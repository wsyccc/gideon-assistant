# -*- coding: utf-8 -*-
"""MyCity courses (courses.py): API "one row per session" -> courses, change detection, calendar reconciliation plan. Samples mirror the live API shape (one row per session,
a holiday week has no row). Family-facing strings asserted below are Chinese by design."""
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from services.mycity import courses as K

TODAY = date(2026, 12, 6)


def item(no, day, st, en, name, venue="Southside Community Hall", room="Annex", addr="9020 Maple Rd, Example City, V0X 1A1",
         client="Mia Smith", age="Preschoolers"):
    return {"ClientName": client, "ActivityID": name, "StartDate": "x", "EndDate": "x", "ActivityDate": day,
            "StartTime": st, "EndTime": en, "EventName": name, "VenueName": venue, "VenueAddress": addr, "VenueDetails": room,
            "AgeGroup": age, "CourseBarcodeNumber": no, "URL": f"https://examplecitycity.perfectmind.com/x?courseId=id-{no}",
            "ID": f"id-{no}", "DayOfWeek": 1, "CourseDays": [1]}


def weekly(no, first, n, st, en, name, skip=(), **kw):
    d0 = date.fromisoformat(first)
    days = [d0 + timedelta(weeks=i) for i in range(n)]
    return [item(no, d.isoformat(), st, en, name, **kw) for d in days if d.isoformat() not in skip]


PHONICS = weekly("00569362", "2027-01-11", 9, "15:45", "16:30", "123, ABC'S - PHONICS AND MATH - PRESCHOOLERS", skip=("2027-02-15",))
CANTO = weekly("00571659", "2027-01-09", 10, "14:30", "15:30", "CANTONESE FUN FOR PRESCHOOLERS - PRESCHOOLERS", skip=("2027-02-13",),
               venue="City Centre Community Centre", room="Multipurpose Room 3", addr="5900 Civic Blvd, Example City, V0X 1A1")
OLD = weekly("00333922", "2024-10-26", 7, "09:15", "10:00", "BALLET - PRESCHOOLERS", venue="Eastside Community Centre", room="Studio")


def cur(items, today=TODAY):
    return K.current(K.parse(items), today)


def test_parse_groups_sessions_and_drops_finished():
    # Regression: not merged by course number / finished courses (an old ballet class) still tracked / holiday week not detected
    c = cur(PHONICS + CANTO + OLD)
    assert sorted(c) == ["00569362", "00571659"]
    p = c["00569362"]
    assert (p.first, p.last, p.hours, p.weekdays) == ("2027-01-11", "2027-03-08", ("15:45", "16:30"), (0,))
    assert len(p.sessions) == 8 and K.skipped(p) == ["2027-02-15"]
    assert p.title == "Mia 123, ABC's - Phonics and Math"
    assert c["00571659"].title == "Mia Cantonese Fun for Preschoolers"
    assert p.location.startswith("Southside Community Hall, 9020 Maple Rd")
    assert "周一 15:45–16:30" in K.describe(p) and "2月15日 不上" in K.describe(p)


@pytest.mark.parametrize("bad", [{"x": 1}, [{"CourseBarcodeNumber": "1"}], [dict(PHONICS[0], StartTime="3:45pm")],
                                 [dict(PHONICS[0], ActivityDate="2027-02-30")], [dict(PHONICS[0], CourseBarcodeNumber="AB")]])
def test_parse_rejects_unknown_shapes(bad):
    # Regression: unrecognised rows silently skipped (on an API change courses look gone -> false cancellations, calendar deletions)
    with pytest.raises(K.ParseError):
        K.parse(bad)


def test_snapshot_roundtrip():
    # Regression: snapshot stores too few fields, next diff reports everything as "venue / room changed"
    p = cur(PHONICS)["00569362"]
    q = K.Course.from_snapshot(p.snapshot())
    assert (q.title, q.hours, q.place, q.dates(), K.sig(q)) == (p.title, p.hours, p.place, p.dates(), K.sig(p))


