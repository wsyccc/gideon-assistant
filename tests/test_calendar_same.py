# -*- coding: utf-8 -*-
"""Recognising "the calendar already has this event" before writing: src/gideon/calendar_same.py.
Calendar reads and the executor are always faked; each comment says which change would turn the test red.
Titles, notes and expected push lines are family-facing Chinese by design."""
from __future__ import annotations

from datetime import date

import pytest

from gideon import calendar_same as CS
from gideon.connectors import calendar_write as CW

DAY = date(2026, 12, 2)
TODAY = date(2026, 12, 1)

# Realistic shape of one family-calendar day (calendar.events output, notes abridged)
MARKER = {"summary": "Mia 学校活动:3P, 5HM Fieldtrip / K Field Trip(EXS)", "start": "2026-12-02", "end": "2026-12-03",
          "all_day": True, "location": "", "description": "Example Christian School 学校活动日。\n(由 Gideon 创建)",
          "uid": "gideon-school-activity-exs-20261202-7ab0b3ce66", "recurrence_id": ""}
SCHOOLDAY = {"summary": "EXS", "start": "2026-12-02T08:25:00-07:00", "end": "2026-12-02T14:40:00-07:00", "all_day": False,
             "location": "Example Christian School Elementary, 5240 Birch Rd, Example City, BC V0X 1A1, Canada",
             "description": "上学日时间段", "uid": "gideon-schoolday-exs-mth-2026", "recurrence_id": "2026-12-02 15:25:00+00:00"}
MUSEUM = {"summary": "Mia 学校参观 Maplewood Village Museum", "start": "2026-12-02T09:30:00-07:00",
          "end": "2026-12-02T10:30:00-07:00", "all_day": False,
          "location": "Maplewood Village Museum, 6501 Lakeview Ave., Maplewood, BC V0X 1A1",
          "description": "需家长同意；准备午餐，邮件对返校时间分别写了 14:30 和 14:40。 (来自邮件,Gideon 自动添加)\n(由 Gideon 创建)",
          "uid": "gideon-gmail-cal-51a38e68f4581311", "recurrence_id": ""}
WALK = {"summary": "Nature Walk", "start": "2026-12-02T10:45:00-07:00", "end": "2026-12-02T11:45:00-07:00", "all_day": False,
        "location": "Northgate Greenway", "description": "(由 Gideon 创建)", "uid": "gideon-fs-0cbd85426d", "recurrence_id": "2026-12-02 17:45:00+00:00"}
DEC2 = [MARKER, SCHOOLDAY, MUSEUM, WALK]

# Calendar params the model produced for a museum field-trip reminder email: different title, same day and place
VAL = {"title": "Mia K2 班博物馆出行", "date": "2026-12-02", "start": "09:30", "location": "Maplewood Village Museum",
       "notes": "准备午餐 (来自邮件,Gideon 自动添加)"}


class Exec:
    """Fake executor: records every call; returns a status per capability."""

    def __init__(self, **status):
        self.calls, self.status = [], status

    def __call__(self, cap, params, rid):
        self.calls.append((cap, params, rid))
        return self.status.get(cap.split(".")[1], ("succeeded", ""))


def ensure(want, events, ex, create=None, source_text=None):
    return CS.ensure(want, create or {"title": want.title}, lookup=lambda d: events, execute=ex, rid="gmail-cal-k",
                     today=TODAY, source_text=source_text)


# ---------------------------------------------------------------- original case: different title, same day and place

def test_museum_email_same_day_same_place_is_silent_no_write():
    # Fails if: no calendar lookup before writing / identity by title only -> create_event again, then a "suggest adding / please confirm" push after the duplicate refusal
    ex = Exec()
    o = ensure(CS.Want.of(VAL, source="Gmail 12-01《Klasso》"), DEC2, ex)
    assert (o.status, o.line, ex.calls) == ("same", "", [])
    assert o.event["uid"] == MUSEUM["uid"]


def test_free_text_title_without_place_still_matches_existing():
    # Fails if: concept words (Chinese "museum" <-> Museum) are not mapped -> Chinese title misses the English entry, a second one is created
    m = CS.match(CS.Want(title="Mia 班级博物馆出行", day=DAY), DEC2)
    assert m.kind == "same" and m.event["uid"] == MUSEUM["uid"]


# ---------------------------------------------------------------- four cases: identical / time changed / place changed / different event

def test_same_event_all_equal_no_write_no_line():
    # Fails if: same event with identical fields still triggers update / a push line
    ex = Exec()
    w = CS.Want(title="Mia 学校参观 Maplewood Village Museum", day=DAY, start="09:30", end="10:30",
                location="Maplewood Village Museum", notes="需家长同意,准备午餐")
    o = ensure(w, DEC2, ex)
    assert (o.status, o.line, ex.calls) == ("same", "", [])


