# -*- coding: utf-8 -*-
"""Replay of a real failure: asked to create an appointment, Elsa timed out reading the calendar and promised "I'll create it once it recovers",
while nothing in the system would ever do it. The `say` exit passes the gateway/promise gate: no queued task -> remove the promise and say so; queued -> append "已排队,会在原话题告诉你结果". Fake model / fake executor."""
from __future__ import annotations

from feishu_bot import test_bot as TB
from gideon.core.executor import Outcome

reg = TB.reg                      # fixture: reuse test_bot's registry (with Alex's open_id)
FakeEx, FakeLlm, call, ev, run = TB.FakeEx, TB.FakeLlm, TB.call, TB.ev, TB.run

PROMISE = "读日历这次超时了。写日历的能力我是有的,等会儿数据源缓过来我就把它建上,不用再麻烦你重复说一遍。"


class TimeoutEx(FakeEx):
    """calendar.events read times out (HA read TimeoutError); other capabilities go to the parent class."""

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        if cid == "calendar.events":
            self.calls.append((cid, args, principal_kind, principal_id, request_id))
            return Outcome("failed", cid, "执行失败:ha_api.py:TimeoutError: timed out")
        return super().execute(cid, args, principal_kind=principal_kind, principal_id=principal_id, request_id=request_id)


def test_replay_1221_elsa_empty_promise_never_reaches_alex(reg, tmp_path):
    # Red if: PM.guard removed from say -> the reply still says "I'll create it once the source recovers" (no task behind it)
    llm = FakeLlm(call("calendar__events", {"calendar": "family", "date": "2026-12-22"}), {"content": PROMISE})
    tag, fs, ex = run(ev("明天 9 点 去图书馆还书"), reg, llm, ex=TimeoutEx(reg), tmp=tmp_path)
    sent = fs.replies[0][1]
    assert tag == "replied" and [c[0] for c in ex.calls] == ["calendar.events"]      # nothing was created
    for bad in ("等会儿", "缓过来", "不用再麻烦", "重复说一遍"):
        assert bad not in sent
    assert "这次没写上,你可以稍后再叫我一次" in sent


def test_replay_1221_queued_write_reply_carries_queue_line(reg, tmp_path):
    # Red if: with a queued task (write returns unknown + pending) the reply lacks "queued, will report in the original thread", or the promise is wrongly removed
    class QueueEx(FakeEx):
        def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
            self.calls.append((cid, args, principal_kind, principal_id, request_id))
            return Outcome("unknown", cid, "没写成,但什么都没写(写入前失败)。已排队自动重试", pending=True)

    llm = FakeLlm(call("ha__presence", {}), {"content": "读日历这次超时了,稍后我再试。"})
    tag, fs, ex = run(ev("明天 9 点 去图书馆还书"), reg, llm, ex=QueueEx(reg), tmp=tmp_path)
    sent = fs.replies[0][1]
    assert tag == "replied" and "已排队,会在原话题告诉你结果" in sent and "稍后我再试" in sent
