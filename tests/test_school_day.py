# -*- coding: utf-8 -*-
"""School-day time blocks: desired state = config + school calendar + today; reconciled to iCloud via the executor (fake CalDAV), writing only changed segments;
deleting a whole series is double-locked by uid + title. The calendar snapshot is faked (monkeypatch school.calendar_snapshot).
Expected notification lines are Chinese because they are pushed to the family."""
from __future__ import annotations

import base64
import json
import shlex
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon import school_family_day as FD
from gideon.connectors import calendar_write as W
from gideon.connectors import ics as I
from gideon.connectors import school as S
from gideon.connectors import school_day as D
from gideon.connectors import school_keydates as KD
from gideon.core.executor import Executor
from gideon.core.store import Store
from tests.test_calendar_write import FakeCalDAV, write_caps_enabled

pytestmark = pytest.mark.usefixtures("fake_caldav_pw")

VAN = ZoneInfo("America/Vancouver")
TODAY = date(2026, 11, 10)                                   # Tuesday
PROD = {"summary": "EC: K-5 Pro-D Day (No School)", "start": "2026-11-27", "end": "2026-11-28", "description": "", "uid": "p1@portal.exampleschool.example"}
PROD_MC = {"summary": "MC: Pro D (No School)", "start": "2026-11-26", "end": "2026-11-27", "description": "", "uid": "p2@portal.exampleschool.example"}
HERO = {"summary": "EC: Hero Day (dress up)", "start": "2026-11-13", "end": "2026-11-14", "description": "", "uid": "h@portal.exampleschool.example"}
PROD30 = {"summary": "EC: Pro-D Day (No School)", "start": "2026-11-30", "end": "2026-12-01", "description": "", "uid": "p3@portal.exampleschool.example"}
FAMILY = {"summary": "EC: Family Morning", "start": "2026-11-18", "end": "2026-11-19", "description": "", "uid": "f@portal.exampleschool.example"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Vancouver")
    fake = FakeCalDAV()
    snap = {"events": [HERO, PROD, PROD_MC, PROD30], "news": [], "incomplete": []}
    monkeypatch.setattr(S, "calendar_snapshot", lambda params, ctx: {"events": snap["events"]})
    def news(today, campus, cache=None):                          # newsletter Key Dates (fake); snap["news"] = None -> DB unreadable
        if snap["news"] is None:
            raise KD.Unavailable("db down")
        return list(snap["news"]), list(snap["incomplete"])
    monkeypatch.setattr(KD, "fetch_issues", news)
    clock = {"now": datetime(2026, 11, 10, 7, 15, tzinfo=VAN)}
    ex = Executor(C.load(write_caps_enabled(tmp_path)), Store(tmp_path / "g.db"), run=fake.run,
                  lock_dir=tmp_path / "l", now=lambda: clock["now"])
    return ex, fake, snap, clock


def go(ex, params, rid, cap="calendar.school_day_sync"):
    return ex.execute(cap, params, principal_kind="cli", principal_id="alex", request_id=rid)


def ours(fake) -> dict:
    return {h: t for h, (_e, t) in fake.res.items() if D.UID_PREFIX in h}


def sched(fake, key: str) -> dict:
    return D.state_from_ics(fake.res[W.href_for(f"gideon-schoolday-{key}-2026")][1], VAN).schedule(TODAY)


# ---------------- pure functions ----------------

def test_conf_matches_alex_spec():
    # Fails if: configured hours / weekdays drift from the agreed schedule
    c = D.load_conf()
    seg = {s.key: s for s in c.segments}
    assert (seg["exs-mth"].days, seg["exs-mth"].start, seg["exs-mth"].end) == (("MO", "TU", "WE", "TH"), time(8, 25), time(14, 40))
    assert (seg["exs-fri"].days, seg["exs-fri"].start, seg["exs-fri"].end) == (("FR",), time(9), time(14, 45))
    assert seg["exs-mth"].family_day == seg["exs-fri"].family_day == (time(8, 10), time(14, 45))
    assert (seg["after"].days, seg["after"].start, seg["after"].end) == (("MO", "TU", "WE", "FR"), time(15), time(17, 30))
    assert (seg["art"].days, seg["art"].start, seg["art"].end) == (("TH",), time(15), time(17))
    assert seg["after"].family_day is None and seg["art"].family_day is None


def test_closed_days_use_mia_campus_only():
    # Fails if: closure_basis does not filter by campus (another campus's Pro-D removes Mia's blocks) / non-closure events (Hero Day) count as closures
    closed = D.closed_days([HERO, PROD, PROD_MC, {"summary": "WC: No School", "start": "2026-11-20", "end": "2026-11-21", "uid": "w"}],
                           TODAY, date(2026, 12, 31))
    assert list(closed) == [date(2026, 11, 27)]                # an unknown campus prefix (WC) does not count either (same as day_status)


def test_desired_drops_closed_days_everywhere_and_family_day_only_moves_exs():
    # Fails if: a closure removes only EXS, not after-school blocks; a family day also shifts after-school hours; a closure day still carries a family-day override
    c = D.load_conf()
    closed = {date(2026, 11, 27): ["Pro-D"], date(2026, 11, 26): ["x"]}
    fam = {date(2026, 11, 25), date(2026, 11, 26)}
    w = {s.key: D.desired(s, c, TODAY, closed=closed, family=fam, current=None) for s in c.segments}
    assert date(2026, 11, 27) not in w["exs-fri"].schedule(TODAY) and date(2026, 11, 27) not in w["after"].schedule(TODAY)
    assert date(2026, 11, 26) not in w["art"].schedule(TODAY) and date(2026, 11, 26) not in w["exs-mth"].schedule(TODAY)
    assert w["exs-mth"].schedule(TODAY)[date(2026, 11, 25)] == (time(8, 10), time(14, 45))
    assert w["after"].schedule(TODAY)[date(2026, 11, 25)] == (time(15), time(17, 30))
    assert date(2026, 11, 26) not in w["exs-mth"].ov()
    assert w["exs-mth"].until == date(2027, 6, 30) and w["exs-fri"].first == date(2026, 11, 13)


def test_desired_keeps_past_exceptions_out_of_snapshot_window():
    # Fails if: a past holiday falling out of the calendar window is treated as "cancelled" and written back (daily calendar churn + false alerts)
    c = D.load_conf()
    seg = c.segments[0]
    cur = D.desired(seg, c, TODAY, closed={date(2026, 11, 11): ["Remembrance"]}, family={date(2026, 11, 12)}, current=None)
    later = date(2026, 11, 20)
    w = D.desired(seg, c, later, closed={}, family=set(), current=cur)
    assert w == cur


def test_ics_roundtrip_utc_no_alarm():
    # Fails if: build_ics keeps TZID (iCloud's old tz database is an hour off in winter) / adds VALARM / read-back semantic state differs from what was written (rewrite every day)
    c = D.load_conf()
    w = D.desired(c.segments[0], c, TODAY, closed={date(2026, 11, 11): ["x"]}, family={date(2026, 11, 25)}, current=None)
    t = D.build_ics(w, "gideon-schoolday-exs-mth-2026", VAN, now=datetime(2026, 11, 10, tzinfo=timezone.utc))
    assert "TZID" not in t and "VALARM" not in t and "DTSTART:20261110T152500Z" in t
    assert D.state_from_ics(t, VAN) == w


def test_changes_lines_name_day_old_new_and_reason():
    # Fails if: notification lines lack date / old hours / new state / reason, or new segments count as changes
    c = D.load_conf()
    segs = {s.key: s for s in c.segments}
    old = {k: D.desired(s, c, TODAY, closed={}, family=set(), current=None) for k, s in segs.items()}
    closed = {date(2026, 11, 27): ["EC: K-5 Pro-D Day (No School)"]}
    new = {k: D.desired(s, c, TODAY, closed=closed, family={date(2026, 11, 25)}, current=None) for k, s in segs.items()}
    lines = [x["line"] for x in D.changes(old, new, TODAY, closed=closed, family={date(2026, 11, 25)})]
    assert lines == ["11-25(周三):EXS 08:25–14:40、After school 15:00–17:30 → EXS 08:10–14:45、After school 15:00–17:30(学校家庭日)",
                     "11-27(周五):EXS 09:00–14:45、After school 15:00–17:30 → 不上学,这天不出现(EC: K-5 Pro-D Day (No School))"]
    assert D.changes({k: None for k in segs}, new, TODAY, closed=closed, family=set()) == []


# ---------------- capability: calendar.school_day_sync ----------------

def test_first_sync_creates_four_series_and_reads_back(env):
    # Fails if: first run does not create / readback not ok / the created series keeps the Pro-D day
    ex, fake, _snap, _clock = env
    out = go(ex, {}, "sd-1")
    assert out.status == "succeeded", out.as_dict()
    assert len(ours(fake)) == 4 and out.receipt.result["written"] == 4
    assert out.receipt.result["changes"] == []                   # creation is not a change; no notification
    assert date(2026, 11, 27) not in sched(fake, "exs-fri") and date(2026, 11, 20) in sched(fake, "exs-fri")
    assert date(2026, 11, 26) in sched(fake, "exs-mth")          # another campus's Pro-D does not affect EC


def test_second_sync_without_change_writes_nothing(env):
    # Fails if: semantic comparison breaks (comparing raw text / DTSTAMP) -> PUT every day, Sam gets a shared-calendar update daily
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    puts = fake.puts
    clock["now"] += timedelta(days=1)
    out = go(ex, {}, "sd-2")
    assert out.status == "succeeded" and fake.puts == puts and out.receipt.result["written"] == 0


def test_new_closure_and_family_day_update_only_affected_series(env):
    # Fails if: new closures / family days do not update the calendar, are missing from the change list, or unchanged segments are rewritten
    ex, fake, snap, clock = env
    go(ex, {}, "sd-1")
    puts = fake.puts
    snap["events"] = snap["events"] + [{"summary": "EC: No School - Snow Day", "start": "2026-11-19", "end": "2026-11-20", "uid": "s"}, FAMILY]
    clock["now"] += timedelta(days=1)
    out = go(ex, {}, "sd-2")
    assert out.status == "succeeded", out.as_dict()
    r = out.receipt.result
    assert {s["key"] for s in r["segments"] if s["action"] == "update"} == {"exs-mth", "art"} and fake.puts == puts + 2
    assert [c["date"] for c in r["changes"]] == ["2026-11-18", "2026-11-19"]
    assert date(2026, 11, 19) not in sched(fake, "art") and sched(fake, "exs-mth")[date(2026, 11, 18)] == (time(8, 10), time(14, 45))


FILL = {"summary": "EC: Gr. 5 Field Trip", "start": "2026-11-20", "end": "2026-11-21", "description": "", "uid": "fill@portal.exampleschool.example"}


def test_closure_withdrawn_puts_day_back_after_two_consistent_days(env):
    # Fails if: EXS withdrawing a closure (or a partial subscription response) flips it back to a school day the same day (revoking needs two consecutive matching days);
    # or it is never restored after two consecutive days (last closure withdrawn -> kept forever); or the notification does not say it was a revocation
    ex, fake, snap, clock = env
    go(ex, {"observe": True}, "sd-1")
    puts = fake.puts
    snap["events"] = [HERO, FILL, PROD30]                         # coverage still to 11-30, but the 11-27 Pro-D is gone
    clock["now"] += timedelta(days=1)
    out = go(ex, {"observe": True}, "sd-2")
    assert out.receipt.result["written"] == 0 and fake.puts == puts and date(2026, 11, 27) not in sched(fake, "exs-fri")
    assert "ex:2026-11-27" in out.receipt.result["revoke_pending"]
    clock["now"] += timedelta(days=1)
    out = go(ex, {"observe": True}, "sd-3")
    assert [c["line"] for c in out.receipt.result["changes"]] == [
        f"11-27(周五):没有安排 → EXS 09:00–14:45、After school 15:00–17:30({D.REVOKED_WHY})"]
    assert date(2026, 11, 27) in sched(fake, "exs-fri")


def test_closure_flapping_snapshot_never_revokes(env):
    # Fails if: a candidate that reappears mid-way (snapshot complete again) is not reset -> two non-consecutive "missing" days still revoke the closure
    ex, fake, snap, clock = env
    go(ex, {"observe": True}, "sd-1")
    full = list(snap["events"])
    for i, evs in enumerate([[HERO, FILL, PROD30], full, [HERO, FILL, PROD30]]):
        snap["events"] = evs
        clock["now"] += timedelta(days=1)
        assert go(ex, {"observe": True}, f"sd-f{i}").receipt.result["written"] == 0
    assert date(2026, 11, 27) not in sched(fake, "exs-fri")


def test_family_override_kept_until_two_consistent_days(env):
    # Fails if: a family-day event temporarily missing from the snapshot reverts EXS to normal hours (family-day override not protected)
    ex, fake, snap, clock = env
    snap["events"] = snap["events"] + [FAMILY]
    go(ex, {"observe": True}, "sd-1")
    assert sched(fake, "exs-mth")[date(2026, 11, 18)] == (time(8, 10), time(14, 45))
    snap["events"] = [x for x in snap["events"] if x is not FAMILY]
    clock["now"] += timedelta(days=1)
    assert go(ex, {"observe": True}, "sd-2").receipt.result["written"] == 0
    assert sched(fake, "exs-mth")[date(2026, 11, 18)] == (time(8, 10), time(14, 45))
    clock["now"] += timedelta(days=1)
    out = go(ex, {"observe": True}, "sd-3")
    assert sched(fake, "exs-mth")[date(2026, 11, 18)] == (time(8, 25), time(14, 40))
    assert D.REVOKED_FAM_WHY in out.receipt.result["changes"][0]["line"]


def test_series_only_scheduled_to_trusted_coverage(env):
    # Fails if: the calendar is published only to 11-30 but the series covers the whole year -> unpublished winter break shows school blocks;
    # or a lone far-off event (a March ceremony) is taken as coverage up to that day
    ex, fake, snap, _clock = env
    snap["events"] = snap["events"] + [{"summary": "EC: Spring Concert", "start": "2027-03-04", "end": "2027-03-05", "uid": "far"}]
    out = go(ex, {}, "sd-1")
    assert out.receipt.result["covered_until"] == "2026-11-30"
    for k in ("exs-mth", "exs-fri", "after", "art"):
        assert max(sched(fake, k)) <= date(2026, 11, 30)
    assert date(2026, 11, 26) in sched(fake, "exs-mth") and date(2026, 12, 1) not in sched(fake, "exs-mth")


def test_newsletter_key_dates_extend_coverage_and_close_winter_break(env):
    # Fails if: winter break from the newsletter (not yet in the HA calendar) is not a closure / does not extend coverage to the return date; or the extension is listed per day instead of in one line
    ex, fake, snap, clock = env
    go(ex, {}, "sd-1")
    snap["news"] = KD.events_from_newsletters([{"title": "EC News - Nov 10, 2026", "published_day": "2026-11-10", "ext_id": "n1",
                                                "body": NEWS_BODY}], "EC")
    clock["now"] += timedelta(days=1)
    out = go(ex, {}, "sd-2")
    assert out.status == "succeeded", out.as_dict()
    r = out.receipt.result
    assert r["covered_until"] == "2027-01-06"
    s = sched(fake, "exs-mth")
    assert date(2026, 12, 15) in s and date(2027, 1, 6) in s
    assert not [d for d in s if date(2026, 12, 16) <= d <= date(2027, 1, 5)]
    assert date(2026, 12, 10) in s                               # Grandparents' Day is not a closure
    assert [c["line"] for c in r["changes"]] == [
        "11-11(周三):EXS 08:25–14:40、After school 15:00–17:30 → 不上学,这天不出现(EC: Remembrance Day (no school))",
        "上学日时间段排到 01-06(周三)(EXS 校历 / 学校通讯发布到这天,更远的发布后再排);"
        "其间不上学:12-16(周三)–01-05(周二) EC: Christmas Break"]


def test_coverage_shrink_needs_two_consistent_days(env):
    # Fails if: a subscription returning only the next few days revokes all later days at once (calendar flapping, EXS group spam); or it never shrinks after two consecutive days
    ex, fake, snap, clock = env
    go(ex, {"observe": True}, "sd-1")
    snap["events"] = [HERO]                                       # covers only to 11-13
    clock["now"] += timedelta(days=1)
    assert go(ex, {"observe": True}, "sd-2").receipt.result["written"] == 0 and date(2026, 11, 20) in sched(fake, "exs-fri")
    clock["now"] += timedelta(days=1)
    out = go(ex, {"observe": True}, "sd-3")
    assert max(sched(fake, "exs-fri")) == date(2026, 11, 13) and date(2026, 11, 27) not in sched(fake, "exs-fri")
    assert [c["line"] for c in out.receipt.result["changes"]] == ["11-14(周六) 起校历还没发布,先不排(之前排到 11-30(周一);连续两天都只看到这里)"]


def test_rebuild_after_series_lost_starts_today(env):
    # Fails if: a series deleted / lost is rebuilt from the start of the year (or its original start), showing a past holiday (11-11 Remembrance) as a school day
    ex, fake, snap, clock = env
    snap["events"] = snap["events"] + [{"summary": "EC: Remembrance Day (No School)", "start": "2026-11-11", "end": "2026-11-12", "uid": "rd"}]
    go(ex, {}, "sd-1")
    for k in ("exs-mth", "after"):
        del fake.res[W.href_for(f"gideon-schoolday-{k}-2026")]
    clock["now"] = datetime(2026, 11, 17, 7, 15, tzinfo=VAN)
    snap["events"] = [x for x in snap["events"] if x["uid"] != "rd"]   # the past holiday has left the snapshot window
    out = go(ex, {}, "sd-2")
    assert {s["key"]: s["action"] for s in out.receipt.result["segments"]}["exs-mth"] == "create"
    for k in ("exs-mth", "after"):
        st = D.state_from_ics(fake.res[W.href_for(f"gideon-schoolday-{k}-2026")][1], VAN)
        assert st.first == date(2026, 11, 17) and date(2026, 11, 11) not in st.schedule(TODAY)


NEWS_BODY = """Not displaying correctly?
Upcoming Key Dates❗
Remembrance Day - Wed, November 11th (no school)
EC Hero Day - Fri, November 13th
Early Learning - Mon, November 30th (no school)
Progress Reports Published - Tues, December 8th
Grandparents Day and Christmas Matinee - Thurs, December 10th (1:00pm)
Last Day of School - Tues, December 15th
Christmas Break - Wed, December 16th to January 5th
First Day Back to School - Wed, January 6th
Why We Remember
This week, our students - Jan 9th
"""


def test_family_day_from_family_calendar_all_day_event(env):
    # Fails if: the all-day family-day event written to the family calendar from Klasso / email is not treated as a family day
    ex, fake, _snap, _clock = env
    t = I.new_event(uid="gideon-school-familyday-exs-20261125", summary=FD.TITLE, start=date(2026, 11, 25),
                    end=date(2026, 11, 26), now=datetime(2026, 11, 9, tzinfo=timezone.utc))
    fake.res[W.href_for("gideon-school-familyday-exs-20261125")] = ("f1", t)
    go(ex, {}, "sd-1")
    assert sched(fake, "exs-mth")[date(2026, 11, 25)] == (time(8, 10), time(14, 45))


def test_empty_snapshot_refuses_before_any_write(env):
    # Fails if: an empty calendar read still writes -> every holiday written back as a school day
    ex, fake, snap, _clock = env
    snap["events"] = []
    out = go(ex, {}, "sd-1")
    assert out.status == "failed" and fake.puts == 0 and "calendar left untouched" in out.message


def test_dry_run_writes_nothing(env):
    # Fails if: dry_run also PUTs (dev / dispatch sessions would change the real calendar)
    ex, fake, _snap, _clock = env
    out = go(ex, {"dry_run": True}, "sd-dry")
    assert out.status == "succeeded" and fake.puts == 0
    assert {s["action"] for s in out.receipt.result["segments"]} == {"create"}


def test_first_put_failure_is_failed_later_is_unknown(env):
    # Fails if: a failure after writing one segment is recorded as failed (would be rerun as if nothing was written) / a first-segment failure is recorded as unknown
    ex, fake, _snap, _clock = env
    fake.fail_put_at = (1, 500)
    assert go(ex, {}, "sd-a").status == "failed"
    fake.put_attempts = 0
    fake.fail_put_at = (2, 500)
    assert go(ex, {}, "sd-b").status == "unknown"


def test_readback_mismatch_is_not_succeeded(env):
    # Fails if: verify does not compare content (what iCloud stored differs from what was written but still succeeds)
    ex, fake, _snap, _clock = env
    orig = fake.run

    def lossy(argv, input=None, timeout=60):
        p = json.loads(base64.b64decode(shlex.split(argv[-1])[-1]))
        rc, out, err = orig(argv, input=input, timeout=timeout)
        if p["op"] == "put" and "exs-fri" in p["href"]:
            e, t = fake.res[p["href"]]
            fake.res[p["href"]] = (e, t.replace("EXDATE", "X-DROPPED"))
        return rc, out, err
    ex.run = lossy
    out = go(ex, {}, "sd-1")
    assert out.status != "succeeded" and "exs-fri" in json.dumps(out.as_dict(), ensure_ascii=False)


def test_same_request_id_replays_without_rewrite(env):
    ex, fake, _snap, _clock = env
    go(ex, {}, "sd-1")
    puts = fake.puts
    out = go(ex, {}, "sd-1")
    assert out.receipt.replayed and fake.puts == puts


# ---------------- capability: calendar.delete_series ----------------

GOOGLE = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Google Inc//EN\r\n"
    "BEGIN:VEVENT\r\nUID:hacx@google.com\r\nDTSTART:20261005T150000Z\r\nDTEND:20261005T151000Z\r\n"
    "RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH\r\nSUMMARY:出发送 Mia 上学\r\nSEQUENCE:0\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


def test_delete_series_removes_whole_series_and_keeps_old_content(env):
    # Fails if: the whole series is not deleted / the receipt lacks the pre-delete content (no manual recovery)
    ex, fake, _snap, _clock = env
    fake.res[W.collection_path() + "g1.ics"] = ("g1", GOOGLE)
    out = go(ex, {"uid": "hacx@google.com", "title": "出发送 Mia 上学"}, "ds-1", "calendar.delete_series")
    assert out.status == "succeeded", out.as_dict()
    assert W.collection_path() + "g1.ics" not in fake.res and "RRULE" in out.receipt.result["deleted_ics"]


def test_delete_series_title_lock_and_single_event_refused(env):
    # Fails if: a title mismatch still deletes (a mistyped uid deletes another series) / one-off events are deleted by this capability
    ex, fake, _snap, _clock = env
    out = go(ex, {"uid": "piano-1", "title": "出发送 Mia 上学"}, "ds-2", "calendar.delete_series")
    assert out.status == "failed" and "标题对不上" in out.message and W.collection_path() + "piano-1.ics" in fake.res
    t = I.new_event(uid="one", summary="x", start=datetime(2026, 11, 20, tzinfo=timezone.utc),
                    end=datetime(2026, 11, 20, 1, tzinfo=timezone.utc), now=datetime(2026, 11, 1, tzinfo=timezone.utc))
    fake.res[W.href_for("one")] = ("o1", t)
    out = go(ex, {"uid": "one", "title": "x"}, "ds-3", "calendar.delete_series")
    assert out.status == "failed" and "delete_event" in out.message and W.href_for("one") in fake.res


def test_delete_series_etag_conflict_deletes_nothing(env):
    ex, fake, _snap, _clock = env
    fake.res[W.collection_path() + "g1.ics"] = ("g1", GOOGLE)
    orig = fake.run

    def racy(argv, input=None, timeout=60):
        p = json.loads(base64.b64decode(shlex.split(argv[-1])[-1]))
        if p["op"] == "delete":
            return 0, json.dumps({"status": 412, "ok": False, "precondition_failed": True}), ""
        return orig(argv, input=input, timeout=timeout)
    ex.run = racy
    out = go(ex, {"uid": "hacx@google.com", "title": "出发送 Mia 上学"}, "ds-4", "calendar.delete_series")
    assert out.status == "failed" and W.collection_path() + "g1.ics" in fake.res


def test_delete_series_missing_param(env):
    ex, _fake, _snap, _clock = env
    out = go(ex, {"uid": "hacx@google.com"}, "ds-5", "calendar.delete_series")
    assert out.status == "needs_clarification" and "title" in out.missing


def test_prepare_error_after_first_write_is_unknown(env, monkeypatch):
    # Fails if: a build_ics / secret error on the second segment after writing the first is still recorded as failed (the calendar is already partly changed)
    ex, fake, _snap, _clock = env
    real = D.build_ics
    n = {"i": 0}

    def flaky(*a, **k):
        n["i"] += 1
        if n["i"] == 2:
            raise ValueError("boom")
        return real(*a, **k)
    monkeypatch.setattr(D, "build_ics", flaky)
    out = go(ex, {}, "sd-p")
    assert out.status == "unknown" and fake.puts == 1


def test_expect_mismatch_writes_nothing(env):
    # Fails if: the calendar changes after the watcher's dry-run and the real write follows the new situation -> the EXS group notification does not match what was written
    ex, fake, snap, _clock = env
    go(ex, {}, "sd-1")
    plan = go(ex, {"dry_run": True}, "sd-plan").receipt.result
    snap["events"] = snap["events"] + [{"summary": "EC: No School - Snow Day", "start": "2026-11-20", "end": "2026-11-21", "uid": "s"}]   # closure added after planning
    puts = fake.puts
    out = go(ex, {"expect": plan["sig"]}, "sd-2")
    assert out.status == "failed" and "differs from the plan" in out.message and fake.puts == puts
    plan2 = go(ex, {"dry_run": True}, "sd-plan2").receipt.result
    assert go(ex, {"expect": plan2["sig"]}, "sd-3").status == "succeeded" and fake.puts == puts + 2


def test_partial_snapshot_keeps_existing_future_closures(env):
    # Fails if: a partial subscription response (no closures at all / only up to some day) flips existing future closures back to school days
    ex, fake, snap, clock = env
    go(ex, {}, "sd-1")
    puts = fake.puts
    snap["events"] = [HERO, {"summary": "EC: Concert", "start": "2026-12-05", "end": "2026-12-06", "uid": "c"}]   # covers to 12-05 with no closure at all: not trusted
    clock["now"] += timedelta(days=1)
    assert go(ex, {}, "sd-2").receipt.result["written"] == 0 and fake.puts == puts
    snap["events"] = [HERO, {"summary": "EC: No School", "start": "2026-11-12", "end": "2026-11-13", "uid": "n"}]   # covers only to 11-12
    out = go(ex, {}, "sd-3")
    assert date(2026, 11, 27) not in sched(fake, "exs-fri") and date(2026, 11, 30) not in sched(fake, "exs-mth")
    assert [c["date"] for c in out.receipt.result["changes"]] == ["2026-11-12"]


def test_new_series_starts_today_not_school_year_start(env):
    # Fails if: a series created / rebuilt mid-year starts at the start of the year, showing past holidays as school days
    ex, fake, snap, clock = env
    clock["now"] = datetime(2026, 12, 2, 7, 15, tzinfo=VAN)
    snap["events"] = snap["events"] + [{"summary": "EC: Gr. 1 Fieldtrip", "start": "2026-12-08", "end": "2026-12-09", "uid": "ft"}]
    go(ex, {}, "sd-1")
    st = D.state_from_ics(fake.res[W.href_for("gideon-schoolday-exs-mth-2026")][1], VAN)
    assert st.first == date(2026, 12, 2)


def test_rrule_freq_interval_change_is_detected(env):
    # Fails if: a series edited to biweekly (INTERVAL=2) still compares as same and passes readback
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    h = W.href_for("gideon-schoolday-after-2026")
    e, t = fake.res[h]
    fake.res[h] = (e, t.replace("FREQ=WEEKLY;", "FREQ=WEEKLY;INTERVAL=2;"))
    clock["now"] += timedelta(days=1)
    out = go(ex, {}, "sd-2")
    assert {s["key"]: s["action"] for s in out.receipt.result["segments"]}["after"] == "update"
    assert "INTERVAL" not in fake.res[h][1]


def test_removed_segment_series_is_retired(env, tmp_path, monkeypatch):
    # Fails if: a segment deleted from config keeps showing; or the notification lists every day instead of one line
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    conf = D.load_conf()
    monkeypatch.setattr(D, "load_conf", lambda path=None: D.Conf(conf.start_from, conf.end_md,
                                                                  tuple(x for x in conf.segments if x.key != "art")))
    clock["now"] = datetime(2026, 11, 20, 7, 15, tzinfo=VAN)
    out = go(ex, {}, "sd-2")
    assert out.status == "succeeded", out.as_dict()
    assert sched(fake, "art") == {} or max(sched(fake, "art")) < date(2026, 11, 20)
    st = D.state_from_ics(fake.res[W.href_for("gideon-schoolday-art-2026")][1], VAN)
    assert st.until == date(2026, 11, 19) and date(2026, 11, 12) in st.schedule(TODAY)
    lines = [c["line"] for c in out.receipt.result["changes"]]
    assert lines == ["画画课(每周四 15:00–17:00)以后不再出现(配置里删了这一段)"]


def test_removed_segment_not_started_yet_is_deleted(env, monkeypatch):
    ex, fake, _snap, clock = env
    clock["now"] = datetime(2026, 11, 13, 7, 15, tzinfo=VAN)      # Friday: art is created from 11-19
    go(ex, {}, "sd-1")
    conf = D.load_conf()
    monkeypatch.setattr(D, "load_conf", lambda path=None: D.Conf(conf.start_from, conf.end_md,
                                                                  tuple(x for x in conf.segments if x.key != "art")))
    out = go(ex, {}, "sd-2")
    assert out.status == "succeeded" and W.href_for("gideon-schoolday-art-2026") not in fake.res


def test_pattern_change_is_one_summary_line(env, monkeypatch):
    # Fails if: a schedule change (after school moves to 15:30) lists 100+ per-day lines in the EXS group
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    conf = D.load_conf()
    segs = tuple(D.Segment(**{**x.__dict__, "start": time(15, 30)}) if x.key == "after" else x for x in conf.segments)
    monkeypatch.setattr(D, "load_conf", lambda path=None: D.Conf(conf.start_from, conf.end_md, segs))
    clock["now"] += timedelta(days=1)
    lines = [c["line"] for c in go(ex, {}, "sd-2").receipt.result["changes"]]
    assert lines == ["After school:每周一二三五 15:00–17:30 → After school 每周一二三五 15:30–17:30(以后都按新的)"]


def test_retire_keeps_foreign_interval_and_rdate():
    # Fails if: retiring a deleted segment rebuilds biweekly / RDATE as weekly, rewriting history and failing readback
    st = D.State(title="x", location="", description="", days=("TH",), start=time(15), end=time(16),
                 first=date(2026, 11, 12), until=date(2026, 12, 31),
                 rrule_extra=(("FREQ", "WEEKLY"), ("INTERVAL", "2")),
                 rdates=frozenset({datetime(2026, 11, 14, 15, tzinfo=VAN)}))
    t = D.build_ics(st, "gideon-schoolday-x-2026", VAN, now=datetime(2026, 11, 10, tzinfo=timezone.utc))
    assert D.state_from_ics(t, VAN) == st and "INTERVAL=2" in t


def test_consecutive_closures_are_one_line():
    # Fails if: winter break is posted as 15 per-day lines in the EXS group; or non-consecutive / different-reason closures are merged into one line
    c = D.load_conf()
    segs = {s.key: s for s in c.segments}
    end = date(2027, 1, 6)
    winter = {d: ["EC: Christmas Break"] for d in (date(2026, 12, 16) + timedelta(days=i) for i in range(21)) if d.weekday() < 5}
    closed = {**winter, date(2026, 11, 27): ["EC: Pro-D"], date(2026, 11, 30): ["EC: Pro-D"]}
    old = {k: D.desired(s, c, TODAY, closed={}, family=set(), current=None, until=end) for k, s in segs.items()}
    new = {k: D.desired(s, c, TODAY, closed=closed, family=set(), current=None, until=end) for k, s in segs.items()}
    lines = [x["line"] for x in D.changes(old, new, TODAY, closed=closed, family=set())]
    assert lines == ["11-27(周五)–11-30(周一):不上学,这几天都不出现(EC: Pro-D)",
                     "12-16(周三)–01-05(周二):不上学,这几天都不出现(EC: Christmas Break)"]


def test_coverage_shrink_only_to_farthest_edge_seen_in_streak(env):
    # Fails if: shrink candidates record only "shrank", not how far: day one to 11-20, day two only to 11-13 shrinks straight to 11-13
    # (the shorter 11-13 edge was seen only once) -> must shrink only to 11-20, which both days agree on
    ex, fake, snap, clock = env
    go(ex, {"observe": True}, "sd-1")
    snap["events"] = [HERO, FILL]                                 # to 11-20
    clock["now"] += timedelta(days=1)
    assert go(ex, {"observe": True}, "sd-2").receipt.result["written"] == 0
    snap["events"] = [HERO]                                       # only to 11-13
    clock["now"] += timedelta(days=1)
    go(ex, {"observe": True}, "sd-3")
    assert max(sched(fake, "exs-fri")) == date(2026, 11, 20)


def test_manual_dry_run_and_gaps_do_not_count_as_consistent_days(env):
    # Fails if: a manual dry run without observe counts as "day one" for the scheduled job; or seeing it again after skipped days counts as "two consecutive days"
    ex, fake, snap, clock = env
    go(ex, {}, "sd-1")
    snap["events"] = [HERO, FILL, PROD30]
    clock["now"] += timedelta(days=1)
    go(ex, {"dry_run": True}, "sd-try")                          # 11-11 manual dry run, does not count
    clock["now"] += timedelta(days=1)
    assert go(ex, {"observe": True}, "sd-2").receipt.result["written"] == 0       # 11-12 day one
    clock["now"] += timedelta(days=2)                             # 11-13 not run
    assert go(ex, {"observe": True}, "sd-3").receipt.result["written"] == 0       # 11-14 gap -> restart
    assert date(2026, 11, 27) not in sched(fake, "exs-fri")
    clock["now"] += timedelta(days=1)
    go(ex, {"observe": True}, "sd-4")                             # 11-15 second consecutive day
    assert date(2026, 11, 27) in sched(fake, "exs-fri")


def test_newsletter_unavailable_freezes_revocations(env):
    # Fails if: an unreachable newsletter DB counts as "no closures in the newsletter" -> two days of DB outage flip newsletter-only winter break back to school days
    ex, fake, snap, clock = env
    snap["news"] = KD.events_from_newsletters([{"title": "EC News - Nov 10, 2026", "published_day": "2026-11-10", "ext_id": "n1",
                                                "body": NEWS_BODY}], "EC")
    go(ex, {"observe": True}, "sd-1")
    assert date(2026, 12, 17) not in sched(fake, "exs-mth") and date(2027, 1, 6) in sched(fake, "exs-mth")
    snap["news"] = None
    for i in range(3):
        clock["now"] += timedelta(days=1)
        r = go(ex, {"observe": True}, f"sd-n{i}").receipt.result
        assert r["written"] == 0 and r["newsletter_ok"] is False
    assert date(2026, 12, 17) not in sched(fake, "exs-mth") and date(2027, 1, 6) in sched(fake, "exs-mth")

    # Day one the newsletter is readable and HA lacks the 11-27 Pro-D (candidate recorded); day two the newsletter DB fails -> no revocation even with a full day accumulated
    snap["news"], snap["events"] = [], [HERO, FILL, PROD30]
    clock["now"] += timedelta(days=1)
    go(ex, {"observe": True}, "sd-m1")
    snap["news"] = None
    clock["now"] += timedelta(days=1)
    assert go(ex, {"observe": True}, "sd-m2").receipt.result["written"] == 0
    assert date(2026, 11, 27) not in sched(fake, "exs-fri")


ODD_NEWS = [{"title": "EC News - Nov 10, 2026", "published_day": "2026-11-10", "ext_id": "n1",
             "body": NEWS_BODY.replace("EC Hero Day - Fri, November 13th", "EC Hero Day ~ 13/11 (dress up)")}]


def test_newsletter_incomplete_freezes_revocations(env):
    # Fails if: an unparseable line in newsletter Key Dates (it might be a closure) still lets existing closures be revoked (_plan only checks news_ok)
    ex, fake, snap, clock = env
    snap["news"] = KD.events_from_newsletters([{**ODD_NEWS[0], "body": NEWS_BODY}], "EC")
    go(ex, {"observe": True}, "sd-1")
    assert date(2026, 11, 27) not in sched(fake, "exs-fri") and date(2026, 12, 17) not in sched(fake, "exs-mth")
    snap["news"], snap["incomplete"] = KD.newsletter_events(ODD_NEWS, "EC")
    snap["events"] = [HERO, FILL, PROD30]                          # HA lacks the 11-27 Pro-D: revocation candidate
    for i in range(3):
        clock["now"] += timedelta(days=1)
        r = go(ex, {"observe": True}, f"sd-p{i}").receipt.result
        assert r["revoked"] == [] and r["newsletter_incomplete"][0]["lines"] == ["EC Hero Day ~ 13/11 (dress up)"]
    assert date(2026, 11, 27) not in sched(fake, "exs-fri")       # closure not revoked
    assert date(2026, 12, 17) not in sched(fake, "exs-mth")       # winter break after the unparsed line still counts as a closure


def test_newsletter_incomplete_does_not_extend_coverage(env):
    # Fails if: items from an incomplete issue still extend the edge past winter break (trusted_until does not filter partial)
    ex, fake, snap, clock = env
    snap["news"], snap["incomplete"] = KD.newsletter_events(ODD_NEWS, "EC")
    r = go(ex, {"observe": True}, "sd-1").receipt.result
    assert r["covered_until"] < "2026-12-16"
    snap["news"], snap["incomplete"] = KD.newsletter_events([{**ODD_NEWS[0], "body": NEWS_BODY}], "EC"), []
    snap["news"] = snap["news"][0]
    clock["now"] += timedelta(days=1)
    assert go(ex, {"observe": True}, "sd-2").receipt.result["covered_until"] == "2027-01-06"


def test_newsletter_incomplete_older_full_issue_does_not_extend_coverage(env):
    # Fails if: when the latest issue is incomplete, the earlier complete issue still extends the edge -> if the unparsed line is a new closure in its range,
    # creating / extending series would schedule that day as a school day
    ex, fake, snap, clock = env
    older = {"title": "EC News - Oct 28, 2026", "published_day": "2026-10-28", "ext_id": "o1", "body": NEWS_BODY}
    snap["news"], snap["incomplete"] = KD.newsletter_events([older] + ODD_NEWS, "EC")
    assert snap["incomplete"] and any(not e.get("partial") for e in snap["news"])
    r = go(ex, {"observe": True}, "sd-1").receipt.result
    assert r["covered_until"] < "2026-12-16"


# ---------------- per-segment stop date / pause (After school: last day 12-18, then paused, resume date undecided)

def _with_pause(monkeypatch, key, pauses=(), until=None):
    conf = D.load_conf()
    segs = tuple(D.Segment(**{**x.__dict__, "pauses": tuple(pauses), "until": until}) if x.key == key else x
                 for x in conf.segments)
    monkeypatch.setattr(D, "load_conf", lambda path=None: D.Conf(conf.start_from, conf.end_md, segs))


def test_conf_pause_and_until_parse_and_reject_bad(tmp_path):
    # Red if: pause / until in config is not read, or resume before start / overlapping segments are not blocked (messy series would be laid out)
    text = D.CONFIG.read_text(encoding="utf-8")
    p = tmp_path / "sd.toml"
    p.write_text(text.replace('key = "after"', 'key = "after"\nuntil = "2027-03-31"\npause = [{from = "2026-12-19"}]'),
                 encoding="utf-8")
    after = next(x for x in D.load_conf(p).segments if x.key == "after")
    assert after.until == date(2027, 3, 31) and after.pauses == ((date(2026, 12, 19), None),)
    assert after.cap() == date(2026, 12, 18) and after.paused(date(2027, 1, 4)) and not after.paused(date(2026, 12, 18))
    for bad in ('pause = [{from = "2026-12-19", resume = "2026-12-19"}]',
                'pause = [{from = "2026-12-19"}, {from = "2027-01-05"}]'):
        p.write_text(text.replace('key = "after"', f'key = "after"\n{bad}'), encoding="utf-8")
        with pytest.raises(ValueError):
            D.load_conf(p)


def test_open_pause_caps_only_that_segment_and_watch_does_not_restore(env, monkeypatch):
    # Red if: the pause does not take (After school still appears after it), EXS / the art class get changed too, or the daily reconciliation puts it back
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    before = {k: sched(fake, k) for k in ("exs-mth", "exs-fri", "art")}
    _with_pause(monkeypatch, "after", [(date(2026, 11, 21), None)])
    clock["now"] += timedelta(days=1)
    out = go(ex, {}, "sd-2")
    assert out.status == "succeeded", out.as_dict()
    r = out.receipt.result
    assert [s["key"] for s in r["segments"] if s["action"] != "same"] == ["after"]
    assert max(sched(fake, "after")) == date(2026, 11, 20)
    st = D.state_from_ics(fake.res[W.href_for("gideon-schoolday-after-2026")][1], VAN)
    assert st.until == date(2026, 11, 20) and not [d for d in st.exdates if d > st.until]   # UNTIL capped, ⛔ no day-by-day EXDATE to the school year end
    assert {k: sched(fake, k) for k in ("exs-mth", "exs-fri", "art")} == before
    assert [c["line"] for c in r["changes"]] == ["After school:11-23(周一) 起暂停(恢复日待定)"]
    puts = fake.puts
    for i in range(3):                                            # daily reconciliation: ⛔ does not restore
        clock["now"] += timedelta(days=1)
        o = go(ex, {}, f"sd-d{i}")
        assert o.status == "succeeded" and o.receipt.result["written"] == 0
    assert fake.puts == puts


def test_resume_date_extends_series_and_keeps_paused_days_out(env, monkeypatch):
    # Red if: after a resume date is set the series is not extended, or the paused days (past ones too) show as attended again / notifications spam day by day
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    _with_pause(monkeypatch, "after", [(date(2026, 11, 16), None)])
    clock["now"] += timedelta(days=1)
    go(ex, {}, "sd-2")
    assert max(sched(fake, "after")) == date(2026, 11, 13)
    _with_pause(monkeypatch, "after", [(date(2026, 11, 16), date(2026, 11, 23))])
    clock["now"] = datetime(2026, 11, 18, 7, 15, tzinfo=VAN)
    out = go(ex, {}, "sd-3")
    assert out.status == "succeeded", out.as_dict()
    st = D.state_from_ics(fake.res[W.href_for("gideon-schoolday-after-2026")][1], VAN)
    days = set(st.schedule(date(2026, 11, 10)))
    assert {date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 20)}.isdisjoint(days)
    assert date(2026, 11, 23) in days and date(2026, 11, 13) in days
    assert [c["line"] for c in out.receipt.result["changes"]] == ["After school:11-23(周一) 起恢复(每周一二三五 15:00–17:30)"]
    assert out.receipt.result["revoke_pending"] == []           # paused days are not "closure lifted" candidates (⛔ no observation, no pending lift)


