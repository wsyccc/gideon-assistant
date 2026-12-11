# -*- coding: utf-8 -*-
"""calendar.create_recurring: RRULE validation / expansion / holiday shifting / duplicate check / end-to-end through the executor (in-memory fake CalDAV)."""
from __future__ import annotations

from datetime import date

import pytest

from gideon.connectors import calendar_recur as R
from gideon.connectors import calendar_write as W
from gideon.connectors import ics as I
from gideon.core.executor import BeforeEffectError

from .test_calendar_write import VAN, go, setup

# The CalDAV password in the secrets table is replaced with a fake value (fixture in conftest)
pytestmark = pytest.mark.usefixtures("fake_caldav_pw")

# Event titles / arrangement values are Chinese by design (family calendar).
BASE = {"title": "Mia 带午餐垫和毯子", "date": "2026-11-09", "start": "08:00", "duration_min": "30",
        "rrule": "FREQ=WEEKLY;BYDAY=MO", "until": "2027-06-25", "arrangement": "外出", "holiday_shift": "true"}


def closed(*days):
    """Fake school calendar: dates in `days` have no school, other weekdays do (weekends are ignored by compute_shifts)."""
    shut = {date.fromisoformat(d) for d in days}
    return lambda ctx, d: d not in shut and d.weekday() < 5


# ---- pure functions ----

# Red: expand gets BYDAY wrong / ignores INTERVAL
def test_expand_weekly_biweekly_monthly():
    p = R.parse_rrule("FREQ=WEEKLY;BYDAY=MO", date(2026, 11, 2), until=None, tz=VAN)
    assert R.expand(p, date(2026, 11, 2), VAN, horizon_end=date(2026, 11, 23)) == [
        date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    p = R.parse_rrule("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE", date(2026, 11, 2), until=None, tz=VAN)
    assert R.expand(p, date(2026, 11, 2), VAN, horizon_end=date(2026, 11, 20)) == [
        date(2026, 11, 2), date(2026, 11, 4), date(2026, 11, 16), date(2026, 11, 18)]
    p = R.parse_rrule("FREQ=MONTHLY;BYDAY=1MO;COUNT=3", date(2026, 11, 2), until=None, tz=VAN)
    assert R.expand(p, date(2026, 11, 2), VAN, horizon_end=date(2027, 12, 1)) == [
        date(2026, 11, 2), date(2026, 12, 7), date(2027, 1, 4)]
    p = R.parse_rrule("FREQ=MONTHLY;BYMONTHDAY=31", date(2026, 12, 31), until=None, tz=VAN)
    assert R.expand(p, date(2026, 12, 31), VAN, horizon_end=date(2027, 4, 30)) == [
        date(2026, 12, 31), date(2027, 1, 31), date(2027, 3, 31)]       # Feb and Apr have no 31st -> skipped


@pytest.mark.parametrize("rr,why", [
    ("BYDAY=MO", "FREQ"), ("FREQ=HOURLY", "FREQ"), ("FREQ=WEEKLY;BYSETPOS=1", "not supported"),
    ("FREQ=WEEKLY;BYDAY=XX", "BYDAY"), ("FREQ=DAILY;BYDAY=MO", "BYDAY"), ("FREQ=WEEKLY;COUNT=0", "COUNT"),
    ("FREQ=WEEKLY;BYDAY=TU", "not in BYDAY"), ("FREQ=WEEKLY;UNTIL=20270101;COUNT=3", "UNTIL"),
    ("FREQ=WEEKLY;DTSTART=20261109", "DTSTART"), ("FREQ=WEEKLY;BYDAY=1MO", "Ordinal"),
])
def test_bad_rrule_rejected(rr, why):
    with pytest.raises(BeforeEffectError, match=why):
        R.parse_rrule(rr, date(2026, 11, 2), until=None, tz=VAN)


def test_until_param_becomes_utc_and_conflicts_with_count():
    p = R.parse_rrule("FREQ=WEEKLY;BYDAY=MO", date(2026, 11, 2), until=date(2027, 6, 25), tz=VAN)
    assert p["UNTIL"] == "20270626T065959Z"                              # 6-25 23:59:59 PDT = next day 06:59:59Z
    with pytest.raises(BeforeEffectError):
        R.parse_rrule("FREQ=WEEKLY;COUNT=3", date(2026, 11, 2), until=date(2027, 6, 25), tz=VAN)


# Red: shifting goes to "the next day" instead of "first school day that week" / weekends shift / a fully closed week is still rebooked
def test_compute_shifts_first_school_day_of_week_and_unplaced():
    mon, nxt = date(2026, 11, 9), date(2026, 11, 16)
    shut = {mon, date(2026, 11, 10), *(date(2026, 11, 16 + i) for i in range(5))}

    def op(d):
        return d.weekday() < 5 and d not in shut
    shifts, unplaced = R.compute_shifts([mon, nxt], op)
    assert shifts == [{"from": "2026-11-09", "to": "2026-11-11"}]       # Mon and Tue both closed -> Wed
    assert unplaced == [{"date": "2026-11-16"}]                         # whole week closed -> cancel only
    assert R.compute_shifts([date(2026, 11, 14)], lambda d: False) == ([], [])      # Saturday never shifts


# ---- end to end ----

def test_create_recurring_ignores_nothing_when_school_open(setup, monkeypatch):
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed())
    out = go(ex, "calendar.create_recurring", BASE, "rr-1")
    assert out.status == "succeeded", out.as_dict()
    text = fake.res[W.href_for("gideon-rr-1")][1]
    m = I.master(I.parse(text))
    # A bounded series with a single offset is written in UTC (iCloud rewrites TZID with its stale tz database, 1 hour late in winter)
    assert "TZID" not in m.get("DTSTART").params and m.get("DTSTART").value == "20261109T150000Z"
    assert I.parse_when(m.get("DTSTART")).astimezone(VAN).strftime("%H:%M") == "08:00"
    assert m.get("RRULE").value == "FREQ=WEEKLY;BYDAY=MO;UNTIL=20270626T065959Z"
    assert not I.has_alarm(text) and "VTIMEZONE" not in text and out.receipt.result["utc"]      # no VALARM added
    assert out.receipt.result["shifts"] == [] and fake.puts == 1
    assert out.receipt.verify["readback"].startswith("ok")                    # 3 read-backs agree


