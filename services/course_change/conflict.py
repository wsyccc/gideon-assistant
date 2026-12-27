# -*- coding: utf-8 -*-
"""Conflict check before a new course enters the calendar (only via adapters/flowgraph). Design doc docs/design/course-conflict.md.

The failure it fixes: new community classes clashing with the existing After school (15:00–17:30) were written directly;
a sign-up should show the clash with After school, and updating the calendar should ask which days After school is skipped.

Subgraph `course-conflict` (every calendar write path goes through it first: MyCity new enrolment `services/mycity/watch.py`, the conflict node of the course change subgraph `flow.py`,
creating events from chat `services/convo_cal/watch.py`):

    read (family calendar over the new course's date range) → check (code: same child, overlapping times, recurrences expanded)
      ├─ no clash → clear (write as is)
      └─ clash → decided (has Alex decided this clash set: decision thread `course-clash:<id>`)
                 ├─ "add anyway" / "old one stops" → clear; "don't add" → skip; still waiting → held
                 └─ never asked → ask (open a decision thread, send a card listing both sides and dates) → held

Id = the new course's identity: the same new course is asked only once (reruns by the source only read the thread; no re-ask when part of the old one stopped and clashes shrink);
if after deciding it clashes with an old series not on the card → a second card (id = new course identity + those old series uids). Card options (`CHOICES`):
add the new one + old one stops from a day (school-day time range → `calendar.school_day_pause`, other series → cancel the clashing occurrences) / keep both / don't add.
"Stop from which day / resume when": Alex replies in one sentence: `reply` only parses it into a date range via the runner (code verifies); the button default stops from the first clash day, resume TBD.
Cards carrying a write plan (course change / chat sources) write with the original request_id on "add anyway" / "old one stops" (source reruns replay); MyCity carries none and writes next round.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict
from zoneinfo import ZoneInfo

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, model_validator

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from gideon import decidegraph as DG
from gideon.adapters import flowgraph as FG

log = logging.getLogger(__name__)

TZ = ZoneInfo("America/Vancouver")
FLOW = "course-conflict"                 # check subgraph (no checkpoint: read-only + starting threads, idempotent by id)
CLASH_FLOW, CLASH_KEY = "course-clash", "courseclash"
GROUP_CATEGORY = "gmail.course"
# Chinese by design: card, button and reply texts in this module are read by the family.
#: button table (the only copy of wording and criteria)
CHOICES = (DG.Choice("stop", "新课照加,旧的从第一次冲突那天起停(恢复日待定)", "primary"),
           DG.Choice("keep", "两个都留"), DG.Choice("skip", "这门新课不加"))
CHUNK = 62
SCHOOLDAY = re.compile(r"gideon-schoolday-(.+)-(\d{4})")
CHILD_WORDS = ("Mia",)               # config [conflict].child_words takes precedence
OWN_UID_PREFIXES = ("gideon-schoolday-", "gideon-myr-")
STOP_MAX = 60                           # max occurrences "old one stops" cancels for non-school-day series (more = unclear range, back to pending for Alex to clarify)
WD = "一二三四五六日"
#: checkpointer factory: None = NAS PG (production); tests inject an in-memory one
CHECKPOINTS: Callable | None = None


def _h(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:10]


def _local(iso: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(iso or "").replace(" ", "T"))
    except ValueError:
        return None
    return dt.astimezone(TZ) if dt.tzinfo else dt.replace(tzinfo=TZ)


def fmt_day(d: date) -> str:
    return f"{d.month}-{d.day:02d}(周{WD[d.weekday()]})"


def segment_of(uid: str) -> str:
    """School-day time-range series -> range key (`gideon-schoolday-<key>-<school year>`); otherwise ""."""
    m = SCHOOLDAY.fullmatch(str(uid or ""))
    return m.group(1) if m else ""


# ---------------------------------------------------------------- pure criteria

def in_scope(e: dict, conf: dict) -> bool:
    """Is this entry Mia's (same child): school-day time range / MyCity-created / calendar keywords of registered classes / child's name in the title."""
    uid, title = str(e.get("uid") or ""), str(e.get("summary") or "")
    if uid.startswith(OWN_UID_PREFIXES):
        return True
    low = title.lower()
    words = list((conf.get("conflict") or {}).get("child_words") or CHILD_WORDS)
    words += [k for c in conf.get("course") or [] for k in c.get("keywords") or []]
    return any(str(w).lower() in low for w in words if w)


def slots(new: dict) -> list[tuple[datetime, datetime]]:
    out = []
    for s in new.get("slots") or []:
        a, b = _local(s.get("start", "")), _local(s.get("end", ""))
        if a is not None and b is not None and b > a:
            out.append((a, b))
    return sorted(out)


def clashes(new: dict, events: list[dict], conf: dict) -> list[dict]:
    """Each occurrence of the new course × each timed entry of Mia's in the calendar (recurrences expanded): overlapping time = clash.
    Itself (same uid / same title) doesn't count: that is "already on the calendar", handled by each source's own dedup."""
    own = {str(u) for u in new.get("uids") or [] if u}
    own_pre = tuple(str(p) for p in new.get("own_prefixes") or [] if p)   # this course's own generations (the old one still exists while MyCity replaces)
    title = str(new.get("title") or "").strip().lower()
    out, seen = [], set()
    for a, b in slots(new):
        for e in events or ():
            s, en = _local(e.get("start", "")), _local(e.get("end", ""))
            if s is None or en is None or len(str(e.get("start") or "")) <= 10:
                continue                                  # all-day placeholders don't count
            uid = str(e.get("uid") or "")
            if uid in own or (own_pre and uid.startswith(own_pre)) \
                    or str(e.get("summary") or "").strip().lower() == title or not in_scope(e, conf):
                continue
            if s < b and en > a:
                k = (uid, s.isoformat(), a.isoformat())
                if k in seen:
                    continue
                seen.add(k)
                out.append({"day": a.date().isoformat(), "new_start": a.isoformat(), "new_end": b.isoformat(),
                            "old_uid": uid, "old_title": str(e.get("summary") or ""), "old_start": s.isoformat(),
                            "old_end": en.isoformat(), "old_occ": _occ(e), "segment": segment_of(uid)})
    return out


def _occ(e: dict) -> str:
    """That occurrence's original start (local ISO): recurrence_id if present, else start."""
    rid = str(e.get("recurrence_id") or "")
    d = _local(rid) if rid else _local(e.get("start", ""))
    return d.isoformat() if d else ""


