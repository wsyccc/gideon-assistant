# -*- coding: utf-8 -*-
"""Pure criteria of the course-change subgraph (core): the "is it decided" code gate, class recognition, write / undo plans against the calendar. Model output is hand-written (no model calls).
Notice texts are invented (EDC fall break 11-10~13, Thanksgiving 10-10~12, EMS winter break)."""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT, ROOT / "src"):
    sys.path.insert(0, str(p))
from services.course_change import core as K

TZ = ZoneInfo("America/Vancouver")
CONF = {"window_days": 400, "range_max_days": 120, "read_pad_days": 7}
COURSES = [{"key": "edc-ballet", "label": "芭蕾(EDC)", "org": ["The Example Dance Centre", "Example Dance", "EDC"],
            "keywords": ["芭蕾", "ballet"], "duration_min": 60},
           {"key": "ems-piano", "label": "钢琴(Example Music School)", "org": ["Example Music School", "EMS"],
            "keywords": ["钢琴", "piano"], "duration_min": 30}]


def weekly(uid: str, summary: str, first: date, hm: str, minutes: int, n: int, loc: str = "") -> list[dict]:
    """Expanded weekly class (as calendar.events: start / end with offset, recurrence_id in UTC)."""
    out = []
    for i in range(n):
        st = datetime.combine(first + timedelta(weeks=i), datetime.strptime(hm, "%H:%M").time(), tzinfo=TZ)
        out.append({"uid": uid, "summary": summary, "start": st.isoformat(), "end": (st + timedelta(minutes=minutes)).isoformat(),
                    "recurrence_id": st.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S+00:00"), "location": loc})
    return out


BALLET = weekly("BALLET-UID", "Mia 芭蕾 ballet", date(2026, 9, 12), "10:00", 60, 20, "The Example Dance Centre")
PIANO = weekly("PIANO-UID", "Mia 钢琴 piano", date(2026, 9, 12), "13:00", 30, 30, "Example Music School")
EVENTS = BALLET + PIANO

EDC_THANKS = ("Hello EDC Families,\nPlease note the studio will be closed for the Thanksgiving long weekend, Saturday October 10 – Monday October 12. "
              "No classes will run on these days. Regular classes resume Tuesday, October 13.\nThe Example Dance Centre")
VAGUE = "Due to the forecasted snow, Saturday classes on December 12 may be cancelled. We will confirm by Friday."


def notice(text: str, sent: str, subject: str = "", sender: str = "The Example Dance Centre <noreply@classportal.example>") -> dict:
    return {"source": "gmail", "ref": "1", "sent": sent, "subject": subject, "text": text, "sender": sender}


def ch(**kw) -> dict:
    base = {"course": "The Example Dance Centre", "kind": "cancel", "certain": True, "quote": "", "summary_zh": ""}
    return K.parse_changes([{**base, **kw}])[0]


# ---------------------------------------------------------------- code gate

def test_check_passes_announced_range_with_both_ends_in_text():
    # Red if: the far end of a range (13 in 「October 10 – Monday October 12」 / 「November 10-13」) is not recognised → a definite cancellation asked as vague
    c = ch(kind="cancel_range", date_from="2026-10-10", date_to="2026-10-12",
           quote="the studio will be closed for the Thanksgiving long weekend, Saturday October 10 – Monday October 12")
    assert K.check(c, notice(EDC_THANKS, "2026-10-05"), date(2026, 10, 5), CONF) == ""
    short = "EDC will be closed for Fall Break November 10-13."
    c2 = ch(kind="cancel_range", date_from="2026-11-10", date_to="2026-11-13", quote="closed for Fall Break November 10-13")
    assert K.check(c2, notice(short, "2026-11-08"), date(2026, 11, 8), CONF) == ""


def test_check_tentative_word_in_sentence_overrides_model_certain():
    # Red if: the model's certain=true is trusted and "may" in the quote (with surrounding half sentences) ignored → a vague notice written automatically
    c = ch(date="2026-12-12", quote="Saturday classes on December 12")
    assert "may" in K.check(c, notice(VAGUE, "2026-12-01"), date(2026, 12, 1), CONF)
    assert K.tentative_word("Classes resume May 5.") == ""                         # the month May is not vague


def test_check_rejects_unverifiable():
    # Red if: passes although quote / date / time do not check out; passes although the model says undecided; reversed or over-long range passes
    n = notice(EDC_THANKS, "2026-10-05")
    t = date(2026, 10, 5)
    assert K.check(ch(date="2026-10-10", quote="studio is on fire"), n, t, CONF) == "引的原话在原文里找不到"
    assert K.check(ch(date="2026-10-17", quote="closed for the Thanksgiving long weekend"), n, t, CONF) == "10 月 17 日在原文里找不到"
    assert K.check(ch(date="2026-10-10", certain=False, quote="closed for the Thanksgiving long weekend"), n, t, CONF) == "通知里说的还没定"
    assert K.check(ch(date="", quote="closed for the Thanksgiving long weekend"), n, t, CONF) == "日期不确定"
    rev = ch(kind="cancel_range", date_from="2026-10-12", date_to="2026-10-10", quote="closed for the Thanksgiving long weekend")
    assert "结束早于开始" in K.check(rev, n, t, CONF)
    long = ch(kind="cancel_range", date_from="2026-10-10", date_to="2027-06-30", quote="closed for the Thanksgiving long weekend")
    assert K.check(long, n, t, CONF) == "日期范围太长,不像一次停课"
    mv = ch(kind="move", date="2026-10-10", new_start="15:00", quote="closed for the Thanksgiving long weekend")
    assert K.check(mv, n, t, CONF) == "15:00 在原文里找不到"
    assert K.check(ch(kind="move", date="2026-10-10", quote="closed for the Thanksgiving long weekend"), n, t, CONF) == "没给新的钟点"
    # structured sources of truth (school calendar / MyCity) skip the text check, but undecided still asks
    trusted = K.parse_changes([{"course": "EDC", "kind": "cancel", "date": "2026-10-10", "certain": True}], trusted=True)[0]
    assert K.check(trusted, {"text": ""}, t, CONF) == ""
    assert K.check({**trusted, "certain": False}, {"text": ""}, t, CONF) == "通知里说的还没定"


# ---------------------------------------------------------------- recognising classes / matching the calendar

def test_target_thanksgiving_cancels_only_saturday_ballet():
    # Replay "EDC Thanksgiving 10-10~12": the Saturday ballet session is cancelled; piano belongs to EMS, untouched. Red if: other classes cancelled by range / series not recognised
    c = ch(kind="cancel_range", date_from="2026-10-10", date_to="2026-10-12")
    t = K.target(c, notice(EDC_THANKS, "2026-10-05"), COURSES, EVENTS, date(2026, 10, 5))
    assert t["verdict"] == "auto" and [op["day"] for op in t["ops"]] == ["2026-10-10"]
    op = t["ops"][0]
    assert op["cap"] == "calendar.cancel_occurrence" and op["params"]["uid"] == "BALLET-UID"
    assert op["params"]["occurrence"].startswith("2026-10-10T10:00:00-07:00")
    assert op["rid"] == f"course-chg:cancel:{K.uid8('BALLET-UID')}:20261010T1000" and op["key"].endswith(":20261010T1000:cancel")
    assert op["undo"]["cap"] == "calendar.create_event" and op["undo"]["params"]["start"] == "10:00" and op["undo"]["params"]["end"] == "11:00"


def test_target_fall_break_midweek_does_not_touch_saturday_class():
    # Replay "EDC fall break 11-10~13": Tuesday to Friday, Saturday ballet unaffected → no change. Red if: a series in the window counts as to change / is asked as unmatched
    c = ch(kind="cancel_range", date_from="2026-11-10", date_to="2026-11-13")
    t = K.target(c, notice("x", "2026-11-08"), COURSES, EVENTS, date(2026, 11, 8))
    assert t["verdict"] == "noop" and "不受影响" in t["reason"] and t["ops"] == []


def test_target_asks_when_zero_or_many_series_or_unknown_course():
    # Red if: auto write with an unregistered class / 0 series in the calendar / several series matched
    t0 = K.target(ch(course="Example City Oval skating", date="2026-10-10"), {"sender": "oval"}, COURSES, EVENTS, date(2026, 10, 1))
    assert t0["verdict"] == "ask" and "没登记" in t0["reason"]
    t1 = K.target(ch(date="2026-10-10"), notice("", ""), COURSES, PIANO, date(2026, 10, 1))
    assert t1["verdict"] == "ask" and "没找到" in t1["reason"]
    twin = weekly("BALLET-2", "Mia ballet 2", date(2026, 9, 12), "15:00", 60, 10)
    t2 = K.target(ch(date="2026-10-10"), notice("", ""), COURSES, EVENTS + twin, date(2026, 10, 1))
    assert t2["verdict"] == "ask" and "2 个系列" in t2["reason"]
    one = [{**BALLET[4], "recurrence_id": ""}]
    t3 = K.target(ch(date="2026-10-10"), notice("", ""), COURSES, one, date(2026, 10, 1))
    assert t3["verdict"] == "ask" and "单次安排" in t3["reason"]


def test_target_past_and_school_day_never_touched():
    # Red if: an already past session is written; school-day time blocks (gideon-schoolday-*) treated as classes
    t = K.target(ch(date="2026-10-10"), notice("", ""), COURSES, EVENTS, date(2026, 10, 11))
    assert t["verdict"] == "noop" and "过去" in t["reason"]
    sd = [{**e, "uid": "gideon-schoolday-1"} for e in BALLET]
    assert K.target(ch(date="2026-10-10"), notice("", ""), COURSES, sd, date(2026, 10, 1))["verdict"] == "ask"


def test_target_move_and_already_moved():
    # Red if: a move drops the original duration / writes again when already at the new time / the undo plan does not restore the old time
    c = ch(kind="move", date="2026-10-17", new_start="15:00")
    t = K.target(c, notice("", ""), COURSES, EVENTS, date(2026, 10, 1))
    op = t["ops"][0]
    assert op["cap"] == "calendar.move_occurrence" and op["params"]["new_end"].startswith("2026-10-17T16:00")
    assert op["undo"]["params"]["new_start"].startswith("2026-10-17T10:00")
    moved = [e if e["start"][:10] != "2026-10-17" else {**e, "start": "2026-10-17T15:00:00-07:00", "end": "2026-10-17T16:00:00-07:00"}
             for e in EVENTS]
    t2 = K.target(c, notice("", ""), COURSES, moved, date(2026, 10, 1))
    assert t2["verdict"] == "noop" and "已经是" in t2["reason"]


def test_target_add_makeup():
    # Red if: a make-up duplicating the same existing session is created / an overlap is not asked / the undo plan does not delete the self-created entry
    c = ch(kind="add", course="Example Music School", date="2026-11-27", new_start="13:45", new_end="14:15")
    t = K.target(c, notice("", ""), COURSES, EVENTS, date(2026, 11, 10))
    op = t["ops"][0]
    assert t["verdict"] == "auto" and op["params"]["duration_min"] == 30 and op["params"]["location"] == "Example Music School"
    assert op["undo"] == {"cap": "calendar.delete_event", "params": {"uid": "gideon-course-chg:add:ems-piano:20261127T1345"}}
    # local time is UTC-7 all year from 2026-11 (tzdata)
    same = [{"uid": "M", "summary": "钢琴补课", "start": "2026-11-27T13:45:00-07:00", "end": "2026-11-27T14:15:00-07:00"}]
    assert K.target(c, notice("", ""), COURSES, EVENTS + same, date(2026, 11, 10))["verdict"] == "noop"
    lap = [{"uid": "M", "summary": "钢琴补课", "start": "2026-11-27T14:00:00-07:00", "end": "2026-11-27T14:30:00-07:00"}]
    assert K.target(c, notice("", ""), COURSES, EVENTS + lap, date(2026, 11, 10))["verdict"] == "ask"


def test_plan_change_uncertain_keeps_ops_for_the_card():
    # vague but writable: verdict ask with the write plan (the decision card writes it on "change as on card"). Red if: vague still auto / write plan lost
    c = ch(date="2026-12-12", quote="Saturday classes on December 12")
    p = K.plan_change(c, notice(VAGUE, "2026-12-01"), COURSES, EVENTS, date(2026, 12, 1), CONF)
    assert p["verdict"] == "ask" and "may" in p["reason"] and p["ops"][0]["day"] == "2026-12-12"


def test_unverifiable_noop_is_asked_not_silent():
    # a quote that does not check out (model copied 10-10 as 10-11) with no class that day used to be a silent noop, missing a real cancellation.
    # Red if: an unverifiable noop is not reported; an undecided and unaffected one still bothers the user
    c = ch(date="2026-10-11", quote="closed for the Thanksgiving long weekend")
    p = K.plan_change(c, notice(EDC_THANKS, "2026-10-05"), COURSES, EVENTS, date(2026, 10, 5), CONF)
    assert p["verdict"] == "ask" and p["ops"] == [] and "找不到" in p["reason"]
    v = ch(date="2026-10-11", quote="Saturday classes on December 12")
    q = K.plan_change({**v, "date": "2026-12-13"}, notice(VAGUE, "2026-12-01"), COURSES, EVENTS, date(2026, 12, 1), CONF)
    assert q["verdict"] == "noop"


def test_two_sessions_same_day_get_distinct_keys():
    # the dedup key only went to the date, merging two sessions of one day: the second unwritten yet reported done. Red if: the key has no time
    twice = BALLET + [{**e, "start": e["start"].replace("T10:00", "T14:00"), "end": e["end"].replace("T11:00", "T15:00"),
                       "recurrence_id": e["recurrence_id"].replace(" 17:00", " 21:00")} for e in BALLET]
    t = K.target(ch(date="2026-10-10"), notice("", ""), COURSES, twice, date(2026, 10, 1))
    assert len(t["ops"]) == 2 and len({op["key"] for op in t["ops"]}) == 2


def test_in_place_reads_back_our_write():
    # re-check before undo. Red if: undone although someone re-added that session after the cancel / moved it after the move
    c = ch(kind="cancel_range", date_from="2026-10-10", date_to="2026-10-12")
    op = K.target(c, notice(EDC_THANKS, "2026-10-05"), COURSES, EVENTS, date(2026, 10, 5))["ops"][0]
    gone = [e for e in EVENTS if not (e["uid"] == "BALLET-UID" and e["start"][:10] == "2026-10-10")]
    assert K.in_place(op, gone) and not K.in_place(op, EVENTS)
    mv = K.target(ch(kind="move", date="2026-10-17", new_start="15:00"), notice("", ""), COURSES, EVENTS, date(2026, 10, 1))["ops"][0]
    moved = [e if not (e["uid"] == "BALLET-UID" and e["start"][:10] == "2026-10-17") else
             {**e, "start": "2026-10-17T15:00:00-07:00", "end": "2026-10-17T16:00:00-07:00"} for e in EVENTS]
    assert K.in_place(mv, moved) and not K.in_place(mv, EVENTS)
    # a session re-added by hand for the undo (other uid, same title and time) = no longer as we wrote it; undoing again would add one more
    restored = gone + [{"uid": "gideon-course-undo-x", "summary": op["title"], "start": op["at"], "end": op["at"]}]
    assert not K.in_place(op, restored)
    # a make-up written by decision has request_id with :ok and another uid: recognised by same title and start (never create another on retry)
    add = K.target(ch(kind="add", course="EMS", date="2026-11-27", new_start="13:45"), notice("", ""), COURSES, EVENTS, date(2026, 11, 10))["ops"][0]
    other_uid = [{"uid": "gideon-course-chg:add:ems-piano:20261127T1345:ok", "summary": add["title"], "start": add["at"], "end": add["at"]}]
    assert K.in_place(add, other_uid) and not K.in_place(add, EVENTS)


# ---------------------------------------------------------------- review round 2

def test_wrong_orig_start_is_asked_not_silent():
    # the model copied the original time wrong (10:30) → that day's classes all filtered out → silent "unaffected". Red if: original time not checked against the text / classes that day not matching the time are not asked
    text = "Saturday ballet at 10:00 on October 17 is cancelled."
    c = ch(date="2026-10-17", orig_start="10:30", quote="Saturday ballet at 10:00 on October 17 is cancelled")
    assert K.check(c, notice(text, "2026-10-05"), date(2026, 10, 5), CONF) == "原定 10:30 在原文里找不到"
    t = K.target(c, notice(text, "2026-10-05"), COURSES, EVENTS, date(2026, 10, 5))
    assert t["verdict"] == "ask" and "10:30" in t["reason"]
    ok = ch(date="2026-10-17", orig_start="10:00", quote="Saturday ballet at 10:00 on October 17 is cancelled")
    assert K.plan_change(ok, notice(text, "2026-10-05"), COURSES, EVENTS, date(2026, 10, 5), CONF)["verdict"] == "auto"


def test_auto_only_when_sender_is_that_course_org():
    # mail from another org / forwarded / impersonating that names an EDC class used to be written automatically. Red if: auto without checking sender / org; sources specifying the class key blocked too
    c = ch(kind="cancel_range", date_from="2026-10-10", date_to="2026-10-12",
           quote="the studio will be closed for the Thanksgiving long weekend, Saturday October 10 – Monday October 12")
    other = notice(EDC_THANKS, "2026-10-05", sender="Someone <x@example.com>")
    p = K.plan_change(c, other, COURSES, EVENTS, date(2026, 10, 5), CONF)
    assert p["verdict"] == "ask" and "不是" in p["reason"] and p["ops"]           # writable once decided
    assert K.plan_change(c, {**other, "org": "The Example Dance Centre"}, COURSES, EVENTS, date(2026, 10, 5), CONF)["verdict"] == "auto"
    assert K.plan_change(c, {**other, "course": "edc-ballet"}, COURSES, EVENTS, date(2026, 10, 5), CONF)["verdict"] == "auto"
    ems = notice(EDC_THANKS, "2026-10-05", sender="Example Music School <info@x.com>")
    assert K.plan_change(c, ems, COURSES, EVENTS, date(2026, 10, 5), CONF)["verdict"] == "ask"


def test_more_tentative_words():
    # Red if: unsettled wording like probably / plan to is treated as decided
    for s in ("Class will probably be cancelled on Dec 12.", "We plan to close on Dec 12.", "12 月 12 日打算停课",
              "Closed Dec 12 unless the snow clears.", "12 月 12 日估计停一次"):
        assert K.tentative_word(s), s
    assert K.tentative_word("The studio will be closed on December 12.") == ""


def test_move_past_occurrence_to_future_is_planned():
    # original day past, moved to later (made up next week) → used to be silent as "already past". Red if: past judged by the original date
    c = ch(kind="move", date="2026-10-10", new_date="2026-10-24", new_start="14:00")
    t = K.target(c, notice("", ""), COURSES, EVENTS, date(2026, 10, 12))
    assert t["verdict"] == "auto" and t["ops"][0]["new_day"] == "2026-10-24"
    gone = K.target({**c, "new_date": "2026-10-11"}, notice("", ""), COURSES, EVENTS, date(2026, 10, 12))
    assert gone["verdict"] == "noop" and "过去" in gone["reason"]


def test_all_day_cancel_same_slot_readback():
    # after an all-day session was cancelled someone re-added a same-title all-day entry → at="" was not recognised and undo added another. Red if: _same_slot is always False for all-day
    allday = [{"uid": "AD", "summary": "Mia 芭蕾 ballet camp", "start": f"2026-10-{d}", "end": f"2026-10-{d}",
               "recurrence_id": f"2026-10-{d}"} for d in (10, 17)]
    op = K.target(ch(date="2026-10-10"), notice("", ""), COURSES, allday, date(2026, 10, 1))["ops"][0]
    assert op["at"] == "2026-10-10"
    gone = allday[1:]
    back = gone + [{"uid": "U2", "summary": op["title"], "start": "2026-10-10", "end": "2026-10-11"}]
    assert K.in_place(op, gone) and not K.in_place(op, back)


def test_ordinal_may_date_is_not_tentative():
    # ordinal suffixes of 「May 10th」「May, 3rd」 break the word boundary, the month May taken as vague → every May notice asked. Red if: ordinals / commas not recognised
    for s in ("Classes resume May 10th.", "No class on May 3rd, 2027.", "Closed on May, 10 for the long weekend."):
        assert K.tentative_word(s) == "", s
    assert K.tentative_word("Class on May 10th may be cancelled.") == "may"
