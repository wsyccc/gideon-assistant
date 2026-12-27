# -*- coding: utf-8 -*-
"""The two graphs of the conversation calendar (only via adapters/flowgraph). Manual docs/design/convo-cal-flow.md.

- `convo-cal` (walks a thread's changes one by one): judge → per item [past / still waiting / unsure / handled / code gate] → read calendar [narrow / wide] →
  [replacement judge] → plan [already so / ask / clash check / write] → execute [ok / unknown / failed: retry or ask a person] → record note.
- `convo-thread` (one thread, one round): wait or not → changed or not → judge (the graph above as subgraph) → record signature → hand out the result (the scheduled round pushes via the entry graph;
  the convo node of the family message entry graph = returns the branch result).
Pure rules are in core.py / replace.py; production Gmail / Klasso reads, executor and push are in watch.py.
Side effects: calendar writes only in the write node (executor + request_id + read-back), saved to disk as soon as written; **no checkpointer** (cross-round truth = state file and executor receipts,
a process death means the next round rereads and recomputes, ⛔ never resumes an old plan mid-graph).
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, TypedDict

from gideon.adapters import flowgraph as FG
from gideon.msgentry import ledger as L

from services.convo_cal import core as K
from services.convo_cal import replace as RP

FLOW = "convo-cal"
THREAD_FLOW = "convo-thread"
MAX_TRIES = 3
WIDE_CHUNK = 62                                # max days of calendar.events (config/capabilities.toml)
PAST_DAYS = WIDE_CHUNK                         # cancel / move read this many days back: the original occurrence may have been moved to a past day


def _noop(*_a, **_k) -> None:
    return None


@dataclass
class Deps:
    """External actions one thread needs (production in watch.py; tests inject fakes)."""
    classify: Callable[[str], dict | None]
    read_events: Callable[..., list | None]
    execute: Callable[[str, dict, str], tuple]
    write: bool = True
    save: Callable[[], None] = _noop
    on_write: Callable | None = None
    conflict: Callable[[dict, date], dict] | None = None
    judge: Callable[[str], dict | None] | None = None
    close_clash: Callable[[str, str], bool] | None = None


# ---------------------------------------------------------------- helpers

def wide_starts(today: date, window: int) -> list[date]:
    """Segment start days for reading [today - PAST_DAYS, today + window]."""
    return [today - timedelta(days=PAST_DAYS)] + [today + timedelta(days=i) for i in range(0, window + 1, WIDE_CHUNK)]


def merge(*lists) -> list[dict]:
    out, seen = [], set()
    for lst in lists:
        for e in lst:
            k = (e.get("uid"), e.get("start"), e.get("recurrence_id"))   # two occurrences of a series moved to the same time are each kept
            if k not in seen:
                seen.add(k)
                out.append(e)
    return out


def request_id(p: dict, rec: dict | None) -> str:
    n = int((rec or {}).get("tries") or 0)
    return p["rid"] + (f"-r{n + 1}" if n else "")


def source_label(th: dict) -> str:
    """The clash card's "source" (required; a comment once swallowed it to empty): counterpart + which exchange (Gmail subject / Klasso thread)."""
    who = (th.get("contact") or {}).get("label") or "对方"
    return f"对话「{who}」" + (f" · {th['source']}" if th.get("source") else "")


def clash_check(p: dict, rid: str, th: dict, conflict, today: date) -> dict:
    """Plan creating a new class → clash check subgraph (services/course_change/conflict.py). The card carries this write (when Alex picks "add anyway / drop the old one",
    it writes with the same request_id and later re-judging here is a replay). Clash check error → unreadable (⛔ never taken as no clash)."""
    pr = p["params"]
    a = datetime.fromisoformat(f"{pr['date']}T{pr['start']}:00")
    new = {"key": p.get("rid") or rid,                                   # identity ⛔ without retry suffix -r<n> (a failed write and retry would send another card)
           "title": pr.get("title") or "", "source": source_label(th),
           "slots": [{"start": a.isoformat(), "end": (a + timedelta(minutes=int(pr.get("duration_min") or 60))).isoformat()}],
           "ops": [{"cap": p["cap"], "params": pr, "rid": rid, "what": p.get("line", "")}]}
    try:
        return conflict(new, today) or {}
    except Exception as e:  # broad on purpose — clash check error: this item is judged again next round
        print(f"  clash check failed (judged again next round): {type(e).__name__}")
        return {"verdict": "unreadable"}


def _clash_ask(r: dict) -> str:
    """Clash card id sent earlier when this item was treated as a new class: recorded separately as clash_ask; old state only has it in why (conflict:<id>:held)."""
    m = re.fullmatch(r"conflict:(cx-[0-9a-f]+):held", str(r.get("why") or ""))
    return str(r.get("clash_ask") or (m.group(1) if m else ""))