def test_changes_cover_each_kind():
    # Regression: a change kind missed (time / venue / room / one session dropped / one added / cancelled / new enrolment)
    old = cur(PHONICS + CANTO)
    moved = [dict(i, StartTime="16:00", EndTime="16:45") for i in PHONICS]
    roomed = [dict(i, VenueDetails="Studio 2") for i in CANTO if i["ActivityDate"] != "2027-02-20"]
    hip = weekly("00575554", "2027-01-12", 3, "16:00", "16:45", "HIP HOP - PRESCHOOLERS")
    new = cur(moved + roomed + hip)
    kinds = {(c.no, c.kind) for c in K.changes(old, new, TODAY)}
    assert ("00569362", "time") in kinds and ("00571659", "room") in kinds and ("00571659", "dropped") in kinds
    assert ("00575554", "new") in kinds
    gone = K.changes(old, cur(PHONICS), TODAY)
    assert [(c.no, c.kind) for c in gone] == [("00571659", "gone")]
    venue = cur([dict(i, VenueName="Northside Community Centre", VenueAddress="5151 Linden Ave") for i in PHONICS])
    assert [c.kind for c in K.changes(old, venue, TODAY) if c.no == "00569362"] == ["venue"]
    extra = cur(PHONICS + [item("00569362", "2027-03-15", "15:45", "16:30", PHONICS[0]["EventName"])])
    assert [c.kind for c in K.changes({"00569362": old["00569362"]}, extra, TODAY)] == ["added"]


def test_finished_course_leaving_is_not_a_cancel():
    # Regression: a finished course leaving the API reported as "cancelled"
    old = cur(PHONICS)
    assert K.changes(old, {}, date(2027, 3, 9)) == []
    assert [c.kind for c in K.changes(old, {}, date(2027, 2, 1))] == ["gone"]


def test_past_session_changes_are_ignored():
    # Regression: a past session leaving the API reported as "dropped"
    old = cur(PHONICS, date(2027, 1, 1))
    later = cur([i for i in PHONICS if i["ActivityDate"] != "2027-01-11"], date(2027, 1, 20))
    assert [c.kind for c in K.changes(old, later, date(2027, 1, 20))] == []


def rec_for(c, gen=0, **kw):
    op = K.create_op(c, gen)
    r = {"rid": op.rid, "uid": K.uid_of(op.rid), "kind": "series" if op.cap == "calendar.create_recurring" else "single"}
    r.update(kw)
    return r


def apply(rec, ops):
    """Record like watch._mark (the test does not import watch)."""
    for o in ops:
        rec.setdefault("k", {})[o.ident] = rec.get("k", {}).get(o.ident, 0) + 1
        w = o.mark[0]
        if w == "notes":
            rec["notes"] = o.mark[1]
        elif w == "cancel":
            rec["cancelled"] = sorted(set(rec.get("cancelled") or []) | {o.mark[1]})
        elif w == "over":
            rec.setdefault("over", {})[o.mark[1]] = list(o.mark[2])
        elif w == "extra":
            rec.setdefault("extra", {})[o.mark[1]] = "gideon-" + o.rid
            rec.setdefault("extra_h", {})[o.mark[1]] = o.mark[2]
        elif w == "extra_h":
            rec.setdefault("extra_h", {})[o.mark[1]] = o.mark[2]
        elif w == "unextra":
            rec["extra"].pop(o.mark[1])
    return rec


def where(o):
    return o.params.get("occurrence") or o.params.get("date") or o.params.get("uid")


def test_create_series_then_follow_until_settled():
    # Regression: series without UNTIL / wrong BYDAY / holiday week not cancelled / follow-up ids not content-derived / steps rescheduled every run after being recorded
    p = cur(PHONICS)["00569362"]
    op = K.create_op(p, 0)
    c0 = op.params
    assert op.cap == "calendar.create_recurring" and op.rid == f"myr-00569362-{K.sig(p)}-v0"
    assert (c0["date"], c0["start"], c0["duration_min"], c0["rrule"], c0["until"]) == ("2027-01-11", "15:45", 45, "FREQ=WEEKLY;BYDAY=MO", "2027-03-08")
    assert "force_new" not in c0 and K.create_op(p, 0, force=True).params["force_new"] is True
    rec = rec_for(p)
    ops = K.follow_ops(p, rec, today=TODAY, fresh=True)
    assert [o.cap for o in ops] == ["calendar.update_event", "calendar.cancel_occurrence"]
    assert ops[1].params == {"uid": rec["uid"], "occurrence": "2027-02-15T15:45:00"}
    assert "00569362" in ops[0].params["notes"] and "Annex" in ops[0].params["notes"]
    assert [o.rid for o in K.follow_ops(p, rec, today=TODAY, fresh=True)] == [o.rid for o in ops]
    assert K.follow_ops(p, apply(rec, ops), today=TODAY) == []