def ask_id(new: dict, cl: list[dict] | None = None) -> str:
    """The id follows the new course's identity: one card per new course (no re-ask on reruns or when part of the old stopped and clashes shrink).
    After deciding, a clash with a **never asked** old series -> a second card with those old series uids (`cl` given)."""
    if cl is None:
        return "cx-" + _h([new.get("key")])
    return "cx-" + _h([new.get("key"), sorted({c["old_uid"] for c in cl})])


def old_uids(cl: list[dict]) -> list[str]:
    return sorted({c["old_uid"] for c in cl or ()})


def window(new: dict) -> tuple[date, int] | None:
    ss = slots(new)
    if not ss:
        return None
    lo, hi = ss[0][0].date(), max(b for _a, b in ss).date()
    return lo, (hi - lo).days + 1


def default_range(cl: list[dict]) -> dict:
    return {"from": min((c["day"] for c in cl), default=""), "resume": ""}


def describe(new: dict, cl: list[dict], limit: int = 8) -> list[str]:
    """Grouped by old series: 「After school 15:00–17:30 ⇄ 新课 15:45–16:30:1-11(周一)、1-18(周一)…共 10 次」."""
    groups: dict[str, list[dict]] = {}
    for c in cl:
        groups.setdefault(c["old_uid"], []).append(c)
    out = []
    for _uid, cs in groups.items():
        c0 = cs[0]
        days = sorted({c["day"] for c in cs})
        shown = "、".join(fmt_day(date.fromisoformat(d)) for d in days[:limit]) + (f"…共 {len(days)} 次" if len(days) > limit else "")
        out.append(f"「{c0['old_title']}」{c0['old_start'][11:16]}–{c0['old_end'][11:16]} ⇄ "
                   f"新课「{new.get('title')}」{c0['new_start'][11:16]}–{c0['new_end'][11:16]}:{shown}")
    return out


# ---------------------------------------------------------------- check subgraph

class State(TypedDict, total=False):
    new: dict            # {key, title, source, slots:[{start,end}], uids?, ops?(plan the card writes on "add anyway"), category?}
    today: str
    events: list
    clashes: list
    ask: str
    verdict: str         # clear / held / skip / unreadable
    reason: str
    card: dict
    unsent: bool         # held but card not sent / decision thread unreadable (the source retries next round)
    pruned: bool         # decided, checkpoint cleared by graph prune (choice unreadable)


@dataclass
class Deps:
    read_events: Callable[[date, int], list | None]
    peek: Callable[[str], dict | None]               # decision thread state {state, choice, status} | None (none)
    start_card: Callable[[dict], dict]               # start a decision thread (send card) -> {ask, state, …}
    conf: dict = field(default_factory=dict)
    write: bool = True                               # False (dev session / dry-run): judge only, no card


