# -*- coding: utf-8 -*-
"""Domain source priority: priority table / trigger detection / conflict detection / reply gate / evidence block.
Pure functions, no DB or network. Question and reply strings are Chinese family I/O by design."""
from __future__ import annotations

from datetime import date

import pytest

from gideon.gateway import srcprio as SP

FM = {"source": "klasso", "id": "s1", "title": "Family Morning", "published": "2026-10-28", "scraped_note": "来自 10月28日抓取的内容",
      "content": "Dear families, Family Morning is on Thursday Oct 29, 8:10-8:25 AM. Parents are welcome to join."}
PT = {"source": "exs", "id": "r1", "title": "Parent-Teacher Conferences", "published": "2026-10-27", "scraped_note": "来自 10月29日抓取的内容",
      "content": "Your booking: Parent-Teacher Conference Thursday 3:50 PM - 4:05 PM with Ms. Lee."}


def lookup_ok(params):
    return {"ok": True, "stale": False, "results": [FM, PT]}


def test_tier_table_is_code_defined_and_ordered():
    # Fails if: the priority table is scrambled (teacher/portal not first, family calendar not last)
    c = SP.load()
    assert [t["id"] for t in c.tiers] == ["teacher-and-portal", "school-calendar", "family-calendar"]
    assert SP.priority_text().startswith("老师消息与门户 > 学校校历 > 家庭出行日历")
    assert set(c.tiers[0]["sources"]) == {"klasso", "exs"}


def test_triggers_and_portal_words():
    # Fails if: a school-schedule question is not recognized (guard inactive) / "check the portal" is not a forced live read
    assert SP.is_school_question("今天是不是要 8 点 10 分到校") and SP.is_school_question("去 portal 看我们约的几点,别看日历")
    assert not SP.is_school_question("明天天气怎么样")
    assert SP.wants_portal("去 portal 看我们约的几点,别看日历") and not SP.wants_portal("今天几点到校")


@pytest.mark.parametrize("q,school", [
    ("这周日几点上滑冰课", False), ("这周日中午12:45，Mia还有没有滑冰课？", False), ("钢琴课几点上课", False),
    ("这周末社区课几点", False), ("明天学校有游泳课吗", True), ("今天几点到校", True), ("EXS 的 art class 几点上课", True),
    ("今天几点放学,放学后有钢琴课吗", True), ("中文学校几点上课", False), ("钢琴老师几点到", False),
    ("今天学校音乐课几点，钢琴课几点", True)])
def test_extracurricular_course_is_not_school_question(q, school):
    # Fails if: an extracurricular class question containing "what time / class" is treated as a school question (the
    # evidence block would push Klasso / EXS and a "no school on weekends" answer), or a question that names school /
    # a school-only subject like swimming is wrongly excluded
    assert SP.is_school_question(q) is school


def test_course_generic_must_be_triggers(tmp_path):
    # Fails if: course_generic containing a word missing from triggers (typo) is silently accepted
    bad = tmp_path / "sp.toml"
    bad.write_text(SP.CONFIG.read_text(encoding="utf-8").replace('course_generic = ["几点"', 'course_generic = ["几点钟"'), encoding="utf-8")
    with pytest.raises(ValueError):
        SP.load.__wrapped__(bad)


def test_conflict_family_morning_and_conference():
    # Fails if: high-priority 15:50 vs calendar 15:30 mismatch is not detected (a calendar entry with the wrong conference time)
    cal = [{"summary": "家长会 Parent-Teacher Conferences", "start": "2026-10-29T15:30:00-07:00"},
           {"summary": "Family Morning", "start": "2026-10-29T08:10:00-07:00"}]
    texts = [f"{r['title']} {r['content']}" for r in (FM, PT)]
    cs = SP.detect_conflicts(texts, cal)
    assert [(c["topic"], c["calendar"], SP.hhmm(c["high"][0])) for c in cs] == [("家长会", "15:30", "15:50")]     # Family Morning 8:10 matches -> not reported
    t = SP.conflict_text(cs)
    assert "15:50" in t and "15:30" in t and "日历要不要改" in t and "没确认不要改" in t
    assert SP.detect_conflicts(texts, [{"summary": "家长会", "start": "2026-10-29T15:50:00-07:00"}]) == []


def test_evidence_block_has_priority_sources_and_conflict():
    # Fails if: the evidence block lacks the priority rules / high-source content / conflict hint
    blk, got = SP.evidence_block("今天几点到校", lookup=lookup_ok, today=date(2026, 10, 29),
                                 events=[{"summary": "家长会", "start": "2026-10-29T15:30:00-07:00"}])
    assert got and "老师消息与门户 > 学校校历 > 家庭出行日历" in blk and "8:10-8:25" in blk and "来源冲突" in blk and "⛔ 不得凭活动名" in blk


def test_evidence_block_empty_forces_live_and_lookup_failure_does_not_raise():
    # Fails if: a cache failure propagates to the bot (breaking the reply) / no hit doesn't force a live query
    def boom(p):
        raise RuntimeError("db down")
    blk, got = SP.evidence_block("今天几点到校", lookup=boom)
    assert not got and "实时查" in blk and "不确定,已去查" in blk


@pytest.mark.parametrize("reply,ev,want", [
    ("是,8:10-8:25 Family Morning,家长可陪同。据 10-28 Klasso 老师消息。", True, ""),
    ("是,8:10-8:25 Family Morning。", True, "no_source"),
    ("今天有 Parent-Teacher Conferences,所以没课。", False, "unsupported"),
    ("今天没课,据学校校历。", True, ""),
    ("这个我现在不确定,已去查。", False, ""),
    ("好的,已经记下了。", False, ""),
])
def test_check_reply(reply, ev, want):
    # Fails if: a conclusion without a source / an unsupported "no class" passes
    assert SP.check_reply(reply, high_evidence=ev) == want


def test_old_conference_notice_not_used_for_conflict():
    # Fails if: an old (>14 days) same-name conference time is used to flag today's calendar as wrong
    old = {**PT, "published": "2026-09-01"}
    blk, _ = SP.evidence_block("家长会几点", lookup=lambda p: {"results": [old]}, today=date(2026, 10, 29),
                               events=[{"summary": "家长会", "start": "2026-10-29T15:30:00-07:00"}])
    assert "来源冲突" not in blk


def test_undated_notice_not_used_for_conflict():
    # Fails if: undated items take part in conflict detection (an old notice flags today's calendar)
    und = {**PT, "published": ""}
    blk, _ = SP.evidence_block("家长会几点", lookup=lambda p: {"results": [und]}, today=date(2026, 10, 29),
                               events=[{"summary": "家长会", "start": "2026-10-29T15:30:00-07:00"}])
    assert "来源冲突" not in blk
