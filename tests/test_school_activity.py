# -*- coding: utf-8 -*-
"""School activity days as all-day family-calendar events: code recognizes activity days (campus / grade / not a
closure / allow-list) and creates / updates / deletes them through the real executor's calendar.create_event /
update_event / delete_event (fake CalDAV), idempotently. Each test's failure condition is in its comment. No network.
Calendar titles and test inputs stay Chinese where the product writes Chinese for the family."""
from __future__ import annotations

import functools
import importlib.util
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon import school_activity as A
from gideon import school_family_day as FD
from gideon.connectors import calendar_write as CW
from gideon.connectors import ics as I
from gideon.connectors import school_keydates as KD
from gideon.core.executor import Executor
from gideon.core.store import Store
from tests.test_calendar_write import FakeCalDAV, write_caps_enabled

pytestmark = pytest.mark.usefixtures("fake_caldav_pw")
VAN = ZoneInfo("America/Vancouver")
ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 11, 16)

spec = importlib.util.spec_from_file_location("school_watch_act", ROOT / "services" / "school_watch" / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
W.run = functools.partial(W.run, get=lambda rid: None)   # empty receipt store; cases that need read-back pass their own get


def ev(summary, start, end=None, uid=None, source=None):
    e = {"summary": summary, "start": start, "end": end or start, "uid": uid or summary, "description": ""}
    if source:
        e["source"] = source
    return e


# Fixture modeled on a school.calendar_snapshot (HA school calendar) + newsletter Key Dates (EC News - Nov 10, 2026)
HA = [ev("SC: Q2 starts", "2026-11-16", "2026-11-17"), ev("AGM - Society Meeting", "2026-11-17T19:00:00-08:00"),
      ev("EC: Gr. 5 Field Trip", "2026-11-18", "2026-11-19"), ev("EC: K Hearing Screening", "2026-11-26", "2026-11-27"),
      ev("EC: EL in Session", "2026-11-27", "2026-11-28"), ev("EC: K-5 Pro-D Day (No School)", "2026-11-27", "2026-11-28"),
      ev("EC: K Field Trip", "2026-12-02", "2026-12-03"), ev("MC/SC: Christmas Concert", "2026-12-03T18:00:00-08:00"),
      ev("EC: Gr. 1 Fieldtrip", "2026-12-08", "2026-12-09"),
      ev("EC: Term 1 Report Cards Published at 3pm", "2026-12-08", "2026-12-09"),
      ev("SC: Theatre Performance", "2026-12-10T19:00:00-08:00"),
      ev("EC: K-5 Grandparents Day", "2026-12-10T13:00:00-08:00", "2026-12-10T14:30:00-08:00"),
      ev("EC: K-5 Christmas Concert", "2026-12-11T19:00:00-08:00", "2026-12-11T20:00:00-08:00"),
      ev("EC: K-5 Gingerbread Day", "2026-12-15", "2026-12-16"), ev("EC: Last Day of Classes", "2026-12-15", "2026-12-16"),
      ev("EC: Family Morning", "2026-11-25", "2026-11-26")]
NEWS = [ev("EC: Hero Day", "2026-11-13", "2026-11-14", source="newsletter"),
        ev("EC: Grandparents Day and Christmas Matinee (1:00pm)", "2026-12-10", "2026-12-11", source="newsletter"),
        ev("EC: Christmas Concert (7:00pm, Riverton Community Church)", "2026-12-11", "2026-12-12", source="newsletter"),
        ev("EC: Gingerbread Cookie Decorating Day", "2026-12-15", "2026-12-16", source="newsletter"),
        ev("EC: Progress Reports Published", "2026-12-08", "2026-12-09", source="newsletter"),
        ev("EC: Christmas Break", "2026-12-16", "2027-01-06", source="newsletter"),
        ev("EC: Grade 4/5 Hillside Cross Country", "2026-12-04", "2026-12-05", source="newsletter"),
        ev("EC: Photo Retake Day", "2026-12-07", "2026-12-08", source="newsletter")]
WANT_DAYS = [date(2026, 12, 2), date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 15)]


