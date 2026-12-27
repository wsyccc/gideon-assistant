# -*- coding: utf-8 -*-
"""Uncertain entries in the MyCity calendar ledger, verified by reading the family calendar. Design doc docs/design/mycity-calendar.md.

Possible uncertainties: series creation outcome unknown (may have been written), single cancel / main delete unknown, series re-adopted after state loss, the owner's manually added occurrences (covered).
Calendar is only read; unreadable = keep as is and look next round, never guess. `lookup(day)` -> that day's events / None (unreadable).
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from services.mycity import courses as K

UNSURE = ("unknown", "running")          # executor: may already have been written
CHECK_DAYS = 6                           # for an unknown outcome, record its first few expected days (for read-back)
MAKEUP_PAD = 14                          # after state loss, how many days past the last class to read for separately added occurrences
SCHOOLDAY = "gideon-schoolday-"


def present(uid: str, days, lookup) -> bool | None:
    """Is this UID on the calendar on these days: found -> True; every day read and none -> False; unreadable (or no day to look at) -> None."""
    blind = not days
    for d in days:
        evs = lookup(date.fromisoformat(d))
        if evs is None:
            blind = True
        elif any(str(e.get("uid") or "") == uid for e in evs):
            return True
    return None if blind else False


def series_left(c: K.Course, rec: dict, today: date) -> list[str]:
    """Days the main series should still appear (from today, not cancelled on the series); single = that day."""
    if rec.get("kind") == "single":
        return [c.first] if c.first >= today.isoformat() else []
    off = set(rec.get("cancelled") or ())
    return [d for d in K.series_days(c) if d >= today.isoformat() and d not in off]


def settle_main(c: K.Course, rec: dict, lookup, today: date) -> None:
    """Main delete outcome unknown (main_unsure) -> read calendar: still there = not deleted, keep using; absent = deleted (main_gone; a new generation if the course returns)."""
    if not rec.get("main_unsure"):
        return
    there = present(rec["uid"], series_left(c, rec, today), lookup)
    if there is None:
        return
    rec.pop("main_unsure")
    if not there:
        rec["main_gone"] = True


def settle_doubt(c: K.Course, rec: dict, lookup, today: date) -> None:
    """Single cancel outcome unknown (doubt) -> read that day: still there = not cancelled; absent and the series visible on other days = cancelled (record in cancelled, recreate on restore);
    series invisible on every day = can't tell (don't count as cancelled)."""
    left = []
    for d in rec.get("doubt") or []:
        there = present(rec["uid"], [d], lookup)
        off = set(rec.get("cancelled") or ()) | {d}
        others = [x for x in K.series_days(c) if x not in off]       # past days also prove the series still exists
        if there is None or (there is False and not present(rec["uid"], others, lookup)):
            left.append(d)
        elif not there:
            rec["cancelled"] = sorted(set(rec.get("cancelled") or []) | {d})
    if left:
        rec["doubt"] = left
    else:
        rec.pop("doubt", None)


def settle_covered(c: K.Course, rec: dict, lookup, today: date) -> list[tuple[str, str]]:
    """covered (occurrences the owner added, skipped on the series) re-checked each round: deleted -> drop from covered (recreate it);
    still there but time / name not fully matching -> keep skipping, return [(dayTtime, reason)] for the caller to say once."""
    from gideon import calendar_same as CS
    keep, odd = [], []
    for key in rec.get("covered") or []:
        day, _, hm = str(key).partition("T")
        s = next((x for x in c.sessions if x.day == day and (not hm or x.start == hm)), None)
        evs = lookup(date.fromisoformat(day)) if s is not None and day >= today.isoformat() else None
        if evs is None:                                  # past / no longer in the timetable / unreadable: keep
            keep.append(key)
            continue
        theirs = [e for e in evs if not str(e.get("uid") or "").startswith((f"gideon-myr-{c.no}-", SCHOOLDAY))]
        m = CS.match(CS.Want(title=c.title, day=date.fromisoformat(day), start=s.start, end=s.end,
                             location=K._loc(s.venue, s.address) or c.location, source="MyCity 报名"), theirs)
        if m.kind == "none":
            continue
        keep.append(key)
        if not (m.kind == "same" and CS.ev_hm(m.event or {}) == s.start):
            odd.append((str(key), m.why or "时间对不上"))
    if "covered" in rec:
        rec["covered"] = keep
    return odd


# ---------------- main creation outcome unknown: record before writing (claim), treat as "may be on the calendar" until verified

def next_rid(rid: str, st: dict) -> str:
    """request_id this step will use this time (-rN after N failures; same rule as watch.run_op)."""
    n = int((st.get("tries") or {}).get(rid) or 0)
    return rid if n == 0 else f"{rid}-r{n}"


def claim(st: dict, c: K.Course, op: K.Op, used: str) -> None:
    """Record before writing the main series: if the process dies / outcome unknown, we still know the calendar may hold this UID."""
    days = [s.day for s in c.sessions][:1] if op.cap == "calendar.create_event" else K.series_days(c)[:CHECK_DAYS]
    mine = st.setdefault("maybe", {}).setdefault(c.no, [])
    if all(x["uid"] != K.uid_of(used) for x in mine):
        mine.append({"rid": op.rid, "uid": K.uid_of(used), "title": c.title, "days": days, "maybe": True,
                     "force": bool(op.params.get("force_new")),
                     "kind": "single" if op.cap == "calendar.create_event" else "series"})


def unclaim(st: dict, no: str, uid: str) -> None:
    """Definitely not written (failed / dry-run) or already in the confirmed ledger -> remove."""
    book = st.get("maybe") or {}
    left = [x for x in book.get(no) or [] if x["uid"] != uid]
    if left:
        book[no] = left
    else:
        book.pop(no, None)


def take(st: dict, no: str, rec: dict) -> None:
    """The course has a confirmed main series: drop same-UID claims; other "maybe written" ones join old and are deleted with the old series."""
    for x in (st.get("maybe") or {}).pop(no, []):
        if x["uid"] != rec["uid"] and all(o["uid"] != x["uid"] for o in rec.get("old") or []):
            rec["old"] = [*(rec.get("old") or []), x]


def drop_ghosts(rec: dict, lookup) -> list[dict]:
    """Before deleting old series: verify "maybe written" ones by reading the calendar. Drop those never written (deleting them would fail forever);
    unreadable ones are temporarily taken out of old and returned to the caller (put back afterwards; don't delete this round)."""
    keep, held = [], []
    for o in rec.get("old") or []:
        if not o.get("maybe"):
            keep.append(o)
            continue
        there = present(o["uid"], o.get("days") or [], lookup)
        if there is None:
            held.append(o)
        elif there:
            keep.append(o)                               # keep the mark: if the delete outcome is unknown, we can read back next round; removed once deleted
    rec["old"] = keep
    return held


def orphans(st: dict, cal: dict, no: str, today: date, lookup) -> list[str]:
    """Course gone from the API but the ledger still has a "maybe written" main: not yet started -> move to old for deletion; started -> never delete the whole series (would delete attended ones)
    -> not confirmed "never written" on the calendar: return the title so the caller tells the owner to check."""
    entries = (st.get("maybe") or {}).pop(no, [])
    for x in entries:                                    # this generation is used up: on re-enrolment, don't replay the old success receipt (points at a deleted UID)
        m = re.search(r"-v(\d+)$", str(x.get("rid") or ""))
        if m:
            gens = st.setdefault("gens", {})
            gens[no] = max(int(gens.get(no, -1)), int(m.group(1)))
    future = [x for x in entries if x.get("days") and x["days"][0] > today.isoformat()]
    if future:
        future = [{**x, "orphan": True} for x in future]
        rec = cal.get(no)
        if not rec or rec.get("mode") != "own":
            rec = cal[no] = {"mode": "own", "rid": future[0]["rid"], "main_gone": True, "old": []}
        rec["old"] = [*(rec.get("old") or []), *future]
    later = {x["uid"] for x in future}
    return sorted({x["title"] for x in entries
                   if x["uid"] not in later and present(x["uid"], x.get("days") or [], lookup) is not False})


def expire_orphans(rec: dict, today: date) -> list[str]:
    """Orphan series waiting for deletion, course started before deletion succeeded -> don't delete the whole series (would delete attended ones); return the title for the owner."""
    late = [o for o in rec.get("old") or [] if o.get("orphan") and o["days"][0] <= today.isoformat()]
    if late:
        rec["old"] = [o for o in rec["old"] if o not in late]
    return sorted({o["title"] for o in late})


def _scan(lookup, start: date, end: date, wanted: set) -> dict:
    """{day: that day's events / None}. Separately added ones may fall on other weekdays or be gone from the timetable -> a lookup with `span` reads the range;
    none / unreadable -> read only the timetable days one by one (never the whole range day by day: 90+ reads take two minutes)."""
    span = getattr(lookup, "span", None)
    got = span(start, end) if span else None
    if got is None:
        return {d: lookup(date.fromisoformat(d)) for d in wanted}
    out: dict = {(start + timedelta(days=i)).isoformat(): [] for i in range(max(0, (end - start).days + 1))}
    for e in got:
        out.get(str(e.get("start") or "")[:10], []).append(e)
    return out


class Lookup:
    """Production calendar read: single days as usual; to scan a range, read in chunks of `chunk` days. `ranged(start, days)` -> events / None."""

    def __init__(self, day, ranged, chunk: int):
        self.day, self.ranged, self.chunk = day, ranged, chunk

    def __call__(self, d: date):
        return self.day(d)

    def span(self, start: date, end: date) -> list | None:
        out: list = []
        while start <= end:
            n = min(self.chunk, (end - start).days + 1)
            got = self.ranged(start, n)
            if got is None:
                return None
            out += got
            start += timedelta(days=n)
        return out


def recover(c: K.Course, rec: dict, lookup, today: date) -> bool:
    """Own series re-adopted from the calendar after state loss: the UID alone is not enough — cancelled days (EXDATE), individually retimed ones and separately added occurrences
    are also recovered from the calendar. If the owner has the same session on a cancelled day -> record covered (don't create another). -> False = some day unread."""
    from gideon import calendar_same as CS
    if rec.get("sig") != K.sig(c) or rec.get("kind") != "series":
        return True                                      # signature changed: a new series replaces it anyway
    series = [d for d in K.series_days(c) if d >= today.isoformat()]
    wanted = set(series) | {s.day for s in c.sessions if s.day >= today.isoformat()}
    complete, (st, en) = True, c.hours
    for d, evs in sorted(_scan(lookup, today, date.fromisoformat(c.last) + timedelta(days=MAKEUP_PAD), wanted).items()):
        if evs is None:
            complete = False
            continue
        if d in series and not any(str(e.get("uid") or "") == rec["uid"] for e in evs):
            rec["cancelled"] = sorted(set(rec.get("cancelled") or []) | {d})
            theirs = [e for e in evs if not str(e.get("uid") or "").startswith((f"gideon-myr-{c.no}-", SCHOOLDAY))]
            for s in (x for x in c.sessions if x.day == d):
                m = CS.match(CS.Want(title=c.title, day=date.fromisoformat(d), start=s.start, end=s.end,
                                     location=K._loc(s.venue, s.address) or c.location, source="MyCity 报名"), theirs)
                if m.kind == "same" and CS.ev_hm(m.event or {}) == s.start:
                    rec["covered"] = sorted(set(rec.get("covered") or []) | {f"{d}T{s.start}"})
        for e in evs:
            uid, hm, end = str(e.get("uid") or ""), CS.ev_hm(e), str(e.get("end") or "")[11:16]
            where = str(e.get("location") or "") or c.location
            if d in series and uid == rec["uid"] and end and (hm, end) != (st, en):
                rec.setdefault("over", {})[d] = [hm, end, where]
            if uid.startswith(f"gideon-{rec['rid']}-e"):
                rec.setdefault("extra", {})[f"{d}T{hm}"] = uid
                if end:
                    rec.setdefault("extra_h", {})[f"{d}T{hm}"] = K._h([end, where])
    return complete
