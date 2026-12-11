# -*- coding: utf-8 -*-
"""Day brief full-day list: collection / missed-item detection / code template / duplicate flags. Pure functions, no network.

Test inputs are Chinese family event titles and replies (by design)."""
from __future__ import annotations

from datetime import date, datetime, timezone

from gideon.connectors import calendar as CAL
from gideon.gateway import daybrief as DB

D = date(2026, 10, 31)
EVS = [
    {"summary": "到达芭蕾课", "start": "2026-10-31T11:40:00-07:00", "end": "2026-10-31T12:40:00-07:00", "all_day": False, "location": ""},
    {"summary": "Mia钢琴演奏", "start": "2026-10-31T10:00:00-07:00", "end": "2026-10-31T11:00:00-07:00", "all_day": False,
     "location": "Harborview Community Hall"},
    {"summary": "钢琴课", "start": "2026-10-31T14:15:00-07:00", "end": "2026-10-31T15:00:00-07:00", "all_day": False, "location": ""},
]
SCHOOL = {"open": False, "basis": ["周末(校历没写周末上课)"]}


def run(cap, params):
    return {"calendar.events": {"events": EVS, "duplicates": []}, "school.day_status": SCHOOL}[cap]


def brief():
    return DB.collect(D, run=run, lookup=lambda p: {"results": []})


def test_target_date_today_tomorrow_and_non_questions():
    # Fails if: "what am I doing today" is not recognised as a day-list question, or small talk is misclassified
    now = datetime(2026, 10, 31, 8, 0, tzinfo=timezone.utc)
    assert DB.target_date("看看今天要做啥", now) == D
    assert DB.target_date("明天有什么安排", now) == date(2026, 11, 1)
    assert DB.target_date("今天天气怎么样", now) is None


def test_replay_1031_brief_has_all_events_and_school_closed():
    # Fails if: the list misses the recital / ballet / piano lesson, or the school line does not say closed (incident replay)
    b = brief()
    blk = DB.prompt_block(b)
    for s in ("10:00 Mia钢琴演奏", "11:40 到达芭蕾课", "14:15 钢琴课", "学校:不上学"):
        assert s in blk
    assert blk.index("10:00") < blk.index("11:40") < blk.index("14:15")


def test_check_reply_catches_missed_event_and_school_open_claim():
    # Fails if: a reply mentioning only ballet and claiming "school is open" is not caught
    b = brief()
    bad = DB.check_reply("今天就一件事:11:40 到达芭蕾课。周六学校开着。", b)
    assert any("钢琴演奏" in x for x in bad) and any("钢琴课" in x for x in bad) and any("school closed" in x for x in bad)


def test_check_reply_accepts_complete_paraphrase():
    # Fails if: a complete answer (colloquial times, school closed) is rejected
    good = "上午10点有Mia钢琴演奏,11点40分到达芭蕾课,下午2点15分钢琴课。周六学校不上课。"
    assert DB.check_reply(good, brief()) == []


def test_render_template_contains_everything():
    # Fails if: the code template misses an item (fallback broken)
    t = DB.render(brief())
    assert DB.check_reply(t, brief()) == [] and "不上学" in t


def test_collect_returns_none_when_calendar_unreadable():
    # Fails if: a calendar read failure raises and breaks the reply instead of falling back
    def boom(cap, p):
        raise RuntimeError("x")
    assert DB.collect(D, run=boom) is None


def test_mark_duplicates_keeps_both_and_flags():
    # Fails if: two entries with the same title and time are merged/hidden or not flagged as duplicates
    evs = [{"summary": "钢琴课", "start": "2026-10-31T14:15:00-07:00", "uid": "a"},
           {"summary": "钢琴课", "start": "2026-10-31T14:15:00-07:00", "uid": "b"},
           {"summary": "芭蕾", "start": "2026-10-31T11:40:00-07:00", "uid": "c"}]
    d = CAL.mark_duplicates(evs)
    assert len(evs) == 3 and d == [{"summary": "钢琴课", "start": "2026-10-31T14:15:00-07:00", "count": 2, "uids": ["a", "b"]}]
    assert evs[0]["duplicate_count"] == 2 and "duplicate_count" not in evs[2]
