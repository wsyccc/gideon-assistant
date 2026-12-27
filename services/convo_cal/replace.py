# -*- coding: utf-8 -*-
"""Conversation calendar: is a newly agreed class "a change to an existing event" (subgraph convo-replace, only via adapters/flowgraph).

The problem: a teacher moved a make-up class by 15 minutes, agreed in the thread; the calendar already had an event created by an Elsa chat
(not recorded by this service, title without the course keyword). convo-cal only knew its own / registered keywords, called it a new class -> conflict check hit the old one -> decision card.
Rule: an existing event of the same teacher / thread / child on that day, where the thread shows a time change, is a replacement: update_event + read-back, ⛔ no card,
only a trace in the ledger / receipts; ask only when replace vs. add can't be told.

    find (code: same day, timed, not a school-day period, and title / notes carry this teacher's keyword / name / new class title, or notes mention this thread)
      ├─ no candidate → new (as before: conflict check before creating)
      ├─ one already at the new time → already ("already so, not written")
      └─ candidates → judge (model via runner: reads the whole thread + candidates; which one is replaced / really new / unsure)
                   └─ plan (code: replace → update_event / move_occurrence plan); bad / unsure answer → ask; no tier answered → retry (judge next round)

Who is "the same teacher", which day, whether it's already at the new time is all code; the model only judges "is this class in the thread a time change of this calendar entry".
Spec: "replacing an existing event" in docs/design/convo-cal.md.
"""
# Chinese by design: the model prompt, the reasons shown on cards and the calendar texts.
from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
from collections.abc import Callable
from datetime import date, datetime, time
from pathlib import Path
from typing import TypedDict

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from gideon.adapters import flowgraph as FG
from services.convo_cal import core as K

log = logging.getLogger(__name__)

FLOW = "convo-replace"
ACTIONS = ("replace", "new", "unsure")
MAX_CANDS = 6                                   # more events than this for one teacher on one day = abnormal, ask
SUBJECT_MIN = 16                                # minimum thread subject length to serve as identity (generic subjects are too short)
_SUBJ_RE = re.compile(r"^\s*((re|fwd?|答复|回复|转发)\s*[:：]\s*)+", re.I)


class State(TypedDict, total=False):
    item: dict           # the item that passed the code gate (kind=new, no replaces)
    contact: dict
    thread: dict         # {key, source, msgs}
    events: list         # family calendar around that day (calendar.events)
    keep: list           # uids written by other still-valid items of this thread this round (not candidates)
    cands: list          # existing events of the same day, same teacher / thread
    verdict: str         # new / already / replace / ask / retry(模型没答,下轮再判)
    pick: int            # number of the candidate the model picked (from 1)
    why: str
    plan: dict           # write plan for replace (same shape as core.plan)


# ---------------------------------------------------------------- pure rules

def _thread_refs(thread: dict) -> list[str]:
    """Identifiers of the thread itself (thread id / subject in notes of events created by other entries): thread id, subject without Re: (>= SUBJECT_MIN chars;
    generic ones like "Lesson time" / "Schedule change" ⛔ would pull other teachers' events of that day into the candidates)."""
    key = str(thread.get("key") or "")
    tail = key.split(":", 1)[1] if ":" in key else ""
    out = [tail] if len(tail) >= 8 else []
    for m in thread.get("msgs") or []:
        s = _SUBJ_RE.sub("", str(m.get("subject") or "")).strip()
        if len(s) >= SUBJECT_MIN and s not in out:
            out.append(s)
    return out


def party_words(contact: dict) -> list[str]:
    """Words this party may appear as in the calendar: registered keywords + new class title + name (`names`, e.g. Jamie)."""
    ws = list(contact.get("keywords") or []) + [contact.get("new_title") or ""] + list(contact.get("names") or [])
    return [str(w) for w in ws if w and len(str(w).strip()) >= 2]


def _has(word: str, text: str) -> bool:
    """Word in text: pure English / digits match as whole words (Mel ⛔ hits Melody); with Chinese, substring."""
    w = word.strip().lower()
    if re.fullmatch(r"[\w .'\-]+", w, re.A):
        return re.search(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])", text) is not None
    return w in text


def same_party(e: dict, contact: dict, thread: dict) -> bool:
    """Title / notes carry this teacher's words, or notes mention this thread (thread id / subject) = same teacher / source."""
    text = f"{e.get('summary') or ''}\n{e.get('description') or ''}".lower()
    return any(_has(w, text) for w in party_words(contact) + _thread_refs(thread))


def new_slot(it: dict) -> tuple[date, datetime, datetime | None]:
    nd = it["new_date"] or it["date"]
    ns = datetime.combine(nd, time.fromisoformat(it["new_start"]), tzinfo=K.TZ)
    ne = datetime.combine(nd, time.fromisoformat(it["new_end"]), tzinfo=K.TZ) if it["new_end"] else None
    return nd, ns, ne