def close_old_card(r: dict, why: str, close_clash) -> dict:
    """This item went through the clash check as a new class and sent a card → the matter is settled, close that card (⛔ if left, "add anyway" would write its plan and create another class).
    → fields to merge into the item state {clash_ask, clash_closed}; cards not closed are retried every round by `retry_closes` (no model)."""
    ask = _clash_ask(r)
    if not ask or r.get("clash_closed"):
        return {}
    if close_clash is None:                                   # dry-run / not wired: only record the card id
        return {"clash_ask": ask}
    try:
        ok = bool(close_clash(ask, f"往来判出是已有日程改时间:{why}"[:180]))
    except Exception as e:  # broad on purpose — closing failed: record not closed, retry_closes closes it next round
        ok = False
        print(f"  closing old clash card {ask} failed: {type(e).__name__}")
    print(f"  old clash card {ask}: {'closed' if ok else 'not closed, retry next round'}")
    return {"clash_ask": ask, "clash_closed": ok}


def retry_closes(rec: dict, close_clash) -> bool:
    """Items whose calendar is already right (succeeded / already) but the earlier clash card is still open → close again. → whether any new one closed."""
    changed = False
    for v in (rec.get("items") or {}).values():
        if v.get("status") in ("succeeded", "already") and v.get("clash_ask") and not v.get("clash_closed"):
            v.update(close_old_card(v, v.get("why") or "日历已改好", close_clash))
            changed = changed or bool(v.get("clash_closed"))
    return changed


def replace_outcome(rp: dict) -> dict | None:
    """Replacement judge subgraph's verdict → write plan (same shape as core.plan); new → None (core.plan as usual: dedup + clash check + create)."""
    v = rp.get("verdict")
    if v == "already":
        return {"op": "already", "reason": rp.get("why") or "日历里已经是这样"}
    if v == "replace":
        return rp["plan"]
    if v == "ask":
        olds = "、".join(f"「{e.get('summary')}」{K._span(e)}" for e in rp.get("cands") or []) or "已有安排"
        reason = f"那天已有 {olds},判不准是它改了时间还是另加一节,没自动改"      # used for dedup (the fixed part)
        return {"op": "ask", "reason": reason, "show": reason.replace(",没自动改", f"({rp.get('why') or '拿不准'}),没自动改")}
    return None


def we_cancelled(st: dict, day: date, who: str, start: str, thread: str) -> bool:
    """This service itself cancelled that day's class of this counterpart at that time (any thread; Gmail / Klasso say the same thing) → not found now because we deleted it.
    Old records without who count only for this thread."""
    for tk, rec in (st.get("threads") or {}).items():
        for k, v in (rec.get("items") or {}).items():
            kind, d, at, *_ = (k.split("|") + ["", ""])[:3]
            if (kind == "cancel" and d == day.isoformat() and v.get("status") == "succeeded"
                    and at == start and (v.get("who") == who or ("who" not in v and tk == thread))):
                return True
    return False


def checked_plan(p: dict, it: dict, contact: dict, events: list[dict], st: dict, today: date, thread: str = "") -> dict:
    """One more check after core.plan against the range actually read:
    - cancel: not found that day and not cancelled by this service → ask (maybe moved out of readable range, ⛔ do not record "already so");
    - the occurrence found for cancel / move now sits on a past day → ask (⛔ never delete / move the record of a class already held)."""
    title = contact.get("label") or "这节课"
    if it["kind"] == "cancel" and p["op"] == "already" and p.get("missing"):
        if we_cancelled(st, it["date"], str(contact.get("key") or ""), it["orig_start"], thread):
            return p
        return {"op": "ask", "reason": f"家庭日历 {K._fmt(it['date'])} 没找到{title}的安排(可能已经取消过,也可能挪到别的日子了),请看一眼"}
    if p["op"] in ("cancel", "move"):
        occ = p["params"]["occurrence"]
        now_at = next((K._local(e.get("start", "")) for e in events
                       if e.get("uid") == p["params"]["uid"] and K.occurrence_of(e) == occ), None)
        if now_at is not None and now_at.date() < today:
            return {"op": "ask", "reason": f"{K._fmt(it['date'])} 那次早先挪到了 {K._fmt(now_at.date(), now_at.strftime('%H:%M'))}"
                                           "(已经过去),没动日历"}
    return p


def _given_up(r: dict) -> bool:
    return r.get("status") == "failed" and int(r.get("tries") or 0) >= MAX_TRIES      # failed the maximum times and asked a person: ⛔ no more writes


# ---------------------------------------------------------------- graph convo-cal: walk a thread's changes one by one

