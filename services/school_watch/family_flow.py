# -*- coding: utf-8 -*-
"""The family-day step of the school-calendar watcher = graph `school-familyday` (only via adapters/flowgraph).
Spec: "family day notice" in docs/design/school-watch-flow.md.

    read pending → record before write → write calendar → collect results ─┬ half-sent notice: replay as is ─┐
                                          ├ days ready: build notice, record claim ┴ send ─┬ ok: clear
                                          └ none: end                        ├ definitely not sent: new id
                                                                              └ still running: leave as is

No checkpoints, no interrupt: cross-round state is `school_familyday.json`; calendar writes / pushes replay by request_id from executor receipts,
⛔ never redo side effects by graph resume. Entry: `watch.family_days`.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TypedDict

from gideon import school_family_day as FD
from gideon.adapters import flowgraph as FG
from gideon.connectors import school as S
from services.school_watch import watch as W
from services.school_watch.school_flow import SENT

FLOW = "school-familyday"


class State(TypedDict, total=False):
    today: str
    events: list
    campus: str
    pending: dict          # {date: writing (undecided) | write result}
    rids: dict             # {date: replaced write request_id}
    note_try: int          # times the notice was definitely not sent (for new ids)
    claim: dict | None     # half-sent notice {rid, body, dates}
    days: list             # family days in this round's school calendar
    use: dict              # {date: write request_id of this round}: record / write / look up the same one
    results: list
    sent: str              # push status of the notice
    rc: int


@dataclass
class Deps:
    execute: Callable
    push: Callable[[str, str, str], str]
    path: Path
    get: Callable | None = None      # receipt store; None = no record-before-write, no cleanup of writing
    real: bool = True


def settle_writing(pending: dict, rids: dict, get, seen: set) -> None:
    """"writing" recorded before the write whose day is gone from this snapshot (crash before finishing; ones in the snapshot = `seen`, settled by the id actually
    used): settle by receipt: written / unknown is reported, never written / failed is cleared; still running (queued retry / awaiting read-back, maybe not written at all)
    stays for next round. Only this source's recorded id is checked (`rids` holds replaced ones, none = the first): writes by other sources with later ids are theirs to report."""
    for k, s in list(pending.items()):
        if s != "writing" or k in seen:
            continue
        rec = get(rids.get(k) or FD.request_id(date.fromisoformat(k)))
        if rec is None or rec.status == "failed":
            pending.pop(k)
        elif rec.status in ("succeeded", "unknown"):
            pending[k] = rec.status


def _queued(rec) -> bool:
    """Failed before writing and queued for retry = calendar not changed yet."""
    return rec is not None and rec.status == "running" and getattr(rec, "phase", "") in ("rhandover", "retry")