def test_pause_started_in_past_retires_at_cap_not_yesterday(env, monkeypatch):
    # Red if: the pause is registered after its start date → series capped at yesterday, days after the pause show as attended
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    _with_pause(monkeypatch, "after", [(date(2026, 11, 13), None)])
    clock["now"] = datetime(2026, 11, 18, 7, 15, tzinfo=VAN)
    assert go(ex, {}, "sd-2").status == "succeeded"
    st = D.state_from_ics(fake.res[W.href_for("gideon-schoolday-after-2026")][1], VAN)
    assert st.until == date(2026, 11, 12) and max(st.schedule(TODAY)) == date(2026, 11, 11)


def test_until_is_segment_last_day(env, monkeypatch):
    # Red if: the segment stop date does not take effect
    ex, fake, _snap, _clock = env
    _with_pause(monkeypatch, "art", until=date(2026, 11, 19))
    go(ex, {}, "sd-1")
    assert sorted(sched(fake, "art")) == [date(2026, 11, 12), date(2026, 11, 19)]


def test_new_pauses_rules():
    # Red if: giving only the resume date cannot edit the open-ended segment / a new pause does not replace the overlapping old one / invalid ones not blocked
    d = date
    cur = ((d(2026, 12, 19), None),)
    assert D.new_pauses(cur, None, d(2027, 1, 5), False) == ((d(2026, 12, 19), d(2027, 1, 5)),)
    assert D.new_pauses(cur, None, None, True) == ()
    # dev-review round 1: overlapping old pauses merge into one (⛔ no losing the non-overlapping days of the old one); same from = edit that segment (may shrink)
    assert D.new_pauses(cur, d(2027, 1, 1), None, False) == ((d(2026, 12, 19), None),)
    b = ((d(2026, 12, 19), d(2027, 1, 5)),)
    assert D.new_pauses(b, d(2027, 1, 2), d(2027, 1, 10), False) == ((d(2026, 12, 19), d(2027, 1, 10)),)
    assert D.new_pauses(b, d(2026, 12, 19), d(2027, 1, 2), False) == ((d(2026, 12, 19), d(2027, 1, 2)),)
    two = ((d(2026, 12, 1), d(2026, 12, 5)), (d(2026, 12, 19), d(2027, 1, 5)))
    assert D.new_pauses(two, d(2027, 2, 1), None, False) == two + ((d(2027, 2, 1), None),)
    for args in ((cur, None, None, False), ((), None, d(2027, 1, 5), False), (cur, None, d(2026, 12, 1), False)):
        with pytest.raises(ValueError):
            D.new_pauses(*args)