class ItemState(TypedDict, total=False):
    items: list          # judged entries (core.parse_items)
    i: int               # index of the next item
    it: dict             # current item
    key: str             # current item identity (core.item_key)
    rec: dict            # state previously recorded for the current item
    summ: str
    events: list         # calendar read for the current item
    p: dict              # write plan of the current item (core.plan shape)
    result: tuple        # executor (status, result, message)
    go: str              # exit label of the current node


class ItemFlow:
    """Handles one thread at a time: bound to the thread's state (st) and external actions. Changes / questions are written into the thread's `note`."""

    def __init__(self, th: dict, st: dict, conf: dict, today: date, deps: Deps):
        self.th, self.st, self.conf, self.today, self.d = th, st, conf, today, deps
        self.window = int(conf.get("window_days", 400))
        self.complete = True
        self.cache: dict[date, list[dict]] = {}
        self.wide: list[list[dict]] = []
        self.pend: list[str] = []
        self.live: set[str] = set()
        rec = st["threads"].setdefault(th["key"], {"sig": "", "items": {}})
        note = rec.setdefault("note", {})
        note.setdefault("done", [])
        note.setdefault("asks", [])
        self.note = note
        self.items_st = rec["items"]

    # ---- judge and per-item routing ----
    def judge(self, s: dict) -> dict:
        applied = [{"kind": "new", "date": v.get("slot", "")[:10], "new_start": v.get("slot", "")[11:]}
                   for v in self.items_st.values() if v.get("status") == "succeeded" and v.get("slot")]
        prompt = K.build_prompt(self.th["contact"].get("label", ""), self.th["msgs"], self.today, [], applied)
        data = self.d.classify(prompt)
        raw = data.get("items") if isinstance(data, dict) else None
        if not isinstance(raw, list) or any(not isinstance(x, dict) for x in raw):   # invalid structure = judge failed, ⛔ not an empty result
            if data is not None:
                print(f"{self.th['key']} judge failed: items is not an array of entries")
            self.complete = False
            return {"go": "fail"}
        items = K.parse_items(data)
        for it in items:                                      # log each verdict (for replay / debugging; no message bodies)
            print(f"{self.th['key']} judged: {it['kind']}/{it['status']}/{it['basis']} #{it['proposal_msg']}→#{it['final_msg']} "
                  f"{it['date']} {it['orig_start']}→{it['new_date'] or ''} {it['new_start']}-{it['new_end']}:{it['summary_zh'][:60]}")
        self.live = {K.item_key(x) for x in items if x["status"] == "confirmed"}   # items still valid this round (events written are not move candidates for other items)
        return {"go": "ok", "items": items, "i": 0}

    def pick(self, s: dict) -> dict:
        items, i = s.get("items") or [], int(s.get("i") or 0)
        if i >= len(items):
            return {"go": "done"}
        it = items[i]
        k = K.item_key(it)
        return {"go": "item", "i": i + 1, "it": it, "key": k, "rec": self.items_st.get(k) or {},
                "summ": it["summary_zh"] or k, "events": [], "p": {}, "result": ()}

    def sort(self, s: dict) -> dict:
        it, r = s["it"], s["rec"]
        ds = [d for d in (it["date"], it["new_date"]) if d is not None]
        if ds and max(ds) < self.today:
            return {"go": "past"}
        if it["status"] == "pending":
            return {"go": "pending"}
        if it["status"] in ("withdrawn", "unsure"):
            return {"go": "doubt"}
        done = r.get("status") in ("succeeded", "already", "unknown")   # unknown outcome: ⛔ no rerun, already asked
        return {"go": "settled" if done or _given_up(r) else "open"}

    def past(self, s: dict) -> dict:
        """Already past (old threads read on the first round): record silently, ⛔ no question, no push."""
        if not s["rec"]:
            self.items_st[s["key"]] = {"status": "past", "summary": s["summ"]}
        return {"go": ""}

    def hold(self, s: dict) -> dict:
        r = s["rec"]
        if r.get("status") not in ("succeeded", "already"):
            if not (r.get("status") == "unknown" or _given_up(r)):   # ⛔ do not overwrite: it would be written again when judged confirmed
                self.items_st[s["key"]] = {**r, "status": "pending", "summary": s["summ"]}
            self.pend.append(s["summ"])
        return {"go": ""}

    def doubt(self, s: dict) -> dict:
        it, r = s["it"], s["rec"]
        if it["status"] == "withdrawn" and not any(v.get("status") == "succeeded" for v in self.items_st.values()):
            return {"go": ""}                                 # withdrew an item we never wrote: nothing to do
        if not r.get("asked"):
            why = "对方 / 双方又撤了,没自动改回" if it["status"] == "withdrawn" else "模型拿不准"
            self.note["asks"].append(f"{s['summ']}({why})")
            self.items_st[s["key"]] = {**r, "status": r.get("status") or it["status"], "asked": True, "summary": s["summ"]}
        return {"go": ""}

    def gate(self, s: dict) -> dict:
        it, r = s["it"], s["rec"]
        skip = K.not_ours(it, self.th["contact"])
        if skip:                                              # structurally not ours to write: record silently without asking (else Klasso group sends would flood the group)
            print(f"  not this service's, neither written nor asked: {skip}")
            self.items_st[s["key"]] = {**r, "status": "skip", "summary": s["summ"], "why": skip}
            return {"go": "skip"}
        why = K.gate(it, self.th["msgs"], self.today, self.window)   # re-judge when a previously asked thread gets new messages: confirmation / date may now be complete
        if why:
            return {"go": "reject", "p": {"op": "ask", "reason": why, "show": f"没自动改:{why}"}}
        return {"go": "pass"}

    # ---- read calendar ----
    def _events_for(self, *ds) -> list[dict] | None:
        got = []
        for d in ds:
            if d is None:
                continue
            if d not in self.cache:
                ev = self.d.read_events(d - timedelta(days=7))   # a week either side: the same uid on other days = recurring series (core.plan)
                if ev is None:
                    return None
                self.cache[d] = ev
            got.append(self.cache[d])
        return merge(*got)

    def _events_wide(self) -> list[dict] | None:
        """The whole [today - PAST_DAYS, today + window] (max 62 days per call, read in segments; once per thread, cleared with the cache after a write)."""
        if not self.wide:
            out = []
            for d in wide_starts(self.today, self.window):
                ev = self.d.read_events(d, WIDE_CHUNK)
                if ev is None:
                    return None
                out += ev
            self.wide.append(out)
        return self.wide[0]

    def read_near(self, s: dict) -> dict:
        it = s["it"]
        evs = self._events_for(it["date"], it["new_date"])
        if evs is None:
            self.complete = False                             # calendar unreadable: judge this item next round
            return {"go": "unread"}
        if it["kind"] in ("cancel", "move"):
            return {"go": "wide", "events": evs}
        return {"go": "match" if it["kind"] == "new" and not it["replaces"] else "plan", "events": evs}

    def read_far(self, s: dict) -> dict:
        """The original occurrence may have been moved far away (the moved instance's recurrence_id stays the original day): cancel / move always read the full range first.
        ⛔ Looking at one week only: cancelling after a far move records already; and if another same-keyword entry sits on the original day, the wrong one is changed."""
        wide = self._events_wide()
        if wide is None:
            self.complete = False
            return {"go": "unread"}
        return {"go": "ok", "events": merge(s["events"], wide)}

    # ---- plan ----
    def _op_label(self, p: dict) -> str:
        if p["op"] in ("already", "ask"):
            return p["op"]
        return "clash" if p["op"] == "create" and self.d.conflict is not None else "write"

    def match_old(self, s: dict) -> dict:
        """A newly agreed class: first check whether it is a time change of one already in the calendar (subgraph convo-replace)."""
        it, k, r = s["it"], s["key"], s["rec"]
        keep = {v["uid"] for kk, v in self.items_st.items() if kk in self.live and kk != k and v.get("uid")}
        rp = RP.decide(it, self.th["contact"], self.th, s["events"], judge=self.d.judge, keep=keep)
        if rp.get("verdict") == "retry":
            n = int(r.get("judge_tries") or 0) + 1
            if n < MAX_TRIES:
                self.items_st[k] = {**r, "status": r.get("status") or "judge-retry", "judge_tries": n, "summary": s["summ"]}
                self.complete = False                         # judge model did not answer: judge next round (⛔ no create as new, ⛔ no asking)
                return {"go": "retry"}
            rp = {**rp, "verdict": "ask", "why": f"判读模型连续 {n} 次没答"}   # never answers: stop spending, ask once
        r = {kk: vv for kk, vv in r.items() if kk != "judge_tries"}   # judge answered: clear the no-answer count (⛔ no carry across rounds)
        if k in self.items_st:
            self.items_st[k] = r                              # save to state: if the item needs another round later, the count is cleared
        p = replace_outcome(rp)
        if p is None:
            return {"go": "plan", "rec": r}
        return {"go": self._op_label(p), "rec": r, "p": p}

    def make_plan(self, s: dict) -> dict:
        it = s["it"]
        p = K.plan(it, self.th["contact"], s["events"], self.items_st)
        p = checked_plan(p, it, self.th["contact"], s["events"], self.st, self.today, self.th["key"])
        return {"go": self._op_label(p), "p": p}

    def already(self, s: dict) -> dict:
        r, p = s["rec"], s["p"]
        print(f"  already so, not writing: {p['reason']}")
        r = {**r, **close_old_card(r, p["reason"], self.d.close_clash if self.d.write else None)}
        self.items_st[s["key"]] = {**r, "status": "already", "summary": s["summ"], "why": p["reason"]}
        return {"go": ""}

    def ask(self, s: dict) -> dict:
        r, p = s["rec"], s["p"]
        if r.get("why") != p["reason"]:                       # dedup on the fixed part only; the model's reason is for display (wording varies, ⛔ no re-asking)
            self.note["asks"].append(f"{s['summ']}({p.get('show') or p['reason']})")
        self.items_st[s["key"]] = {**r, "status": "ask", "asked": True, "summary": s["summ"], "why": p["reason"]}
        return {"go": ""}

    def clash(self, s: dict) -> dict:
        """A new class is first checked for clashes with Mia's existing plans (clash check subgraph)."""
        p, r, summ = s["p"], s["rec"], s["summ"]
        g = clash_check(p, request_id(p, r), self.th, self.d.conflict, self.today)
        v = g.get("verdict")
        if v not in ("clear", "held", "skip") or (v == "held" and g.get("unsent")):
            self.complete = False                             # calendar unreadable / clash card not sent: judge next round (⛔ do not record as asked)
            return {"go": "wait"}
        if v == "clear":
            return {"go": "write"}
        why = f"conflict:{g.get('ask')}:{v}"
        if r.get("why") != why:
            olds = "、".join(sorted({c["old_title"] for c in g.get("clashes") or []})) or "已有安排"
            self.note["asks"].append(f"{summ}(跟「{olds}」时间撞了,没自动加,等在冲突卡上定)" if v == "held"
                                     else f"{summ}(Alex 定了不加,没写日历)")
        self.items_st[s["key"]] = {**r, "status": "ask" if v == "held" else "skip", "asked": True, "summary": summ, "why": why,
                                   **({"clash_ask": g["ask"]} if v == "held" and g.get("ask") else {})}   # card id stored apart: why gets rewritten
        return {"go": "held"}

    # ---- execute and record ----
    def write(self, s: dict) -> dict:
        p = s["p"]
        rid = request_id(p, s["rec"])
        if not self.d.write:
            print(f"[dry-run] {p['cap']} {json.dumps(p['params'], ensure_ascii=False)} request_id={rid}")
            if p["op"] == "replace":
                print(f"  replaced existing event (no notification, trace only): {p['line']}")
            else:
                self.note["done"].append(p["line"] + "(dry-run 未写)")
            return {"go": "dry"}
        status, res, msg = self.d.execute(p["cap"], p["params"], rid)
        if status not in ("succeeded", "failed", "rejected", "needs_clarification"):
            status = "unknown"                        # running (still reading back) etc.: may have been written, ⛔ not treated as failed and rewritten with a new id
        return {"go": status if status in ("succeeded", "unknown") else "failed", "result": (status, res, msg)}

    def _base(self, s: dict) -> dict:
        p = s["p"]
        base = {**s["rec"], "op": p["op"], "rid": request_id(p, s["rec"]), "summary": s["summ"], "status": s["result"][0],
                "who": str(self.th["contact"].get("key") or "")}
        if p.get("slot"):
            base["slot"] = p["slot"]
        return base

    def _written(self) -> None:
        self.cache.clear()                                    # calendar changed: later items of the thread reread, no judging on the pre-write calendar
        self.wide.clear()
        self.d.save()                                         # first save "changed" into note (source of the notification), then the shared ledger

    def done_ok(self, s: dict) -> dict:
        p, r, base = s["p"], s["rec"], self._base(s)
        if p["op"] == "create":
            base["uid"] = s["result"][1].get("uid", "")
        elif p.get("uid"):
            base["uid"] = p["uid"]
        self.items_st[s["key"]] = base
        if p["op"] == "replace":                              # replacing an existing event: trace only, no notification
            print(f"  replaced existing event (no notification, trace only): {p['line']} request_id={base['rid']}")
            self.items_st[s["key"]] = {**base, **close_old_card(r, p["line"], self.d.close_clash)}
        else:
            self.note["done"].append(p["line"])
        self._written()
        if self.d.on_write is not None:
            try:
                self.d.on_write(p, base["rid"], self.th, s["it"])
            except Exception as e:  # broad on purpose — ledger busy / disk write failed: only one own_cal entry is lost, ⛔ do not lose the notification
                print(f"  recording own_cal failed (notification unaffected): {type(e).__name__}")
        return {"go": ""}

    def unknown(self, s: dict) -> dict:
        self.items_st[s["key"]] = {**self._base(s), "asked": True}
        self.note["asks"].append(f"{s['summ']}(已提交改日历但没确认结果,⛔ 没重试,请看一下家庭日历:{s['result'][2][:80]})")
        self._written()
        return {"go": ""}

    def failed(self, s: dict) -> dict:
        tries = int(s["rec"].get("tries") or 0) + 1
        self.items_st[s["key"]] = {**self._base(s), "status": "failed", "tries": tries, "why": s["result"][2]}
        return {"rec": self.items_st[s["key"]]}

    def give_up(self, s: dict) -> dict:
        """On hitting the cap, always tell a person (even if asked before for another reason), then write no more."""
        r = s["rec"]
        self.items_st[s["key"]] = {**r, "asked": True}
        self.note["asks"].append(f"{s['summ']}(改日历失败 {r['tries']} 次:{s['result'][2][:80]})")
        return {"go": ""}

    def record(self, s: dict) -> dict:
        items = s.get("items") or []
        self.note["pend"] = self.pend

        def handled(it: dict) -> bool:
            r = self.items_st.get(K.item_key(it))
            if r is None:                                     # unwritten dry-run items are not saved; withdrawn never-written ones are skipped
                return not self.d.write and it["status"] != "withdrawn"
            if r.get("status") == "failed" and not r.get("asked"):
                return False                                  # failed write will retry and nobody was told: calendar not changed, caldiff still asks for that day
            return r.get("status") not in ("past", "skip", "judge-retry")   # replacement judge not answered yet: calendar untouched, caldiff still asks
        self.note["days"] = sorted({d.isoformat() for it in items if handled(it)
                                    for d in (it["date"], it["new_date"]) if d is not None and d >= self.today})
        return {"go": ""}

    # ---- routing ----
    def after_judge(self, s: dict) -> str:
        return s["go"]

    def after_pick(self, s: dict) -> str:
        return s["go"]

    def after_sort(self, s: dict) -> str:
        return s["go"]

    def after_gate(self, s: dict) -> str:
        return s["go"]

    def after_read_near(self, s: dict) -> str:
        return s["go"]

    def after_read_far(self, s: dict) -> str:
        return s["go"]

    def after_match(self, s: dict) -> str:
        return s["go"]

    def after_plan(self, s: dict) -> str:
        return s["go"]

    def after_clash(self, s: dict) -> str:
        return s["go"]

    def after_write(self, s: dict) -> str:
        return s["go"]

    def after_failed(self, s: dict) -> str:
        return "give_up" if int(s["rec"].get("tries") or 0) >= MAX_TRIES else "retry"

    def build(self):
        ops = {"already": "already", "ask": "ask", "write": "write"}
        nodes = {"judge": self.judge, "pick": self.pick, "sort": self.sort, "past": self.past, "hold": self.hold,
                 "doubt": self.doubt, "gate": self.gate, "read_near": self.read_near, "read_far": self.read_far,
                 "match_old": self.match_old, "make_plan": self.make_plan, "already": self.already, "ask": self.ask,
                 "clash": self.clash, "write": self.write, "done_ok": self.done_ok, "unknown": self.unknown,
                 "failed": self.failed, "give_up": self.give_up, "record": self.record}
        branches = {
            "judge": (self.after_judge, {"ok": "pick", "fail": FG.END}),
            "pick": (self.after_pick, {"item": "sort", "done": "record"}),
            "sort": (self.after_sort, {"past": "past", "pending": "hold", "doubt": "doubt", "settled": "pick", "open": "gate"}),
            "gate": (self.after_gate, {"skip": "pick", "reject": "ask", "pass": "read_near"}),
            "read_near": (self.after_read_near, {"unread": "pick", "wide": "read_far", "match": "match_old", "plan": "make_plan"}),
            "read_far": (self.after_read_far, {"unread": "pick", "ok": "make_plan"}),
            "match_old": (self.after_match, {**ops, "retry": "pick", "plan": "make_plan"}),
            "make_plan": (self.after_plan, {**ops, "clash": "clash"}),
            "clash": (self.after_clash, {"write": "write", "held": "pick", "wait": "pick"}),
            "write": (self.after_write, {"dry": "pick", "succeeded": "done_ok", "unknown": "unknown", "failed": "failed"}),
            "failed": (self.after_failed, {"retry": "pick", "give_up": "give_up"}),
        }
        edges = [(n, "pick") for n in ("past", "hold", "doubt", "already", "ask", "done_ok", "unknown", "give_up")]
        return FG.build(ItemState, nodes, entry="judge", edges=[*edges, ("record", FG.END)], branches=branches, name=FLOW)


