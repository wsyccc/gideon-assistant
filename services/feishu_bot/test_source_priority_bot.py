# -*- coding: utf-8 -*-
"""Source-priority wiring: replay of a real incident. Fixtures reuse test_bot / test_school_cache_bot (fake model / executor, no network).
Chinese strings are user inputs / model replies (by design)."""
from __future__ import annotations

import importlib
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace as N

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

T = importlib.import_module("feishu_bot.test_bot")
FakeLlm, ev, run, reg, call = T.FakeLlm, T.ev, T.run, T.reg, T.call
SB = importlib.import_module("feishu_bot.test_school_cache_bot")
from feishu_bot import bot as B  # noqa: E402

# publish dates are relative to today: evidence_block only accepts items published within 14 days (real clock); hard-coded dates would expire and go red
def _D(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


FM = {"source": "klasso", "id": "s1", "title": "Family Morning", "published": _D(1), "scraped_note": "来自 10月28日抓取的内容",
      "content": "Family Morning is on Thursday Oct 29, 8:10-8:25 AM. Parents are welcome to join."}
PT = {"source": "exs", "id": "r1", "title": "Parent-Teacher Conferences", "published": _D(2), "scraped_note": "来自 10月29日抓取的内容",
      "content": "Your booking: Parent-Teacher Conference Thursday 3:50 PM - 4:05 PM."}


class CalEx(SB.LiveEx):
    """calendar.events returns the family calendar (conference written as 15:30, conflicting with the portal)."""

    def execute(self, cid, args, **kw):
        out = super().execute(cid, args, **kw)
        if cid == "calendar.events":
            res = {"events": [{"summary": "家长会 Parent-Teacher Conferences", "start": "2026-10-29T15:30:00-07:00"}]}
            out.receipt = N(status="succeeded", result=res, replayed=False)
        return out


def patch(monkeypatch, results=(FM, PT)):
    monkeypatch.setattr(B.SCACHE, "lookup", lambda params, **kw: {"ok": True, "stale": False, "results": list(results)})


def test_morning_question_answers_from_teacher_message_with_source_and_conflict_prompt(reg, tmp_path, monkeypatch):
    # red if: not wired (old behavior) → context lacks source priority / high-priority content / conflict hint
    patch(monkeypatch)
    llm = FakeLlm({"content": "是,8:10-8:25 Family Morning,家长可陪同,据 10-28 Klasso 老师消息;下午 15:50 家长会。日历写的是 15:30,要不要改?"})
    tag, fs, ex = run(ev("今天是不是要 8 点 10 分到校"), reg, llm, ex=CalEx(reg), tmp=tmp_path)
    sent = str(llm.seen[0])
    assert tag == "replied" and "8:10-8:25" in sent and "来源冲突" in sent and "老师消息与门户 > 学校校历" in sent
    assert "15:50" in sent and "15:30" in sent
    assert "据 10-28 Klasso" in fs.replies[-1][1]


def test_calendar_inference_no_class_is_not_a_conclusion(reg, tmp_path, monkeypatch):
    # red if: answering "no school" without source support is allowed (incident: an event name was taken to mean no school)
    patch(monkeypatch, results=())
    llm = FakeLlm({"content": "今天有家长会,所以没课。"}, {"content": "今天不用上学。"})
    tag, fs, _ = run(ev("今天要上学吗"), reg, llm, ex=CalEx(reg), tmp=tmp_path)
    assert "不确定" in fs.replies[-1][1] and "已去查" in fs.replies[-1][1] and "没课" not in fs.replies[-1][1]
    assert any("不得凭活动名" in str(m) for m in llm.seen[-1])        # bounced once


def test_portal_phrase_forces_live_portal_read(reg, tmp_path, monkeypatch):
    # red if: "去 portal 看,别看日历" ("check the portal, not the calendar") still uses cache / calendar (no forced live portal read)
    patch(monkeypatch)
    llm = FakeLlm(call("school__cache_search", {"query": "conference"}),        # wants the cache → blocked
                  call("school__exs_search", {"query": "conference booking"}),
                  {"content": "门户预约页显示 15:50-16:05,据 EXS 门户预约页。日历写的 15:30 不对,要改吗?"})
    ex = CalEx(reg)
    tag, fs, _ = run(ev("去 portal 看我们约的几点,别看日历"), reg, llm, ex=ex, tmp=tmp_path)
    assert [c[0] for c in ex.calls if c[0].startswith("school.")] == ["school.exs_search"]
    assert "15:50-16:05" in fs.replies[-1][1] and "据 EXS 门户" in fs.replies[-1][1]


def test_portal_request_not_satisfied_by_klasso_refresh(reg, tmp_path, monkeypatch):
    # red if: parent asks for the portal but only refreshing Klasso lets the answer through (EXS not actually read)
    patch(monkeypatch)
    llm = FakeLlm(call("school__klasso_search", {"query": "conference"}), {"content": "15:50,据 Klasso。"}, {"content": "15:50,据 Klasso。"})
    tag, fs, _ = run(ev("去 portal 看我们约的几点,别看日历"), reg, llm, ex=CalEx(reg), tmp=tmp_path)
    assert "没能实时查" in fs.replies[-1][1]