def candidates(it: dict, contact: dict, thread: dict, events: list[dict], keep=frozenset()) -> list[dict]:
    """Existing events on the same day, timed, ⛔ not school-day periods, of the same teacher / thread (including ones from other entries).
    keep = uids written by other still-valid items of this thread this round (two classes booked the same day: ⛔ don't move the other one as a "time change")."""
    nd = new_slot(it)[0]
    out, seen = [], set()
    for e in events or ():
        s = K._local(e.get("start", ""))
        if s is None or len(str(e.get("start") or "")) <= 10 or s.date() != nd:
            continue
        if str(e.get("uid", "")).startswith(K.SCHOOLDAY_PREFIX) or e.get("uid") in keep or not same_party(e, contact, thread):
            continue
        k = (e.get("uid"), e.get("recurrence_id") or e.get("start"))
        if k not in seen:
            seen.add(k)
            out.append(e)
    return out


def at_new_time(e: dict, ns: datetime, ne: datetime | None) -> bool:
    if K._local(e.get("start", "")) != ns:
        return False
    return ne is None or K._local(e.get("end", "")) == ne


def build_prompt(it: dict, contact: dict, thread: dict, cands: list[dict]) -> str:
    nd, ns, ne = new_slot(it)
    msgs = "\n\n".join(f"[#{m['idx']}] {K.side_label(m.get('side', ''))}({m.get('who') or '?'})· {m.get('when')}\n"
                       + str(m.get("text") or "")[:1200] for m in (thread.get("msgs") or [])[-12:])
    cs = "\n".join(f"[{i}] 「{e.get('summary')}」{K._span(e)}"
                   + (f";备注:{str(e.get('description') or '').strip()[:300]}" if e.get("description") else "")
                   for i, e in enumerate(cands, 1))
    new = f"{nd.isoformat()} {ns:%H:%M}" + (f"–{ne:%H:%M}" if ne else "")
    return (
        f"我们家跟「{contact.get('label') or '老师'}」的一整段往来如下(按时间顺序;我方 = 我们家,对方 = 老师 / 机构)。\n\n{msgs}\n\n"
        f"从这段往来里读出:双方谈妥了一节课,时间 {new}(原话:「{it.get('quote') or ''}」;摘要:{it.get('summary_zh') or ''})。\n"
        f"家庭日历里同一天已经有这位老师的这些安排(可能是别的入口按更早的说法建的):\n{cs}\n\n"
        "任务:按整段往来判断,谈妥的这节课是不是上面某一条安排**改了时间 / 改了时长**(同一节课,之前说的时间被后来的说法取代),"
        "还是另外再加的一节(原来那条照样上)。\n"
        "- action:replace = 是某一条改了时间(填 pick = 那一条的编号);new = 另外加的一节、原来的照上;unsure = 读不出来。\n"
        "- why:一句中文理由(引往来里的关键说法,如「老师问 2:30 行不行、我方确认」)。\n"
        '只回 JSON:{"action": "", "pick": null, "why": ""}')


def check_answer(data, n: int) -> tuple[str, int, str]:
    """Code gate on the model answer -> (action, pick, why); bad -> ("unsure", 0, reason)."""
    if not isinstance(data, dict):
        return "unsure", 0, "模型没答"
    act = str(data.get("action") or "").strip().lower()
    if act not in ACTIONS:
        return "unsure", 0, f"模型答的 action 不认识:{act[:20]}"
    why = str(data.get("why") or "").strip()[:200]
    if act != "replace":
        return act, 0, why
    pick = K._i(data.get("pick"))
    if pick is None or not 1 <= pick <= n:
        return "unsure", 0, f"模型说是替换,可没指出是哪一条(pick={data.get('pick')!r})"
    return act, pick, why


def _uid8(uid: str) -> str:
    return hashlib.sha1(uid.encode()).hexdigest()[:10]


def replace_plan(it: dict, contact: dict, e: dict, events: list[dict]) -> dict:
    """Replace that entry -> write plan (same shape as core.plan: op / cap / params / rid / uid / slot / line).
    One occurrence of a series -> move_occurrence; single event -> update_event (require_single: on a series ⛔ don't move it all).
    No end in the source: ⛔ don't write a guessed end; the capability keeps the duration at write time. request_id depends only on event identity + new time."""
    nd, ns, ne = new_slot(it)
    tail = f"{ns:%Y%m%dT%H%M}" + (f"-{ne:%H%M}" if ne else "")   # with the end: a duration-only change (14:30–15:15 -> 15:30) ⛔ must not hit the previous id and be replayed
    new_span = f"{ns:%H:%M}" + (f"–{ne:%H:%M}" if ne else "")
    line = f"{K._fmt(nd)}「{e.get('summary')}」{K._span(e)} 改到 {new_span}(按「{contact.get('label') or ''}」往来替换已有日程)"
    recurring = bool(e.get("recurrence_id")) or any(o.get("uid") == e.get("uid") and str(o.get("start", ""))[:10] != str(e.get("start", ""))[:10]
                                                    for o in events)
    slot = f"{nd.isoformat()} {it['new_start']}"
    if recurring:
        occ = K.occurrence_of(e)
        params = {"uid": e["uid"], "occurrence": occ, "new_start": ns.isoformat(), **({"new_end": ne.isoformat()} if ne else {})}
        return {"op": "replace", "cap": "calendar.move_occurrence", "params": params, "uid": e["uid"], "slot": slot,
                "rid": f"convo-repl-{_uid8(e['uid'])}-{occ[:16].replace('-', '').replace(':', '')}-{tail}", "line": line}
    note = f"[按「{contact.get('label') or ''}」往来改时间] {K._span(e)} → {new_span}:「{str(it.get('quote') or '')[:120]}」"
    params = {"uid": e["uid"], "scope": "series", "start": ns.isoformat(), **({"end": ne.isoformat()} if ne else {}),
              "require_single": True, "notes_append": note}
    return {"op": "replace", "cap": "calendar.update_event", "params": params, "uid": e["uid"], "slot": slot,
            "rid": f"convo-repl-{_uid8(e['uid'])}-{tail}", "line": line}