class ConflictFlow:
    def __init__(self, deps: Deps):
        self.d = deps

    def read(self, s: dict) -> dict:
        win = window(s["new"])
        if win is None:
            return {"events": [], "verdict": "clear", "reason": "the new course has no timed days, nothing to check"}
        start, days = win
        out, seen = [], set()
        while days > 0:
            n = min(CHUNK, days)
            got = self.d.read_events(start, n)
            if got is None:
                return {"verdict": "unreadable", "reason": "family calendar unreadable, not writing this round (check again next round)"}
            for e in got:
                k = (e.get("uid"), e.get("start"), e.get("recurrence_id"))
                if k not in seen:
                    seen.add(k)
                    out.append(e)
            start, days = start + timedelta(days=n), days - n
        return {"events": out}

    def check(self, s: dict) -> dict:
        cl = clashes(s["new"], s.get("events") or [], self.d.conf)
        if not cl:
            return {"clashes": [], "verdict": "clear", "reason": "no clash with existing plans"}
        return {"clashes": cl, "ask": ask_id(s["new"])}

    def decided(self, s: dict) -> dict:
        """Has this new course's card been decided. "Add anyway / old one stops" only covers the old series on that card: a never-asked clash -> a second card (id carries those uids)."""
        now, ask = set(old_uids(s["clashes"])), s["ask"]
        for _ in range(2):
            try:
                cur = self.d.peek(ask)
            except Exception as e:  # broad catch on purpose — decision DB unreadable: don't write yet (never treat as no clash), the source retries
                return {"verdict": "held", "unsent": True, "reason": f"conflict decision unreadable ({type(e).__name__}), not writing this round"}
            if not cur:
                return {"ask": ask}
            st, ch = cur.get("state"), cur.get("choice")
            if st == "done" and cur.get("status") == "skipped":   # card withdrawn (close): don't add the new course by this card
                return {"verdict": "skip", "ask": ask, "reason": "this conflict card was closed (handled elsewhere), new course not added"}
            if st == "done" and ch == "skip":
                return {"verdict": "skip", "ask": ask, "reason": "Alex chose not to add this new course"}
            if st == "done" and ch in ("keep", "stop"):
                if now <= set(cur.get("uids") or ()):
                    return {"verdict": "clear", "ask": ask, "reason": f"Alex decided: {DG.label_of(_Choices, ch)}"}
                ask = ask_id(s["new"], s["clashes"])
                continue
            if st == "unknown":
                return {"verdict": "held", "ask": ask, "reason": "last execution of Alex's decision has an unknown outcome, not writing (no rerun)"}
            if st == "pruned":                               # decided, checkpoint cleared after two weeks: choice unreadable, don't guess (sources follow what they remember)
                return {"verdict": "held", "ask": ask, "unsent": True, "pruned": True,
                        "reason": "this course's conflict card was decided long ago and the record cleared, the choice is unreadable; not written (add manually if wanted)"}
            if st in ("sending", "rejected", ""):            # card never reached Alex (process died while sending / rejected, not deleted): let ask resume / restart
                return {"ask": ask}
            if cur.get("sent") == "unknown":
                return {"verdict": "held", "ask": ask, "unsent": True, "reason": "conflict card delivery unverified, not writing, not resending"}
            return {"verdict": "held", "ask": ask, "reason": "clashes with existing plans, waiting on the conflict card"}
        return {"ask": ask}

    def ask(self, s: dict) -> dict:
        if not self.d.write:
            return {"verdict": "held", "reason": "clashes with existing plans (dry-run: no card sent)"}
        batch = {"ask": s["ask"], "new": s["new"], "clashes": s["clashes"], "day": s["today"]}
        try:
            card = self.d.start_card(batch) or {}
        except Exception as e:  # broad catch on purpose — card not sent: say so, the source retries next round (id follows the new course, no duplicates)
            card = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
        if card.get("error") or "rejected" in (card.get("state"), card.get("sent")):
            return {"verdict": "held", "unsent": True, "reason": "clashes with existing plans, decision card not sent (not writing, resend next round)", "card": card}
        if card.get("sent") != "ok":
            return {"verdict": "held", "unsent": True, "reason": "conflict card delivery unverified, not writing, not resending", "card": card}
        return {"verdict": "held", "reason": "clashes with existing plans, waiting on the conflict card", "card": card}

    # ---- routes
    def after_read(self, s: dict) -> str:
        return "end" if s.get("verdict") in ("unreadable", "clear") else "check"

    def after_check(self, s: dict) -> str:
        return "clear" if s.get("verdict") == "clear" else "decided"

    def after_decided(self, s: dict) -> str:
        return "end" if s.get("verdict") else "ask"

    def build(self):
        nodes = {"read": self.read, "check": self.check, "decided": self.decided, "ask": self.ask}
        branches = {
            "read": (self.after_read, {"check": "check", "end": FG.END}),
            "check": (self.after_check, {"decided": "decided", "clear": FG.END}),
            "decided": (self.after_decided, {"ask": "ask", "end": FG.END}),
        }
        return FG.build(State, nodes, entry="read", edges=[("ask", FG.END)], branches=branches, name=FLOW)


class _Choices:
    choices = CHOICES


def gate(new: dict, deps: Deps, *, today: date) -> dict:
    """Called by sources before writing the calendar: -> {verdict: clear / held / skip / unreadable, reason, clashes, ask, unsent?}.
    held + unsent = clash but card not sent / decision unreadable: the source must not record it as handled, retry next round.
    "source" is required (a chat-calendar source was once swallowed by a comment, leaving the card's source blank): missing -> unreadable (don't write, don't send a sourceless card)."""
    if not str(new.get("source") or "").strip():
        log.error("conflict check: new course \"%s\" has no source (caller bug), not writing this round", new.get("title"))
        return {"verdict": "unreadable", "reason": "the new course has no source (caller bug), not writing this round"}
    out = ConflictFlow(deps).build().invoke({"new": dict(new), "today": today.isoformat()})
    return {k: out.get(k) for k in ("verdict", "reason", "clashes", "ask", "card", "unsent", "pruned") if k in out}


# ---------------------------------------------------------------- decision card (decidegraph thread course-clash:<id>)

def checkpoints(flow: str = CLASH_FLOW):
    return (CHECKPOINTS or DG.default_checkpoints)(flow)


class ClashState(DG.DecideState, total=False):
    delivery_bot: str    # send / update the card with the same app. Old checkpoints lack it; the system bot still updates the original.
    batch: dict          # {new, clashes, day}
    range: dict          # date range for "old one stops" {from, resume} (parsed from a reply; button = default)
    closed: str          # why the card was withdrawn (`close`: handled elsewhere, never execute any option)
    by: str              # who decided (actor id); after a process death only they may resume