@pytest.fixture
def cal(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Vancouver")
    fake = FakeCalDAV()
    store = Store(tmp_path / "g.db")
    ex = Executor(C.load(write_caps_enabled(tmp_path)), store, run=fake.run, lock_dir=tmp_path / "l",
                  now=lambda: datetime(2026, 11, 16, 7, 15, tzinfo=VAN))

    def execute(cap, params, rid):
        return ex.execute(cap, params, principal_kind="cli", principal_id="alex", request_id=rid)
    return SimpleNamespace(fake=fake, store=store, execute=execute, path=tmp_path / "act.json")


def activity_events(fake):
    """All-day school activity events Gideon wrote into the calendar -> {date: title}."""
    out = {}
    for _href, (_, text) in fake.res.items():
        m = I.master(I.parse(text))
        t = I.unescape_text(m.get("SUMMARY").value)
        if t.startswith(A.PREFIX):
            d = I.parse_when(m.get("DTSTART"))
            assert not isinstance(d, datetime), "must be all-day"
            assert m.get("VALARM") is None
            assert d not in out, f"{d} written twice"
            out[d] = t
    return out


def sync(cal, events, today=TODAY, **kw):
    return A.sync(events, today, cal.execute, path=cal.path, get=cal.store.get, **kw)


# ---------------------------------------------------------------- recognition: what counts as an activity day

def test_real_calendar_and_newsletter_pick_only_mia_activity_days():
    # Fails if: Gr. 5 / Gr. 1 / Grade 4/5 (no K) or MC/SC-only entries are written; Pro-D / Report Cards / Last Day /
    # Hearing Screening / EL / Photo Retake / Christmas Break / AGM count as activity days; family days are written
    # again (they belong to school_family_day); the past Hero Day is written; two sources on one day give two names
    got = A.desired(HA + NEWS, TODAY)
    assert list(got) == WANT_DAYS
    assert got[date(2026, 12, 10)].title == "Mia 学校活动:Grandparents Day and Christmas Matinee (1:00pm)(EXS)"
    assert got[date(2026, 12, 11)].title == "Mia 学校活动:Christmas Concert (7:00pm, Riverton Community Church)(EXS)"
    assert got[date(2026, 12, 15)].title == "Mia 学校活动:Gingerbread Cookie Decorating Day(EXS)"
    assert "EC: K-5 Grandparents Day" in got[date(2026, 12, 10)].notes          # all original entries go into the notes
    assert date(2026, 11, 13) in A.desired(HA + NEWS, date(2026, 11, 10))       # seen on 11-10: Hero Day is included


@pytest.mark.parametrize("title,want", [
    ("K-5 Grandparents Day", set("K12345")), ("K Field Trip", {"K"}), ("Gr. 5 Field Trip", {"5"}),
    ("Grade 4/5 Hillside Cross Country", {"4", "5"}), ("Stronger Together Grades 3-5 Parent Night", {"3", "4", "5"}),
    ("Kindergarten Literacy Night (7:00pm)", {"K"}), ("Christmas Concert (7:00pm)", set()),
    ("Grandparents Day and Christmas Matinee (1:00pm)", set()), ("K–Grade 2 Sports Day", {"K", "1", "2"}),
])
def test_grades_in(title, want):
    # Fails if: grade ranges / slashes / Kindergarten are misread, "1:00" is read as grade 1, or "gr" in Grandparents counts
    assert A.grades_in(title) == want


def test_same_day_two_unrelated_activities_both_in_title():
    # Fails if: two unrelated activities on one day collapse into one, or the title order follows source order
    a = [ev("EC: Pajama Day", "2026-12-02", "2026-12-03"), ev("EC: K Field Trip", "2026-12-02", "2026-12-03")]
    t1, t2 = A.desired(a, TODAY)[date(2026, 12, 2)], A.desired(a[::-1], TODAY)[date(2026, 12, 2)]
    assert t1 == t2 and t1.title == "Mia 学校活动:K Field Trip / Pajama Day(EXS)"


# ---------------------------------------------------------------- write: create / idempotent / update / withdraw

def test_creates_all_day_once_and_rerun_or_lost_state_never_duplicates(cal):
    # Fails if: not all-day / two events per day / second run PUTs again / lost state creates a duplicate (request_id not date + content)
    r = sync(cal, HA + NEWS)
    assert r.failed == 0 and cal.fake.puts == 4
    assert list(activity_events(cal.fake)) == WANT_DAYS
    sync(cal, HA + NEWS)
    assert cal.fake.puts == 4
    cal.path.unlink()
    r = sync(cal, HA + NEWS)
    assert cal.fake.puts == 4 and r.failed == 0 and list(activity_events(cal.fake)) == WANT_DAYS
    st = json.loads(cal.path.read_text())
    assert st["days"]["2026-12-10"]["uid"] == CW.uid_for(st["days"]["2026-12-10"]["rid"])


def test_changed_title_updates_same_event(cal):
    # Fails if: a renamed activity is not updated / creates a second event / is deleted and recreated (uid changes)
    sync(cal, HA + NEWS)
    uid = json.loads(cal.path.read_text())["days"]["2026-12-02"]["uid"]
    changed = [e if e["summary"] != "EC: K Field Trip" else {**e, "summary": "EC: K Field Trip to Maplewood Village Museum"}
               for e in HA] + NEWS
    r = sync(cal, changed)
    assert r.failed == 0 and any(x.startswith("updated: 2026-12-02") for x in r.lines)
    assert activity_events(cal.fake)[date(2026, 12, 2)] == "Mia 学校活动:K Field Trip to Maplewood Village Museum(EXS)"
    assert json.loads(cal.path.read_text())["days"]["2026-12-02"]["uid"] == uid
    assert len(activity_events(cal.fake)) == 4


def test_removed_deleted_only_after_two_days_and_comeback_recreated(cal):
    # Fails if: one missed day deletes (a flaky HA subscription would delete events) / still missing on a later day but
    # not deleted / on comeback the deleted create is replayed (calendar lacks it but state thinks it exists)
    sync(cal, HA + NEWS)
    gone = [e for e in HA + NEWS if "Field Trip" not in e["summary"]]
    r = sync(cal, gone)
    assert date(2026, 12, 2) in activity_events(cal.fake) and any("withdrawn? 2026-12-02" in x for x in r.lines)
    sync(cal, gone)                                                        # rerun the same day: still not deleted
    assert date(2026, 12, 2) in activity_events(cal.fake)
    r = sync(cal, gone, today=date(2026, 11, 17))
    assert r.failed == 0 and date(2026, 12, 2) not in activity_events(cal.fake)
    assert len(activity_events(cal.fake)) == 3
    r = sync(cal, HA + NEWS, today=date(2026, 11, 18))                     # school adds it back (same content)
    assert r.failed == 0 and date(2026, 12, 2) in activity_events(cal.fake)
    assert json.loads(cal.path.read_text())["days"]["2026-12-02"]["rid"].endswith("-r2")


def test_moved_to_new_day_creates_new_and_deletes_old_next_day(cal):
    # Fails if: an activity moved by a day is not written on the new day, or the old day stays
    sync(cal, HA + NEWS)
    moved = [e if e["summary"] != "EC: K Field Trip" else {**e, "start": "2026-12-03", "end": "2026-12-04"} for e in HA] + NEWS
    sync(cal, moved)
    assert {date(2026, 12, 2), date(2026, 12, 3)} <= set(activity_events(cal.fake))
    sync(cal, moved, today=date(2026, 11, 17))
    days = activity_events(cal.fake)
    assert date(2026, 12, 3) in days and date(2026, 12, 2) not in days


def test_newsletter_unknown_freezes_update_and_delete_but_still_creates(cal):
    # Fails if: with the newsletter unreadable, newsletter-only activities are deleted, or the merged title shrinks to the HA name
    sync(cal, HA + NEWS)
    for t in (TODAY, date(2026, 11, 17), date(2026, 11, 18)):
        r = sync(cal, HA, today=t, news_full=False)
    days = activity_events(cal.fake)
    assert days[date(2026, 12, 10)] == "Mia 学校活动:Grandparents Day and Christmas Matinee (1:00pm)(EXS)"
    assert r.failed == 0 and any("not updating yet" in x for x in r.lines)
    extra = HA + [ev("EC: Pajama Day", "2026-12-04", "2026-12-05")]
    sync(cal, extra, today=date(2026, 11, 18), news_full=False)
    assert date(2026, 12, 4) in activity_events(cal.fake)


def test_failed_create_retries_next_id_unknown_never(cal):
    # Fails if: a pre-side-effect failure (iCloud rejects) is never retried / retried with the same failed request_id; unknown is rerun
    cal.fake.fail_next_put_with = 500
    r = sync(cal, [ev("EC: K Field Trip", "2026-12-02", "2026-12-03")])
    assert r.failed == 1 and activity_events(cal.fake) == {}
    r = sync(cal, [ev("EC: K Field Trip", "2026-12-02", "2026-12-03")])
    assert r.failed == 0 and list(activity_events(cal.fake)) == [date(2026, 12, 2)]
    assert json.loads(cal.path.read_text())["days"]["2026-12-02"]["rid"].endswith("-r2")
    un = SimpleNamespace(status="unknown")
    assert A.fresh_rid("x", lambda rid: un) == "x"
    assert A.fresh_rid("x", lambda rid: SimpleNamespace(status="failed")) is None


def test_existing_manual_same_day_all_day_counts_as_exists_and_never_deleted(cal):
    # Fails if: a manual same-name all-day event leads to a second event or a failure; a later withdrawal deletes the manual one
    w = A.desired([ev("EC: K Field Trip", "2026-12-02", "2026-12-03")], TODAY)[date(2026, 12, 2)]
    text = I.new_event(uid="manual-1", summary=w.title, start=date(2026, 12, 2), end=date(2026, 12, 3),
                       now=datetime(2026, 11, 1, tzinfo=VAN))
    cal.fake.res[CW.collection_path() + "manual-1.ics"] = ("m1", text)
    r = sync(cal, [ev("EC: K Field Trip", "2026-12-02", "2026-12-03")])
    assert r.failed == 0 and cal.fake.puts == 0 and any("already in calendar" in x for x in r.lines)
    for t in (TODAY, date(2026, 11, 17), date(2026, 11, 18)):
        sync(cal, [], today=t)
    assert CW.collection_path() + "manual-1.ics" in cal.fake.res


def test_dry_run_touches_nothing(cal):
    # Fails if: a dev / dispatch session (real=False) writes the calendar or touches the state file
    def boom(*a):
        raise AssertionError("dry-run must not touch the executor")
    r = A.sync(HA + NEWS, TODAY, boom, path=cal.path, real=False)
    assert len([x for x in r.lines if x.startswith("would create")]) == 4 and not cal.path.exists()


# ---------------------------------------------------------------- wiring into school-calendar-watch

def test_watch_activity_days_wires_newsletter_and_freezes_when_unavailable(cal, capsys):
    # Fails if: the watch doesn't merge newsletter Key Dates (newsletter-only days like Hero Day are lost) / updates or deletes when the newsletter is unreadable
    rc = W.activity_days(cal.execute, HA, TODAY, "EC", path=cal.path, get=cal.store.get,
                         newsletters=lambda td, campus: (NEWS, []), look=lambda d: [])
    assert rc == 0 and list(activity_events(cal.fake)) == WANT_DAYS
    assert activity_events(cal.fake)[date(2026, 12, 10)].startswith("Mia 学校活动:Grandparents Day and Christmas")

    def down(td, campus):
        raise KD.Unavailable("db not configured")
    for t in (date(2026, 11, 17), date(2026, 11, 18)):
        assert W.activity_days(cal.execute, [], t, "EC", path=cal.path, get=cal.store.get, newsletters=down,
                               look=lambda d: []) == 0
    assert list(activity_events(cal.fake)) == WANT_DAYS
    assert "create-only this run" in capsys.readouterr().out


def test_watch_run_calls_activity_and_its_error_does_not_block(tmp_path):
    # Fails if: run doesn't call activity days, or an activity-day error breaks the calendar diff
    snap = SimpleNamespace(status="succeeded", message="", receipt=SimpleNamespace(result={"events": HA}))
    seen = []

    def act(evs, td, campus):
        seen.append((len(evs), td, campus))
        raise FD.ERRORS[0]("boom")
    rc = W.run(lambda *a: snap, lambda *a: "succeeded", state_path=tmp_path / "s.json", today=TODAY, activity=act)
    assert seen == [(len(HA), TODAY, "EC")] and rc == 1
    assert json.loads((tmp_path / "s.json").read_text())["digest"]


def test_manually_deleted_then_changed_stops_failing_and_readds(cal):
    # Fails if: after a manual delete plus a school rename, update fails and errors every day forever (daily
    # service-health alerts), or new content is never written after retries are used up
    sync(cal, [ev("EC: K Field Trip", "2026-12-02", "2026-12-03")])
    href = next(h for h, (_, t) in cal.fake.res.items() if A.PREFIX in I.unescape_text(t))
    del cal.fake.res[href]
    changed = [ev("EC: K Field Trip to the Museum", "2026-12-02", "2026-12-03")]
    rs = [sync(cal, changed) for _ in range(A.MAX_ATTEMPTS + 2)]
    assert [r.failed for r in rs] == [1] * (A.MAX_ATTEMPTS + 1) + [0]
    assert activity_events(cal.fake) == {date(2026, 12, 2): "Mia 学校活动:K Field Trip to the Museum(EXS)"}


@pytest.mark.parametrize("summary", ["EC: Pajama Day (No School)", "EC: Sports Day - Early Dismissal",
                                     "EC: Family Fun Day", "家庭日 Day", "SC: Spirit Day"])
def test_closure_family_and_other_campus_never_activity(summary):
    # Fails if: closure / early-dismissal "X Day" entries are written (they belong to school-day reconciliation), school
    # family days are written again here (duplicating school_family_day), or SC-only entries are written
    assert A.desired([ev(summary, "2026-12-04", "2026-12-05")], TODAY) == {}


# Family-calendar fixture: a manually created all-day "祖父母日" (Grandparents Day) plus a timed event created by gmail-watch / Feishu (Chinese family data)
GRANDPA = {"summary": "祖父母日", "start": "2026-12-10", "end": "2026-12-11", "all_day": True,
           "description": "学校活动:Grandparents Day\n(由 Gideon 创建)", "uid": "gideon-main-20261111-grandparents"}
CONCERT = {"summary": "EC 圣诞音乐会", "start": "2026-12-11T19:00:00-07:00", "all_day": False,
           "description": "EXS 小学部 EC 圣诞音乐会,7:00pm", "uid": "gideon-fs-example-concert-uid"}


def test_existing_all_day_by_someone_else_not_duplicated_timed_ones_dont_count(cal):
    # Fails if: a manual all-day "祖父母日" on 12-10 (description mentions Grandparents Day) still gets a second all-day
    # event; or a timed (not all-day) concert counts as existing; or creation proceeds when the calendar is unreadable
    look = {date(2026, 12, 10): [GRANDPA], date(2026, 12, 11): [CONCERT]}
    r = sync(cal, HA + NEWS, existing=lambda d: look.get(d, []))
    assert r.failed == 0 and any('already in calendar: 2026-12-10 "祖父母日"' in x for x in r.lines)
    assert list(activity_events(cal.fake)) == [date(2026, 12, 2), date(2026, 12, 11), date(2026, 12, 15)]
    for t in (date(2026, 11, 17), date(2026, 11, 18)):                       # later withdrawal: don't delete theirs (we never created one)
        sync(cal, [], today=t, existing=lambda d: [])
    assert json.loads(cal.path.read_text())["days"] == {}
    own = {"summary": "x", "all_day": True, "description": "Grandparents Day", "uid": "gideon-school-activity-exs-1"}
    w = A.desired(HA + NEWS, TODAY)[date(2026, 12, 10)]
    assert A.covered_by_other([own], w, frozenset({own["uid"]})) is None      # our own tracked event is not "someone else's"

    def boom(d):
        raise RuntimeError("HA unreachable")
    cal2 = SimpleNamespace(**{**cal.__dict__, "path": cal.path.with_name("b.json")})
    r = A.sync([ev("EC: Pajama Day", "2026-12-04", "2026-12-05")], TODAY, cal.execute, path=cal2.path,
               get=cal.store.get, existing=boom)
    assert r.failed == 1 and date(2026, 12, 4) not in activity_events(cal.fake)


def test_watch_default_look_reads_family_calendar_via_executor(cal):
    # Fails if: school-calendar-watch doesn't read that day's family calendar (calendar.events) and duplicates the manual
    # "祖父母日"; or a failed calendar.events is treated as "nothing that day" and creates anyway
    looked = []

    def execute(cap, params, rid):
        if cap == "calendar.events":
            looked.append((params["start"], params["days"]))
            d = date.fromisoformat(params["start"])
            if d == date(2026, 12, 15):
                return SimpleNamespace(status="failed", message="HA unreachable", receipt=None)
            return SimpleNamespace(status="succeeded", message="",
                                   receipt=SimpleNamespace(result={"events": [GRANDPA] if d == date(2026, 12, 10) else []}))
        return cal.execute(cap, params, rid)
    rc = W.activity_days(execute, HA, TODAY, "EC", path=cal.path, get=cal.store.get,
                         newsletters=lambda td, campus: (NEWS, []))
    assert rc == 1 and ("2026-12-10", 1) in looked
    assert list(activity_events(cal.fake)) == [date(2026, 12, 2), date(2026, 12, 11)]


def test_partial_cover_still_creates_and_exists_rechecked_each_run(cal):
    # Fails if: with two activities on one day and only one (Grandparents Day) created by someone else, the whole day is skipped
    # and Pajama Day is lost; or once marked "exists" it is never re-checked, so deleting theirs loses the day
    two = HA + NEWS + [ev("EC: Pajama Day", "2026-12-10", "2026-12-11")]
    r = sync(cal, two, existing=lambda d: [GRANDPA] if d == date(2026, 12, 10) else [])
    assert r.failed == 0 and date(2026, 12, 10) in activity_events(cal.fake)
    cal.path.unlink()
    for f in list(cal.fake.res):
        if "school-activity" in f:
            del cal.fake.res[f]
    cal2 = SimpleNamespace(**{**cal.__dict__, "path": cal.path.with_name("c.json")})
    look = {date(2026, 12, 10): [GRANDPA]}
    sync(cal2, HA + NEWS, existing=lambda d: look.get(d, []))
    assert json.loads(cal2.path.read_text())["days"]["2026-12-10"]["status"] == "exists"
    assert date(2026, 12, 10) not in activity_events(cal.fake)
    look.clear()                                                              # the manual event gets deleted
    r = sync(cal2, HA + NEWS, existing=lambda d: look.get(d, []))
    assert r.failed == 0 and date(2026, 12, 10) in activity_events(cal.fake)


def test_title_flip_flop_each_update_really_applied(cal):
    # Fails if: renames A→B→A→B reuse the first →B request_id, the executor replays it, and the calendar stays A while
    # state records B (permanently inconsistent)
    a = [ev("EC: K Field Trip", "2026-12-02", "2026-12-03")]
    b = [ev("EC: K Field Trip to the Museum", "2026-12-02", "2026-12-03")]
    sync(cal, a)
    for evs in (b, a, b):
        assert sync(cal, evs).failed == 0
        assert activity_events(cal.fake)[date(2026, 12, 2)] == A.desired(evs, TODAY)[date(2026, 12, 2)].title


def test_near_same_title_all_day_blocks_without_claiming_covered(cal):
    # Fails if: a similar-title all-day event (blocked by the duplicate check) still triggers creates, churning ids and
    # reporting failures daily; or a similar whole-day title claims every item is covered while Concert is missing
    two = [ev("EC: K Field Trip", "2026-12-02", "2026-12-03"), ev("EC: Christmas Concert", "2026-12-02", "2026-12-03")]
    w = A.desired(two, TODAY)[date(2026, 12, 2)]
    near = {"summary": "K Field Trip", "all_day": True, "uid": "old-1", "description": ""}
    assert A.covered_by_other([near], w) is None and A.blocked_by([near], w) == "K Field Trip"
    assert A.blocked_by([{**near, "all_day": False}], w) is None
    r = sync(cal, two, existing=lambda d: [near])
    assert r.failed == 0 and cal.fake.puts == 0
    assert any(x.startswith("cannot write: 2026-12-02") and "K Field Trip" in x for x in r.lines)
    assert not any(x.startswith("already in calendar") for x in r.lines)


def test_newsletter_only_activity_not_deleted_when_issue_slides_out_of_window(cal):
    # Fails if: an activity only in an old newsletter issue (not in the calendar) is deleted after the issue slides out of LOOKBACK
    old = [ev("EC: Spring Concert", "2027-06-10", "2027-06-11", source="newsletter")]
    old[0]["published"] = "2026-11-16"
    sync(cal, old)
    assert date(2027, 6, 10) in activity_events(cal.fake)
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    for t in (edge, edge + timedelta(days=1), edge + timedelta(days=2)):
        r = sync(cal, [], today=t)
    assert date(2027, 6, 10) in activity_events(cal.fake) and any("keep (not deleting)" in x for x in r.lines)
    cal2 = SimpleNamespace(**{**cal.__dict__, "path": cal.path.with_name("n.json")})
    fresh = [ev("EC: Spring Fair", "2027-03-11", "2027-03-12", source="newsletter")]
    fresh[0]["published"] = "2026-11-10"
    sync(cal2, fresh)
    sync(cal2, [], today=date(2026, 11, 20))
    sync(cal2, [], today=date(2026, 11, 21))                                 # vanished while the issue is still in the window = withdrawn: delete
    assert date(2027, 3, 11) not in activity_events(cal.fake)


def test_newsletter_events_carry_published_day():
    # Fails if: newsletter events lack the issue date, so slide-out cannot be judged
    rows = [{"title": "EC News - Nov 10, 2026", "published_day": "2026-11-10", "ext_id": "x",
             "body": "Upcoming Key Dates\nHero Day - Fri, November 13th\n"}]
    evs, _ = KD.newsletter_events(rows, "EC")
    assert evs and all(e["published"] == "2026-11-10" for e in evs)


def test_watch_reads_newsletters_of_every_campus_in_window(cal):
    # Fails if: only today's campus newsletter is read; when the window crosses into MC (grade 6) MC activities are lost
    asked = []

    def news(td, campus):
        asked.append(campus)
        return [], []
    W.activity_days(cal.execute, [], date(2032, 6, 1), "EC", path=cal.path, get=cal.store.get, newsletters=news,
                    look=lambda d: [])
    assert asked == ["EC", "MC"]


def _mixed_day():
    """2027-06-10: K Field Trip from the calendar + Spring Concert only in the 2026-11-16 newsletter issue."""
    trip = ev("EC: K Field Trip", "2027-06-10", "2027-06-11")
    concert = ev("EC: Spring Concert", "2027-06-10", "2027-06-11", source="newsletter")
    concert["published"] = "2026-11-16"
    return trip, concert


def test_slid_out_item_kept_when_other_item_same_day_still_there(cal):
    # Fails if: sources are tracked per day, so when the newsletter-only item slides out while the calendar item stays, an update drops it
    trip, concert = _mixed_day()
    sync(cal, [trip, concert])
    both = "Mia 学校活动:K Field Trip / Spring Concert(EXS)"
    assert activity_events(cal.fake)[date(2027, 6, 10)] == both
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    for t in (edge, edge + timedelta(days=1), edge + timedelta(days=2)):
        r = sync(cal, [trip], today=t)
        assert r.failed == 0 and not any(x.startswith("updated") for x in r.lines)
    assert activity_events(cal.fake)[date(2027, 6, 10)] == both and any("keep (not deleting): 2027-06-10 Spring Concert" in x for x in r.lines)
    r = sync(cal, [], today=edge + timedelta(days=3))                        # the calendar item is truly withdrawn: title keeps only the newsletter item; day not deleted
    sync(cal, [], today=edge + timedelta(days=4))
    assert activity_events(cal.fake)[date(2027, 6, 10)] == "Mia 学校活动:Spring Concert(EXS)"


def test_incomplete_newsletter_run_does_not_overwrite_sources(cal):
    # Fails if: a newsletter-unreadable run overwrites src/pub/items with only the calendar item, so after that item is
    # withdrawn and the old issue slides out, the whole day is deleted
    trip, concert = _mixed_day()
    sync(cal, [trip, concert])
    before = json.loads(cal.path.read_text())["days"]["2027-06-10"]
    sync(cal, [trip], today=date(2026, 11, 17), news_full=False)
    after = json.loads(cal.path.read_text())["days"]["2027-06-10"]
    assert (after["src"], after["pub"], after["items"]) == (before["src"], before["pub"], before["items"])
    assert after["items"]["EC: Spring Concert"] == {"src": ["newsletter"], "pub": "2026-11-16"}
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    for t in (edge, edge + timedelta(days=1), edge + timedelta(days=2)):
        sync(cal, [], today=t)
    assert date(2027, 6, 10) in activity_events(cal.fake)


def test_legacy_state_without_items_still_keeps_slid_out_item(cal):
    # Fails if: legacy state without items (whole-day src / pub only) makes the first run after upgrade drop the
    # slid-out newsletter item via an update while the calendar item remains
    trip, concert = _mixed_day()
    sync(cal, [trip, concert])
    st = json.loads(cal.path.read_text())
    st["days"]["2027-06-10"].pop("items")
    cal.path.write_text(json.dumps(st))
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    r = sync(cal, [trip], today=edge)
    assert not any(x.startswith("updated") for x in r.lines)
    assert activity_events(cal.fake)[date(2027, 6, 10)] == "Mia 学校活动:K Field Trip / Spring Concert(EXS)"
    assert json.loads(cal.path.read_text())["days"]["2027-06-10"]["items"]["EC: Spring Concert"]["src"] == ["newsletter"]


def test_item_gone_inside_window_not_carried_back_after_it_slides(cal):
    # Fails if: a day that vanished inside the window (withdrawn, recorded in missing) is judged by today's date once the
    # issue slides past the edge -> restored, missing cleared, never deleted
    concert = ev("EC: Spring Concert", "2027-06-10", "2027-06-11", source="newsletter")
    concert["published"] = "2026-11-16"
    sync(cal, [concert])
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    r = sync(cal, [], today=edge - timedelta(days=2))                       # vanished inside the window -> withdrawn?
    assert any("withdrawn? 2027-06-10" in x for x in r.lines)
    r = sync(cal, [], today=edge)                                            # next day, issue past the edge: still judged by first miss -> delete
    assert date(2027, 6, 10) not in activity_events(cal.fake) and any(x.startswith("deleted: 2027-06-10") for x in r.lines)


def test_exists_day_remembers_slid_out_item_for_later_recreate(cal):
    # Fails if: a day covered by someone else (exists) doesn't record per-item sources, so the slid-out newsletter item
    # is forgotten and, after theirs is deleted, only the calendar item is recreated
    trip, concert = _mixed_day()
    theirs = [{"all_day": True, "uid": "manual-1", "summary": "K Field Trip and Spring Concert", "description": ""}]
    sync(cal, [trip, concert], existing=lambda d: theirs)
    assert date(2027, 6, 10) not in activity_events(cal.fake)
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    sync(cal, [trip], today=edge - timedelta(days=2), news_full=False, existing=lambda d: theirs)   # newsletter-unreadable run before slide-out: must not lose the item
    sync(cal, [trip], today=edge, existing=lambda d: theirs)
    r = sync(cal, [trip], today=edge + timedelta(days=2), existing=lambda d: [])
    assert r.failed == 0
    assert activity_events(cal.fake)[date(2027, 6, 10)] == "Mia 学校活动:K Field Trip / Spring Concert(EXS)"


# ---------------- fixed along the way (graph migration) ----------------

def _twins():
    """The same thing: the calendar calls it "K-5 Grandparents Day", the newsletter "Grandparents Day and Christmas Matinee"."""
    cal_item = ev("EC: K-5 Grandparents Day", "2027-06-10", "2027-06-11")
    news_item = ev("EC: Grandparents Day and Christmas Matinee", "2027-06-10", "2027-06-11", source="newsletter")
    news_item["published"] = "2026-11-16"
    return cal_item, news_item


@pytest.mark.parametrize("withdrawn_before_slide", [True, False])
def test_withdrawn_calendar_twin_not_carried_back_from_slid_newsletter(cal, withdrawn_before_slide):
    # Red if: after the calendar withdraws it, the same item under another name in the newsletter slides out of the window and is brought back for good, leaving a cancelled activity on the calendar
    cal_item, news_item = _twins()
    sync(cal, [cal_item, news_item])
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    if withdrawn_before_slide:
        sync(cal, [news_item], today=edge - timedelta(days=3))                 # calendar withdraws first while the newsletter is still in the window: keep
        assert date(2027, 6, 10) in activity_events(cal.fake)
    for t in (edge, edge + timedelta(days=1), edge + timedelta(days=2)):
        r = sync(cal, [], today=t)
        assert r.failed == 0
    assert date(2027, 6, 10) not in activity_events(cal.fake)


def test_slid_newsletter_twin_still_kept_while_calendar_has_it(cal):
    # Red if: over-corrected — the calendar item is still there, but once the richer newsletter item slides out it is not carried, shortening the title
    cal_item, news_item = _twins()
    sync(cal, [cal_item, news_item])
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    r = sync(cal, [cal_item], today=edge)
    assert not any(x.startswith("updated: ") for x in r.lines)
    assert activity_events(cal.fake)[date(2027, 6, 10)] == "Mia 学校活动:Grandparents Day and Christmas Matinee(EXS)"


def test_recreate_during_incomplete_newsletter_keeps_recorded_sources(cal):
    # Red if: a day that exists is re-created during an incomplete-newsletter round and the record is overwritten with incomplete sources → the missed newsletter item is deleted / unrecoverable after sliding out
    trip, concert = _mixed_day()
    theirs = [{"all_day": True, "uid": "manual-1", "summary": "K Field Trip and Spring Concert", "description": ""}]
    sync(cal, [trip, concert], existing=lambda d: theirs)
    before = json.loads(cal.path.read_text())["days"]["2027-06-10"]["items"]
    r = sync(cal, [trip], today=date(2026, 11, 17), news_full=False, existing=lambda d: [])
    assert any(x.startswith("created: 2027-06-10") for x in r.lines)
    assert json.loads(cal.path.read_text())["days"]["2027-06-10"]["items"] == before


def test_calendar_history_survives_newsletter_retitle(cal):
    # Red if: after the calendar withdraws it, a later newsletter issue changes punctuation in the title, the mark is inherited by the old name → lost, brought back for good after sliding out
    cal_item, news_item = _twins()
    sync(cal, [cal_item, news_item])
    renamed = {**news_item, "summary": "EC: Grandparents Day, and Christmas Matinee!", "published": "2026-11-17"}
    sync(cal, [renamed], today=date(2026, 11, 17))
    edge = date(2026, 11, 17) + timedelta(days=KD.LOOKBACK_DAYS)
    for t in (edge, edge + timedelta(days=1), edge + timedelta(days=2)):
        sync(cal, [], today=t)
    assert date(2027, 6, 10) not in activity_events(cal.fake)


def test_recreate_during_incomplete_newsletter_also_records_what_it_wrote(cal):
    # Red if: re-creation in an incomplete round keeps only the old record and omits the new newsletter item written this time → removed from the calendar after it slides out
    trip, concert = _mixed_day()
    theirs = [{"all_day": True, "uid": "manual-1", "summary": "K Field Trip", "description": ""}]
    sync(cal, [trip], existing=lambda d: theirs)
    r = sync(cal, [trip, concert], today=date(2026, 11, 17), news_full=False, existing=lambda d: [])
    assert any(x.startswith("created: 2027-06-10") for x in r.lines)
    items = json.loads(cal.path.read_text())["days"]["2027-06-10"]["items"]
    assert set(items) == {"EC: K Field Trip", "EC: Spring Concert"}


def test_calendar_history_not_passed_on_through_a_combined_newsletter_title(cal):
    # Red if: the mark travels through the newsletter's combined title to a separate activity → the separate Christmas Matinee is deleted as "calendar withdrew it" after sliding out
    cal_item = ev("EC: Grandparents Day", "2027-06-10", "2027-06-11")
    combined, matinee = (ev(n, "2027-06-10", "2027-06-11", source="newsletter")
                         for n in ("EC: Grandparents Day and Christmas Matinee", "EC: Christmas Matinee"))
    combined["published"] = matinee["published"] = "2026-11-16"
    sync(cal, [cal_item, combined])
    sync(cal, [cal_item, matinee], today=date(2026, 11, 17))
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    for t in (edge, edge + timedelta(days=1), edge + timedelta(days=2)):
        sync(cal, [cal_item], today=t)
    assert "Christmas Matinee" in activity_events(cal.fake)[date(2027, 6, 10)]


def test_withdrawn_item_not_brought_back_because_the_other_half_is_still_on_calendar(cal):
    # Red if: the combined title names two things, the calendar withdraws one and still lists the other → the combined title counts as "still on the calendar", bringing the withdrawn one back
    grand, matinee = (ev(n, "2027-06-10", "2027-06-11") for n in ("EC: Grandparents Day", "EC: Christmas Matinee"))
    combined = ev("EC: Grandparents Day and Christmas Matinee", "2027-06-10", "2027-06-11", source="newsletter")
    combined["published"] = "2026-11-16"
    sync(cal, [grand, matinee, combined])
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    for t in (edge, edge + timedelta(days=1)):
        sync(cal, [matinee], today=t)
    assert activity_events(cal.fake)[date(2027, 6, 10)] == "Mia 学校活动:Christmas Matinee(EXS)"


def test_combined_calendar_item_shrunk_does_not_bring_withdrawn_half_back(cal):
    # Red if: the calendar had them as one item and later only half remains, still counted as "on the calendar" → the half listed separately in the newsletter is brought back after sliding out
    combined = ev("EC: Grandparents Day and Christmas Matinee", "2027-06-10", "2027-06-11")
    matinee = ev("EC: Christmas Matinee", "2027-06-10", "2027-06-11")
    grand = ev("EC: Grandparents Day", "2027-06-10", "2027-06-11", source="newsletter")
    grand["published"] = "2026-11-16"
    sync(cal, [combined, grand])
    edge = date(2026, 11, 16) + timedelta(days=KD.LOOKBACK_DAYS)
    for t in (edge, edge + timedelta(days=1)):
        sync(cal, [matinee], today=t)
    assert activity_events(cal.fake)[date(2027, 6, 10)] == "Mia 学校活动:Christmas Matinee(EXS)"