def process(th: dict, st: dict, conf: dict, today: date, *, classify, read_events, execute, write: bool, save=_noop,
            on_write=None, conflict=None, judge=None, close_clash=None) -> bool:
    """Changes / questions are appended to the thread's `note` (saved after each successful write: after a mid-thread crash the next round still reports it), pending ones go to note["pend"],
    and note["days"] holds the days of items really handled this round (written / already so / asked / pending / failed; not past, not ours, or withdrawn never-written ones)
    (the entry graph passes them to the calendar comparison: the conversation calendar owns those days, ⛔ it does not ask again).
    on_write(plan, request_id, thread, judged item): each successful write is recorded in the shared ledger "calendar changes made by Gideon".
    judge: model that first checks whether a newly agreed class is a change of an existing event (replace.py subgraph convo-replace); None = ask when there are candidates (tests / not wired).
    A replacement (op=replace) leaves a trace only (ledger + receipt + log), ⛔ not in the notification.
    close_clash(id, reason): the clash card sent earlier when this item was treated as new is closed once the replacement is written / read as already so.
    → ok; False = model / calendar read failed, retry next round (signature not updated); a calendar read failure skips only that item, earlier writes still go into the notification."""
    deps = Deps(classify=classify, read_events=read_events, execute=execute, write=write, save=save, on_write=on_write,
                conflict=conflict, judge=judge, close_clash=close_clash)
    run = ItemFlow(th, st, conf, today, deps)
    FG.invoke_detached(run.build(), {"go": ""})
    return run.complete