def test_series_rid_changes_with_content_and_generation():
    # Regression: series id unchanged after time / venue / room change (no new series) / reverting reuses a deleted series id (executor replays the old receipt)
    base = K.series_rid(cur(PHONICS)["00569362"])
    for f in (lambda i: dict(i, StartTime="16:00"), lambda i: dict(i, VenueName="Other Hall"), lambda i: dict(i, VenueDetails="Gym")):
        assert K.series_rid(cur([f(i) for i in PHONICS])["00569362"]) != base
    assert K.series_rid(cur(PHONICS)["00569362"], 2) != base
    assert K.SERIES_UID_RE.fullmatch(K.uid_of(base) + "-r1").group(1) == "00569362"


def test_makeup_off_time_and_second_session_same_day():
    # Regression: a make-up Wednesday treated as regular (every Wednesday scheduled) / single re-time not applied / a second session that day merged into one instance (only one left)
    name = PHONICS[0]["EventName"]
    items = PHONICS + [item("00569362", "2027-02-17", "15:45", "16:30", name), item("00569362", "2027-02-01", "17:00", "17:45", name)]
    items = [dict(i, StartTime="17:00", EndTime="17:45") if i["ActivityDate"] == "2027-01-25" else i for i in items]
    p = cur(items)["00569362"]
    assert p.weekdays == (0,)
    ops = K.follow_ops(p, rec_for(p), today=TODAY, fresh=True)
    got = [(o.cap, where(o)) for o in ops]
    assert ("calendar.create_event", "2027-02-17") in got and ("calendar.create_event", "2027-02-01") in got
    ov = [o for o in ops if o.params.get("scope") == "occurrence"]
    assert [(o.params["occurrence"], o.params["start"]) for o in ov] == [("2027-01-25T15:45:00", "2027-01-25T17:00:00")]
    assert sum(1 for c, _ in got if c == "calendar.cancel_occurrence") == 1


def test_series_starts_on_first_regular_day():
    # Regression: an off-weekday make-up first session used as series start (capability rejects it against BYDAY, the whole course never reaches the calendar)
    name = PHONICS[0]["EventName"]
    p = cur([item("00569362", "2027-01-06", "15:45", "16:30", name)] + PHONICS)["00569362"]
    assert K.create_op(p, 0).params["date"] == "2027-01-11"
    assert ("calendar.create_event", "2027-01-06") in [(o.cap, where(o)) for o in K.follow_ops(p, rec_for(p), today=TODAY, fresh=True)]


def test_restored_session_and_moved_back():
    # Regression: a cancelled session that was restored not re-added / an overridden session back at the regular time not reverted
    p = cur(PHONICS)["00569362"]
    rec = rec_for(p, notes=K._h(K.notes(p)), cancelled=["2027-01-18", "2027-02-15"],
                  over={"2027-01-25": ["17:00", "17:45", p.location]})
    got = {(o.cap, where(o)): o for o in K.follow_ops(p, rec, today=TODAY)}
    assert ("calendar.create_event", "2027-01-18") in got
    back = got[("calendar.update_event", "2027-01-25T15:45:00")]
    assert back.params["start"] == "2027-01-25T15:45:00" and back.params["location"] == p.location


def test_back_and_forth_gets_new_request_ids():
    # Regression: 17->18->17->18 replays the first 18:00 receipt (calendar stuck at 17:00)
    p = cur(PHONICS)["00569362"]
    rec = apply(rec_for(p), K.follow_ops(p, rec_for(p), today=TODAY, fresh=True))
    seen = []
    for hh in ("18", "15", "18"):
        q = cur([dict(i, StartTime=f"{hh}:{'00' if hh == '18' else '45'}", EndTime=f"{hh}:{'45' if hh == '18' else '30'}")
                 if i["ActivityDate"] == "2027-01-25" else i for i in PHONICS])["00569362"]
        ops = [o for o in K.follow_ops(q, rec, today=TODAY) if o.ident == "o20270125"]
        assert len(ops) == 1
        seen.append(ops[0].rid)
        apply(rec, ops)
    assert len(set(seen)) == 3


