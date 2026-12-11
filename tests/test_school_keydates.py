# -*- coding: utf-8 -*-
"""School newsletter Upcoming Key Dates -> calendar-shaped events: code parsing, newer issues override older ones,
Early Learning entries do not apply; school.day_status recognizes the winter break from newsletters. Fake cache, no NAS."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

from gideon.connectors import school as S
from gideon.connectors import school_keydates as KD
from tests.test_connectors import Ctx
from tests.test_school import FAMILY_CAL, SCHOOL_CAL, route_run

NOV10 = """Not displaying correctly? (https://out.smore.com/x) View in browser
Upcoming Key Dates❗
Wearing Poppy and Moment of Silence - Tuesday Nov 10th
Remembrance Day - Wed, November 11th (no school)
EC Pro D Day - Fri, November 27th (no school)
Early Learning - Mon, November 30th (no school)
Grandparents Day and Christmas Matinee - Thurs, December 10th (1:00pm)
EC Christmas Concert - Fri, December 11th (7:00pm, Riverton Community Church)
Christmas Break - Wed, December 16th to January 5th
First Day Back to School - Wed, January 6th
Why We Remember
On Tuesday November 10 our campus - Nov 12th
"""
OCT28 = """Upcoming Key Dates❗
EC Book Fair - Mon to Fri, October 26th to 30th (3:00–4:00pm)
EC Parent Teacher Conferences - Fri, October 30th (no school K–Grade 5)
Pro D Day - Fri, November 27th (no school K–Grade 5)
Christmas Break - Wed, December 16th to January 4th
Closely Noticing
"""


def test_parse_key_dates_formats_and_year_rollover():
    # Regression: "Mon to Fri, October 26th to 30th" / "Tuesday Nov 10th" / cross-year "December 16th to January 5th"
    # misparsed; body dates after the first non-date line (Why We Remember … Nov 12th) taken as key dates.
    got = {x["title"]: (x["start"], x["end"], x["note"]) for x in KD.parse_key_dates(NOV10, date(2026, 11, 10))}
    assert got["Christmas Break"] == (date(2026, 12, 16), date(2027, 1, 5), "")
    assert got["Wearing Poppy and Moment of Silence"][0] == date(2026, 11, 10)
    assert got["Remembrance Day"] == (date(2026, 11, 11), date(2026, 11, 11), "no school")
    assert got["First Day Back to School"][0] == date(2027, 1, 6)
    assert "On Tuesday November 10 our campus" not in got and len(got) == 8
    oct = KD.parse_key_dates(OCT28, date(2026, 10, 28))
    assert (oct[0]["start"], oct[0]["end"]) == (date(2026, 10, 26), date(2026, 10, 30))
    assert KD.parse_key_dates("Remembrance Day - Wed, November 11th (no school)", date(2026, 11, 10)) == []   # no header -> nothing


def test_newer_issue_supersedes_older_and_el_skipped():
    # Regression: older issue's break end (01-04) used although the newer issue says 01-05; older entries outside the
    # newer range (10-30 closure) dropped; Early Learning closures counted; duplicated prefix ("EC: EC Pro D Day").
    rows = [{"title": "EXS EC Newsletter - October 28, 2026", "published_day": "2026-10-28", "ext_id": "o", "body": OCT28},
            {"title": "EC News - Nov 10, 2026", "published_day": "2026-11-10", "ext_id": "n", "body": NOV10},
            {"title": "Superintendent's Newsletter - Oct 30, 2026", "published_day": "2026-10-30", "ext_id": "s", "body": OCT28}]
    ev = KD.events_from_newsletters(rows, "EC")
    breaks = [e for e in ev if "Christmas Break" in e["summary"]]
    assert [(e["start"], e["end"]) for e in breaks] == [("2026-12-16", "2027-01-06")]
    assert "EC: Parent Teacher Conferences (no school K–Grade 5)" in [e["summary"] for e in ev]
    assert not [e for e in ev if "Early Learning" in e["summary"]]
    assert "EC: Pro D Day (no school)" in [e["summary"] for e in ev]
    closed = [d for d in (date(2026, 12, 17), date(2027, 1, 5), date(2027, 1, 6), date(2026, 11, 30))
              if S.closure_basis(ev, d, "EC")]
    assert closed == [date(2026, 12, 17), date(2027, 1, 5)]


class FakeCache:
    def __init__(self, rows):
        self.rows = rows

    def titled(self, source, words, *, since=None):
        return [r for r in self.rows if r["published_day"] >= since.isoformat()
                and all(w.lower() in r["title"].lower() for w in words)]


def test_load_reads_full_body_and_survives_cache_errors():
    # Regression: truncated search body (key dates after 2500 chars lost) / a store error broke the whole calendar verdict
    c = FakeCache([{"title": "EC News - Nov 10, 2026", "published_day": "2026-11-10", "ext_id": "n", "body": NOV10}])
    assert any("Christmas Break" in e["summary"] for e in KD.load(date(2026, 11, 11), "EC", cache=c))

    class Boom:
        def titled(self, *a, **k):
            raise RuntimeError("db down")
    assert KD.load(date(2026, 11, 11), "EC", cache=Boom()) == []
    try:                                                          # reconciliation fetch: unreadable = "unknown", not "none"
        KD.fetch(date(2026, 11, 11), "EC", cache=Boom())
        raise AssertionError("expected Unavailable")
    except KD.Unavailable:
        pass


def test_day_status_closed_in_newsletter_winter_break(monkeypatch):
    # Regression: with winter break missing from the HA calendar, school.day_status returned open=True on 12-17
    news = KD.events_from_newsletters([{"title": "EC News - Nov 10, 2026", "published_day": "2026-11-10", "ext_id": "n",
                                        "body": NOV10}], "EC")
    monkeypatch.setattr(KD, "load", lambda today, campus, cache=None: news)
    routes = {("calendar", SCHOOL_CAL): {"events": []}, ("calendar", FAMILY_CAL): {"events": []},
              ("state", SCHOOL_CAL): {"state": {"last_updated": "2026-11-10T03:17:02+00:00"}}}
    ctx = Ctx(route_run(routes, []), now=lambda: datetime(2026, 11, 11, 18, tzinfo=timezone.utc).astimezone())
    out = S.day_status({"date": date(2026, 12, 17)}, ctx)
    assert out["open"] is False and out["basis"] == ["EC: Christmas Break"] and "学校通讯" in out["source"]
    assert S.day_status({"date": date(2026, 12, 10)}, ctx)["open"] is True
    json.dumps(out)


def test_older_issue_tail_outside_newer_span_is_kept():
    # Regression: an older break overlapping the newer range by one day was dropped entirely -> its tail outside the
    # newer range became school days
    old = """Upcoming Key Dates
Spring Break - Mon, March 15th to March 26th
Next
"""
    new = """Upcoming Key Dates
Report Cards - Mon, March 1st
Pro D - Tues, March 16th (no school)
Next
"""
    ev = KD.events_from_newsletters([{"title": "EC News - Feb 1", "published_day": "2027-02-01", "ext_id": "o", "body": old},
                                     {"title": "EC News - Feb 20", "published_day": "2027-02-20", "ext_id": "n", "body": new}], "EC")
    closed = [d for d in (date(2027, 3, 15), date(2027, 3, 16), date(2027, 3, 17), date(2027, 3, 26))
              if S.closure_basis(ev, d, "EC")]
    assert closed == [date(2027, 3, 16), date(2027, 3, 17), date(2027, 3, 26)]   # 03-15 is inside the newer range with no closure listed -> newer wins


def test_unrecognized_middle_line_skipped_later_closures_kept():
    # Regression: one unrecognized line ("13/11", "February 30th") stopped parsing -> later break / Pro-D silently lost;
    # or unrecognized lines were not reported (reconciliation unaware of incompleteness); or body dates after a subheading
    # were taken as key dates.
    body = """Upcoming Key Dates
Remembrance Day - Wed, November 11th (no school)
EC Hero Day ~ 13/11 (dress up)
Pizza Day - Mon, February 30th
EC Pro D Day - Fri, November 27th (no school)
Christmas Break - Wed, December 16th to January 5th
Why We Remember
On Tuesday November 10 our campus - Nov 12th
"""
    got, bad = KD.parse_section(body, date(2026, 11, 10))
    assert [x["title"] for x in got] == ["Remembrance Day", "EC Pro D Day", "Christmas Break"]
    assert bad == ["EC Hero Day ~ 13/11 (dress up)", "Pizza Day - Mon, February 30th"]
    assert KD.parse_section(NOV10, date(2026, 11, 10))[1] == []          # real-shaped 11-10 issue: fully parsed, complete
    assert KD.parse_section(OCT28, date(2026, 10, 28))[1] == []
    ev, inc = KD.newsletter_events([{"title": "EC News - Nov 10, 2026", "published_day": "2026-11-10", "ext_id": "n",
                                     "body": body}], "EC")
    assert S.closure_basis(ev, date(2026, 12, 17), "EC") and S.closure_basis(ev, date(2026, 11, 27), "EC")
    assert all(e.get("partial") for e in ev)
    assert inc == [{"title": "EC News - Nov 10, 2026", "published": "2026-11-10", "ext_id": "n",
                    "lines": ["EC Hero Day ~ 13/11 (dress up)", "Pizza Day - Mon, February 30th"]}]


def test_incomplete_newer_issue_does_not_trim_older():
    # Regression: an incomplete newer issue still trimmed older entries in its range -> the closure behind its unrecognized
    # line became a school day
    old = """Upcoming Key Dates
Spring Break - Mon, March 15th to March 26th
Next
"""
    new = """Upcoming Key Dates
Report Cards - Mon, March 1st
Spring Break ~ 15/3 to 26/3
Pro D - Tues, March 30th (no school)
Next
"""
    ev, inc = KD.newsletter_events([{"title": "EC News - Feb 1", "published_day": "2027-02-01", "ext_id": "o", "body": old},
                                    {"title": "EC News - Feb 20", "published_day": "2027-02-20", "ext_id": "n", "body": new}],
                                   "EC")
    assert [x["ext_id"] for x in inc] == ["n"]
    assert S.closure_basis(ev, date(2027, 3, 16), "EC") and S.closure_basis(ev, date(2027, 3, 30), "EC")


def _rows(*bodies):
    return [{"title": f"EC News - {pub}", "published_day": pub, "ext_id": pub, "body": b} for pub, b in bodies]


def test_incomplete_newer_issue_does_not_shadow_older_same_title():
    # Regression: an incomplete newer issue still recorded its titles as seen -> an older, longer same-name closure was dropped
    old = "Upcoming Key Dates\nSpring Break - Mon, March 15th to March 26th\nNext\n"
    new = "Upcoming Key Dates\nSpring Break - Mon, March 15th\nArt Show ~ 18/3\nNext\n"
    ev, inc = KD.newsletter_events(_rows(("2027-02-01", old), ("2027-02-20", new)), "EC")
    assert inc and S.closure_basis(ev, date(2027, 3, 24), "EC")


def test_older_incomplete_issue_superseded_by_newer_full_issue_not_reported():
    # Regression: an older unrecognized line covered by a newer complete issue was still reported -> withdrawals frozen
    # for months within LOOKBACK. Also: a shorter newer issue (or a trailing line with no upper bound) was treated as
    # covering it -> not frozen.
    odd = "Upcoming Key Dates\nArt Show ~ 18/11\nPro D - Fri, November 27th (no school)\nNext\n"   # unrecognized line spans 10-28..11-27
    full = "Upcoming Key Dates\nRemembrance Day - Wed, November 11th (no school)\nPro D - Fri, November 27th (no school)\nNext\n"
    assert KD.newsletter_events(_rows(("2026-10-28", odd), ("2026-11-10", full)), "EC", date(2026, 11, 12))[1] == []
    # no today: [10-28, 11-11) not covered by the newer issue -> still reported (start is compared too)
    assert KD.newsletter_events(_rows(("2026-10-28", odd), ("2026-11-10", full)), "EC")[1]
    assert [x["ext_id"] for x in KD.newsletter_events(_rows(("2026-10-28", full), ("2026-11-10", odd)), "EC")[1]] \
        == ["2026-11-10"]                                                 # newer issue incomplete: still reported
    short = "Upcoming Key Dates\nRemembrance Day - Wed, November 11th (no school)\nNext\n"
    assert KD.newsletter_events(_rows(("2026-10-28", odd), ("2026-11-10", short)), "EC")[1]          # newer only reaches 11-11
    tail = "Upcoming Key Dates\nPro D - Fri, November 27th (no school)\nArt Show ~ 18/12\nNext\n"  # last line has no upper bound
    assert KD.newsletter_events(_rows(("2026-10-28", tail), ("2026-11-10", full)), "EC")[1]
    only_bad = "Upcoming Key Dates\nArt Show ~ 18/11\nNext\n"            # nothing parsed still counts as incomplete
    assert KD.newsletter_events(_rows(("2026-11-10", only_bad)), "EC")[1][0]["lines"] == ["Art Show ~ 18/11"]


def test_older_bad_line_needs_newer_full_issues_to_cover_its_start():
    # Regression: only the end was compared — an older unrecognized line in 11-11..12-04, newer complete issue lists only
    # the break (12-16..01-05); 12-04 <= 01-05 was treated as covered, so a November closure would become a school day.
    old = ("Upcoming Key Dates\nRemembrance Day - Wed, November 11th (no school)\nArt Show ~ 18/11\n"
           "Pro D - Fri, December 4th (no school)\nNext\n")
    xmas = "Upcoming Key Dates\nChristmas Break - Wed, December 16th to January 5th\nNext\n"
    today = date(2026, 11, 12)
    inc = KD.newsletter_events(_rows(("2026-10-28", old), ("2026-11-10", xmas)), "EC", today)[1]
    assert [x["ext_id"] for x in inc] == ["2026-10-28"]
    # two newer complete issues contiguously cover [11-12, 12-04] -> covered; a one-day gap (12-01) -> still reported
    a = "Upcoming Key Dates\nRemembrance Day - Wed, November 11th\nPro D - Mon, November 30th\nNext\n"
    b = "Upcoming Key Dates\nAdvent - Tues, December 1st\nPro D - Fri, December 4th (no school)\nNext\n"
    gap = "Upcoming Key Dates\nAdvent - Wed, December 2nd\nPro D - Fri, December 4th (no school)\nNext\n"
    assert KD.newsletter_events(_rows(("2026-10-28", old), ("2026-11-05", a), ("2026-11-10", b)), "EC", today)[1] == []
    assert KD.newsletter_events(_rows(("2026-10-28", old), ("2026-11-05", a), ("2026-11-10", gap)), "EC", today)[1]
    # line entirely before today (reconciliation only withdraws from today) -> ignored; fetch_issues passes today
    assert KD.newsletter_events(_rows(("2026-10-28", old), ("2026-11-10", xmas)), "EC", date(2026, 12, 5))[1] == []
    c = FakeCache([{"title": f"EC News - {d}", "published_day": d, "ext_id": d, "body": x}
                   for d, x in (("2026-10-28", old), ("2026-11-10", xmas))])
    assert KD.fetch_issues(date(2026, 12, 5), "EC", cache=c)[1] == []
    assert KD.fetch_issues(today, "EC", cache=c)[1]


def test_older_bad_range_line_crossing_next_item_has_no_upper_bound():
    # Regression: an unrecognized break spanning past the next item's start (16/12 to 5/1, next item 12-18) got upper
    # bound 12-18 -> a newer issue covering up to 12-18 counted as covering it and 12-19..01-05 became school days.
    old = ("Upcoming Key Dates\nRemembrance Day - Wed, November 11th\nChristmas Break ~ 16/12 to 5/1\n"
           "Staff Party - Fri, December 18th\nNext\n")
    new = "Upcoming Key Dates\nRemembrance Day - Wed, November 11th\nStaff Party - Fri, December 18th\nNext\n"
    inc = KD.newsletter_events(_rows(("2026-10-28", old), ("2026-11-10", new)), "EC", date(2026, 11, 12))[1]
    assert [x["ext_id"] for x in inc] == ["2026-10-28"]
    # a single day (13/11; a clock time is not a second day) keeps its upper bound -> contiguous coverage counts
    one = ("Upcoming Key Dates\nRemembrance Day - Wed, November 11th\nConcert ~ 11/12 (3:00–4:00pm)\n"
           "Staff Party - Fri, December 18th\nNext\n")
    assert KD.newsletter_events(_rows(("2026-10-28", one), ("2026-11-10", new)), "EC", date(2026, 11, 12))[1] == []
    for line, want in [("Spring Break ~ 15/3 to 26/3", True), ("Winter Break ~ Dec 16 – Jan 5", True),
                       ("Book Fair - Mon to Fri, Oct 26", True), ("Closed 2026-12-15 to 2026-12-18", True),
                       ("Break ~ 16/12 - 5/1", True), ("Art Show ~ 18/11", False), ("School Closed - 2026-12-15", False),
                       ("Back to School Night ~ 6/1", False), ("Grandparents ~ 10/12 (1:00pm)", False),
                       # open-ended range / multi-day event with one date is also a range
                       ("School closed from November 20 onwards", True), ("Spirit Week ~ 13/11", True),
                       ("Winter Break begins 16/12", True), ("School closed from 3pm November 20", True),
                       ("School closed 16 December (reopens January)", True)]:
        assert KD._rangeish(line) is want, line
    # Regression: unsorted items (previous 12-10 in the future, next 11-05 past) -> lo > hi is undecidable; must not be
    # treated as "entirely past" and unfrozen
    unsorted = ("Upcoming Key Dates\nConcert - Thurs, December 10th\nArt Show ~ 18/11\n"
                "Picture Day - Thurs, November 5th\nNext\n")
    full = "Upcoming Key Dates\nPicture Day - Thurs, November 5th\nConcert - Thurs, December 10th\nNext\n"
    assert KD.newsletter_events(_rows(("2026-10-28", unsorted), ("2026-11-10", full)), "EC", date(2026, 11, 12))[1]
    # Regression: the line itself says 12-30 ("Closure on December 30", unparsed for lack of " - ") between 11-13 / 11-20 ->
    # sort-based range [11-13, 11-20] got unfrozen by November coverage; days readable from the line must be merged
    # (both readings of 13/11 count).
    odd = ("Upcoming Key Dates\nHero Day - Fri, November 13th\nClosure on December 30\nPro D - Fri, November 20th\nNext\n")
    nov = "Upcoming Key Dates\nHero Day - Fri, November 13th\nPro D - Fri, November 20th\nNext\n"
    long = "Upcoming Key Dates\nHero Day - Fri, November 13th\nNew Year - Thurs, December 31st\nNext\n"
    assert KD.newsletter_events(_rows(("2026-10-28", odd), ("2026-11-10", nov)), "EC", date(2026, 11, 12))[1]
    assert KD.newsletter_events(_rows(("2026-10-28", odd), ("2026-11-10", long)), "EC", date(2026, 11, 12))[1] == []
    assert KD._line_dates("Art ~ 3/12", date(2026, 11, 10)) == [date(2026, 12, 3), date(2027, 3, 12)]
    assert KD._line_dates("Pizza Day - Mon, February 30th", date(2026, 11, 10)) == []
    assert KD._line_dates("Closed - 2026-12-15", date(2026, 11, 10)) == [date(2026, 12, 15)]
    assert KD._line_dates("Closed ~ 13/01/2028", date(2026, 11, 10)) == [date(2028, 1, 13)]     # explicit year is used
    assert KD._line_dates("Closed ~ 13/01/28", date(2026, 11, 10)) == [date(2028, 1, 13)]
    assert KD._line_dates("Leap Day Closure on February 29", date(2027, 11, 10)) == [date(2028, 2, 29)]   # next year's leap day


def test_iso_date_line_counts_as_unrecognized():
    # Regression: an ISO-date line like "School Closed - 2026-12-15" ended the list, was not flagged incomplete, and later
    # closures were lost
    body = "Upcoming Key Dates\nSchool Closed - 2026-12-15\nChristmas Break - Wed, December 16th to January 5th\nNext\n"
    got, bad = KD.parse_section(body, date(2026, 11, 10))
    assert bad == ["School Closed - 2026-12-15"] and [x["title"] for x in got] == ["Christmas Break"]


def test_fetch_finds_old_newsletter_behind_many_announcements(pgdb):
    # Regression: fetching the latest 60 EXS rows then filtering missed the 11-10 issue after 80 ordinary announcements
    # while reporting success; or the title prefilter dropped EC newsletters / the body was truncated (Key Dates after
    # 2500 chars).
    from gideon.connectors import school_cache as SC
    from gideon.dev import backlogdb as BD
    c, name = pgdb
    assert BD.migrate(c.pg("gideon_admin", name), execute=True)[1] == []
    ca = SC.Cache(c.pg("gideon_rw", name), "gideon", None)

    def row(ext, title, body, day):
        return {"source": "exs", "ext_id": ext, "kind": "公告", "klass": "", "title": title, "body": body,
                "attachment_text": "", "image_caption": "", "url": "", "published_at": "", "published_day": day}
    pad = "x" * 3000 + "\n"
    ca.put_many([row("n", "EC News - Nov 10, 2026", pad + NOV10, "2026-11-10"),
                 row("old", "EC News - Jun 1, 2026", NOV10, "2026-06-01"),            # outside LOOKBACK_DAYS
                 row("ecnot", "EC Bus schedule", "Upcoming Key Dates", "2026-11-20"),   # title has EC but no news
                 row("other", "SEC Newsletter", OCT28, "2026-11-20")]                    # SEC ≠ EC
                + [row(f"a{i}", f"Grade 5 announcement {i}", "hello", "2026-11-11") for i in range(80)])
    ev, incomplete = KD.fetch_issues(date(2026, 11, 12), "EC", cache=ca)
    assert [(e["start"], e["end"]) for e in ev if "Christmas Break" in e["summary"]] == [("2026-12-16", "2027-01-06")]
    assert incomplete == []
    assert [r["ext_id"] for r in ca.titled("exs", ["EC", "news"], since=date(2026, 7, 15))] == ["other", "n"]
    assert ca.titled("exs", ["E%"]) == []                                                  # wildcards are literal