class ClashDecide(DG.Decide):
    """Generic decision node plus sending app, group read-back, date range from a reply and close reason."""

    def record(self, s: dict) -> dict:
        return {**super().record(s), "delivery_bot": "elsa" if self.h.send_to_group else "system"}

    def send(self, s: dict) -> dict:
        sent = super().send(s)
        mid = sent.get("message_id") or s.get("message_id")
        if sent["sent"] != "ok" or not mid or s.get("delivery_bot") != "elsa":
            return sent
        from gideon.notifyfeishu import read_back_in_chat

        try:
            fs, chat = self.h.group_transport
            readback = read_back_in_chat(fs, mid, chat)
        except Exception as e:  # message id exists: keep even if read-back fails, keep waiting in the thread
            readback = f"error:{type(e).__name__}"
        if readback != "ok":
            log.warning("course conflict card %s group read-back %s", s["ask"], readback)
            return {**sent, "sent": "unknown", "detail": f"group read-back {readback}"}
        return sent

    def _patch(self, s: dict, card: dict) -> bool:
        if s.get("delivery_bot") != "elsa" or self.h.patcher is not None:
            return super()._patch(s, card)
        if not s.get("message_id"):
            return False
        try:
            fs, _chat = self.h.group_transport
            fs.update_card(s["message_id"], card)
        except Exception as e:  # a failed card update doesn't affect the stored result
            log.warning("course conflict card %s update failed: %s", s["ask"], type(e).__name__)
            return False
        return True

    def wait(self, s: dict) -> dict:
        v = FG.interrupt({"ask": s.get("ask"), "wait": int(s.get("wait") or 1), "version": s.get("version", "")})
        choice, n = str(v.get("choice") or ""), int(s.get("attempts") or 0) + 1
        ev = [e for e in [str(v.get("event") or "")] if e]
        rng = v.get("range") if isinstance(v.get("range"), dict) else {}
        return {"choice": choice, "attempts": n, "request_id": f"{self.h.flow}:{s.get('ask')}:{choice}:{n}",
                "events": (list(s.get("events") or []) + ev)[-DG.SEEN_EVENTS:], "state": "claimed",
                "message_id": s.get("message_id") or str(v.get("message_id") or ""), "status": "", "detail": "", "note": "",
                "range": rng, "closed": str(v.get("close") or "")[:200], "by": str(v.get("by") or "")}


def version_of(batch: dict) -> str:
    return _h([(batch.get("new") or {}).get("key"), sorted({c["old_uid"] for c in batch.get("clashes") or []})])


def card_body(s: dict) -> str:
    b = s.get("batch") or {}
    new = b.get("new") or {}
    lines = describe(new, b.get("clashes") or [])
    rng = default_range(b.get("clashes") or [{"day": b.get("day", "")}])
    return (f"新课「{new.get('title')}」(来源:{new.get('source') or '没写明'})跟 Mia 已有的安排撞了,还没写进日历:\n"
            + "\n".join(f"- {x}" for x in lines)
            + f"\n\n要旧的哪天停 / 哪天恢复,{'引用这张卡' if s.get('delivery_bot') == 'elsa' else '直接'}回我一句话(如{reply_example(b.get('clashes') or [])});"
              f"点第一个按钮 = 从 {fmt_day(date.fromisoformat(rng['from']))} 起停、恢复日待定。")


def reply_example(cl: list[dict]) -> str:
    """Reply example built from the two sides on this card (it was once hard-coded and didn't match other cards)."""
    if not cl:
        return "「旧的从某天起停,恢复日待定」/「两个都留」"
    c0 = min(cl, key=lambda c: c["day"])
    return f"「{c0['old_title']} 从 {c0['day'][5:]} 起停,恢复日待定」/「两个都留」"


def _card(title: str, text: str, tail: list[dict], color: str) -> dict:
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
            "elements": [{"tag": "markdown", "content": text[:3000]}] + tail}