# ---------------------------------------------------------------- handed-out results: the duty to notify lives only in the state file

def thread_keys(th: dict) -> tuple[list[str], list[str]]:
    """Ledger keys: (all keys of the matter, message keys to record this time). Gmail = thread + each Message-ID; Klasso = conversation + each message id
    (klasso-watch matches by `klasso.msg:<id>` when pushing it: scheduled round said it first → elsewhere; it said first → the scheduled round stops waiting)."""
    k = str(th.get("key", ""))
    if k.startswith("gmail:"):
        msgs = [f"gmail.msg:{m['id']}" for m in th.get("msgs") or [] if str(m.get("id", "")).startswith("<")]
        return [f"gmail.thread:{k[6:]}", *msgs], msgs
    msgs = [f"klasso.msg:{m['id']}" for m in th.get("msgs") or [] if m.get("id") and m.get("id") != "None"]
    return [f"klasso.conv:{k.split(':', 1)[-1]}", *msgs], msgs


def _union(*lists) -> list:
    return list(dict.fromkeys(x for lst in lists for x in lst or ()))


def said(part: dict) -> bool:
    return bool(part.get("done") or part.get("asks"))


def hand_off(rec: dict, th: dict, part: dict, *, by: str, now_ts: float, judged: bool = True) -> dict:
    """Hand the branch result to the entry graph: move notification content from note into rec["handed"] (the duty stays with this service until delivered); an undelivered earlier one of the same source is merged in.
    → parts for the entry graph (ones with something to say carry handoffs ids; after a successful push the entry graph records by id)."""
    old = [h for h in rec.get("handed") or [] if h.get("by") == by]
    if old:
        prev = [h["part"] for h in old]
        for k in ("done", "asks", "keywords"):
            part[k] = _union(*(p.get(k) for p in prev), part.get(k))
        if not judged:                                        # not re-judged this round: keep previous pending / handled days; re-judged: this round wins
            part["pend"], part["days"] = prev[-1].get("pend") or [], prev[-1].get("days") or []
        part["mail"] = part.get("mail") or prev[-1].get("mail") or {}
    if not said(part):
        return part
    keys, msg_keys = thread_keys(th)
    at = min([h["at"] for h in old] + [now_ts])               # counted from the first non-delivery; the same words after delivery = new id
    hid = hashlib.sha256(json.dumps([th["key"], by, at, part.get("done"), part.get("asks")], ensure_ascii=False).encode()).hexdigest()[:16]
    part["handoffs"] = [hid]
    rec["handed"] = [h for h in rec.get("handed") or [] if h.get("by") != by] + [
        {"id": hid, "by": by, "at": at, "keys": keys, "msg_keys": msg_keys, "part": dict(part)}]
    return part