def test_makeup_dropped_is_deleted_and_past_dates_left_alone():
    # Regression: extra session left in the calendar after its make-up was cancelled / past days cancelled after the series is created
    p = cur(PHONICS)["00569362"]
    rec = rec_for(p, notes=K._h(K.notes(p)), cancelled=["2027-02-15"], extra={"2027-02-17T15:45": "gideon-old-extra"})
    ops = K.follow_ops(p, rec, today=TODAY)
    assert [(o.cap, o.params) for o in ops] == [("calendar.delete_event", {"uid": "gideon-old-extra", "start": "2027-02-17T15:45:00"})]
    mid = cur([i for i in PHONICS if i["ActivityDate"] != "2027-01-18"], date(2027, 1, 20))["00569362"]
    rec2 = rec_for(mid, notes=K._h(K.notes(mid)), cancelled=["2027-02-15"])
    assert "x20270118" not in {o.ident for o in K.follow_ops(mid, rec2, today=date(2027, 1, 20))}
    assert "x20270118" in {o.ident for o in K.follow_ops(mid, rec2, today=date(2027, 1, 20), fresh=True)}


def test_covered_day_is_cancelled_not_recreated():
    # Regression: Alex added that session himself, yet the series shows another one that day (duplicate) / created separately again
    p = cur(PHONICS)["00569362"]
    ops = K.follow_ops(p, rec_for(p, covered=["2027-01-11"]), today=TODAY, fresh=True)
    got = [(o.cap, where(o)) for o in ops]
    assert ("calendar.cancel_occurrence", "2027-01-11T15:45:00") in got
    assert not [g for g in got if g[0] == "calendar.create_event"]


def test_single_session_is_one_off():
    # Regression: a single-session course created as a weekly series
    one = cur([item("00999999", "2027-01-20", "10:00", "11:00", "DROP-IN ART - PRESCHOOLERS")])["00999999"]
    op = K.create_op(one, 0)
    assert op.cap == "calendar.create_event" and op.params["end"] == "11:00"
    assert K.follow_ops(one, rec_for(one), today=TODAY, fresh=True) == []


def test_per_session_change_is_told():
    # Regression: a single session re-timed / moved not reported
    old = cur(PHONICS)
    one = cur([dict(i, StartTime="17:00", EndTime="17:45", VenueDetails="Gym") if i["ActivityDate"] == "2027-01-25" else i
               for i in PHONICS])
    got = {c.kind: c.line for c in K.changes(old, one, TODAY)}
    assert "1月25日 15:45–16:30 → 17:00–17:45" in got["moved"] and "1月25日" in got["spot"] and "Gym" in got["spot"]


def test_blank_or_object_course_name_is_parse_error():
    # Regression: empty / object course name reconciled (series replaced by an event named after a person)
    for bad in ("", "   ", {"en": "HIP HOP"}, None):
        with pytest.raises(K.ParseError):
            K.parse([dict(PHONICS[0], EventName=bad)])


def test_sig_changes_with_single_vs_series_and_series_start():
    # Regression: a single-session course gaining a second session that day / first regular session cancelled (make-up still first) keeps the signature -> calendar not updated
    name = PHONICS[0]["EventName"]
    one = [item("00569362", "2027-01-11", "15:45", "16:30", name)]
    two = one + [item("00569362", "2027-01-11", "17:00", "17:45", name)]
    assert K.sig(cur(one)["00569362"]) != K.sig(cur(two)["00569362"])
    mk = [item("00569362", "2027-01-06", "15:45", "16:30", name)]
    a = cur(mk + PHONICS)["00569362"]
    b = cur(mk + [i for i in PHONICS if i["ActivityDate"] != "2027-01-11"])["00569362"]
    assert (a.first, a.last) == (b.first, b.last) and K.sig(a) != K.sig(b)


def test_makeup_end_or_place_change_updates_that_event():
    # Regression: extra session's end time / venue changed but treated as matched by day + start time only
    name = PHONICS[0]["EventName"]
    p = cur(PHONICS + [item("00569362", "2027-02-17", "15:45", "16:30", name)])["00569362"]
    rec = apply(rec_for(p), K.follow_ops(p, rec_for(p), today=TODAY, fresh=True))
    assert K.follow_ops(p, rec, today=TODAY) == []
    q = cur(PHONICS + [item("00569362", "2027-02-17", "15:45", "17:00", name, venue="Other Hall")])["00569362"]
    [op] = K.follow_ops(q, rec, today=TODAY)
    assert op.cap == "calendar.update_event" and op.params["uid"] == rec["extra"]["2027-02-17T15:45"]
    assert op.params["require_single"] is True and op.params["end"] == "2027-02-17T17:00:00" and "Other Hall" in op.params["location"]
    assert op.params["occurrence"] == "2027-02-17T15:45:00"                 # find that entry by original start (past ones too)
    assert K.follow_ops(q, apply(rec, [op]), today=TODAY) == []