def test_pause_capability_writes_override_syncs_and_reads_back(env):
    # Red if: the pause capability writes no override file / does not reconcile at once / does not read back; replaying the same request_id writes again; giving only the resume date does not pick up that pause
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    clock["now"] += timedelta(days=1)
    out = go(ex, {"segment": "after", "from": "2026-11-21"}, "pz-1", cap="calendar.school_day_pause")
    assert out.status == "succeeded", out.as_dict()
    assert D.read_overrides()["after"]["pause"] == [{"from": "2026-11-21", "resume": ""}]
    assert max(sched(fake, "after")) == date(2026, 11, 20) and out.receipt.verify["readback"] == "ok"
    puts = fake.puts
    again = go(ex, {"segment": "after", "from": "2026-11-21"}, "pz-1", cap="calendar.school_day_pause")
    assert again.receipt.replayed and fake.puts == puts
    clock["now"] += timedelta(days=1)
    assert go(ex, {}, "sd-3").receipt.result["written"] == 0     # daily reconciliation follows the override file, ⛔ does not restore
    out = go(ex, {"segment": "after", "resume": "2026-11-25"}, "pz-2", cap="calendar.school_day_pause")
    assert out.status == "succeeded", out.as_dict()
    assert D.read_overrides()["after"]["pause"] == [{"from": "2026-11-21", "resume": "2026-11-25"}]
    s = sched(fake, "after")
    assert date(2026, 11, 23) not in s and date(2026, 11, 25) in s