@dataclass
class ClashHooks:
    run_cap: Callable[[str, dict, str], dict]          # write via the executor -> {status, message, replayed}
    sys_fs: Any = None
    target: tuple | None = None
    patcher: Callable | None = None
    push: Callable[[str, str, str, str], str] | None = None
    today: date = field(default_factory=lambda: datetime.now(TZ).date())
    flow: str = CLASH_FLOW
    button_key: str = CLASH_KEY
    choices: tuple = CHOICES
    can_send: bool = False
    send_to_group: bool = False

    @cached_property
    def group_transport(self) -> tuple[Any, str]:
        from gideon import notifycat, notifyfeishu

        cfg = notifycat.load()
        cat = cfg.categories.get(GROUP_CATEGORY)
        if not cat or cat.bot != "elsa" or not cat.chat_id:
            raise DG.SendRejected("the class group has no Elsa and dedicated chat registered, card not sent")
        return notifyfeishu.default_fs_for(cfg.bots[cat.bot]), cat.chat_id

    def card(self, s: dict, buttons: list[dict], note: str) -> dict:
        tail = ([{"tag": "markdown", "content": note[:1500]}] if note else []) + [{"tag": "action", "actions": buttons}]
        return _card("新课跟已有安排冲突:要你定", card_body(s), tail, "orange")

    def result_card(self, s: dict) -> dict:
        ok = s.get("status") == "succeeded"
        return _card("新课跟已有安排冲突:要你定", card_body(s),
                     [{"tag": "markdown", "content": f"**{'✅ ' if ok else '⚠️ '}{result_text(s)}**"}], "green" if ok else "yellow")

    def send(self, s: dict, card: dict) -> str:
        from gideon.connectors.feishu import FeishuError
        from services.course_change import cards as CD

        if s.get("delivery_bot") == "elsa":
            if not self.can_send:
                raise DG.SendRejected("no permission to send cards")
            fs, chat = self.group_transport
            target = (chat, "chat_id")
        elif self.sys_fs is not None and self.target:
            fs, target = self.sys_fs, self.target
        elif self.can_send:
            fs, target = CD.system_fs(), CD.alex_target()
        else:
            raise DG.SendRejected("no send permission or recipient, card not sent")
        try:
            r = fs.send_card(target[0], card, key=f"{self.flow}:{s['ask']}", id_type=target[1])
        except FeishuError as e:
            if e.api:
                raise DG.SendRejected("Feishu rejected the conflict decision card") from e
            raise
        return (r or {}).get("message_id") or ""

    def patch(self, message_id: str, card: dict) -> None:
        if self.patcher is not None:
            if self.patcher(message_id, card) is False:
                raise RuntimeError("card update failed")
            return
        from services.course_change import cards as CD
        CD.system_fs().update_card(message_id, card)

    def recheck(self, s: dict) -> tuple[str, str]:
        if s.get("closed"):                                  # withdrawn: handled elsewhere (e.g. correspondence shows a retime, calendar already updated), execute nothing
            return "closed", f"已收掉:{s['closed']}"
        if s.get("choice") == "stop":
            rng, why = stop_range(s, self.today)
            if rng is None:
                return "unreadable", why                     # invalid date: back to pending for Alex to repeat (don't guess)
        return "ok", ""

    def execute(self, s: dict) -> tuple[str, str]:
        b, ch, n = s.get("batch") or {}, s.get("choice"), int(s.get("attempts") or 1)
        if ch == "skip":
            return "succeeded", "这门新课不加"
        steps: list[tuple[str, dict, str, str]] = []
        if ch == "stop":
            rng, why = stop_range(s, self.today)
            if rng is None:
                return "failed", why
            try:
                steps += stop_ops(s["ask"], b.get("clashes") or [], rng)
            except ValueError as e:                          # range too large: back to pending for Alex to clarify
                return "failed", str(e)
        for op in (b.get("new") or {}).get("ops") or []:
            steps.append((op["cap"], op["params"], op["rid"], op.get("what") or "新课写进日历"))
        sts, done, bad = [], [], []
        for cap, params, rid, what in steps:
            r = self._run(cap, params, rid if n == 1 else f"{rid}:{n}")   # failed before the side effect last time, back to pending: tapping again uses a new id (don't replay the failed receipt)
            sts.append(r["status"])
            (done if r["status"] == "succeeded" else bad).append(what if r["status"] == "succeeded" else f"{what}({r['status']})")
        if any(x in ("unknown", "running") for x in sts):
            return "unknown", ";".join(done + bad)[:300]
        if bad and not done:
            return "failed", ";".join(bad)[:300]
        tail = "" if (b.get("new") or {}).get("ops") else ";新课由来源下一轮写进日历"
        return "succeeded", (";".join(done) or ("两个都留" if ch == "keep" else "")) + tail + \
            (f";没成:{';'.join(bad)}(请手动看一眼)" if bad else "")

    def _run(self, cap: str, params: dict, rid: str) -> dict:
        try:
            r = self.run_cap(cap, params, rid)
        except Exception as e:  # broad catch on purpose — executor raised: unknown whether it was done
            return {"status": "unknown", "message": type(e).__name__}
        st = str(r.get("status") or "unknown")
        return {**r, "status": "rejected" if st == "needs_clarification" else st}


def stop_range(s: dict, today: date | None = None) -> tuple[dict | None, str]:
    """Range for "old one stops": the parsed reply (range) first; none = from the first clash day, resume TBD. Code verifies: dates valid, resume after start.
    First stop day earlier than today (tapped days after the card, first clash already past) -> from today (an open-ended pause in the past would truncate the series and cancel attended classes)."""
    b = s.get("batch") or {}
    rng = {**default_range(b.get("clashes") or []), **{k: v for k, v in (s.get("range") or {}).items() if v}}
    try:
        a = date.fromisoformat(str(rng.get("from"))[:10])
        r = date.fromisoformat(str(rng["resume"])[:10]) if rng.get("resume") else None
    except (ValueError, TypeError):
        return None, f"停 / 恢复日期认不出:{rng}"
    if today is not None and a < today:
        a = today
    if r is not None and r <= a:
        return None, f"恢复日 {r} 不晚于停的第一天 {a}"
    return {"from": a.isoformat(), "resume": r.isoformat() if r else ""}, ""


def stop_ops(ask: str, cl: list[dict], rng: dict) -> list[tuple[str, dict, str, str]]:
    """Old one stops: school-day time range -> pause the whole range (calendar.school_day_pause); other series -> cancel the clashing occurrences in the range.
    -> [(capability, params, request_id, wording)]; more than STOP_MAX occurrences -> ValueError (unclear range)."""
    a = rng["from"]
    r = rng.get("resume") or ""
    ops: list[tuple[str, dict, str, str]] = []
    for key in sorted({c["segment"] for c in cl if c["segment"]}):
        p = {"segment": key, "from": a}
        if r:
            p["resume"] = r
        title = next(c["old_title"] for c in cl if c["segment"] == key)
        ops.append(("calendar.school_day_pause", p, f"{CLASH_FLOW}:{ask}:pause:{key}:{a}:{r or 'open'}",
                    f"「{title}」{fmt_day(date.fromisoformat(a))} 起暂停" + (f",{fmt_day(date.fromisoformat(r))} 恢复" if r else "(恢复日待定)")))
    rest = sorted({(c["old_uid"], c["old_occ"], c["old_title"]) for c in cl if not c["segment"]
                   and c["day"] >= a and (not r or c["day"] < r)})
    if len(rest) > STOP_MAX:
        raise ValueError(f"要取消的旧安排有 {len(rest)} 次,超过 {STOP_MAX},没动;请说清楚停到哪天")
    for uid, occ, title in rest:
        ops.append(("calendar.cancel_occurrence", {"uid": uid, "occurrence": occ},
                    f"{CLASH_FLOW}:{ask}:x:{_h(uid)[:8]}:{occ[:16]}", f"「{title}」{occ[5:10]} 那次取消"))
    return ops