# Replay: "every Monday... if Monday is a holiday, move it to the first school day of that week"
def test_replay_monday_holiday_shifts_to_first_school_day(setup, monkeypatch):
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed("2026-12-21", "2026-12-22", "2027-02-15"))
    out = go(ex, "calendar.create_recurring", {**BASE, "date": "2026-11-09", "until": "2027-02-28"}, "rr-2")
    assert out.status == "succeeded", out.as_dict()
    assert out.receipt.result["shifts"] == [{"from": "2026-12-21", "to": "2026-12-23"},
                                            {"from": "2027-02-15", "to": "2027-02-16"}]
    cal = I.parse(fake.res[W.href_for("gideon-rr-2")][1])
    ov = {e.get("RECURRENCE-ID").value: I.parse_when(e.get("DTSTART")) for e in cal.events() if e.get("RECURRENCE-ID")}
    assert ov["20261221T150000Z"].astimezone(VAN).strftime("%Y-%m-%d %H:%M") == "2026-12-23 08:00"
    assert ov["20270215T150000Z"].astimezone(VAN).strftime("%Y-%m-%d %H:%M") == "2027-02-16 08:00"
    # the rebooked occurrence keeps title / location / description and the same duration
    e0 = [e for e in cal.events() if e.get("RECURRENCE-ID")][0]
    assert I.unescape_text(e0.get("SUMMARY").value) == BASE["title"]
    assert (I.parse_when(e0.get("DTEND")) - I.parse_when(e0.get("DTSTART"))).seconds == 1800


def test_shift_horizon_only_180_days_and_dense_rule_refused(setup, monkeypatch):
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed("2027-06-07"))             # beyond 180 days -> not handled this time
    out = go(ex, "calendar.create_recurring", BASE, "rr-3")
    assert out.status == "succeeded" and out.receipt.result["shifts"] == []
    dense = go(ex, "calendar.create_recurring", {**BASE, "rrule": "FREQ=DAILY", "title": "每天"}, "rr-4")
    assert dense.status == "failed" and "太密" in str(dense.as_dict())


def test_date_not_on_rule_and_bad_rrule_fail_before_write(setup, monkeypatch):
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed())
    a = go(ex, "calendar.create_recurring", {**BASE, "date": "2026-11-10"}, "rr-5")        # Tuesday is not in BYDAY=MO
    b = go(ex, "calendar.create_recurring", {**BASE, "rrule": "FREQ=WEEKLY;BYSETPOS=1"}, "rr-6")
    assert a.status == "failed" and b.status == "failed" and fake.puts == 0