# ---------------------------------------------------------------- subgraph

class ReplaceFlow:
    def __init__(self, judge: Callable[[str], dict | None] | None):
        self.judge_fn = judge

    def find(self, s: dict) -> dict:
        it = s["item"]
        cs = candidates(it, s["contact"], s["thread"], s.get("events") or [], frozenset(s.get("keep") or ()))
        _nd, ns, ne = new_slot(it)
        hit = next((e for e in cs if at_new_time(e, ns, ne)), None)
        if hit is not None:
            return {"cands": cs, "verdict": "already", "why": f"「{hit.get('summary')}」已经是 {K._fmt(ns.date(), ns.strftime('%H:%M'))}"}
        if not cs:
            return {"cands": [], "verdict": "new", "why": "那天没有这位老师 / 这条往来的已有安排"}
        if len(cs) > MAX_CANDS:
            return {"cands": cs, "verdict": "ask", "why": f"那天这位老师的安排有 {len(cs)} 条,不知道改哪条"}
        return {"cands": cs}

    def judge(self, s: dict) -> dict:
        if self.judge_fn is None:
            return {"verdict": "ask", "why": "没接判读模型"}
        prompt = build_prompt(s["item"], s["contact"], s["thread"], s["cands"])   # build the prompt outside try: a bug of this repo ⛔ must not count as "model didn't answer"
        try:
            data = self.judge_fn(prompt)
        except (RuntimeError, OSError, ValueError, LookupError, TypeError) as e:   # model call error: same as no answer, ⛔ no guessing
            log.warning("replace judgement error:%s", type(e).__name__)
            data = None
        if data is None:                                 # no tier answered ≠ unsure: judge next round (⛔ don't create as new, ⛔ don't bother anyone)
            return {"verdict": "retry", "why": "替换判读模型没答"}
        act, pick, why = check_answer(data, len(s["cands"]))
        if act == "unsure":
            return {"verdict": "ask", "why": why or "模型拿不准"}
        return {"verdict": act, "pick": pick, "why": why}

    def plan(self, s: dict) -> dict:
        e = s["cands"][int(s["pick"]) - 1]
        return {"plan": replace_plan(s["item"], s["contact"], e, s.get("events") or [])}

    # ---- routes
    def after_find(self, s: dict) -> str:
        return "end" if s.get("verdict") else "judge"

    def after_judge(self, s: dict) -> str:
        return "plan" if s.get("verdict") == "replace" else "end"

    def build(self):
        return FG.build(State, {"find": self.find, "judge": self.judge, "plan": self.plan}, entry="find",
                        edges=[("plan", FG.END)],
                        branches={"find": (self.after_find, {"judge": "judge", "end": FG.END}),
                                  "judge": (self.after_judge, {"plan": "plan", "end": FG.END})},
                        name=FLOW)


def decide(it: dict, contact: dict, thread: dict, events: list[dict], *, judge=None, keep=()) -> dict:
    """→ {verdict: new / already / replace / ask / retry, why, plan?, cands}。"""
    out = ReplaceFlow(judge).build().invoke({"item": it, "contact": contact, "thread": thread, "events": list(events or []),
                                             "keep": sorted(keep)})
    return {k: out.get(k) for k in ("verdict", "why", "plan", "cands") if k in out}


def judge_real(prompt: str) -> dict | None:
    """Through the unified runner (local Qwen first -> Codex -> agy -> Claude); all failed -> None (the caller asks, ⛔ no guessing)."""
    from gideon.agents.runner import AgentTask, run_agent
    res = run_agent(AgentTask(name="convo-replace", prompt=prompt, expect="json", required_keys=("action",), tools="none",
                              timeout_sec=300, priority="background", think="medium"))
    if not res.ok or not isinstance(res.data, dict):
        print("replace judgement model failed:" + res.summary())
        return None
    print("replace judgement:" + json.dumps(res.data, ensure_ascii=False)[:300])
    return res.data