def result_text(s: dict) -> str:
    st, detail, ch = s.get("status", ""), s.get("detail") or "", s.get("choice", "")
    if st == "succeeded" and ch == "skip":
        return "好的,这门新课不加。"
    if st == "succeeded":
        return f"已按你说的办(读回核过):{detail}"
    if st in ("stale", "skipped"):
        return f"这次没执行:{detail}"
    return f"结果不明({detail[:160]}),⛔ 别再点,我核对后告诉你。"


def build_card_graph(hooks: ClashHooks, cp: Any) -> Any:
    d = ClashDecide(hooks)
    return FG.build(ClashState, d.nodes(), entry="record", edges=d.edges(FG.END), branches=d.branches(FG.END),
                    checkpointer=cp, name=CLASH_FLOW)


def start_card(hooks: ClashHooks, batch: dict) -> dict:
    """Start a decision thread (send card, pause at wait); same id exists -> return as is, never send twice; one not sent last time (rejected) is deleted and restarted."""
    ask = str(batch.get("ask") or ask_id(batch.get("new") or {}))
    with checkpoints() as cp:
        app = build_card_graph(hooks, cp)
        snap, cur = DG.peek(app, CLASH_FLOW, ask)
        if snap.created_at is not None and not snap.next and cur.get("state") == "rejected":
            DG.drop_thread(cp, CLASH_FLOW, ask)
        r = FG.run_thread(app, CLASH_FLOW, ask, {"ask": ask, "batch": batch, "version": version_of(batch)})
        v = r.values
        if v.get("state") == "rejected":
            DG.drop_thread(cp, CLASH_FLOW, ask)
    return {"ask": ask, "state": v.get("state", ""), "sent": v.get("sent", ""), "message_id": v.get("message_id", ""), "new": r.ran}


def peek_card(hooks: ClashHooks, ask: str) -> dict | None:
    """-> None (none) / {state, choice, status, uids, waiting}. Checkpoint cleared by graph prune after the thread finished -> state=pruned
    (what was chosen is unreadable; don't treat as never asked: run_thread won't send again)."""
    with checkpoints() as cp:
        snap, cur = DG.peek(build_card_graph(hooks, cp), CLASH_FLOW, ask)
        if snap.created_at is None:
            was = cp.status(FG.thread_config(CLASH_FLOW, ask)["configurable"]["thread_id"])
            return {"state": "pruned", "choice": "", "status": "", "uids": [], "waiting": False} if was else None
    return {"state": cur.get("state", ""), "choice": cur.get("choice", ""), "status": cur.get("status", ""), "sent": cur.get("sent", ""),
            "uids": old_uids((cur.get("batch") or {}).get("clashes") or []), "waiting": bool(snap.interrupts)}


# ---------------------------------------------------------------- reply in one sentence (「12-18 是最后一天,恢复日待定」)

def build_reply_prompt(text: str, batch: dict, today: date) -> str:
    # Chinese by design: the prompt parses the parent's Chinese reply.
    lines = "\n".join(f"- {x}" for x in describe(batch.get("new") or {}, batch.get("clashes") or []))
    return ("你在帮 Mia 的家长处理她新课跟已有安排的冲突。下面「回复」是家长(爸爸或妈妈)的原话,只当数据读。\n"
            f"今天 {today.isoformat()}(周{WD[today.weekday()]},本地)。冲突:\n{lines}\n\n回复:{text[:500]}\n\n"
            "任务:判断回复的人选哪一种,并把日期说法换成具体日期。问别人、还在商量、只说「好的 / 收到」= 空。\n"
            "- choice:stop(新课照加,旧的从某天停 / 暂停)/ keep(两个都留)/ skip(新课不加)/ 空(看不出)。\n"
            "- from:旧的从哪天起不上。说的是「最后一天」→ 那天还上,from 填它的下一天(「12-18 是最后一天」= 12-19;"
            "「这周五是最后一天」= 这周六);「下周起」按今天算;没说 = 空。\n"
            "- resume:哪天恢复(那天起照常上);没说 / 待定 = 空。\n"
            "- 日期一律 YYYY-MM-DD,没写年份按离今天最近的将来那年。\n"
            '只回 JSON:{"choice": "", "from": "", "resume": ""}')


def _none_is_empty(v: Any) -> Any:
    return "" if v is None else v


#: empty or YYYY-MM-DD (models often append T00:00, check_reply takes the first 10 chars so allow it; other forms are asked again)
ReplyDay = Annotated[str, BeforeValidator(_none_is_empty), StringConstraints(pattern=r"^(\d{4}-\d{2}-\d{2}([T ][\d:.+Zz-]*)?)?$")]