def test_time_changed_updates_existing_and_tells_one_line():
    # Fails if: a time change creates a new event / is not applied / not reported; the note lacks what changed and the source;
    # request_id is unstable (a replay would update again)
    ex = Exec()
    w = CS.Want(title="Mia 学校参观 Maplewood Village Museum", day=DAY, start="09:00", location="Maplewood Village Museum",
                source="Gmail 12-01《Field trip》")
    o = ensure(w, DEC2, ex)
    assert o.status == "updated" and [c[0] for c in ex.calls] == ["calendar.update_event"]
    cap, p, rid = ex.calls[0]
    assert p["uid"] == MUSEUM["uid"] and p["scope"] == "series" and p["require_single"] is True
    assert p["start"] == "2026-12-02T09:00:00-07:00" and "end" not in p      # end not verified: omitted, capability keeps duration
    assert "开始 09:30 → 09:00" in p["notes_append"] and "按Gmail 12-01《Field trip》更新" in p["notes_append"]
    assert "notes" not in p                                                       # never overwrite with the earlier-read note
    assert "开始 09:30 → 09:00" in o.line and "确认" not in o.line
    later = [{**MUSEUM, "description": MUSEUM["description"] + "\n家长补的一句"} if e is MUSEUM else e for e in DEC2]
    ex2 = Exec()
    CS.ensure(w, {"title": w.title}, lookup=lambda d: later, execute=ex2, rid="gmail-cal-k", today=date(2026, 12, 3))
    assert ex2.calls[0][2] == rid and rid.startswith("gmail-cal-k-upd-")   # rerun next day / note edited: same request_id -> executor replay


def test_location_changed_updates_location():
    # Fails if: a location change is not applied / not reported
    ex = Exec()
    w = CS.Want(title="Mia 学校参观 Maplewood Village Museum", day=DAY, start="09:30", location="Discovery Hall, 1455 Market St")
    o = ensure(w, DEC2, ex)
    assert o.status == "updated" and ex.calls[0][1]["location"] == "Discovery Hall, 1455 Market St"
    assert "地点" in o.line and "Discovery Hall" in o.line


def test_not_the_same_event_creates():
    # Fails if: an unrelated event that day (dentist) is treated as existing and nothing is created
    ex = Exec()
    o = ensure(CS.Want(title="Dentist checkup", day=DAY, start="16:00", location="Example City Centre Dental"), DEC2, ex,
               create={"title": "Dentist checkup"})
    assert o.status == "created" and [c[0] for c in ex.calls] == ["calendar.create_event"] and ex.calls[0][2] == "gmail-cal-k"


# ---------------------------------------------------------------- unsure / cannot auto-update

def test_weak_identity_holds_and_reports_once_key():
    # Fails if: one shared word is enough to update / silently skip; or it is treated as absent and created
    ex = Exec()
    evs = [{"summary": "Swim party", "start": "2026-12-02T10:00:00-07:00", "end": "2026-12-02T12:00:00-07:00",
            "location": "", "uid": "u-swim", "recurrence_id": ""}]
    o = ensure(CS.Want(title="Swim lesson", day=DAY, start="16:00"), evs, ex)
    assert o.status == "hold" and ex.calls == [] and "拿不准" in o.line and "Swim party" in o.line
    assert o.key == ensure(CS.Want(title="Swim lesson", day=DAY, start="16:00"), evs, Exec()).key   # same situation, same key -> caller reports once


