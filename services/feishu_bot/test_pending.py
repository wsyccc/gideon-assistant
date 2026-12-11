# -*- coding: utf-8 -*-
"""Pending lifecycle: an interjected question does not void it; a new proposal replaces it and says so. Replays a real lesson-scheduling thread."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_tb = importlib.import_module("feishu_bot.test_bot")
FakeLlm, ev, reg, run, call = _tb.FakeLlm, _tb.ev, _tb.reg, _tb.run, _tb.call


def test_interleaved_question_keeps_pending_one_do_executes(reg, tmp_path):
    # Lesson replay: after holding, ask about the address, then "做" ("do") once executes it; old behavior (any interjection voids) -> red
    llm = FakeLlm(call("calendar__create_event", {"title": "x", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}), {"content": "好"}, {"content": "在 A 路 1 号"})
    _, fs, ex = run(ev("建"), reg, llm, tmp=tmp_path)
    run(ev("地址是哪?", mid="om_2"), reg, llm, ex=ex, fs=fs, tmp=tmp_path)
    tag, *_ = run(ev("做", mid="om_3"), reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    assert tag == "confirmed" and len(ex.calls) == 1


def test_new_proposal_replaces_old_and_says_so(reg, tmp_path):
    # Only one pending per thread; a new proposal says "上一条待确认作废" ("previous pending voided"); remove the notice -> red
    llm = FakeLlm(call("calendar__create_event", {"title": "x", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}), {"content": "好"},
                  call("calendar__create_event", {"title": "y", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}), {"content": "改成 y"})
    _, fs, ex = run(ev("建"), reg, llm, tmp=tmp_path)
    run(ev("改成y", mid="om_2"), reg, llm, ex=ex, fs=fs, tmp=tmp_path)
    assert "上一条待确认作废" in fs.replies[-1][1]
    run(ev("做", mid="om_3"), reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    assert [c[1] for c in ex.calls] == [{"title": "y", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}]