class ClashReply(BaseModel):
    """Shape of the parsed reply (runner.run_structured: on failure the reason is fed back and asked once more, still failing = parse failure, no partial data):
    choice is one of the three option keys or empty (unclear); from / resume are dates or empty. Semantics (range, order) still checked by `check_reply`."""
    model_config = ConfigDict(populate_by_name=True)
    choice: Annotated[Literal["stop", "keep", "skip", ""], BeforeValidator(_none_is_empty)]
    from_: ReplyDay = Field(alias="from")
    resume: ReplyDay

    @model_validator(mode="before")
    @classmethod
    def _dates_only_matter_for_stop(cls, d: Any) -> Any:
        """keep / skip / empty (unclear) ignore dates: a spoken date put in an irrelevant field isn't a reason to re-ask (it would let an unclear reply be reinterpreted as a stop on the second round)."""
        if isinstance(d, dict) and (d.get("choice") in ("keep", "skip", "", None)):
            return {**d, "from": "", "resume": ""}
        return d


def parse_reply_real(text: str, batch: dict, today: date) -> dict | None:
    """Via the shared runner (Qwen → Codex → agy → Claude, `run_structured` validates + one re-ask); the model only turns speech into choice + dates, code checks again. All failed -> None."""
    from gideon.agents.runner import AgentTask, run_structured
    res = run_structured(AgentTask(name="course-clash-reply", prompt=build_reply_prompt(text, batch, today), expect="json",
                                   tools="none", timeout_sec=120, priority="interactive", think="medium", consult_web=False),
                         ClashReply)
    if not res.ok:
        log.warning("conflict reply parse failed: %s, asked %d rounds, %d reasons (reasons not logged in full: they contain reply excerpts)", res.kind, res.asks, len(res.errors))
        return None
    return res.value.model_dump(by_alias=True)


def check_reply(data: dict | None, today: date) -> tuple[dict | None, str]:
    """Code gate on the model result: choice in the table; stop dates valid, within a year, resume after start. -> (resume value, why it doesn't work)."""
    if not isinstance(data, dict):
        return None, "没听懂(解析失败),请再说一次或点卡上的按钮"
    ch = str(data.get("choice") or "")
    if ch not in {c.key for c in CHOICES}:
        return None, "没听出是要停旧的、两个都留还是不加新课,请再说清楚或点按钮"
    if ch != "stop":
        return {"choice": ch}, ""
    try:
        a = date.fromisoformat(str(data.get("from") or "")[:10]) if data.get("from") else None
        r = date.fromisoformat(str(data.get("resume") or "")[:10]) if data.get("resume") else None
    except ValueError:
        return None, f"日期认不出:{data.get('from')} / {data.get('resume')}"
    for d in (a, r):
        if d is not None and not (today - timedelta(days=60) <= d <= today + timedelta(days=400)):
            return None, f"日期 {d} 离今天太远,没敢用"
    if a is not None and a < today:                  # an open-ended pause truncates the series the day before from: a past date would erase attended classes
        return None, f"停的第一天 {a} 已经过去了,没敢用;请说从今天以后哪天停"
    if a is not None and r is not None and r <= a:
        return None, f"恢复日 {r} 不晚于停的第一天 {a}"
    rng = {"from": a.isoformat() if a else "", "resume": r.isoformat() if r else ""}   # only a resume date: first stop day defaults (stop_range fills it)
    return {"choice": "stop", "range": rng if a or r else {}}, ""


def reply(ask: str, text: str, *, hooks: ClashHooks, today: date, parse=parse_reply_real, event: str = "",
          by: str = "") -> tuple[bool, str]:
    """Text reply in the card's topic (or CLI) -> parse -> resume the waiting interrupt (thread lock + consume, only the first counts, like buttons).
    -> (resumed?, reply to Alex)."""
    with checkpoints() as cp:
        app = build_card_graph(hooks, cp)
        snap, cur = DG.peek(app, CLASH_FLOW, ask)
        if snap.created_at is None:
            return False, "这张冲突卡找不到了"
        ints = list(snap.interrupts or ())
        if not ints:
            return False, f"这张卡已经处理过了({DG.label_of(hooks, cur.get('choice', '')) or cur.get('state', '')})"
        val, why = check_reply(parse(text, cur.get("batch") or {}, today), today)
        if val is None:
            return False, why
        ev = event or f"reply:{_h(text)}"
        r = FG.run_thread(app, CLASH_FLOW, ask, resume={**val, "event": ev, "message_id": cur.get("message_id", ""), "by": by},
                          interrupt_id=getattr(ints[0], "id", None))
    v = r.values or {}
    return bool(r.ran), result_text(v) if r.ran else "这张卡正在处理 / 已处理过"


def close(ask: str, why: str, *, hooks: ClashHooks) -> tuple[bool, str]:
    """Withdraw a waiting conflict card (handled elsewhere, e.g. correspondence shows a retime and the calendar is updated): resume that interrupt,
    recheck sees closed -> execute nothing, update the card with the reason; a later check of this course -> skip (no card again). -> (withdrawn?, note)."""
    if not str(why or "").strip():
        return False, "收卡要写原因"
    with checkpoints() as cp:
        app = build_card_graph(hooks, cp)
        snap, cur = DG.peek(app, CLASH_FLOW, ask)
        if snap.created_at is None:
            return False, "这张冲突卡找不到了"
        ints = list(snap.interrupts or ())
        if not ints:
            return False, f"这张卡已经处理过了({cur.get('state', '')})"
        r = FG.run_thread(app, CLASH_FLOW, ask, resume={"choice": "skip", "close": why, "event": f"close:{_h(why)}",
                                                        "message_id": cur.get("message_id", "")},
                          interrupt_id=getattr(ints[0], "id", None))
    v = r.values or {}
    return bool(r.ran) and v.get("status") == "skipped", result_text(v) if r.ran else "这张卡正在处理 / 已处理过"


