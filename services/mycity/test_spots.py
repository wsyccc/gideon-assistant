# -*- coding: utf-8 -*-
"""MyCity spot alerts (spots.py): subscription input, spots read from the public course page, full -> spot open alerts once, auto-unsubscribe on close. No network.
Family-facing strings asserted below are Chinese by design."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from services.mycity import spots as P

EID = "6b1f5c2e-0a4d-4c55-9a3e-1f2e3d4c5b6a"
OTHER = "0d9c8b7a-6f5e-4d3c-2b1a-0f9e8d7c6b5a"
NOW = 1_796_000_000.0            # around 2026-11


def course(eid=EID, **kw):
    o = {"CourseId": "00575554", "EventId": eid, "EventName": "HIP HOP - PRESCHOOLERS", "SpotsLeft": 0, "IsFull": True,
         "Spots": "FULL - Waitlist Available", "IsRegistrationClosed": False, "RegistrationEndDateUtc": "2027-03-01T08:00:00Z",
         "EndDateWithOffset": "2027-03-09T16:45:00-08:00", "Location": "Southside Community Hall",
         "EventTimeDescription": "Tue 04:00 PM - 04:45 PM", "EventDates": "12-Jan-2027 - 09-Mar-2027"}
    o.update(kw)
    return o


def page(*objs):
    # Live shape: a one-line JS call with the course JSON as its argument; other {"..."} fragments precede it
    pre = '<script>var cfg = {"theme": "x", "n": 1};</script>'
    return pre + "".join(f'<script>BookMe4.init({json.dumps(o)}, "en");</script>' for o in objs)


def test_event_id_of_accepts_link_guid_and_known_number():
    # Regression: links to other hosts accepted / course numbers not among enrolled courses guessed
    assert P.event_id_of(P.url_of(EID.upper())) == EID
    assert P.event_id_of(f"https://{P.PM_HOST}/Customers/BookMe4LandingPages/CoursesLandingPage?courseId={EID}&a=1") == EID
    assert P.event_id_of(EID.upper()) == EID
    assert P.event_id_of("00575554", {"00575554": EID}) == EID
    for bad, known in ((f"https://evil.example.com/x?courseId={EID}", None), ("00575554", {}),
                       (f"https://{P.PM_HOST}/x?q=1", None), ("hip hop", None), ("http://" + P.PM_HOST + "/x?courseId=" + EID, None)):
        with pytest.raises(P.SpotError) as e:
            P.event_id_of(bad, known)
        assert e.value.kind == "input"


def test_parse_reads_the_matching_course_only():
    # Regression: picks the other course when the page has two / unreadable page does not error (treated as no spots, never alerts)
    info = P.parse(page(course(OTHER, SpotsLeft=7, IsFull=False), course()), EID)
    assert (info["no"], info["spots_left"], info["full"], info["closed"]) == ("00575554", 0, True, False)
    assert info["name"] == "HIP HOP - PRESCHOOLERS" and info["time"].startswith("Tue")
    with pytest.raises(P.SpotError) as e:
        P.parse(page(course(OTHER)), EID)
    assert e.value.kind == "format"
    with pytest.raises(P.SpotError):
        P.parse("<html>maintenance</html>", EID)
    assert P.parse(page(course(SpotsLeft="3")), EID)["spots_left"] == 0           # spots unreadable but marked full: treat as full
    with pytest.raises(P.SpotError) as e:                                         # spots unreadable and not marked full: treat as not read (never as full)
        P.parse(page(course(SpotsLeft="3", IsFull=False)), EID)
    assert e.value.kind == "format"


def test_full_flag_wins_over_positive_spots():
    # Regression: page marked full with positive spots false-alerts "spot open"
    info = P.parse(page(course(SpotsLeft=2, IsFull=True)), EID)
    assert not P.has_room(info)
    s, line, _ = P.step({"id": EID, "armed": True}, info, None, NOW)
    assert line == "" and s["armed"] is True and info["spots_left"] == 0      # list must never show "2 left"


def test_negative_spots_deep_json_and_odd_link_do_not_crash_or_mislead():
    # Regression: negative spots treated as full (repeat alert after recovery) / deeply nested fragment RecursionError crashes the run / malformed URL raises a traceback
    with pytest.raises(P.SpotError):
        P.parse(page(course(SpotsLeft=-1, IsFull=False)), EID)
    deep = '<script>x({"a":' + '[' * 200000 + ']' * 200000 + '})</script>'          # exceeds the decoder recursion limit (RecursionError)
    assert P.parse(deep + page(course(SpotsLeft=2, IsFull=False)), EID)["spots_left"] == 2
    with pytest.raises(P.SpotError) as e:
        P.event_id_of(f"https://[{P.PM_HOST}/x?courseId={EID}")
    assert e.value.kind == "input"


@pytest.mark.parametrize("bad", [{"IsRegistrationClosed": "Y"}, {"IsFull": 1}, {"RegistrationEndDateUtc": "next Friday"},
                                 {"EndDateWithOffset": "2026-13-45"}])
def test_unreadable_closed_flag_or_deadline_is_not_open(bad):
    # Regression: unreadable "registration closed" / deadline treated as open -> "spot open" for a closed course with positive spots
    with pytest.raises(P.SpotError):
        P.parse(page(course(SpotsLeft=3, **bad)), EID)
    assert P.parse(page(course(SpotsLeft=3, IsRegistrationClosed="false")), EID)["closed"] is False


def test_end_time_with_microseconds_still_parsed():
    # Regression: end time with microseconds and timezone truncated -> unreadable, keeps watching after the course ended
    info = P.parse(page(course(EndDateWithOffset="2026-02-01T10:00:00.1234567-08:00", RegistrationEndDateUtc="")), EID)
    assert P.over(info, NOW) == "课已经结束了"


def test_step_alerts_once_when_room_opens_and_rearms_when_full():
    # Regression: alert every run while open / not re-armed when full again (next opening missed) / no alert when open right at subscription
    sub = {"id": EID, "armed": True}
    full = P.parse(page(course()), EID)
    room = P.parse(page(course(SpotsLeft=2, IsFull=False, Spots="2 spots left")), EID)
    s, line, alert = P.step(sub, full, None, NOW)
    assert (line, alert, s["armed"]) == ("", "", True)
    s, line, _ = P.step(s, room, None, NOW)
    assert line.startswith("有空位了:HIP HOP") and "剩 2 个名额" in line and s["armed"] is False
    s, line, _ = P.step(s, room, None, NOW)
    assert line == ""
    s, line, _ = P.step(s, full, None, NOW)
    assert line == "" and s["armed"] is True
    s, line, _ = P.step(s, room, None, NOW)
    assert line.startswith("有空位了")


def test_step_unsubscribes_when_closed_or_over():
    # Regression: keeps watching after registration closed / course ended (and false-alerts "spot open" when SpotsLeft>0 after the deadline)
    for kw in ({"IsRegistrationClosed": True, "SpotsLeft": 3}, {"RegistrationEndDateUtc": "2026-01-01T00:00:00Z", "SpotsLeft": 3},
               {"EndDateWithOffset": "2026-02-01T10:00:00-08:00"}):
        s, line, _ = P.step({"id": EID, "armed": True}, P.parse(page(course(**kw)), EID), None, NOW)
        assert s is None and "不再帮你盯了" in line and "有空位" not in line


def test_step_fail_alert_once_at_threshold():
    # Regression: alert every run when the page is unreadable / never alerts / subscription lost on failure
    s = {"id": EID, "name": "Hip Hop", "armed": True}
    alerts = []
    for _ in range(P.FAIL_ALERT + 2):
        s, line, alert = P.step(s, None, P.SpotError("x", "format"), NOW)
        assert s is not None and line == ""
        alerts.append(alert)
    assert sum(1 for a in alerts if a) == 1 and alerts[P.FAIL_ALERT - 1]
    s, _, _ = P.step(s, P.parse(page(course()), EID), None, NOW)
    assert s["fails"] == 0


def test_fetch_refuses_non_guid_without_network():
    # Regression: arbitrary strings spliced into the request URL
    with pytest.raises(P.SpotError) as e:
        P.fetch("../../etc")
    assert e.value.kind == "input"
