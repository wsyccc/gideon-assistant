# -*- coding: utf-8 -*-
"""MyCity calendar reconciliation = graph `mycity-calendar` (only via adapters/flowgraph). Design doc docs/design/mycity-flow.md.

One course at a time: verify unconfirmed bookkeeping from last round -> adopt someone's own / create ours -> check conflicts -> record what will be written (claim) -> write the main series -> record -> follow-up steps -> delete old series;
after the running courses, clean up those gone from the API. The criteria live in watch.py / courses.py / readback.py; this module only orders the steps.

No checkpointer, no interrupt (decision cards live in course_change threads): cross-round state is the calendar ledger in the state JSON, saved after each course;
calendar writes go only through the executor with a request_id, so a rerun only replays; never rely on graph resume to redo side effects. Entry `watch.reconcile`.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import TypedDict

from gideon.adapters import flowgraph as FG
from services.mycity import courses as K
from services.mycity import readback as R
from services.mycity import watch as W

FLOW = "mycity-calendar"
DONE_KINDS = ("created", "replaced", "removed")
ORPHAN = "日历:{} 之前写了但没读回,课已经没了,去家庭出行日历看一眼"


def _booked(rec: dict, c: K.Course) -> K.Course:
    return K.Course.from_snapshot(rec["course"]) if rec.get("course") else c


class State(TypedDict, total=False):
    todo: list          # course numbers not yet reconciled (running)
    gone: list          # course numbers not yet cleaned up (gone from the API)
    no: str
    go: str             # route label
    said: list          # calendar issues to report for this course
    result: str         # calendar result of this course


class Calendar:
    """One reconciliation binds one timetable and ledger; `work` holds the current course's intermediates."""

    def __init__(self, cur: dict, st: dict, *, execute: Callable, lookup: Callable, at: datetime, real: bool, log=print,
                 gate=None, save: Callable = lambda: None, book: dict | None = None):
        self.cur, self.st, self.execute, self.lookup, self.at = cur, st, execute, lookup, at
        self.real, self.log, self.gate, self.save = real, log, gate, save
        book = {} if book is None else book              # messages and results carried across rounds (if the process dies, finish next round)
        self.lines: list[str] = book.setdefault("lines", [])
        self.res: dict[str, str] = book.setdefault("res", {})
        self.cal: dict = st.setdefault("cal", {})
        self.work: dict = {}

    def initial(self) -> dict:
        maybe = self.st.get("maybe") or {}
        gone = [n for n in self.cal if n not in self.cur] + [n for n in maybe if n not in self.cur and n not in self.cal]
        return {"todo": list(self.cur), "gone": gone}

    def _done(self, s: dict, result: str, said=()) -> dict:
        return {"go": "done", "result": result, "said": s["said"] + list(said)}

    # ---- nodes: running courses ----
    def pick(self, s: dict) -> dict:
        todo = list(s["todo"])
        if not todo:
            return {"go": "gone"}
        self.work = {}
        return {"no": todo.pop(0), "todo": todo, "go": "course", "said": [], "result": ""}

    def recall(self, s: dict) -> dict:
        """Verify last round's unconfirmed entries (main delete / single-occurrence cancel with unknown outcome, the owner's manually added occurrences)."""
        no, c, today = s["no"], self.cur[s["no"]], self.at.date()
        rec, said = self.cal.get(no), []
        if rec and rec.get("mode") == "adopted" and no in (self.st.get("theirs_todo") or {}):
            return self._done(s, "adopted")              # their entry is about to be updated; judge "does it fully match" next round
        if rec and rec.get("mode") == "own":
            if rec.get("recover") and R.recover(c, rec, self.lookup, today):
                rec.pop("recover")
            old = _booked(rec, c)                        # read back with the timetable the booked UID was created from
            R.settle_main(old, rec, self.lookup, today)
            R.settle_doubt(old, rec, self.lookup, today)
        if rec and rec.get("covered"):
            for key, why in R.settle_covered(c, rec, self.lookup, today):
                said += W.tell_once(self.st, f"covered:{no}:{key}", f"日历:{c.title} {K.md(key[:10])} 你自己加的那条对不全了"
                                    f"({why}),没另加,去家庭出行日历看一眼", self.at.timestamp())
        self.lines.extend(said)                          # the save before writing the main series persists what was said
        theirs = rec is None or rec.get("mode") in ("adopted", "hold", "new")
        return {"go": "decide" if theirs else "plan", "said": s["said"] + said}

    def decide(self, s: dict) -> dict:
        said = W._decide(self.cur[s["no"]], self.cal, self.st, self.lookup, self.at.date(), self.at.timestamp())
        if said is None:
            return {"go": "plan"}
        return self._done(s, self.cal[s["no"]]["mode"], said)

    def plan(self, s: dict) -> dict:
        c, rec = self.cur[s["no"]], self.cal.get(s["no"])
        own = rec if rec and rec.get("mode") == "own" else None
        if own and own.get("main_unsure"):               # still unknown whether the main series exists: no follow-ups on a possibly deleted UID
            return self._done(s, "")
        self.work.update(own=own, rec=rec)
        if own is None or own.get("sig") != K.sig(c) or own.get("main_gone"):   # main_gone: deleted on withdrawal, then the course came back
            return {"go": "new"}
        own["course"] = c.snapshot()
        self.work["result"] = "same"
        return {"go": "follow"}

    def clash(self, s: dict) -> dict:
        """New / retimed replacement: first check for clashes with Mia's existing plans."""
        c, own, rec = self.cur[s["no"]], self.work["own"], self.work["rec"]
        if self.gate is not None and not W._same_hours(own, c):
            said = W._clash(c, self.st, self.gate, self.at.date(), self.at.timestamp(), covered=(rec or {}).get("covered") or ())
            if said is not None:
                return {**self._done(s, said[1], said[0]), "go": "blocked"}
        return {"go": "clear"}

    def claim(self, s: dict) -> dict:
        """Fix this generation of the series; record and save before writing (claim -> write -> result)."""
        c, own, rec = self.cur[s["no"]], self.work["own"], self.work["rec"]
        covered = list((rec or {}).get("covered") or [])
        gen = W._next_gen(self.st, c.no)
        # old series / separately added occurrence / created before (re-enrolled, past occurrences remain) / may have been written: fuzzy-name dedup would block, so force
        maybe = (self.st.get("maybe") or {}).get(c.no) or []
        mine = next((x for x in maybe if x["rid"] == K.series_rid(c, gen)), None)
        if mine is not None:                             # this request_id was sent once: not one replay argument may change
            force = bool(mine.get("force"))
        else:
            force = bool(own) or bool(covered) or c.no in (self.st.get("gens") or {}) or bool(maybe)
        op = K.create_op(c, gen, force=force)
        if op is None:
            return {**self._done(s, ""), "go": "unbuildable"}
        used = R.next_rid(op.rid, self.st)
        if int((self.st.get("tries") or {}).get(op.rid) or 0) < W.RETRY_MAX:
            R.claim(self.st, c, op, used)
            self.save()
        self.work.update(op=op, gen=gen, covered=covered, used=used)
        return {"go": "write"}

    def create(self, s: dict) -> dict:
        c, op = self.cur[s["no"]], self.work["op"]
        status, msg, used = W.run_op(op, self.st, self.execute)
        self.log(f"  {op.cap} {op.rid}: {status}")
        self.work["used"] = used
        if status == "succeeded":
            return {"go": "made"}
        if not (status in R.UNSURE or (status == "rejected" and W.REUSED_MARK in msg)):
            R.unclaim(self.st, c.no, K.uid_of(used))     # definitely not written
        if status == "dry-run" and not self.real:        # dev session: list the remaining steps after creation (empty ledger); nothing is really written
            draft = {"rid": op.rid, "uid": K.uid_of(op.rid), "covered": self.work["covered"],
                     "kind": "series" if op.cap != "calendar.create_event" else "single"}
            for o in K.follow_ops(c, draft, today=self.at.date(), fresh=True):
                self.log(f"  {o.cap} {o.rid}: dry-run")
        return {**self._done(s, "", W._problem(self.st, op, status, msg, self.at.timestamp())), "go": "failed"}

    def adopt(self, s: dict) -> dict:
        """The new generation exists: record it, move the old one to old, save (so it can be cleaned up even if the process dies)."""
        c, own, op = self.cur[s["no"]], self.work["own"], self.work["op"]
        W._bump_gen(self.st, c.no, self.work["gen"])
        rec = self.cal[c.no] = {
            "mode": "own", "sig": K.sig(c), "gen": self.work["gen"], "rid": op.rid, "uid": K.uid_of(self.work["used"]),
            "title": c.title, "kind": "single" if op.cap == "calendar.create_event" else "series", "course": c.snapshot(),
            "cancelled": [], "over": {}, "extra": {}, "k": {}, "covered": self.work["covered"],
            "old": list((own or {}).get("old") or []) + ([W._old_of(own)] if own else []),
            "backfill": True}                            # a new series also backfills past occurrences; unfinished ones continue next round
        R.take(self.st, c.no, rec)
        self.work["result"] = "replaced" if own and not own.get("main_gone") else "created"
        self.save()
        return {}

    def follow(self, s: dict) -> dict:
        """Follow-up steps (notes / cancellations / single changes / single additions): finish the new series first, then delete the old."""
        c, rec, said, behind = self.cur[s["no"]], self.cal[s["no"]], [], False
        bad_days: set[str] = set()
        for op in K.follow_ops(c, rec, today=self.at.date(), fresh=bool(rec.get("backfill"))):
            if op.mark and op.mark[0] == "unextra" and op.mark[1][:10] in bad_days:
                behind = True                            # the new one for that day failed: keep the old for now (the session must not vanish)
                continue
            status, msg, used = W.run_op(op, self.st, self.execute)
            self.log(f"  {op.cap} {op.rid}: {status}")
            if status == "succeeded":
                W._mark(rec, op, used)
                continue
            behind = True
            if op.mark and op.mark[0] == "extra":
                bad_days.add(op.mark[1][:10])
            W._note_doubt(rec, op, status, msg)
            said += W._problem(self.st, op, status, msg, self.at.timestamp())
        if not behind:
            rec.pop("backfill", None)
        behind = behind or bool(rec.get("doubt"))        # cancellation outcome unverified: do not claim it matches
        self.work["behind"] = behind
        return {"said": s["said"] + said, "go": "clean" if rec.get("old") and not behind else "done"}

    def clean(self, s: dict) -> dict:
        rec, said = self.cal[s["no"]], self._late_orphans(s["no"], self.cal[s["no"]])
        held = R.drop_ghosts(rec, self.lookup)
        said += W._clean_old(rec, self.st, self.execute, self.at.timestamp(), self.log)
        rec["old"] = rec["old"] + held
        return {"said": s["said"] + said}

    def _late_orphans(self, no: str, rec: dict) -> list[str]:
        """An orphan series waiting for deletion has already started: don't delete it, hand it to the owner."""
        return [x for title in R.expire_orphans(rec, self.at.date())
                for x in W.tell_once(self.st, f"orphan-late:{no}", ORPHAN.format(title), self.at.timestamp())]

    def record(self, s: dict) -> dict:
        no, result = s["no"], s.get("result") or ""
        if "behind" in self.work:                        # follow-up steps ran: old not fully deleted / a step failed = not fully written this round
            stuck = self.work["behind"] or bool(self.cal[no].get("old"))
            result = "" if stuck else self.work["result"]
        self._keep(no, result, s["said"])
        self.work = {}
        return {}

    def _keep(self, no: str, result: str, said: list) -> None:
        if result == "same" and self.res.get(no) in DONE_KINDS:
            result = self.res[no]                        # created by the unfinished previous round: report it as "created"
        self.res[no] = result
        self.lines.extend(x for x in said if x not in self.lines)
        self.save()

    # ---- nodes: courses gone from the API ----
    def pick_gone(self, s: dict) -> dict:
        gone = list(s["gone"])
        if not gone:
            return {"go": "end"}
        return {"no": gone.pop(0), "gone": gone, "go": "retire"}

    def retire(self, s: dict) -> dict:
        no, now, today = s["no"], self.at.timestamp(), self.at.date()
        said: list[str] = []
        for title in R.orphans(self.st, self.cal, no, today, self.lookup):
            said += W.tell_once(self.st, f"orphan:{no}", ORPHAN.format(title), now)
        rec = self.cal.get(no)
        if rec is None:
            self._keep(no, "", said)
            return {}
        held: list[dict] = []
        if rec.get("mode") == "own":
            if rec.get("course"):
                c = K.Course.from_snapshot(rec["course"])
                R.settle_main(c, rec, self.lookup, today)
                R.settle_doubt(c, rec, self.lookup, today)
            said += self._late_orphans(no, rec)
            held = R.drop_ghosts(rec, self.lookup)
        out, done, result = W._gone(rec, self.st, execute=self.execute, at=self.at, log=self.log)
        if held:
            rec["old"], done = rec["old"] + held, False
        if done:
            self.cal.pop(no, None)
        self._keep(no, result if done else "", said + out)
        return {}

    def prune(self, s: dict) -> dict:
        W._prune(self.st, set(self.cur) | set(self.cal))
        return {}

    # ---- routes ----
    def after_pick(self, s: dict) -> str:
        return s["go"]

    def after_recall(self, s: dict) -> str:
        return s["go"]

    def after_decide(self, s: dict) -> str:
        return s["go"]

    def after_plan(self, s: dict) -> str:
        return s["go"]

    def after_clash(self, s: dict) -> str:
        return s["go"]

    def after_claim(self, s: dict) -> str:
        return s["go"]

    def after_create(self, s: dict) -> str:
        return s["go"]

    def after_follow(self, s: dict) -> str:
        return s["go"]

    def after_pick_gone(self, s: dict) -> str:
        return s["go"]

    def build(self):
        nodes = {"pick": self.pick, "recall": self.recall, "decide": self.decide, "plan": self.plan, "clash": self.clash,
                 "claim": self.claim, "create": self.create, "adopt": self.adopt, "follow": self.follow, "clean": self.clean,
                 "record": self.record, "pick_gone": self.pick_gone, "retire": self.retire, "prune": self.prune}
        branches = {
            "pick": (self.after_pick, {"course": "recall", "gone": "pick_gone"}),
            "recall": (self.after_recall, {"decide": "decide", "plan": "plan", "done": "record"}),
            "decide": (self.after_decide, {"plan": "plan", "done": "record"}),
            "plan": (self.after_plan, {"new": "clash", "follow": "follow", "done": "record"}),
            "clash": (self.after_clash, {"clear": "claim", "blocked": "record"}),
            "claim": (self.after_claim, {"write": "create", "unbuildable": "record"}),
            "create": (self.after_create, {"made": "adopt", "failed": "record"}),
            "follow": (self.after_follow, {"clean": "clean", "done": "record"}),
            "pick_gone": (self.after_pick_gone, {"retire": "retire", "end": "prune"}),
        }
        return FG.build(State, nodes, entry="pick", branches=branches, name=FLOW,
                        edges=[("adopt", "follow"), ("clean", "record"), ("record", "pick"), ("retire", "pick_gone"),
                               ("prune", FG.END)])


def run(cur: dict, st: dict, **deps) -> tuple[list[str], dict]:
    """-> (calendar issues to report, {course number: created / replaced / same / adopted / hold / removed / theirs / ""})."""
    flow = Calendar(cur, st, **deps)
    flow.build().invoke(flow.initial())
    return list(flow.lines), dict(flow.res)