def test_clearing_or_shortening_pause_restores_days_in_the_same_sync(env):
    # Red if (dev-review round 1): after a pause is removed / shortened, the EXDATEs it wrote go through "a closure lift needs two consistent days" → not restored that day (and reported pending);
    # after removing an open-ended pause the series is not laid out again at once (waits for the extension to accumulate enough days)
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    full = max(sched(fake, "after"))
    clock["now"] += timedelta(days=1)
    pz = "calendar.school_day_pause"
    assert go(ex, {"segment": "after", "from": "2026-11-23", "resume": "2026-11-30"}, "pz-1", cap=pz).status == "succeeded"
    assert {date(2026, 11, 23), date(2026, 11, 25), date(2026, 11, 27)}.isdisjoint(sched(fake, "after"))
    out = go(ex, {"segment": "after", "from": "2026-11-23", "resume": "2026-11-25"}, "pz-2", cap=pz)
    assert out.status == "succeeded", out.as_dict()
    s = sched(fake, "after")
    assert date(2026, 11, 23) not in s and date(2026, 11, 25) in s and date(2026, 11, 27) not in s   # 11-27 Pro-D still does not appear
    assert out.receipt.result["sync"]["revoke_pending"] == []
    out = go(ex, {"segment": "after", "clear": True}, "pz-3", cap=pz)
    assert out.status == "succeeded" and date(2026, 11, 23) in sched(fake, "after")
    assert go(ex, {"segment": "after", "from": "2026-11-21"}, "pz-4", cap=pz).status == "succeeded"
    assert max(sched(fake, "after")) == date(2026, 11, 20)
    assert go(ex, {"segment": "after", "clear": True}, "pz-5", cap=pz).status == "succeeded"
    assert max(sched(fake, "after")) == full
    near = full.isoformat()                 # pause closer than EXTEND_STEP_DAYS to the coverage edge: removing it must also lay it out at once
    assert go(ex, {"segment": "after", "from": near}, "pz-6", cap=pz).status == "succeeded"
    assert max(sched(fake, "after")) < full
    assert go(ex, {"segment": "after", "clear": True}, "pz-7", cap=pz).status == "succeeded"
    assert max(sched(fake, "after")) == full