def delivered(h: dict, lg) -> bool:
    return bool(lg.status(L.HANDOFF_PREFIX + h["id"]))


# ---------------------------------------------------------------- graph convo-thread: one thread per round

class ThreadState(TypedDict, total=False):
    go: str
    ran: bool
    part: dict
    out: dict            # what the entry branch returns (None = not finished)


@dataclass
class ThreadJob:
    """What one thread round needs. entry_by non-empty = branch of the family message entry graph (return the result); empty = scheduled round (pushes via the entry graph itself)."""
    th: dict
    st: dict
    sig: str
    stale: Callable[[dict], bool]                    # does this thread need (re)judging
    judge_items: Callable[[], bool]                  # run the convo-cal graph → finished or not
    note_part: Callable[[dict, dict], dict]
    ledger: Callable[[], Any]
    save: Callable[[], None] = _noop
    wait: Callable[[], str] = field(default=lambda: "")     # scheduled round: wait for the other watcher? → whom / ""
    close_clash: Callable | None = None
    notify: Callable[[dict], None] = _noop           # scheduled round: compose into the outbox via the entry graph
    entry_by: str = ""
    part_name: str = ""                              # the entry branch result's name in the ledger
    now_ts: float = 0.0
    incomplete: bool = False


class ThreadFlow:
    def __init__(self, job: ThreadJob):
        self.j = job

    def admit(self, s: dict) -> dict:
        j = self.j
        if j.wait():
            return {"go": "wait"}
        rec = j.st["threads"].get(j.th["key"]) or {}
        if j.close_clash is not None and retry_closes(rec, j.close_clash):
            j.save()                                          # old clash cards not closed last round: retried every round (no model)
        return {"go": "judge" if j.stale(rec) else "same", "ran": False}

    def judge(self, s: dict) -> dict:
        if self.j.judge_items():
            return {"go": "ok", "ran": True}
        self.j.incomplete = True
        rec = self.j.st["threads"].get(self.j.th["key"])
        if rec is not None:
            rec["sig"] = ""                               # not finished: clear the signature so the next round re-judges (⛔ not skipped because another item was written)
        return {"go": "incomplete", "ran": True}

    def sign(self, s: dict) -> dict:
        self.j.st["threads"][self.j.th["key"]]["sig"] = self.j.sig
        return {"go": ""}

    def give_back(self, s: dict) -> dict:
        """Entry branch not finished: state saved (written items recorded), the whole mail comes again next round."""
        self.j.save()
        return {"go": ""}

    def collect(self, s: dict) -> dict:
        j = self.j
        rec = j.st["threads"].get(j.th["key"]) or {}
        part = j.note_part(j.th, rec.get("note") or {})
        if j.entry_by:
            return {"go": "hand", "part": part}
        return {"go": "notify" if s.get("ran") or said(part) else "quiet", "part": part}

    def hand(self, s: dict) -> dict:
        """First save "who it was handed to" (clearing note), then put it in the ledger as a draft: after a crash the next branch run takes it back from handed."""
        j = self.j
        rec = j.st["threads"].setdefault(j.th["key"], {"sig": "", "items": {}})
        if rec.get("handed"):                                 # delivered but not yet settled by the scheduled round ⛔ do not merge in and say again
            with j.ledger() as lg:
                rec["handed"] = [h for h in rec["handed"] if not delivered(h, lg)]
        part = hand_off(rec, j.th, dict(s["part"]), by=j.entry_by, now_ts=j.now_ts, judged=bool(s.get("ran")))
        rec["note"] = {}
        j.save()
        if part.get("handoffs"):
            with j.ledger() as lg:
                lg.put_part(lg.matter(thread_keys(j.th)[0], source="convo-cal"), j.part_name, part)
        return {"out": part}

    def notify(self, s: dict) -> dict:
        j = self.j
        j.notify(s["part"])
        if said(s["part"]):
            j.st["threads"][j.th["key"]]["note"] = {}
        return {"go": ""}

    # ---- routing ----
    def after_admit(self, s: dict) -> str:
        return s["go"]

    def after_judge(self, s: dict) -> str:
        if s["go"] == "ok":
            return "ok"
        return "retry" if self.j.entry_by else "partial"

    def after_collect(self, s: dict) -> str:
        return s["go"]

    def build(self):
        nodes = {"admit": self.admit, "judge": self.judge, "sign": self.sign, "give_back": self.give_back,
                 "collect": self.collect, "hand": self.hand, "notify": self.notify}
        branches = {
            "admit": (self.after_admit, {"wait": FG.END, "judge": "judge", "same": "collect"}),
            "judge": (self.after_judge, {"ok": "sign", "retry": "give_back", "partial": "collect"}),
            "collect": (self.after_collect, {"hand": "hand", "notify": "notify", "quiet": FG.END}),
        }
        edges = [("sign", "collect"), ("give_back", FG.END), ("hand", FG.END), ("notify", FG.END)]
        return FG.build(ThreadState, nodes, entry="admit", edges=edges, branches=branches, name=THREAD_FLOW)


def run_thread_round(job: ThreadJob) -> dict:
    """Run one thread for one round → the graph's final state (out = entry branch result)."""
    return FG.invoke_detached(ThreadFlow(job).build(), {"go": ""})
