from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from feishu_bot.test_bot import FakeLlm, call, ev, run
from feishu_bot.test_bot import reg as _reg


@pytest.fixture
def reg(_reg):
    return _reg


def test_write_with_bad_args_is_not_held_and_dates_are_frozen(reg, tmp_path):
    # Remove ConfirmGate's preflight -> missing fields get held, relative dates stored raw -> red
    llm = FakeLlm(call("calendar__create_event", {}), {"content": "请问日程标题?"})
    tag, fs, ex = run(ev("建个日程"), reg, llm, tmp=tmp_path)
    assert tag == "replied" and ex.calls == [] and "待确认" not in fs.replies[0][1]
    held = []
    out = B.ConfirmGate(ex, held).execute("calendar.create_event", {"title": "x", "date": "明天", "start": "09:00"},
                                          principal_kind="feishu", principal_id="u")
    assert out.status == "needs_clarification" and len(held) == 1
    assert held[0]["args"]["date"] == "2026-11-06" and held[0]["args"]["duration_min"] == 60