def test_pause_capability_bad_segment_and_failed_sync_leave_override_alone(env):
    # Red if: a wrong segment name still writes the override; reconciliation fails (empty school calendar) but the override stays → next daily run applies it silently, contradicting this failed report
    ex, fake, snap, _clock = env
    bad = go(ex, {"segment": "nope", "from": "2026-11-21"}, "pz-x", cap="calendar.school_day_pause")
    assert bad.status == "failed" and "after" in bad.message and not D.pause_path().exists()
    snap["events"] = []
    out = go(ex, {"segment": "after", "from": "2026-11-21"}, "pz-y", cap="calendar.school_day_pause")
    assert out.status == "failed" and D.read_overrides() == {} and fake.puts == 0


def test_corrupt_override_file_refuses_to_sync(env):
    # Red if: a broken override file is taken as no pause → the paused segment is put back into the calendar
    ex, fake, _snap, _clock = env
    D.pause_path().parent.mkdir(parents=True, exist_ok=True)
    D.pause_path().write_text("{oops", encoding="utf-8")
    out = go(ex, {}, "sd-1")
    assert out.status == "failed" and fake.puts == 0


def test_bounded_pause_days_are_not_revoke_candidates(env, monkeypatch):
    # Red if: after a pause with a resume date is written as EXDATE, the next day's reconciliation records these days as "closure lifted" candidates and reports them pending
    ex, fake, _snap, clock = env
    _with_pause(monkeypatch, "after", [(date(2026, 11, 23), date(2026, 11, 25))])
    go(ex, {}, "sd-1")
    assert date(2026, 11, 23) not in sched(fake, "after") and date(2026, 11, 25) in sched(fake, "after")
    clock["now"] += timedelta(days=1)
    out = go(ex, {"observe": True}, "sd-2")
    assert out.receipt.result["revoke_pending"] == [] and out.receipt.result["written"] == 0