class FamilyNote:
    def __init__(self, deps: Deps):
        self.d = deps

    def _save(self, s: dict) -> None:
        extra = {k: s[k] for k in ("rids", "claim") if s.get(k)}
        W.save_state(self.d.path, {"pending": s["pending"], "note_try": s["note_try"], **extra})

    # ---- nodes ----
    def load(self, s: dict) -> dict:
        st = W.load_state(self.d.path)
        pending = {d: v for d, v in (st.get("pending") or {}).items() if d >= s["today"]}
        days = FD.days_from_events(s["events"], date.fromisoformat(s["today"]),
                                   lambda e: S.applies_to_campus(e, s["campus"]))
        return {"pending": pending, "rids": {d: r for d, r in (st.get("rids") or {}).items() if d in pending},
                "note_try": int(st.get("note_try") or 0), "claim": st.get("claim"), "days": days}

    def intend(self, s: dict) -> dict:
        """Record "to push" first, then write: a crash after writing but before saving = still in pending next round."""
        pending, rids, use = dict(s["pending"]), dict(s["rids"]), {}
        if self.d.real and self.d.get is not None:
            for d in s["days"]:
                k = d.isoformat()
                rid = use[d] = FD.next_rid(d, self.d.get)
                if pending.get(k, "writing") == "writing" and self.d.get(rid) is None:  # change the record too when last round's writing gets a new id
                    pending[k] = "writing"
                    rids.pop(k, None)
                    if rid != FD.request_id(d):
                        rids[k] = rid
        self._save({**s, "pending": pending, "rids": rids})
        return {"pending": pending, "rids": rids, "use": use}

    def write(self, s: dict) -> dict:
        if not s["days"]:
            return {"results": []}
        return {"results": FD.write(s["days"], self.d.execute, get=self.d.get, real=self.d.real, rids=s["use"])}

    def settle(self, s: dict) -> dict:
        pending, rids, failed = dict(s["pending"]), dict(s["rids"]), False
        for r in s["results"]:
            k = f"{r.day:%Y-%m-%d}"
            if r.status == "failed":
                failed = True
                print(f"family day not written:{r.line()}")
                pending.pop(k, None)
                rids.pop(k, None)
            elif r.status == "exists" and k in rids:
                pending.pop(k, None)                   # a new id still finds "exists": it has been in the calendar all along, ⛔ don't say it again
                rids.pop(k)
            elif k in pending:
                # queued retries stay writing, checked by receipt next round; others: succeeded / replayed (crashed after writing) / unknown / exists
                queued = r.day in s["use"] and _queued(self.d.get(s["use"][r.day]))
                pending[k] = "writing" if queued else r.status
        if self.d.real and self.d.get is not None:
            settle_writing(pending, rids, self.d.get, {d.isoformat() for d in s["days"]})
        self._save({**s, "pending": pending, "rids": rids})
        return {"pending": pending, "rids": rids, "rc": 1 if failed else 0}

    def compose(self, s: dict) -> dict:
        rids = s["rids"]
        due = {d: v for d, v in s["pending"].items() if v != "writing"}     # undecidable ones don't block other days
        res = [FD.Result(date.fromisoformat(d), v if v != "replayed" else "succeeded") for d, v in sorted(due.items())]
        added, unsure = FD.lines(res)
        # the notice id carries replaced write ids: deleted and re-created the same day is a new sentence (⛔ reusing the first id = replayed / rejected)
        key = "-".join(d.replace("-", "") + rids.get(d, "").partition(FD.request_id(date.fromisoformat(d)))[2]
                       for d in sorted(due))
        claim = {"rid": f"school-familyday-note-{key}" + (f"-t{s['note_try']}" if s["note_try"] else ""),
                 "body": "\n".join(x for x in (added, unsure) if x), "dates": sorted(due)}
        self._save({**s, "claim": claim})                 # record the whole notice before sending: after a crash replay as is (sent ones aren't re-sent)
        return {"claim": claim}

    def send(self, s: dict) -> dict:
        claim = s["claim"]
        st = self.d.push("EXS 校历:学校家庭日", claim["body"], claim["rid"])
        print(f"家庭日:{claim['body']}(推送 {st})")
        return {"sent": st, "rc": s["rc"] if st in SENT else 1}

    def clear(self, s: dict) -> dict:
        done = set(s["claim"]["dates"])
        out = {"pending": {d: v for d, v in s["pending"].items() if d not in done},
               "rids": {d: v for d, v in s["rids"].items() if d not in done}, "claim": None, "note_try": 0}
        self._save({**s, **out})
        return out

    def renumber(self, s: dict) -> dict:
        """Definitely not sent: drop the claim; next round rebuilds from the then pending with a new id."""
        out = {"claim": None, "note_try": s["note_try"] + 1}
        self._save({**s, **out})
        return out

    # ---- routes ----
    def after_settle(self, s: dict) -> str:
        if s.get("claim"):
            return "claimed"
        return "due" if any(v != "writing" for v in s["pending"].values()) else "nothing"

    def after_send(self, s: dict) -> str:
        if s["sent"] in SENT:
            return "sent"
        return "dropped" if s["sent"] in ("failed", "rejected") else "running"

    def build(self):
        nodes = {"load": self.load, "intend": self.intend, "write": self.write, "settle": self.settle,
                 "compose": self.compose, "send": self.send, "clear": self.clear, "renumber": self.renumber}
        branches = {
            "settle": (self.after_settle, {"claimed": "send", "due": "compose", "nothing": FG.END}),
            "send": (self.after_send, {"sent": "clear", "dropped": "renumber", "running": FG.END}),
        }
        edges = [("load", "intend"), ("intend", "write"), ("write", "settle"), ("compose", "send"),
                 ("clear", FG.END), ("renumber", FG.END)]
        return FG.build(State, nodes, entry="load", edges=edges, branches=branches, name=FLOW)


def initial(events: list, today: date, campus) -> dict:
    return {"today": today.isoformat(), "events": events, "campus": campus}


def run(deps: Deps, events: list, today: date, campus) -> int:
    return FamilyNote(deps).build().invoke(initial(events, today, campus))["rc"]
