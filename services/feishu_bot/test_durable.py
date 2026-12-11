# -*- coding: utf-8 -*-
"""Event persistence + recoverable confirmed execution: a crash loses neither the action nor the result reply. All-fake fs / executor, no network."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B  # noqa: E402
from feishu_bot import listener as L  # noqa: E402

_tb = importlib.import_module("feishu_bot.test_bot")
FakeLlm, FakeFs, FakeEx, ev, reg, run, call = _tb.FakeLlm, _tb.FakeFs, _tb.FakeEx, _tb.ev, _tb.reg, _tb.run, _tb.call


def test_confirm_clears_exec_record_after_reply(reg, tmp_path):
    # Red: executing.json not cleared after the reply is sent -> the record stays forever and is resent on every startup
    llm = FakeLlm(call("calendar__create_event", {"title": "x", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}), {"content": "好"})
    _, fs, ex = run(ev("建"), reg, llm, tmp=tmp_path)
    run(ev("做", mid="om_2"), reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    assert B._load(tmp_path / "executing.json", {}) == {}


def test_reply_failure_keeps_result_and_recovery_resends_without_rerun(reg, tmp_path):
    # Red: execution result not persisted / execution rerun on recovery -> reply lost or side effects done twice
    llm = FakeLlm(call("calendar__create_event", {"title": "x", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}), {"content": "好"})
    _, fs, ex = run(ev("建"), reg, llm, tmp=tmp_path)
    real = fs.reply_text

    def boom(*a, **k):
        raise RuntimeError("发送失败")
    fs.reply_text = boom
    try:
        run(ev("做", mid="om_2"), reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    except RuntimeError:
        pass
    assert len(ex.calls) == 1 and B._load(tmp_path / "executing.json", {})
    fs.reply_text = real
    assert B.recover_executions(tmp_path, fs=fs, reg=reg, executor=ex) == 1
    assert len(ex.calls) == 1 and "已按确认执行" in fs.replies[-1][1]
    assert B._load(tmp_path / "executing.json", {}) == {}


def test_crash_while_running_replays_with_original_request_id(reg, tmp_path):
    # Red: recovery uses a different idempotency key -> the executor treats it as a new request and does it again
    item = {"cap": "calendar.create_event", "args": {"title": "x", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}}
    B.exec_begin(tmp_path, "k", {"ts": 0, "src": "om_1", "items": [item]}, kind="feishu", pid="ou_alex", mid="om_2")
    fs, ex = FakeFs(), FakeEx(reg)
    assert B.recover_executions(tmp_path, fs=fs, reg=reg, executor=ex) == 1
    assert ex.calls[0][4] == B.request_id_for("om_1", item) and fs.replies


def test_pending_mark_written_before_pool_and_cleared(tmp_path, monkeypatch):
    # Red: on_message does not persist the marker first -> messages lost on restart during buffering
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path))
    f = L._pending_mark("om_9", "elsa")
    assert json.loads(f.read_text())["key"] == "om_9"
    L._clear_pending_mark("elsa", "om_9")
    assert not f.exists()