def test_released_days_are_one_shot_and_expire(env):
    # Red if (dev-review round 2): was (the removed / shrunk old pause) stays forever → later closure lifts for that segment no longer need two consistent days, extension does not accumulate steps;
    # the pause capability does not record the change for the EXS group notification
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    clock["now"] += timedelta(days=1)
    pz = "calendar.school_day_pause"
    assert go(ex, {"segment": "after", "from": "2026-11-21"}, "pz-1", cap=pz).status == "succeeded"
    out = go(ex, {"segment": "after", "resume": "2026-11-25"}, "pz-2", cap=pz)
    assert out.status == "succeeded" and out.receipt.result["notes"]
    assert "was" not in D.read_overrides()["after"]
    assert {n["rid"] for n in D.take_notes()} == {"pz-1", "pz-2"}
    today = clock["now"].date()
    conf = D.load_conf()
    o = {"after": {"pause": [], "was": [{"from": "2026-11-21", "resume": ""}], "at": today.isoformat()}}
    seg = lambda c: next(s for s in c.segments if s.key == "after")
    assert seg(D.apply_overrides(conf, o, today)).released
    late = today + timedelta(days=D.RELEASE_DAYS + 1)
    assert seg(D.apply_overrides(conf, o, late)).released == ()


def test_resume_only_near_coverage_edge_reextends_at_once(env):
    # Red if (dev-review round 2): setting a resume date on an open-ended pause closer than EXTEND_STEP_DAYS to the edge → series still cut the day before the pause, nothing on the calendar from the resume day
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    full = max(sched(fake, "after"))
    clock["now"] += timedelta(days=1)
    pz = "calendar.school_day_pause"
    assert go(ex, {"segment": "after", "from": full.isoformat()}, "pz-1", cap=pz).status == "succeeded"
    assert max(sched(fake, "after")) < full
    assert go(ex, {"segment": "after", "resume": (full + timedelta(days=5)).isoformat()}, "pz-2", cap=pz).status == "succeeded"
    st = D.state_from_ics(fake.res[W.href_for("gideon-schoolday-after-2026")][1], VAN)
    assert st.until >= full + timedelta(days=5) and full not in sched(fake, "after")


def test_pause_does_not_carry_expired_was_forward(env):
    # Red if (dev-review round 3): an expired was left by an unknown result is copied into the new file by the next pause (at refreshed) → life extended, closure lifts bypass the two-day rule again
    ex, fake, _snap, clock = env
    go(ex, {}, "sd-1")
    old = (clock["now"].date() - timedelta(days=D.RELEASE_DAYS + 2)).isoformat()
    D._write_overrides({"after": {"pause": [], "was": [{"from": "2026-10-01", "resume": ""}], "at": old}})
    out = go(ex, {"segment": "after", "from": "2026-11-23", "resume": "2026-11-25"}, "pz-1", cap="calendar.school_day_pause")
    assert out.status == "succeeded", out.as_dict()
    assert out.receipt.result["released"] == []
