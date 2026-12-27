# -*- coding: utf-8 -*-
"""One round of school-calendar-watch = graph `school-watch` (only via adapters/flowgraph). Docs: docs/design/school-watch-flow.md.

    fetch calendar → family days → activity days → school days → diff ─┬ first run: baseline
                                                                       ├ campus changed: rescan all ┐
                                                                       └ same campus ───────────────┴ find unrecognized closures → [agent judges] → push ─┬ ok: advance baseline
                                                                                                                                                         └ fail: keep old
    → [Jun-Aug] new school year reminder

No checkpointer, no interrupt: runs from the start once a day; cross-round state is the snapshot JSON (`watch.default_state_path`), a push's
claim → pushing → result lives in the executor receipt (replayed by request_id), side effects are never redone by resuming the graph. Entry `watch.run`.

Push titles / bodies and the judge's situation text are Chinese by design.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from itertools import count
from pathlib import Path
from typing import TypedDict

from gideon import school_family_day as FD
from gideon.adapters import flowgraph as FG
from gideon.connectors import calendar_fallback as CF
from gideon.connectors import school as S
from services.school_watch import watch as W

FLOW = "school-watch"
SENT = ("succeeded", "unknown")        # the push counts as out (never resend unknown)


class State(TypedDict, total=False):
    today: str
    status: str            # fetch_failed
    events: list           # calendar fetched this round
    digest: dict           # {uid: event}
    campus: str
    old: dict              # last persisted snapshot state
    fam_rc: int
    act_rc: int
    sd_rc: int
    diff: dict
    worthy: dict           # closure-like changes relevant to Mia
    maybe: list            # look like closures but no keyword matches
    verdict: dict          # agent judgment
    sent: str              # push status
    saved: dict            # state persisted this round
    rc: int


@dataclass
class Deps:
    """External actions the graph uses (hook None = skip)."""
    execute: Callable
    push: Callable[[str, str, str], str]
    state_path: Path
    get: Callable[[str], object]             # executor receipt store (request_id → receipt / None), read back before pushing
    judge: Callable | None = None
    family: Callable | None = None
    activity: Callable | None = None
    school_day: Callable | None = None


def _hook(label: str, errors: tuple, fn: Callable, *args) -> int:
    """An error in a calendar-writing step does not block the calendar diff: log it, exit code 1."""
    try:
        return fn(*args)
    except errors as e:
        print(f"{label}:{type(e).__name__}: {e}")
        return 1


class SchoolWatch:
    def __init__(self, deps: Deps):
        self.d = deps

    def _today(self, s: dict) -> date:
        return date.fromisoformat(s["today"])

    # ---- nodes ----
    def fetch(self, s: dict) -> dict:
        today = self._today(s)
        out = self.d.execute("school.calendar_snapshot", {}, "school-watch-fetch-" + today.isoformat())
        if out.status != "succeeded":
            print(f"school calendar fetch failed: {out.status} {out.message}")
            return {"status": "fetch_failed", "rc": 1}
        events = out.receipt.result["events"]
        return {"events": events, "digest": S.events_digest(events), "campus": S.campus_for_grade(S.grade_for_date(today)),
                "old": W.load_state(self.d.state_path)}

    def family(self, s: dict) -> dict:
        if self.d.family is None:
            return {}
        return {"fam_rc": _hook("family-day calendar write failed", FD.ERRORS, self.d.family, s["events"], self._today(s), s["campus"])}

    def activity(self, s: dict) -> dict:
        if self.d.activity is None:
            return {}
        return {"act_rc": _hook("activity-day calendar write failed", FD.ERRORS, self.d.activity, s["events"], self._today(s), s["campus"])}

    def school_day(self, s: dict) -> dict:
        """Runs after family days: the all-day events they write are one source of the school-day family-day hours."""
        if self.d.school_day is None:
            return {}
        errors = (OSError, ValueError, LookupError, RuntimeError, TypeError)
        return {"sd_rc": _hook("school-day blocks error", errors, self.d.school_day, self._today(s))}

    def compare(self, s: dict) -> dict:
        old = s["old"].get("digest")
        if old is None:
            return {}
        diff = S.diff_digests(old, s["digest"])
        # The 400-day window slides daily: past events dropping out is normal, not an EXS cancellation.
        diff["removed"] = [e for e in diff["removed"] if not S.is_past(e, self._today(s))]
        return {"diff": diff, "worthy": S.notify_worthy(diff, s["campus"])}

    def rescan(self, s: dict) -> dict:
        """Campus changed (moving up a grade across campuses): the diff only sees what changed in this run, events already in the
        snapshot that become relevant only via the new campus would not appear -- rescan all against the new campus."""
        worthy, campus = s["worthy"], s["campus"]
        seen = {e["uid"] for e in worthy["added"]} | {o["uid"] for o, _ in worthy["changed"]}
        catch_up = [e for e in s["digest"].values()
                    if e.get("uid") not in seen and S.applies_to_campus(e, campus) and S.is_closure_event(e)]
        return {"worthy": {**worthy, "added": worthy["added"] + catch_up}}

    def screen(self, s: dict) -> dict:
        """Unrecognized entries: added / moved / cancelled items that look like closures but match no known keyword and are
        relevant to Mia's campus -- never silently swallow new wording. Items already in worthy are skipped; removed ones are checked too (unrecognized wording withdrawn);
        both sides of changed are checked (closure wording edited into a normal event)."""
        diff, worthy, campus = s["diff"], s["worthy"], s["campus"]

        def maybe(e):
            return S.applies_to_campus(e, campus) and S.possibly_closure_event(e)

        known = ({e["uid"] for e in worthy["added"]} | {n["uid"] for _, n in worthy["changed"]}
                 | {e["uid"] for e in worthy["removed"]})
        out = [e for e in diff["added"] + diff["removed"] if e.get("uid") not in known and maybe(e)]
        out += [n for o, n in diff["changed"] if n.get("uid") not in known and (maybe(o) or maybe(n))]
        return {"maybe": out}

    def judge(self, s: dict) -> dict:
        found = s["maybe"]
        ask = self.d.judge or CF.judge
        return {"verdict": ask(name="school-calendar-watch", today=self._today(s),
                               situation=f"{len(found)} 条校历改动看着像停课类但没匹配到已知关键词(可能是新说法)",
                               evidence=json.dumps(found, ensure_ascii=False))}

    def _send(self, title: str, body: str, base: str) -> str:
        """Read the receipt back, then send → status. A failed receipt (definitely not sent) moves to the next -t<n>: the same id would only be replayed as failed by the executor
        (the body carries agent wording and a change is rejected), so the notice would never go out. Other receipts (succeeded / unknown / running) = this id was sent
        or is sending: use its status, never resend (a rerun after a crash between send and snapshot lands here)."""
        for n in count():
            rid = base + (f"-t{n}" if n else "")
            rec = self.d.get(rid)
            if rec is None:
                return self.d.push(title, body, rid)
            if rec.status != "failed":
                return rec.status

    def push(self, s: dict) -> dict:
        worthy, verdict = s["worthy"], s.get("verdict")
        title, body = W.message(worthy, verdict)
        st = self._send(title, body, W.request_id_for(worthy, verdict, s.get("maybe")))
        print(f"push: {st} -- {title}")
        return {"sent": st}

    def _commit(self, s: dict, digest, campus) -> dict:
        state = {"digest": digest, "last_campus": campus, "last_reminder_year": s["old"].get("last_reminder_year")}
        W.save_state(self.d.state_path, state)
        return {"saved": state}

    def baseline(self, s: dict) -> dict:
        print(f"first run: baseline snapshot of {len(s['digest'])} events, nothing pushed")
        return self._commit(s, s["digest"], s["campus"])

    def advance(self, s: dict) -> dict:
        if not s.get("sent"):
            print("school calendar: no new changes relevant to Mia")
        return self._commit(s, s["digest"], s["campus"])

    def hold(self, s: dict) -> dict:
        """Push not confirmed: do not fold this diff into the baseline -- keep the old digest / campus so the next round recomputes and retries it."""
        return {**self._commit(s, s["old"].get("digest"), s["old"].get("last_campus")), "rc": 1}

    def remind(self, s: dict) -> dict:
        today = self._today(s)
        upcoming = S.school_year_start(today) + 1
        title, body = W.year_reminder_message(upcoming, S.calendar_published_for_school_year(s["events"], upcoming))
        st = self._send(title, body, f"school-year-reminder-{upcoming}")
        print(f"new school year reminder: {st}")
        if st not in SENT:
            return {"rc": 1}
        state = {**s["saved"], "last_reminder_year": today.year}
        W.save_state(self.d.state_path, state)
        return {"saved": state}

    # ---- routes ----
    def after_fetch(self, s: dict) -> str:
        return "failed" if s.get("status") == "fetch_failed" else "ok"

    def after_compare(self, s: dict) -> str:
        if s["old"].get("digest") is None:
            return "first"
        last = s["old"].get("last_campus")
        return "moved" if last is not None and last != s["campus"] else "same"

    def after_screen(self, s: dict) -> str:
        if s.get("maybe"):
            return "judge"
        return "quiet" if S.notify_worthy_empty(s["worthy"]) else "push"

    def after_judge(self, s: dict) -> str:
        return "quiet" if S.notify_worthy_empty(s["worthy"]) and s.get("verdict") is None else "push"

    def after_push(self, s: dict) -> str:
        return "sent" if s["sent"] in SENT else "failed"

    def after_commit(self, s: dict) -> str:
        today = self._today(s)
        due = today.month in W.REMINDER_MONTHS and s["saved"].get("last_reminder_year") != today.year
        return "remind" if due else "done"

    def build(self):
        nodes = {"fetch": self.fetch, "family": self.family, "activity": self.activity, "school_day": self.school_day,
                 "compare": self.compare, "rescan": self.rescan, "screen": self.screen, "judge": self.judge,
                 "push": self.push, "baseline": self.baseline, "advance": self.advance, "hold": self.hold,
                 "remind": self.remind}
        commit = (self.after_commit, {"remind": "remind", "done": FG.END})
        branches = {
            "fetch": (self.after_fetch, {"ok": "family", "failed": FG.END}),
            "compare": (self.after_compare, {"first": "baseline", "moved": "rescan", "same": "screen"}),
            "screen": (self.after_screen, {"judge": "judge", "push": "push", "quiet": "advance"}),
            "judge": (self.after_judge, {"push": "push", "quiet": "advance"}),
            "push": (self.after_push, {"sent": "advance", "failed": "hold"}),
            "baseline": commit, "advance": commit, "hold": commit,
        }
        edges = [("family", "activity"), ("activity", "school_day"), ("school_day", "compare"), ("rescan", "screen"),
                 ("remind", FG.END)]
        return FG.build(State, nodes, entry="fetch", edges=edges, branches=branches, name=FLOW)


def initial(today: date) -> dict:
    return {"today": today.isoformat()}


def exit_code(final: dict) -> int:
    return next((final[k] for k in ("rc", "fam_rc", "sd_rc", "act_rc") if final.get(k)), 0)


def run(deps: Deps, today: date) -> int:
    return exit_code(SchoolWatch(deps).build().invoke(initial(today)))
