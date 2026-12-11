# -*- coding: utf-8 -*-
"""Grade / campus derived per school year (Kindergarten never hard-coded); per-campus filtering of the EXS calendar
for school-day status; conflicting sources (family calendar vs school calendar) reported; snapshot diffs keep only
closures relevant to Mia's campus. All via a fake ctx.run, no real hosts. Chinese data mirrors family-facing values."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pytest

from gideon.connectors import calendar as CAL
from gideon.connectors import school as S
from gideon.core.executor import BeforeEffectError
from tests.test_connectors import Ctx, payload_of

SCHOOL_CAL = "calendar.exs_xue_xiao_xiao_li"
FAMILY_CAL = "calendar.jia_ting_chu_xing_2"


def route_run(routes: dict, seen: list):
    def run(argv, input=None, timeout=60):
        seen.append(argv)
        p = payload_of(argv)
        key = (p.get("op"), p.get("entity_id"))
        return 0, json.dumps(routes[key]) + "\n", ""
    return run


def ha_event(uid, summary, start, end, description=""):
    return {"uid": uid, "summary": summary, "description": description,
            "start": {"dateTime": start} if "T" in start else {"date": start},
            "end": {"dateTime": end} if "T" in end else {"date": end}}


# ---------- grade / campus derivation (never hard-coded) ----------

def test_grade_for_date_boundary_is_september():
    # Fails if: grade hard-coded to Kindergarten, or the school-year boundary is not September
    assert S.grade_for_date(date(2026, 10, 20)) == "K"
    assert S.grade_for_date(date(2027, 8, 31)) == "K"      # still K on 2027-08-31
    assert S.grade_for_date(date(2027, 9, 1)) == "1"       # Grade 1 from Sept 2027
    assert S.grade_for_date(date(2028, 9, 15)) == "2"


def test_grade_for_date_out_of_known_range_raises():
    # Fails if: before enrollment / beyond the sequence a grade is silently returned instead of signalling the setting needs updating
    with pytest.raises(ValueError):
        S.grade_for_date(date(2025, 9, 1))
    with pytest.raises(ValueError):
        S.grade_for_date(date(2040, 9, 1))


def test_campus_for_grade_maps_elementary_middle_secondary():
    assert S.campus_for_grade("K") == "EC" and S.campus_for_grade("5") == "EC"
    assert S.campus_for_grade("6") == "MC" and S.campus_for_grade("8") == "MC"
    assert S.campus_for_grade("9") == "SC" and S.campus_for_grade("12") == "SC"
    with pytest.raises(ValueError):
        S.campus_for_grade("13")


# ---------- applies_to_campus / is_closure_event / covers ----------

def test_applies_to_campus_untagged_event_is_schoolwide():
    assert S.applies_to_campus({"summary": "Remembrance Day (no school)", "description": ""}, "EC")


def test_applies_to_campus_tagged_event_filters_by_campus():
    e = {"summary": "MC: Pro-D (no school)", "description": ""}
    assert not S.applies_to_campus(e, "EC")
    assert S.applies_to_campus(e, "MC")


def test_applies_to_campus_reads_description_too():
    e = {"summary": "No School on Oct 30", "description": "No School for EC, MC and SC."}
    assert S.applies_to_campus(e, "EC") and S.applies_to_campus(e, "SC")


def test_is_closure_event_keywords():
    # Fails if: an unrelated event (Grandparents Day) counts as a closure, or "break" / "no school" is missed
    assert S.is_closure_event({"summary": "Remembrance Day (no school)", "description": ""})
    assert S.is_closure_event({"summary": "Christmas Break", "description": ""})
    assert not S.is_closure_event({"summary": "MC Grandparents Day", "description": ""})


def test_is_closure_event_does_not_match_breakfast():
    # Fails if: CLOSURE_RE uses a bare `break` and matches non-closure words like Breakfast
    assert not S.is_closure_event({"summary": "Hot Breakfast Fundraiser", "description": ""})


# ---------- the two "unrecognized entry" checks behind the agent fallback ----------

def test_unrecognized_campus_marker_flags_unknown_prefix():
    # Fails if: known EC/MC/SC prefixes are flagged as unknown, or a genuinely new prefix is missed
    assert S.unrecognized_campus_marker({"summary": "EC: Pro-D (no school)"}) is None
    assert S.unrecognized_campus_marker({"summary": "WC: Winter Camp"}) == "WC"
    assert S.unrecognized_campus_marker({"summary": "MC Grandparents Day"}) is None   # no colon prefix


def test_possibly_closure_event_flags_unmatched_closure_wording():
    # Fails if: "no school" already matched by CLOSURE_RE is reported again as new wording,
    # or genuinely new wording (early dismissal) slips past this broader check
    assert not S.possibly_closure_event({"summary": "EC: Pro-D (no school)", "description": ""})
    assert S.possibly_closure_event({"summary": "EC: Early Dismissal at noon", "description": ""})
    assert not S.possibly_closure_event({"summary": "MC Grandparents Day", "description": ""})


def test_covers_all_day_end_is_exclusive():
    e = {"start": "2026-12-16", "end": "2027-01-06"}
    assert S.covers(e, date(2026, 12, 20)) and S.covers(e, date(2026, 12, 16))
    assert not S.covers(e, date(2027, 1, 6))   # Fails if: DTEND is treated as inclusive


def test_covers_single_day_event():
    e = {"start": "2026-10-30", "end": "2026-10-31"}
    assert S.covers(e, date(2026, 10, 30)) and not S.covers(e, date(2026, 10, 31))


# ---------- snapshot digest / diff / notify_worthy ----------

EC_CLOSURE = {"uid": "u1", "summary": "EC: Pro-D (no school)", "start": "2026-11-27", "end": "2026-11-28",
              "description": ""}
MC_CLOSURE = {"uid": "u2", "summary": "MC: Pro-D (no school)", "start": "2026-11-27", "end": "2026-11-28",
              "description": ""}
INFO_ONLY = {"uid": "u3", "summary": "MC Grandparents Day", "start": "2026-11-06", "end": "2026-11-07",
             "description": ""}


def test_diff_digests_classifies_added_removed_changed():
    old = S.events_digest([EC_CLOSURE, INFO_ONLY, MC_CLOSURE])
    moved = {**MC_CLOSURE, "start": "2026-11-28", "end": "2026-11-29"}
    new = S.events_digest([EC_CLOSURE, moved])
    diff = S.diff_digests(old, new)
    assert diff["added"] == [] and [e["uid"] for e in diff["removed"]] == ["u3"]
    assert [n["uid"] for _, n in diff["changed"]] == ["u2"]


def test_notify_worthy_filters_out_other_campus_and_non_closure():
    # Fails if: MC-only changes are pushed for Mia (EC), or Grandparents Day (no "no school") is pushed as a closure
    diff = {"added": [MC_CLOSURE, INFO_ONLY], "removed": [], "changed": []}
    worthy = S.notify_worthy(diff, "EC")
    assert S.notify_worthy_empty(worthy)
    diff2 = {"added": [EC_CLOSURE], "removed": [], "changed": []}
    worthy2 = S.notify_worthy(diff2, "EC")
    assert not S.notify_worthy_empty(worthy2) and worthy2["added"][0]["uid"] == "u1"


def test_calendar_snapshot_uses_400_day_window_not_the_62_day_cap():
    # Fails if: switched to calendar.events' days parameter (capped at 62 via execute()), missing Pro-D events in the 400-day window
    seen = []
    routes = {("calendar", SCHOOL_CAL): {"events": [ha_event("u1", "EC: Pro-D (no school)",
                                                                "2026-11-27", "2026-11-28")]}}
    out = S.calendar_snapshot({}, Ctx(route_run(routes, seen), now=_now))
    p = payload_of(seen[0])
    assert p["op"] == "calendar" and p["entity_id"] == SCHOOL_CAL
    assert out["count"] == 1 and out["events"][0]["uid"] == "u1"
    # the start~end span must clearly exceed the 62-day manual-query cap
    start = datetime.fromisoformat(p["start"])
    end = datetime.fromisoformat(p["end"])
    assert (end - start).days > 62


def test_calendar_published_for_school_year():
    events_list = [{"start": "2027-06-01"}, {"start": "2027-09-10"}]
    assert S.calendar_published_for_school_year(events_list, 2027)
    assert not S.calendar_published_for_school_year(events_list, 2028)


# ---------- day_status (fake executor-shaped ctx.run) ----------

def _now():
    return datetime(2026, 10, 20, 9, 0, tzinfo=timezone.utc).astimezone()


def test_day_status_open_by_default_when_no_closure_matches():
    seen = []
    routes = {
        ("calendar", SCHOOL_CAL): {"events": []},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00",
                                           "last_changed": "2026-10-17T03:17:02+00:00"}},
    }
    out = S.day_status({"date": date(2026, 10, 20)}, Ctx(route_run(routes, seen), now=_now))
    assert out["open"] is True and out["basis"] == [] and out["conflicts"] == []
    assert out["grade"] == "K" and out["campus"] == "EC"
    assert out["ha_entity_last_updated"] == "2026-10-17T03:17:02+00:00"


def test_day_status_closed_when_campus_matching_closure_covers_date():
    seen = []
    routes = {
        ("calendar", SCHOOL_CAL): {"events": [ha_event("u1", "Remembrance Day (no school)",
                                                         "2026-11-11", "2026-11-12")]},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
        ("calendar", FAMILY_CAL): {"events": []},
    }
    out = S.day_status({"date": date(2026, 11, 11)}, Ctx(route_run(routes, seen), now=_now))
    assert out["open"] is False and out["basis"] == ["Remembrance Day (no school)"]


def test_day_status_ignores_closure_for_other_campus():
    # Fails if: an MC-only Pro-D closure also closes Mia's day (EC)
    seen = []
    routes = {
        ("calendar", SCHOOL_CAL): {"events": [ha_event("u2", "MC: Pro-D (no school)",
                                                         "2026-11-27", "2026-11-28")]},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
    }
    out = S.day_status({"date": date(2026, 11, 27)}, Ctx(route_run(routes, seen), now=_now))
    assert out["open"] is True


def fake_judge(calls):
    def judge(**kw):
        calls.append(kw)
        return {"situation": kw["situation"], "judged": True, "verdict": "V(假判读)",
                "label": "agent 判读+依据", "attempts": "codex:ok"}
    return judge


def test_day_status_reports_conflict_with_family_calendar_not_pick_a_winner(monkeypatch):
    calls = []
    monkeypatch.setattr(S.CF, "judge", fake_judge(calls))
    seen = []
    routes = {
        ("calendar", SCHOOL_CAL): {"events": [ha_event("u1", "Remembrance Day (no school)",
                                                         "2026-11-11", "2026-11-12")]},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
        ("calendar", FAMILY_CAL): {"events": [
            {"summary": "接 Mia 放学", "start": {"dateTime": "2026-11-11T14:30:00-08:00"},
             "end": {"dateTime": "2026-11-11T15:00:00-08:00"}, "description": "安排：学校接人"}]},
    }
    out = S.day_status({"date": date(2026, 11, 11)}, Ctx(route_run(routes, seen), now=_now))
    assert out["open"] is False
    assert out["conflicts"] and out["conflicts"][0]["type"] == "family_calendar_assumes_school"
    assert out["conflicts"][0]["events"] == ["接 Mia 放学"]
    # Fails if: a source conflict does not trigger the agent fallback, or triggers it with the wrong situation
    assert len(calls) == 1 and "矛盾" in calls[0]["situation"]
    assert out["fallback"]["judged"] is True and out["fallback"]["label"] == "agent 判读+依据"


def test_day_status_unrecognized_campus_marker_triggers_fallback(monkeypatch):
    # Fails if: an unseen campus prefix (WC) is silently dropped instead of going to the agent
    calls = []
    monkeypatch.setattr(S.CF, "judge", fake_judge(calls))
    seen = []
    routes = {
        ("calendar", SCHOOL_CAL): {"events": [ha_event("u9", "WC: Winter Camp (no school)",
                                                         "2026-11-11", "2026-11-12")]},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
        ("calendar", FAMILY_CAL): {"events": []},
    }
    out = S.day_status({"date": date(2026, 11, 11)}, Ctx(route_run(routes, seen), now=_now))
    assert len(calls) == 1 and "WC" in calls[0]["situation"]
    assert out["fallback"]["judged"] is True


def test_day_status_judge_today_is_run_date_not_queried_date(monkeypatch):
    # Fails if: judge() gets the queried date d as today instead of the actual run day -- repeated failures for the
    # same future date would lock the request_id and Bark would never send again; today must follow the run day.
    calls = []
    monkeypatch.setattr(S.CF, "judge", fake_judge(calls))
    routes = {
        ("calendar", SCHOOL_CAL): {"events": [ha_event("u9", "WC: Winter Camp (no school)",
                                                         "2026-11-11", "2026-11-12")]},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
        ("calendar", FAMILY_CAL): {"events": []},
    }
    S.day_status({"date": date(2026, 11, 11)}, Ctx(route_run(routes, []), now=_now))
    assert calls[0]["today"] == date(2026, 10, 20)   # actual run day (_now()), not the queried 2026-11-11


def test_day_status_unrecognized_marker_is_not_counted_as_applying_to_mia(monkeypatch):
    # Fails if: an unrecognized campus prefix is treated as "untagged = whole school" -- the unknown WC tag must not
    # close the day, since the code itself cannot read it.
    calls = []
    monkeypatch.setattr(S.CF, "judge", fake_judge(calls))
    routes = {
        ("calendar", SCHOOL_CAL): {"events": [ha_event("u9", "WC: Winter Camp (no school)",
                                                         "2026-11-11", "2026-11-12")]},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
    }
    out = S.day_status({"date": date(2026, 11, 11)}, Ctx(route_run(routes, []), now=_now))
    assert out["open"] is True and out["basis"] == []   # an unreadable tag must not close the day
    assert len(calls) == 1 and "WC" in calls[0]["situation"]   # but the uncertainty still goes to the agent


def test_day_status_unknown_marker_takes_priority_and_only_asks_once(monkeypatch):
    # Fails if: both "unrecognized entry" and "source conflict" hit in one day_status and the agent is asked twice.
    # A known Remembrance Day closure drives the conflict (the WC event itself must not close the day, see above).
    calls = []
    monkeypatch.setattr(S.CF, "judge", fake_judge(calls))
    seen = []
    routes = {
        ("calendar", SCHOOL_CAL): {"events": [
            ha_event("u1", "Remembrance Day (no school)", "2026-11-11", "2026-11-12"),
            ha_event("u9", "WC: Winter Camp", "2026-11-11", "2026-11-12"),
        ]},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
        ("calendar", FAMILY_CAL): {"events": [
            {"summary": "接 Mia 放学", "start": {"dateTime": "2026-11-11T14:30:00-08:00"},
             "end": {"dateTime": "2026-11-11T15:00:00-08:00"}, "description": "安排：学校接人"}]},
    }
    out = S.day_status({"date": date(2026, 11, 11)}, Ctx(route_run(routes, seen), now=_now))
    assert out["open"] is False and out["conflicts"]     # the known Remembrance Day closure still closes and reports the conflict
    assert len(calls) == 1 and "WC" in calls[0]["situation"]   # asked only once, about the unknown tag rather than the conflict


def test_day_status_reuses_time_drift_fallback_from_events_without_asking_twice(monkeypatch):
    # Fails if: events() already asked the agent about time drift and day_status asks again (or drops that verdict)
    calls = []
    monkeypatch.setattr(S.CF, "judge", fake_judge(calls))   # school.CF and calendar.CF are the same module object
    seen = []
    routes = {
        ("calendar", SCHOOL_CAL): {"events": [
            ha_event("u5", "钢琴课", "2026-10-17T17:15:00-07:00", "2026-10-17T18:00:00-07:00"),
            ha_event("u5", "钢琴课", "2026-11-07T18:15:00-08:00", "2026-11-07T19:00:00-08:00"),
        ]},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
    }
    out = S.day_status({"date": date(2026, 10, 20)}, Ctx(route_run(routes, seen), now=_now))
    assert len(calls) == 1   # only events()'s own call; day_status did not ask again
    assert out["fallback"]["judged"] is True


def test_day_status_no_fallback_when_nothing_unusual():
    # Fails if: the normal case carries an empty / extra fallback field
    seen = []
    routes = {
        ("calendar", SCHOOL_CAL): {"events": []},
        ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
    }
    out = S.day_status({"date": date(2026, 10, 20)}, Ctx(route_run(routes, seen), now=_now))
    assert "fallback" not in out


def test_day_status_propagates_ha_failure(monkeypatch):
    # Fails if: an HA read failure is swallowed as "school day"; the agent fallback only adds a diagnosis and still fails
    calls = []
    monkeypatch.setattr(CAL.CF, "judge", fake_judge(calls))
    with pytest.raises(BeforeEffectError):
        S.day_status({"date": date(2026, 10, 20)}, Ctx(lambda *a, **k: (255, "", "Connection refused"), now=_now))
    assert len(calls) == 1 and "拉不到" in calls[0]["situation"]


def _weekend_routes(events_on_day):
    return {("calendar", SCHOOL_CAL): {"events": events_on_day},
            ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-10-17T03:17:02+00:00"}},
            ("calendar", FAMILY_CAL): {"events": []}}


@pytest.mark.parametrize("day", [date(2026, 10, 31), date(2026, 11, 1)])
def test_day_status_weekend_is_not_school_by_default(day):
    # Fails if: Saturday / Sunday returns open=true just because the calendar lists no closure
    out = S.day_status({"date": day}, Ctx(route_run(_weekend_routes([]), []), now=_now))
    assert out["open"] is False and out["weekend"] is True and out["basis"] == [S.WEEKEND_BASIS]


def test_day_status_weekend_open_when_calendar_says_makeup_day():
    # Fails if: an explicit Saturday make-up day is still judged no-school (exception ignored)
    ev = ha_event("u9", "Make-up School Day", "2026-10-31", "2026-11-01")
    out = S.day_status({"date": date(2026, 10, 31)}, Ctx(route_run(_weekend_routes([ev]), []), now=_now))
    assert out["open"] is True


# ---------- day windows use the local day, not the ctx machine timezone (server is UTC) ----------

def _utc_now():
    return datetime(2026, 11, 7, 20, 0, tzinfo=timezone.utc)   # machine is UTC; local 12:00


def test_events_window_is_local_day_even_when_machine_is_utc():
    # Fails if: the window falls back to ctx.now().tzinfo (UTC day) -> local 17:15 / 23:59 events land on the next
    # UTC day and are missed (expected values computed with ZoneInfo, independent of local DST rules)
    from zoneinfo import ZoneInfo
    van = ZoneInfo("America/Vancouver")
    seen = []
    CAL.events({"calendar": "family", "start": date(2026, 11, 7), "days": 1},
               Ctx(route_run({("calendar", FAMILY_CAL): {"events": []}}, seen), now=_utc_now))
    p = payload_of(seen[0])
    lo, hi = datetime.fromisoformat(p["start"]), datetime.fromisoformat(p["end"])
    for hh, mm in ((0, 0), (11, 40), (17, 15), (23, 59)):
        assert lo <= datetime(2026, 11, 7, hh, mm, tzinfo=van) < hi
    assert not lo <= datetime(2026, 11, 6, 23, 59, tzinfo=van)
    assert not datetime(2026, 11, 8, 0, 0, tzinfo=van) < hi


@pytest.mark.parametrize("day,hours", [(date(2026, 11, 1), 25), (date(2027, 3, 14), 23), (date(2026, 11, 2), 24)])
def test_events_window_dst_days_are_local_24h_boundaries(monkeypatch, day, hours):
    # Fails if: the window uses start + fixed 24h UTC or UTC day cuts -> on fall-back (11-01) / spring-forward days it is
    # an hour short / long, missing trailing events or pulling in neighbours. LA (same DST rules) pins the rule.
    from zoneinfo import ZoneInfo
    monkeypatch.setattr(CAL, "home_tz", lambda: ZoneInfo("America/Los_Angeles"))
    seen = []
    CAL.events({"calendar": "family", "start": day, "days": 1},
               Ctx(route_run({("calendar", FAMILY_CAL): {"events": []}}, seen), now=_utc_now))
    p = payload_of(seen[0])
    lo, hi = datetime.fromisoformat(p["start"]), datetime.fromisoformat(p["end"])
    assert (hi - lo).total_seconds() == hours * 3600
    assert lo.hour == 0 and hi.hour == 0 and lo.utcoffset() is not None