# Red: without the duplicate check, a second series is created when a Gideon piano-lesson series already exists
def test_existing_same_name_series_proposes_edit_not_new(setup, monkeypatch):
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed())
    out = go(ex, "calendar.create_recurring",
             {"title": "钢琴课", "date": "2026-11-07", "start": "17:15", "rrule": "FREQ=WEEKLY;BYDAY=SA"}, "rr-7")
    assert out.status == "failed" and "calendar.update_event" in str(out.as_dict()) and "piano-1" in str(out.as_dict())
    assert fake.puts == 0
    forced = go(ex, "calendar.create_recurring",
                {"title": "钢琴课", "date": "2026-11-07", "start": "17:15", "rrule": "FREQ=WEEKLY;BYDAY=SA", "force_new": "true"}, "rr-8")
    assert forced.status == "succeeded"


def test_replay_same_request_id_is_idempotent(setup, monkeypatch, tmp_path):
    from gideon.core.store import Store
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed())
    go(ex, "calendar.create_recurring", BASE, "rr-9")
    assert go(ex, "calendar.create_recurring", BASE, "rr-9").receipt.replayed and fake.puts == 1
    ex.store = Store(tmp_path / "fresh.db")                                  # receipt lost: own series is not a duplicate, 412 -> read back
    again = go(ex, "calendar.create_recurring", BASE, "rr-9")
    assert again.status == "succeeded" and fake.puts == 1 and again.receipt.result["already_existed"]


def test_verify_detects_wrong_content(setup, monkeypatch):
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed("2026-12-21"))
    out = go(ex, "calendar.create_recurring", BASE, "rr-10")
    href = W.href_for("gideon-rr-10")
    e, t = fake.res[href]
    fake.res[href] = (e, t.replace("BYDAY=MO", "BYDAY=TU"))                  # server corrupts the rule
    ok, info = W.verify_create_recurring({**{"title": BASE["title"], "date": date(2026, 11, 9), "start": __import__("datetime").time(8, 0),
                                              "duration_min": 30, "rrule": BASE["rrule"], "until": date(2027, 6, 25)}},
                                         out.receipt.result, ex.run_ctx if hasattr(ex, "run_ctx") else _Ctx(ex, fake))
    assert not ok and info["readback"] == "内容不符"


class _Ctx:
    def __init__(self, ex, fake):
        self.request_id = "x"
        self.run = fake.run
        self.runner = fake.run
        self.executor = ex


# Replay: a winter weekly series (Mia skating 1/10-3/7) reads back the requested wall-clock time; unbounded / day-crossing series keep TZID
def test_replay_winter_series_written_as_utc_and_first_last_readback(setup, monkeypatch):
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed())
    p = {"title": "Mia 滑冰课", "date": "2027-01-10", "start": "13:00", "duration_min": "30", "rrule": "FREQ=WEEKLY;BYDAY=SU", "until": "2027-03-07"}
    out = go(ex, "calendar.create_recurring", p, "rr-w1")
    assert out.status == "succeeded", out.as_dict()
    m = I.master(I.parse(fake.res[W.href_for("gideon-rr-w1")][1]))
    assert I.parse_when(m.get("DTSTART")).astimezone(VAN).strftime("%Y-%m-%d %H:%M") == "2027-01-10 13:00"
    assert "TZID" not in m.get("DTSTART").params


def test_unbounded_and_day_crossing_keep_tzid(setup, monkeypatch):
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed())
    a = go(ex, "calendar.create_recurring", {**BASE, "until": "", "rrule": "FREQ=WEEKLY;BYDAY=MO", "title": "无限"}, "rr-w2")
    assert a.status == "succeeded" and a.receipt.result["utc"] is False
    b = go(ex, "calendar.create_recurring", {**BASE, "start": "17:30", "title": "傍晚"}, "rr-w3")   # 17:30 PDT = 00:30Z next day
    assert b.status == "succeeded" and b.receipt.result["utc"] is False
    assert I.master(I.parse(fake.res[W.href_for("gideon-rr-w3")][1])).get("DTSTART").params["TZID"] == "America/Vancouver"


def test_verify_detects_utc_hour_shift(setup, monkeypatch):
    ex, fake = setup
    monkeypatch.setattr(W, "school_open", closed())
    out = go(ex, "calendar.create_recurring", BASE, "rr-w4")
    href = W.href_for("gideon-rr-w4")
    e, t = fake.res[href]
    fake.res[href] = (e, t.replace("20261109T150000Z", "20261109T160000Z"))
    ok, info = W.verify_create_recurring({"title": BASE["title"], "date": date(2026, 11, 9), "start": __import__("datetime").time(8, 0),
                                          "duration_min": 30, "rrule": BASE["rrule"], "until": date(2027, 6, 25)}, out.receipt.result, _Ctx(ex, fake))
    assert not ok