def test_two_equally_likely_events_hold():
    # Fails if: two equally likely events and one is picked arbitrarily
    a = {**MUSEUM, "uid": "u-a"}
    b = {**MUSEUM, "uid": "u-b"}
    ex = Exec()
    o = ensure(CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00", location="Maplewood Village Museum"), [a, b], ex)
    assert o.status == "hold" and ex.calls == []


def test_school_sync_marker_counts_as_existing_and_is_never_modified():
    # Fails if: a school-calendar-synced all-day entry is modified via update_event / treated as absent
    ex = Exec()
    o = ensure(CS.Want(title="K2 Field Trip", day=DAY, start="09:00", location="Maplewood Village Museum", notes="带午餐"),
               [MARKER, SCHOOLDAY], ex)
    assert (o.status, o.line, ex.calls) == ("same", "", [])
    assert CS.match(CS.Want(title="Pro-D Day camp", day=DAY), [{**MARKER, "summary": "Mia 学校活动:Pro-D Day(EXS)"}]).kind == "none"


def test_recurring_occurrence_with_diff_holds():
    # Fails if: one occurrence of a recurring series is updated as a one-off (scope=series would change the whole series)
    ex = Exec()
    o = ensure(CS.Want(title="Nature Walk", day=DAY, start="11:00", location="Northgate Greenway"), DEC2, ex)
    assert o.status == "hold" and ex.calls == [] and "重复安排" in o.line


def test_schoolday_segment_is_not_an_event():
    # Fails if: the school-day time block (location = school) counts as "the event at school"
    m = CS.match(CS.Want(title="Christmas concert", day=DAY, start="08:25",
                         location="Example Christian School Elementary, 5240 Birch Rd"), [SCHOOLDAY])
    assert m.kind == "none"


def test_model_filled_time_not_in_source_is_not_used_to_update():
    # Fails if: the source has no time and the model-filled 08:30 overwrites the calendar's 09:30
    src = "Tomorrow K2 will visit Maplewood Village Museum. Please pack a lunch."
    m = CS.match(CS.Want(title=MUSEUM["summary"], day=DAY, start="08:30", location="Maplewood Village Museum"), DEC2, src)
    assert m.kind == "same"
    m = CS.match(CS.Want(title=MUSEUM["summary"], day=DAY, start="08:30"), DEC2, src + " Buses leave at 8:30 am.")
    assert m.kind == "update" and m.diffs[0].field == "start"


def test_notes_only_update_is_silent():
    # Fails if: adding only bring / do items pushes a line; or they are not added at all
    ex = Exec()
    o = ensure(CS.Want(title=MUSEUM["summary"], day=DAY, start="09:30", notes="穿雨靴,带可回收水瓶"), DEC2, ex)
    assert o.status == "updated" and o.line == "" and "穿雨靴" in ex.calls[0][1]["notes_append"]
    after = {**MUSEUM, "description": MUSEUM["description"].replace("\n(由 Gideon 创建)", "") + "\n" + ex.calls[0][1]["notes_append"]
             + "\n(由 Gideon 创建)"}
    assert CS.match(CS.Want(title=MUSEUM["summary"], day=DAY, start="09:30", notes="穿雨靴,带可回收水瓶"), [after]).kind == "same"


# ---------------------------------------------------------------- write outcomes

def test_lookup_failure_falls_back_to_create():
    # Fails if: an unreadable calendar is treated as "exists" -> event never created
    ex = Exec()
    o = CS.ensure(CS.Want(title="x", day=DAY), {"title": "x"}, lookup=lambda d: None, execute=ex, rid="r", today=TODAY)
    assert o.status == "created" and ex.calls[0][0] == "calendar.create_event"


def _dup_msg(day_iso: str) -> str:
    return CW.duplicate_advice("Mia 学校参观", [{"title": "Mia 学校参观 Maplewood Village Museum", "at": f"{day_iso}T09:30:00-07:00",
                                                    "kind": "single", "uid": "gideon-x", "made_by_gideon": True, "days": [day_iso]}])


def test_create_refused_as_duplicate_same_day_is_silent():
    # Fails if (acceptance 1): create_event refused as duplicate -> pushes "not written / suggest adding"
    o = ensure(CS.Want(title="x", day=DAY), None, Exec(create_event=("failed", _dup_msg("2026-12-02"))))
    assert (o.status, o.line) == ("exists", "")
    o = ensure(CS.Want(title="x", day=DAY), [], Exec(create_event=("failed", _dup_msg("2026-12-02")[:60])))   # refusal text truncated
    assert o.status == "hold" and "看不出是哪天" in o.line                         # day unclear: not swallowed as existing


def test_create_refused_by_duplicate_on_other_day_holds():
    # Fails if: a similar entry on the previous day (possibly rescheduled) is silently swallowed / reported as "not written"
    o = ensure(CS.Want(title="x", day=DAY), [], Exec(create_event=("failed", _dup_msg("2026-12-01"))))
    assert o.status == "hold" and "2026-12-01" in o.line and "确认" not in o.line


def test_create_failed_for_other_reason_says_why_without_asking():
    # Fails if (acceptance 2): a real failure asks the user to "confirm adding" / gives no reason
    o = ensure(CS.Want(title="x", day=DAY, start="09:00"), [], Exec(create_event=("failed", "iCloud 拒绝新建(HTTP 503)")))
    assert o.status == "create_failed" and "HTTP 503" in o.line and "确认" not in o.line and "建议" not in o.line


def test_unknown_results_never_retry():
    # Fails if: unknown is treated as failure / the user is asked to add again (duplicate write)
    o = ensure(CS.Want(title="x", day=DAY), [], Exec(create_event=("unknown", "")))
    assert o.status == "create_unknown" and "不重写" in o.line
    o = ensure(CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00"), DEC2, Exec(update_event=("unknown", "")))
    assert o.status == "update_unknown" and "不重跑" in o.line
    o = ensure(CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00"), DEC2, Exec(update_event=("failed", "412 别人刚改过")))
    assert o.status == "update_failed" and "412" in o.line


def test_execute_real_dry_run_never_calls_executor():
    # Fails if: dev / dispatch sessions actually write the calendar
    assert CS.execute_real(real=False)("calendar.create_event", {}, "r") == ("dry-run", "dry-run 未写")


# ---------------------------------------------------------------- parsing the duplicate-refusal text

def test_parse_duplicate_refusal_roundtrip():
    # Fails if: duplicate_advice changes format and parsing breaks -> a duplicate hit is pushed as "not written"
    got = CW.parse_duplicate_refusal(_dup_msg("2026-12-02"))
    assert got == [{"title": "Mia 学校参观 Maplewood Village Museum", "at": "2026-12-02T09:30:00-07:00", "kind": "single",
                    "uid": "gideon-x", "days": ["2026-12-02"]}]
    assert CW.parse_duplicate_refusal("iCloud 拒绝新建(HTTP 500)") is None
    same_day = CW.duplicate_advice("t", [{"title": "t", "at": "2026-12-02", "kind": "single", "uid": "u", "made_by_gideon": False,
                                           "days": ["2026-12-02", "2026-12-03"]}], scope="same_day_all_day")
    assert CW.parse_duplicate_refusal(same_day)[0]["days"] == ["2026-12-02", "2026-12-03"]


# ---------------------------------------------------------------- suggestion-only path

def test_drop_known_removes_existing_suggestion():
    # Fails if (klasso-watch case): an event already on the calendar is still suggested for adding
    s = "2026-12-02 Mia 随 EXS K2 班去 Maplewood Village Museum 研学"
    assert CS.drop_known(s, lookup=lambda d: DEC2, today=TODAY) == ""


def test_drop_known_keeps_other_clauses_and_unknowns():
    # Fails if: one known clause deletes the whole line (incl. other days); or deletion happens when the calendar is unreadable
    look = {DAY: DEC2, date(2026, 12, 17): []}
    s = "12 月 2 日 博物馆研学;12 月 17 日 家长会"
    assert CS.drop_known(s, lookup=look.get, today=TODAY) == "12 月 17 日 家长会"
    assert CS.drop_known(s, lookup=lambda d: None, today=TODAY) == s
    assert CS.drop_known("博物馆研学", lookup=lambda d: DEC2, today=TODAY, fallback_day="2026-12-02") == ""
    assert CS.drop_known("博物馆研学", lookup=lambda d: DEC2, today=TODAY) == "博物馆研学"          # no date and no fallback day: do not guess


def test_days_in_formats_and_year():
    # Fails if: common date formats are not recognised; "1/3" said in December resolves to January of this year
    t = date(2026, 12, 20)
    assert CS.days_in("2026-12-02 出行", t) == [date(2026, 12, 2)]
    assert CS.days_in("12 月 2 日出行", t) == [date(2026, 12, 2)]
    assert CS.days_in("Field trip on Dec 2nd", t) == [date(2026, 12, 2)]
    assert CS.days_in("1/3 返校", t) == [date(2027, 1, 3)]


def test_time_in_text_formats():
    # Fails if: "9:30 am / 2:30 pm / Chinese half-past forms" are not recognised -> real time changes are missed
    assert CS.time_in_text("09:30", "leave at 9:30 am")
    assert CS.time_in_text("14:30", "back by 2:30 pm")
    assert CS.time_in_text("09:00", "arrive 9am")
    assert CS.time_in_text("09:30", "9 点半出发")
    assert not CS.time_in_text("08:30", "arrive 9:30")
    assert not CS.time_in_text("09:30", "Room 19:30")


def test_drop_known_single_sentence_with_trailing_fragment_uses_fallback_day():
    # Fails if (real-mail replay): the trailing ")" after the final full stop counts as a second clause -> no fallback day -> known event still suggested
    s = "Mia K2 实地考察 Maplewood Village Museum   Maplewood Village Museum(原文未给具体日期,需确认后再写入日历。)"
    assert CS.drop_known(s, lookup=lambda d: DEC2 if d == DAY else [], today=TODAY, fallback_day="2026-12-02") == ""
    assert CS.drop_known(s, lookup=lambda d: [], today=TODAY, fallback_day="2026-12-02") == s


def test_drop_known_uses_single_date_from_summary_context():
    # Fails if (real-mail replay: model calendar fields have no date, only the summary does): the summary date is not used and
    # the known event is still suggested; or one of two summary dates is guessed
    s = "Mia K2 实地考察 Maplewood Village Museum"
    look = lambda d: DEC2 if d == DAY else []
    assert CS.drop_known(s, lookup=look, today=TODAY, context="学校提醒 2026 年 12 月 2 日去博物馆") == ""
    assert CS.drop_known(s, lookup=look, today=TODAY, context="12 月 2 日去博物馆,12 月 17 日交回条") == s


# ---------------------------------------------------------------- review findings, part 1

def test_series_instance_without_recurrence_id_is_refused_and_held():
    # Fails if: an expanded instance without recurrence_id is updated with scope=series (whole series changed); or the
    # capability refusal is pushed as "update failed"
    ex = Exec(update_event=("failed", CW.SINGLE_ONLY_MARK))
    walk = {**WALK, "recurrence_id": ""}
    o = ensure(CS.Want(title="Nature Walk", day=DAY, start="11:00", location="Northgate Greenway"), [walk], ex)
    assert ex.calls[0][1]["require_single"] is True and o.status == "hold" and "重复安排" in o.line


def test_same_venue_different_event_is_not_merged():
    # Fails if: two events at one venue reach two shared words via the place name (Village / Museum) and get merged
    ex = Exec()
    o = ensure(CS.Want(title="Christmas lights night", day=DAY, start="18:00", location="Maplewood Village Museum"), DEC2, ex)
    assert o.status == "hold" and [c[0] for c in ex.calls] == []
    assert CS.match(CS.Want(title="Maplewood Village Museum Christmas", day=DAY, start="18:00"), [MUSEUM]).kind != "update"


def test_unverified_end_is_not_written_when_start_changes():
    # Fails if: start is verified but end is not in the source, and the model's end is still written
    src = "Buses leave at 9:00 am."
    w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00", end="15:00")
    m = CS.match(w, [MUSEUM], src)
    assert [d.field for d in m.diffs] == ["start"]
    assert "end" not in CS.update_params(w, m)


def test_time_in_text_respects_am_pm():
    # Fails if: "2:30 am" counts as evidence for 14:30; Chinese "9 AM" counts as 21:00
    assert not CS.time_in_text("14:30", "pickup 2:30 am")
    assert CS.time_in_text("14:30", "pickup 2:30 pm") and CS.time_in_text("14:30", "pickup 2:30")
    assert not CS.time_in_text("21:00", "上午 9 点出发") and CS.time_in_text("21:00", "晚上 9 点")
    assert not CS.time_in_text("09:30", "9:30 pm")


def test_location_needs_all_place_words_in_source():
    # Fails if: source says Maplewood Village Museum, model says Maplewood Village Pool, and one shared "Village" passes the check
    src = "We will visit Maplewood Village Museum tomorrow."
    assert not CS.loc_in_text("Maplewood Village Pool", src) and CS.loc_in_text("Maplewood Village Museum", src)
    w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:30", location="Maplewood Village Pool")
    assert CS.match(w, [MUSEUM], src).kind == "same"


def test_suggestion_with_changed_time_is_kept():
    # Fails if: calendar has 09:30, suggestion says 9:00, and the suggestion-only path drops the change
    s = "12 月 2 日 9:00 去 Maplewood Village Museum 研学"
    assert CS.drop_known(s, lookup=lambda d: [MUSEUM], today=TODAY) == s


def test_multi_date_clause_and_fullwidth_semicolon():
    # Fails if: a clause with two days, only one recorded, is dropped; full-width semicolon not treated as a separator
    look = {DAY: DEC2, date(2026, 12, 17): []}.get
    s = "12 月 2 日博物馆研学和 12 月 17 日家长会"
    assert CS.drop_known(s, lookup=look, today=TODAY) == s
    s2 = "12 月 2 日 博物馆研学\uff1b12 月 17 日 家长会"
    assert CS.drop_known(s2, lookup=look, today=TODAY) == "12 月 17 日 家长会"


def test_school_marker_needs_matching_activity():
    # Fails if: the all-day "Christmas Pajama Day" entry swallows an unrecorded Christmas Concert via "Christmas"
    pj = {**MARKER, "summary": "Mia 学校活动:Christmas Pajama Day(EXS)"}
    assert CS.match(CS.Want(title="Christmas Concert", day=DAY, start="18:00"), [pj]).kind == "none"
    assert CS.match(CS.Want(title="Mia 班级博物馆出行", day=DAY), [MARKER]).kind == "same"


def test_execute_real_uses_receipt_error_on_replay_and_keeps_full_message():
    # Fails if: on replay the executor only says "already executed" -> duplicate refusal not recognised, pushed as "not
    # written"; or the message is truncated and loses detail
    from types import SimpleNamespace as N
    long_msg = _dup_msg("2026-12-02") + "\n" + "x" * 400

    class FakeEx:
        def execute(self, cap, params, **kw):
            return N(status="failed", message="同一请求已执行过,返回上次结果(未重跑)", receipt=N(error=long_msg))
    st, msg = CS.execute_real(real=True, executor=FakeEx())("calendar.create_event", {}, "r")
    assert st == "failed" and msg == long_msg and CW.parse_duplicate_refusal(msg)


def test_notes_negation_is_not_covered():
    # Fails if: old note "Bring lunch" and new "Do not bring lunch" are judged covered by 60% token overlap
    assert not CS.notes_covered("Do not bring lunch", "Bring lunch")
    assert not CS.notes_covered("不用带午餐", "带午餐")
    assert CS.notes_covered("bring a lunch", "Please bring lunch and water")


def test_fullwidth_auto_tail_stripped():
    # Fails if: the full-width "(from email, added by Gideon)" tail is not stripped -> appended as a new item every time
    assert CS.strip_auto("准备午餐\uff08来自邮件\uff0cGideon 自动添加\uff09") == "准备午餐"


def test_concept_words_survive_plural_stemming():
    # Fails if (caught by mutation testing): plural stripping runs before concept lookup -> "Christmas" / "sports" lose their concept
    assert "概念:christmas" in CS.tokens("Christmas Concert") and "概念:sports" in CS.tokens("Sports Day")
    assert "概念:christmas" in CS.tokens("圣诞音乐会")


# ---------------------------------------------------------------- review findings, part 2

def test_two_trips_same_day_different_places_are_not_merged():
    # Fails if: after removing both places, "Field Trip" alone merges two trips -> the other trip's place / time is overwritten
    sci = {"summary": "Field Trip to Discovery Hall", "start": "2026-12-02T09:00:00-07:00", "end": "2026-12-02T14:00:00-07:00",
           "all_day": False, "location": "Discovery Hall, 1455 Market St", "description": "", "uid": "gideon-sci", "recurrence_id": ""}
    w = CS.Want(title="Field Trip to Riverton Aquarium", day=DAY, start="09:00", location="Riverton Aquarium, 845 Park Way")
    m = CS.match(w, [sci])
    assert m.kind in ("hold", "none")
    ex = Exec()
    ensure(w, [sci], ex)
    assert [c[0] for c in ex.calls] != ["calendar.update_event"]
    same_title = CS.Want(title="Field Trip to Discovery Hall", day=DAY, start="09:00", location="Discovery Hall of Science, 1455 Market St")
    assert CS.match(same_title, [sci]).kind in ("same", "update")       # same activity, new wording / venue: still the same event


def test_house_number_change_is_a_different_place():
    # Fails if: house number 123 -> 125 counts as the same place and the change is lost
    assert not CS.same_place("123 Maple Grove Road", "125 Maple Grove Road")
    assert CS.same_place("123 Maple Grove Road, Example City", "123 Maple Grove Road")


def test_notes_negation_checked_before_containment_and_not_on_plain_words():
    # Fails if: "Do not bring lunch" counts as covered because it contains "bring lunch"; or Chinese words that merely
    # contain a negating character are treated as negation
    assert not CS.notes_covered("Bring lunch", "Do not bring lunch")
    assert CS.notes_covered("准备午餐", "需家长同意;准备午餐,邮件对返校时间分别写了 14:30 和 14:40。")
    assert CS.notes_covered("别忘了带午餐", "别忘了带午餐") and not CS.notes_covered("不用带午餐", "带午餐")


def test_update_rid_depends_on_target_not_old_values():
    # Fails if: request_id includes old values -> after an unknown outcome and a manual edit, a rerun gets a new id and writes again
    w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00", source="Gmail 12-01")
    a = CS.match(w, [MUSEUM])
    b = CS.match(w, [{**MUSEUM, "start": "2026-12-02T09:45:00-07:00"}])
    assert a.kind == b.kind == "update" and CS.update_rid("r", w, a) == CS.update_rid("r", w, b)
    ex = Exec(update_event=("rejected", "request_id r-upd-x 已用于另一个请求,⛔ 不复用"))
    o = ensure(w, [{**MUSEUM, "start": "2026-12-02T09:45:00-07:00"}], ex)
    assert o.status == "hold" and "不再改" in o.line and len(ex.calls) == 1


def test_suggestion_end_time_and_am_pm_are_compared():
    # Fails if: only the first time in a suggestion is compared (an end change is dropped); Chinese "afternoon 2:30" / "2:30 pm" read as 02:30
    look = lambda d: DEC2 if d == DAY else []
    assert CS.drop_known("12 月 2 日 9:30-10:30 Mia 学校参观 Maplewood Village Museum", lookup=look, today=TODAY) == ""
    kept = "12 月 2 日 9:30-15:00 Mia 学校参观 Maplewood Village Museum"
    assert CS.drop_known(kept, lookup=look, today=TODAY) == kept
    assert CS.times_in("下午 2:30 游泳") == ["14:30"] and CS.times_in("2:30 pm swim") == ["14:30"] and CS.times_in("9:30") == ["09:30"]
    swim = {"summary": "Mia swim lesson", "start": "2026-12-02T14:30:00-07:00", "end": "2026-12-02T15:00:00-07:00",
            "all_day": False, "location": "", "description": "", "uid": "gideon-swim", "recurrence_id": ""}
    night = {**swim, "start": "2026-12-02T02:30:00-07:00", "end": "2026-12-02T03:00:00-07:00"}
    assert CS.drop_known("12/2 下午 2:30 Mia swim lesson", lookup=lambda d: [swim], today=TODAY) == ""
    assert CS.drop_known("12/2 2:30 Mia swim lesson", lookup=lambda d: [swim], today=TODAY) == ""     # no AM/PM: matches the calendar entry
    s = "12/2 2:30 pm Mia swim lesson"
    assert CS.drop_known(s, lookup=lambda d: [night], today=TODAY) == s


def test_date_range_suggestion_is_kept():
    # Fails if: a Chinese "Dec 2 to 5" range reads as just 12-02 and the clause is dropped because day one exists
    look = lambda d: DEC2 if d == DAY else []
    for s in ("12 月 2 日至 5 日 Maplewood Village Museum 研学营", "Dec 2-5 Maplewood Village Museum camp",
              "12/2-12/5 Maplewood Village Museum 研学营", "2026-12-02 到 2026-12-05 Maplewood Village Museum 研学营"):
        assert CS.drop_known(s, lookup=look, today=TODAY) == s, s
    assert CS.drop_known("2026-12-02 Maplewood Village Museum 研学", lookup=look, today=TODAY) == ""


def test_lookup_failure_stops_further_reads():
    # Fails if: during an HA outage every date is read (timeout + agent diagnosis each), delaying school pushes
    calls = []

    def look(d):
        calls.append(d)
        return None
    s = "12 月 2 日 博物馆;12 月 3 日 游泳;12 月 4 日 音乐会"
    assert CS.drop_known(s, lookup=look, today=TODAY) == s and len(calls) == 1

    class Boom:
        n = 0

        def execute(self, *a, **k):
            Boom.n += 1
            raise OSError("HA down")
    CS._DOWN.clear()
    assert CS.lookup_real(DAY, executor=Boom()) is None and CS.lookup_real(DAY, executor=Boom()) is None and Boom.n == 1
    CS._DOWN.clear()


def test_dup_refusal_without_lookup_reports_time_difference():
    # Fails if: with the calendar unreadable, a same-day duplicate refusal stays silent even when its start time differs from
    # the source; the refusal time is UTC (16:30Z = 09:30 local) and naive slicing would read 16:30
    msg = ("家庭日历这天前后已有同名 / 近似「Mia K2 班博物馆出行」的安排,⛔ 没有新建:\n"
           "- Mia 学校参观 Maplewood Village Museum @ 2026-12-02T16:30:00+00:00(single,uid=gideon-gmail-cal-1,Gideon 建的,日期 2026-12-02)")
    w = CS.Want(title="Mia K2 班博物馆出行", day=DAY, start="09:00")
    o = CS.ensure(w, {"title": w.title}, lookup=lambda d: None, execute=Exec(create_event=("failed", msg)), rid="r",
                  source_text="Buses leave at 9:00 am.")
    assert o.status == "hold" and "09:30" in o.line and "09:00" in o.line
    w2 = CS.Want(title="Mia K2 班博物馆出行", day=DAY, start="09:30")
    o2 = CS.ensure(w2, {"title": w2.title}, lookup=lambda d: None, execute=Exec(create_event=("failed", msg)), rid="r")
    assert (o2.status, o2.line) == ("exists", "")


def test_want_of_normalises_clock_strings():
    # Fails if: slicing 5 chars makes "9:00" != "09:00" and building the update raises ValueError
    assert CS.Want.of({"title": "x", "date": "2026-12-02", "start": "9:00", "end": "10:30:00"}).start == "09:00"
    assert CS.Want.of({"title": "x", "date": "2026-12-02", "end": "10:30:00"}).end == "10:30"
    assert CS.Want.of({"title": "x", "date": "2026-12-02", "start": "nine"}).start == ""


# ---------------------------------------------------------------- leftover follow-up fixes

def _day_of(events: list[dict]):
    """Return events only when asked for DAY, empty for other days (looking for "the same one, moved" reads a few days around)."""
    return lambda d: events if d == DAY else []


def test_partial_restore_replays_same_update_request_id():
    # Red if: request_id is derived from the fields that still differ -> the first start/end change is unknown, the user restores only the start,
    # and replaying the same mail gets a new id and writes again
    w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00", end="11:00", source="Gmail 12-01")
    first = Exec(update_event=("unknown", ""))
    CS.ensure(w, {}, lookup=_day_of([MUSEUM]), execute=first, rid="r")
    restored = {**MUSEUM, "end": "2026-12-02T11:00:00-07:00"}              # the end is already the new value, the start still the old one
    again = Exec(update_event=("rejected", "request_id 已用于另一个请求,⛔ 不复用"))
    o = CS.ensure(w, {}, lookup=_day_of([restored]), execute=again, rid="r")
    assert again.calls[0][2] == first.calls[0][2] and o.status == "hold" and "不再改" in o.line


def test_update_rid_differs_by_letter_uid_and_wanted_values():
    # Red if (the other way round): the id depends only on the mail / uid -> a change to another time hits the old receipt and counts as already tried
    a = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00")
    b = CS.Want(title=MUSEUM["summary"], day=DAY, start="08:45")
    ids = {CS.update_rid("r", w, CS.match(w, [MUSEUM])) for w in (a, b)}
    ids.add(CS.update_rid("r2", a, CS.match(a, [MUSEUM])))
    assert len(ids) == 3


def test_stale_duplicate_refusal_is_reported_when_day_has_no_such_event():
    # Red if: replaying the same create request gets the same-day duplicate refusal from the old receipt and ends silently as exists although this round read no such event that day
    def run():
        return CS.ensure(CS.Want(title="x", day=DAY), {"title": "x"}, lookup=_day_of([]),
                         execute=Exec(create_event=("failed", _dup_msg("2026-12-02"))), rid="r")
    o = run()
    assert o.status == "hold" and "没读到同一件" in o.line and "没建" in o.line
    assert o.key == run().key                                                        # same key -> the caller reports it only once


def test_update_carries_expected_start():
    # Red if: ensure does not pass the start it read to update_event -> an event moved to another day is still overwritten with the old date
    ex = Exec()
    ensure(CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00"), [MUSEUM], ex)
    assert ex.calls[0][1]["expect_start"] == MUSEUM["start"]
    moved = Exec(update_event=("failed", CW.MOVED_MARK))
    o = ensure(CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00"), [MUSEUM], moved)
    assert o.status == "hold" and "刚被人挪过" in o.line


def test_verified_unchanged_end_is_written_with_new_start():
    # Red if: 09:30–12:00 -> 09:00–12:00 omits the unchanged end -> the capability shifts it to 11:30 by the old duration
    ev = {**MUSEUM, "end": "2026-12-02T12:00:00-07:00"}
    w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00", end="12:00")
    p = CS.update_params(w, CS.match(w, [ev], "New time: 9:00 am to 12:00 pm"))
    assert p["start"] == "2026-12-02T09:00:00-07:00" and p["end"] == "2026-12-02T12:00:00-07:00"
    assert "end" not in CS.update_params(w, CS.match(w, [ev], "Buses leave at 9:00 am."))     # end not checked against the source text: not passed
    late = CS.Want(title=MUSEUM["summary"], day=DAY, start="13:00", end="12:00")
    assert "end" not in CS.update_params(late, CS.match(late, [ev]))                           # end not after start: not passed


MOVED_MUSEUM = {**MUSEUM, "start": "2026-12-05T09:30:00-07:00", "end": "2026-12-05T10:30:00-07:00"}


def _on(events: list[dict]):
    return lambda d: [e for e in events if CS.ev_day(e) == d.isoformat()]


def test_same_event_on_another_day_holds_instead_of_creating():
    # Red if: the activity moved (beyond the 1 day around that dedup looks at) -> a new one is created and the old one stays
    w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:30", location=MUSEUM["location"])
    ex = Exec()
    o = CS.ensure(w, {"title": w.title}, lookup=_on([MOVED_MUSEUM]), execute=ex, rid="r")
    assert o.status == "hold" and ex.calls == [] and "2026-12-05" in o.line and "改了日子" in o.line
    assert o.key == CS.ensure(w, {"title": w.title}, lookup=_on([MOVED_MUSEUM]), execute=Exec(), rid="r2").key


def test_own_event_moved_to_another_day_holds_even_with_new_title():
    # Red if: an event this path created itself sits on another day, and a changed title creates one more
    w = CS.Want(title="完全不同的标题", day=DAY, uid=MUSEUM["uid"])
    ex = Exec()
    assert CS.ensure(w, {}, lookup=_on([MOVED_MUSEUM]), execute=ex, rid="r").status == "hold" and ex.calls == []


@pytest.mark.parametrize("other", [
    {**MOVED_MUSEUM, "location": "Science World, 1 Museum St"},                       # different location
    {**MOVED_MUSEUM, "summary": "Dentist checkup"},                                       # different title
    {**MOVED_MUSEUM, "recurrence_id": "2026-12-05 17:30:00+00:00"},                       # one instance of a weekly class
    {**MOVED_MUSEUM, "uid": "gideon-school-activity-exs-20261205-aa"},                     # school-calendar sync entry
    {**MOVED_MUSEUM, "start": "2026-12-20T09:30:00-07:00"},                               # beyond the days around
])
def test_unrelated_events_on_other_days_do_not_block_create(other):
    # Red if (the other way round): anything slightly similar in the days around means hold -> events that should be created are missed
    w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:30", location=MUSEUM["location"])
    assert CS.ensure(w, {"title": w.title}, lookup=_on([other]), execute=Exec(), rid="r").status == "created"


def test_nearby_read_failure_still_creates():
    # Red if: unreadable days around count as existing -> events that should be created are missed
    o = CS.ensure(CS.Want(title="x", day=DAY), {"title": "x"}, lookup=lambda d: [] if d == DAY else None,
                  execute=Exec(), rid="r")
    assert o.status == "created"


def test_one_unreadable_nearby_day_does_not_stop_the_search():
    # Red if: one unreadable day aborts the search -> a later readable day holds the same event and one more is created
    w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:30", location=MUSEUM["location"])
    look = _on([MOVED_MUSEUM])
    o = CS.ensure(w, {"title": w.title}, lookup=lambda d: None if (d - DAY).days == -1 else look(d), execute=Exec(), rid="r")
    assert o.status == "hold" and "2026-12-05" in o.line


def test_update_rid_ignores_location_spelling_drift():
    # Red if: rerunning the same mail with a location differing only in case / punctuation / trailing street address gets a new id and writes the time again
    def rid(loc):
        w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:00", location=loc)
        return CS.update_rid("r", w, CS.match(w, [MUSEUM]))
    assert rid("Maplewood Village Museum") == rid("maplewood village museum.") == rid(MUSEUM["location"])
    assert rid("Maplewood Village Museum") != rid("Science World")


def test_same_weekday_a_week_apart_is_not_a_moved_event():
    # Red if: separately booked weekly classes with the same name and place (exactly 7 days apart) count as rescheduled and the second cannot be created
    last_week = {**MUSEUM, "start": "2026-11-25T09:30:00-07:00", "end": "2026-11-25T10:30:00-07:00"}
    w = CS.Want(title=MUSEUM["summary"], day=DAY, start="09:30", location=MUSEUM["location"])
    assert CS.ensure(w, {"title": w.title}, lookup=_on([last_week]), execute=Exec(), rid="r").status == "created"
