# -*- coding: utf-8 -*-
"""Elsa must not promise a "later" follow-up the system can't do (bl-32c6cbe5): a promise in a reply needs a really queued task behind it, else it is cut and the truth is said. Pure function + agent recording task ids, fake executor / fake model."""
from __future__ import annotations

import pytest

from gideon.core.executor import Outcome
from gideon.gateway import agent
from gideon.gateway import promise as PM

#: sample reply after a calendar read timed out
LIVE_1221 = "读日历这次超时了。写日历的能力我是有的,等会儿数据源缓过来我就把它建上,不用再麻烦你重复说一遍。"
QUEUED = [{"capability": "calendar.create_event", "status": "unknown", "task": "om_1-abc",
           "result": {"status": "unknown", "pending": True, "message": "没写成,但什么都没写…已排队自动重试"}}]


def test_replay_1221_promise_without_queue_becomes_honest():
    # Red if: the promise sentence goes out as is (nothing will ever create the event); or it is cut without telling Alex the write did not happen
    out = PM.guard(LIVE_1221, [{"capability": "calendar.events", "status": "failed", "result": {"status": "failed"}}])
    for bad in ("等会儿", "缓过来", "不用再麻烦", "重复说一遍", "我就把它建上"):
        assert bad not in out
    assert out.endswith(PM.HONEST_WRITE) and "这次没写上,你可以稍后再叫我一次" in out
    assert "读日历这次超时了" in out and "写日历的能力我是有的" in out        # facts without a promise are kept
    assert PM.guard(out) == out                                               # idempotent: the honest sentence isn't itself read as a promise


def test_promise_with_queued_task_keeps_text_and_adds_queued_line():
    # Red if: queued but cut as "not written"; or a task is queued and the reply lacks "已排队,会在原话题告诉你结果"
    out = PM.guard(LIVE_1221, QUEUED)
    assert out.startswith(LIVE_1221) and out.endswith("已排队,会在原话题告诉你结果。")
    assert PM.guard(out, QUEUED) == out                                       # idempotent, not appended twice
    assert PM.guard("没写成,先这样。", QUEUED).endswith("已排队,会在原话题告诉你结果。")
    own = "没写上,但已排队重试,结果会回这里。"
    assert PM.guard(own, QUEUED) == own                                       # the model already said it is queued: not appended


@pytest.mark.parametrize("text", [
    "请稍后再试。", "稍后你再试一次。", "你可以稍后再叫我一次。", "明天 9 点复诊我已经建好了。", "一会儿雨就停了。",
    "今天晚点下雨,带伞。", "已排队重试。", "原邮件这次没读到。过一会儿再问我一次,我重新去 Gmail 读。", "没有后续。", "",
])
def test_not_promises_pass_through(text):
    # Red if: telling the user to come back later / weather talk / a finished action is cut as a promise
    assert PM.promise_sentences(text) == [] and PM.guard(text) == text


@pytest.mark.parametrize("text", [
    "等会儿数据源缓过来我就把它建上。", "稍后我再查一次。", "我会补上的。", "过一会儿我帮你提醒。", "等会儿我会通知你结果。",
    "好的,不用你再说一遍。", "缓过来我就写。", "先这样,回头我给你补建。", "稍等,我再试一下。",
])
def test_promises_without_queue_removed(text):
    # Red if: any phrasing of "I will do it later" slips through (稍后 / 等会儿 / 缓过来 / 我会补上 / 不用你再说)
    out = PM.guard(text)
    assert PM.promise_sentences(out) == [] and out.endswith((PM.HONEST_WRITE, PM.HONEST_OTHER))


def test_queued_tasks_only_counts_pending_unknown():
    # Red if: an unqueued result (failed / plain unknown / no result) counts as queued -> the promise passes
    assert PM.queued_tasks(QUEUED) == ["om_1-abc"]
    assert PM.queued_tasks([{"capability": "x", "result": {"status": "failed", "pending": True}}]) == []
    assert PM.queued_tasks([{"capability": "x", "result": {"status": "unknown"}}]) == []
    assert PM.queued_tasks([{"capability": "x"}, "junk", None]) == []


def test_agent_records_task_id_for_pending_write(tmp_path):
    # Red if: handle does not record the queued task id in calls -> the exit gate sees no queue and cuts it as an empty promise
    from tests.test_gateway import NOW, ScriptedLLM, call, reg_with_test_caps

    reg = reg_with_test_caps(tmp_path)

    class Ex:
        holds_writes = False

        def __init__(self):
            self.reg = reg

        def normalized_hash(self, cid, args):
            return None

        def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
            return Outcome("unknown", cid, "没写成,但什么都没写。已排队自动重试", pending=True)

    llm = ScriptedLLM([call("t__write", {"name": "复诊"}), {"content": "等会儿我就建上"}])
    r = agent.handle("明天 9 点复诊", principal_kind="cli", principal_id="alex", message_id="m9", llm=llm, executor=Ex(), now=NOW)
    tasks = PM.queued_tasks(r.calls)
    assert len(tasks) == 1 and tasks[0].startswith("m9-")
    out = PM.guard(r.text, r.calls)
    assert out.endswith(PM.QUEUED_TEXT) and "等会儿我就建上" in out
    assert PM.guard(r.text, [{**c, "result": {"status": "failed"}} for c in r.calls]) == PM.HONEST_WRITE     # not queued -> cut