def test_time_checked_whole_and_conflicting_duplicates_order_free():
    # Regression: "10:00 PM" truncated to 10 am in the calendar / two rows for one session picked by response order (reordering changes the calendar) / whole payload rejected for it (happens in real data)
    for bad in ({"StartTime": "10:00 PM"}, {"EndTime": "4:30"}, {"ActivityDate": "2027-01-11T09:00:00"}):
        with pytest.raises(K.ParseError):
            K.parse([dict(PHONICS[0], **bad)])
    assert K.parse([dict(PHONICS[0], StartTime="15:45:00", ActivityDate="2027-01-11T00:00:00")])[0].sessions[0].start == "15:45"
    a, b = PHONICS[0], dict(PHONICS[0], VenueDetails="Room 2", ID="id-other", URL="https://x/other")   # seen live: two EventIds of one course number overlapping on a day
    one, two = K.parse([a, b] + PHONICS[1:]), K.parse([b, a] + PHONICS[1:][::-1])
    assert one[0].sessions == two[0].sessions and (one[0].id, one[0].url) == (two[0].id, two[0].url)
    assert K.sig(one[0]) == K.sig(two[0]) and K.notes(one[0]) == K.notes(two[0])


def test_covered_by_alex_skips_exactly_the_session_he_added():
    # Regression: he added the earlier session that day, but the regular session was skipped (earlier duplicated, regular missing)
    name = PHONICS[0]["EventName"]
    p = cur(PHONICS + [item("00569362", "2027-01-11", "13:00", "13:45", name)])["00569362"]
    got = [(o.cap, where(o), o.params.get("start")) for o in K.follow_ops(p, rec_for(p, covered=["2027-01-11T13:00"]), today=TODAY, fresh=True)]
    assert not [g for g in got if g[1] in ("2027-01-11", "2027-01-11T15:45:00")]


def test_covered_day_still_gets_second_session():
    # Regression: Alex added only the regular session that day, yet the second session that day was also treated as "already added"
    name = PHONICS[0]["EventName"]
    p = cur(PHONICS + [item("00569362", "2027-01-11", "17:00", "17:45", name)])["00569362"]
    got = [(o.cap, where(o), o.params.get("start")) for o in K.follow_ops(p, rec_for(p, covered=["2027-01-11"]), today=TODAY, fresh=True)]
    assert ("calendar.create_event", "2027-01-11", "17:00") in got
    assert not [g for g in got if g[0] == "calendar.create_event" and g[2] == "15:45"]


def test_changes_look_only_at_sessions_ahead():
    # Regression: API dropping past sessions shifts the mode and reports a "time change" / a second session added that day not reported
    early = [dict(i, StartTime="15:00", EndTime="15:45") if i["ActivityDate"] < "2027-02-20" else i for i in PHONICS]
    today = date(2027, 2, 20)                              # 5 past sessions at 15:00, 3 upcoming at 15:45 (always so)
    old = cur(early, today)
    new = cur([i for i in early if i["ActivityDate"] >= "2027-02-20"], today)
    assert old["00569362"].hours != new["00569362"].hours and [c.kind for c in K.changes(old, new, today)] == []
    name = PHONICS[0]["EventName"]
    more = cur(PHONICS + [item("00569362", "2027-02-01", "17:00", "17:45", name)])
    got = {c.kind: c.line for c in K.changes(cur(PHONICS), more, TODAY)}
    assert "2月1日 15:45–16:30 → 15:45–16:30、17:00–17:45" in got["moved"]


def test_two_family_members_on_one_course():
    # Regression: parent-and-child class with two family members on one course number -> title has only the first person
    both = PHONICS + [dict(i, ClientName="Alex Smith") for i in PHONICS]
    p = cur(both)["00569362"]
    assert p.title == "Alex & Mia 123, ABC's - Phonics and Math" and len(p.sessions) == 8


def test_nice_name():
    # Regression: all-caps course name copied into the calendar title / age-group suffix not removed
    assert K.nice_name("HIP HOP - PRESCHOOLERS", "Preschoolers") == "Hip Hop"
    assert K.nice_name("CANTONESE FUN FOR PRESCHOOLERS - PRESCHOOLERS", "Preschoolers") == "Cantonese Fun for Preschoolers"
    assert K.nice_name("Learn to Skate L3-5") == "Learn to Skate L3-5"
