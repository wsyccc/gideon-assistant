# -*- coding: utf-8 -*-
"""Cancellations / retimes / added sessions on an adopted course (a series the owner added) -> notice adapter for the course change subgraph.

Our own series are reconciled by the calendar ledger (cal_flow); this only handles what the ledger does not touch. Criteria / calendar writes / undo / decision cards all live in
`services/course_change/flow.py`; here only: snapshot diff -> structured notice (trusted) + temporarily register that course as a target.
- The todo only records "which timetable their entry currently matches" (base) + adopted UIDs; each reconciliation diffs against the **latest** timetable (never replay old notices: deleting after the class was restored).
- Cancel / change targets only the adopted UIDs (the series and single occurrences of the same session accepted at adoption; never find another series by title).
- A card was sent and the timetable changed again -> say that card is stale (the subgraph cannot retract cards).
- The subgraph's own after-the-fact notices are not sent; results are merged into this service's one (one message per event). `sync(notice, course, uids)` -> subgraph final state.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date

from services.mycity import courses as K

PREFIX = "gideon-myr-"                   # series this service created: never edited as if theirs
RETRY_LATER = ("unreadable", "extract_failed")
WRITTEN = "succeeded"                    # the subgraph's dups also hold replayed unknown / running: those don't count as written


def changes(o: K.Course, c: K.Course, today: date) -> tuple[list[dict], dict[str, str]]:
    """Every occurrence from today on in the two snapshots -> (what the subgraph can change: cancel / add / move, {day: change it cannot}).
    The subgraph detects changes by start time; it cannot write an end time / room change alone: leave it to the caller to tell the owner.
    With only one session that day, omit the old time: after their entry was changed once, the subgraph matches the original time, so it would not match."""
    t = today.isoformat()
    was, now = K._by_day(o), K._by_day(c)

    def item(kind, day, **kw):
        return {"course": c.title, "kind": kind, "date": day, "certain": True, "summary_zh": f"{c.title} {K.md(day)}", **kw}

    out, odd = [], {}
    for d in sorted(set(was) | set(now)):
        if d < t:
            continue
        a = {s.start: s for s in was.get(d) or ()}
        b = {s.start: s for s in now.get(d) or ()}
        for x in set(a) & set(b):
            if a[x].end != b[x].end:
                odd[d] = "结束时间"
            elif (a[x].venue, a[x].address, a[x].room) != (b[x].venue, b[x].address, b[x].room):
                odd[d] = "地点 / 教室"
        gone, new = sorted(set(a) - set(b)), sorted(set(b) - set(a))
        at = (lambda x: {"orig_start": x}) if len(a) > 1 else (lambda x: {})
        if len(a) == 1 and len(b) == 1 and gone:
            out.append(item("move", d, new_date=d, new_start=new[0], new_end=b[new[0]].end, **at(gone[0])))
            continue
        out += [item("cancel", d, **at(x)) for x in gone]
        out += [item("add", d, new_start=x, new_end=b[x].end) for x in new]
    return out, odd


def queue(st: dict, old: dict, cur: dict, today: date) -> None:
    """Call **before reconciling** (which re-judges adoption as "incomplete" by the new timetable): an adopted course differs from the last snapshot -> record base."""
    todo = st.setdefault("theirs_todo", {})
    for no, c in cur.items():
        rec = (st.get("cal") or {}).get(no) or {}
        o = old.get(no)
        if no in todo or o is None or rec.get("mode") != "adopted" or not rec.get("uid") or not rec.get("title"):
            continue
        if any(changes(o, c, today)):
            todo[no] = {"uid": rec["uid"], "title": rec["title"], "base": o.snapshot()}
    if not todo:
        st.pop("theirs_todo")


def _notice(no: str, c: K.Course, chs: list[dict], his_title: str, today: date) -> tuple[dict, dict]:
    ref = f"{no}:{hashlib.sha256(json.dumps(chs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]}"
    notice = {"source": "mycity", "ref": ref, "sent": today.isoformat(), "subject": c.title, "text": "",
              "sender": "MyCity", "org": "MyCity", "course": f"myr-{no}", "category": "mycity",
              "label": f"MyCity 报名数据({c.title})", "trusted": True, "changes": chs}
    course = {"key": f"myr-{no}", "label": c.title, "org": ["MyCity"], "keywords": [his_title], "duration_min": 60}
    return notice, course


def _stale_cards(st: dict, cur: dict, today: date, *, notes: list, say) -> None:
    """The calendar card already sent, then the timetable changed again -> tell them not to tap it (cards can't be retracted; it would write the old timetable)."""
    cards = st.get("theirs_cards") or {}
    for no, card in list(cards.items()):
        days = [d for d in card["days"] if d >= today.isoformat()]
        c = cur.get(no)
        was = K._by_day(K.Course.from_snapshot(card["after"]))
        if days and c is not None and all(was.get(d) == K._by_day(c).get(d) for d in days):
            continue
        cards.pop(no)
        if days:
            notes += say(f"theirs-stale:{no}:{days[0]}", f"日历:{card['title']} 之前问你改日历的那张卡按的是旧课表,别点同意了")
    if not cards:
        st.pop("theirs_cards", None)


def apply(st: dict, sync, cur: dict, today: date, *, notes: list, res: dict, say, log=print) -> None:
    """Run the todos through the subgraph. Calendar unreadable / error -> keep and recompute next time; otherwise delete. Course gone / no longer adopted -> drop.
    notes / res are updated in place: what was not changed for them goes into the messages (say(key, line) says each once); followed only if all changed."""
    _stale_cards(st, cur, today, notes=notes, say=say)
    todo = st.get("theirs_todo") or {}
    for no, job in list(todo.items()):
        c, rec = cur.get(no), (st.get("cal") or {}).get(no) or {}
        if c is None or rec.get("mode") != "adopted" or rec.get("uid") != job["uid"]:
            todo.pop(no)
            continue
        chs, odd = changes(K.Course.from_snapshot(job["base"]), c, today)
        if odd:
            what = "、".join(sorted(set(odd.values())))
            notes += say(f"theirs-odd:{no}:{','.join(odd)}",
                         f"日历:{c.title} {'、'.join(K.md(d) for d in list(odd)[:4])} {what}改了,你自己加的那条没替你改")
            res[no] = ""
        if not chs:
            todo.pop(no)
            continue
        notice, course = _notice(no, c, chs, job["title"], today)
        try:
            out = sync(notice, course, [rec["uid"], *(rec.get("also") or [])]) or {}
        except Exception as e:  # broad catch on purpose — subgraph error: retry next time, never disturb this round's course notices
            out = {"status": "unreadable", "detail": type(e).__name__}
        status = str(out.get("status") or "")
        log(f"  adopted course update {notice['ref']}: {status}")
        if status in RETRY_LATER:
            notes += say(f"theirs-later:{notice['ref']}", f"日历:{c.title} 你自己加的那条还没照着改(日历这会儿读不了)")
            res[no] = ""
            continue
        if status == "dry":
            continue
        todo.pop(no)
        done = [*(out.get("fresh") or []), *[r for r in out.get("dups") or [] if r.get("status") == WRITTEN]]
        added = [str(r["uid"]) for r in done if r.get("kind") == "add" and r.get("uid")]
        if added:                                        # to remove this session later, we must know which entry it is
            rec["also"] = sorted(set(rec.get("also") or []) | set(added))
        unsure = [r for r in out.get("dups") or [] if r.get("status") != WRITTEN]
        left = len(unsure) + sum(len(out.get(k) or []) for k in ("asks", "unknown", "held"))   # held = clashes with another plan, awaiting the conflict card
        if out.get("held") or any(a.get("ops") for a in out.get("asks") or []):
            st.setdefault("theirs_cards", {})[no] = {"title": c.title, "after": c.snapshot(), "days": [x["date"] for x in chs]}
        if left:
            notes += say(f"theirs:{notice['ref']}", f"日历:{c.title} 你自己加的那条有 {left} 处还没改好")
            res[no] = ""
        elif not odd and done:
            res[no] = "followed"
    if not todo:
        st.pop("theirs_todo", None)


def sync_real(write: bool):
    """Production: the course change subgraph's real dependencies, plus this course's temporary registration."""
    def sync(notice: dict, course: dict, uids: list) -> dict:
        from services.course_change import flow as CF
        d = CF.real_deps(write=write)
        d.read_events = theirs_only(d.read_events, notice, uids)
        d.push = lambda title, body, category, rid: "succeeded"
        d.conf = {**d.conf, "course": [*(d.conf.get("course") or []), course]}
        return CF.run(notice, d)
    return sync


def theirs_only(read, notice: dict, uids: list):
    """Cancel / change lets the subgraph see only the adopted UIDs; add-only days also look at other plans (dedup), matched by the subgraph's "original day",
    excluding this service's own series. The clash check is the subgraph's other read path, unaffected here."""
    mine = {str(u) for u in uids}
    moved = {x["date"] for x in notice["changes"] if x["kind"] != "add"}
    added = {x["date"] for x in notice["changes"] if x["kind"] == "add"} - moved

    def narrowed(start, days):
        from services.course_change.core import orig_day
        got = read(start, days)
        if got is None:
            return None
        return [e for e in got if str(e.get("uid") or "") in mine
                or (str(orig_day(e)) in added and not str(e.get("uid") or "").startswith(PREFIX))]
    return narrowed