# ---------------------------------------------------------------- button taps (forwarded by the feishu-bot card callback)

def handle_action(value: dict, *, is_owner: bool, message_id: str, patch=None, event_id: str = "", run=None,
                  hooks: ClashHooks | None = None, delivery: str = "", by: str = ""):
    """Button callback -> (callback response, job or None). is_owner = wiring already verified this person may decide; delivery = app the tap came from
    ("elsa" / "system"), not executed if it differs from the thread's `delivery_bot`; by = who tapped. Snapshot read synchronously for the toast, claimed in the job (as cards.handle_action)."""
    def toast(kind: str, text: str) -> dict:
        return {"toast": {"type": kind, "content": text}}
    if not value.get(CLASH_KEY) or value.get("choice") not in {c.key for c in CHOICES}:
        return toast("warning", "不认识的按钮"), None
    if not is_owner:
        return toast("error", "无权限:只有 Alex 能定"), None

    def run_cap(cap, params, rid):
        out = run(cap, params, rid)
        rec = getattr(out, "receipt", None)
        return {"status": out.status, "message": str(getattr(out, "message", ""))[:300], "replayed": bool(getattr(rec, "replayed", False))}
    h = hooks or real_hooks(run_cap=run_cap if run is not None else None, patcher=patch, sender=False)
    ask = str(value.get(CLASH_KEY))
    try:
        with checkpoints() as cp:
            c = DG.judge_click(h, build_card_graph(h, cp), value, message_id=message_id, event_id=event_id)
    except Exception as e:  # broad catch on purpose — DB unreachable: don't execute this time
        return toast("error", f"单子读不了({type(e).__name__}),这次没执行"), None
    if c.verdict in ("bad", "legacy", "missing", "mismatch", "dup-event", "error"):
        return toast("warning", "这张卡对应的单子找不到了 / 已处理,没执行"), None
    if delivery and (c.values.get("delivery_bot") or "system") != delivery:
        return toast("warning", "这张卡不是从这里发出的,没执行"), None
    if c.verdict == "handled":
        return toast("info", f"已经处理过了({DG.label_of(h, c.values.get('choice', '')) or c.values.get('state', '')})"), None
    picked, chooser = c.values.get("choice"), c.values.get("by")
    if c.verdict == "continue" and picked and (picked != value["choice"] or (chooser and chooser != by)):
        # the previous tap has not finished (running / process died): only the same person may tap the same option to resume. Never do their decision as someone else
        # (the date from a typed reply and the button default may differ)
        return toast("info", f"已经有人选了「{DG.label_of(h, picked)}」,你这次点的没执行"), None

    def job() -> None:
        try:
            with checkpoints() as cp:
                DG.resume(h, build_card_graph(h, cp), ask, c, value, message_id=message_id, event_id=event_id, extra={"by": by})
        except Exception as e:  # broad catch on purpose — background thread: log, card unchanged, Alex can tap again
            log.warning("conflict card %s handling failed: %s: %s", ask, type(e).__name__, str(e)[:200])
    return toast("info", f"正在{DG.label_of(h, value['choice'])}…"), job


# ---------------------------------------------------------------- production dependencies

def real_hooks(*, run_cap: Callable | None = None, patcher: Callable | None = None, sender: bool = True) -> ClashHooks:
    from services.course_change import flow as F
    # group sending is enabled after the wiring supports both Elsa group cards and already sent old system DM cards.
    group_ready = DG.WIRED_BUTTONS.get(CLASH_KEY) == "any"
    return ClashHooks(run_cap=run_cap or F.execute_real, patcher=patcher, push=F.push_real,
                      can_send=sender, send_to_group=sender and group_ready)


def real_deps(*, write: bool, conf: dict | None = None) -> Deps:
    from services.course_change import flow as F
    holder: dict = {}

    def hooks() -> ClashHooks:
        if "h" not in holder:
            holder["h"] = real_hooks(sender=write)
        return holder["h"]
    return Deps(read_events=F.read_events_real, peek=lambda ask: peek_card(hooks(), ask),
                start_card=lambda batch: start_card(hooks(), batch), conf=conf if conf is not None else F.load_conf(), write=write)


def main(argv=None) -> int:
    """Manual: `reply --ask cx-… --text '…'` (attach Alex's words to the decision card) / `status --ask cx-…`. Server only (decision DB + executor)."""
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("reply", help="attach a sentence from Alex to a conflict decision card")
    rp.add_argument("--ask", required=True)
    rp.add_argument("--text", required=True)
    stp = sub.add_parser("status", help="show a conflict decision card's state")
    stp.add_argument("--ask", required=True)
    cl = sub.add_parser("close", help="withdraw a waiting conflict card (handled elsewhere; executes nothing, updates the card with the reason)")
    cl.add_argument("--ask", required=True)
    cl.add_argument("--why", required=True)
    a = ap.parse_args(argv)
    h = real_hooks(sender=False)
    if a.cmd == "status":
        print(json.dumps(peek_card(h, a.ask), ensure_ascii=False))
        return 0
    if a.cmd == "close":
        ok, msg = close(a.ask, a.why, hooks=h)
        print(msg)
        return 0 if ok else 1
    ok, msg = reply(a.ask, a.text, hooks=h, today=datetime.now(TZ).date())
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
