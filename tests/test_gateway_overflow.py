# -*- coding: utf-8 -*-
"""On context overflow, compress and retry once; if still too long, attach what this turn found to the exception for the fallback.
Seen live: after listing all capabilities with 71 tools + three whole mail threads, context_overflow in round 7 threw everything away."""
from __future__ import annotations

import pytest

from gideon.gateway import agent as A
from gideon.gateway import toolpick as TP
from gideon.gateway.llm import LLMUnavailable
from tests.test_gateway import NOW, ScriptedLLM, call, make


def test_shrink_cuts_only_long_tool_results():
    # Red check: dropping the whole message (breaks tool_call pairing) or cutting the user's own words too
    msgs = [{"role": "user", "content": "u" * 9000}, {"role": "tool", "tool_call_id": "a", "content": "x" * 9000},
            {"role": "tool", "tool_call_id": "b", "content": "short"}]
    keep = [dict(m) for m in msgs]
    A.shrink_tool_results(msgs, keep=100)
    assert len(msgs) == 3 and msgs[0] == keep[0] and msgs[2] == keep[2]
    assert msgs[1]["tool_call_id"] == "a" and len(msgs[1]["content"]) < 160 and "掐短" in msgs[1]["content"]


class Overflowing(ScriptedLLM):
    """None in the script = context overflow this round."""

    def chat(self, messages, tools_, effort=None):
        if self.replies and self.replies[0] is None:
            self.replies.pop(0)
            self.seen.append((list(messages), [t["function"]["name"] for t in tools_]))
            raise LLMUnavailable("Qwen unavailable: context_overflow (est. 61134)")
        return super().chat(messages, tools_, effort)


def ask(llm, ex):
    return A.handle("查一下", principal_kind="cli", principal_id="alex", message_id="m-over", llm=llm, executor=ex, now=NOW)


def test_overflow_retries_once_with_fewer_tools(tmp_path):
    # Red check: raising straight on overflow → all the local model found is wasted
    ex, _ = make(tmp_path)
    llm = Overflowing([call(TP.LIST_ALL_SPEC["function"]["name"], {}), call("t__read", {"n": 2}), None, {"content": "查好了"}])
    assert ask(llm, ex).text == "查好了"
    before, after = llm.seen[2][1], llm.seen[3][1]
    assert {"t__read", "t__write"} <= set(before) and "t__read" in after and "t__write" not in after


def test_second_overflow_carries_calls_to_the_fallback(tmp_path):
    # Red check: exception lacks this turn's calls → fallback has no material; endless retry
    ex, _ = make(tmp_path)
    llm = Overflowing([call("t__read", {"n": 2}), None, None, {"content": "should not get here"}])
    with pytest.raises(LLMUnavailable) as e:
        ask(llm, ex)
    assert [c["capability"] for c in e.value.partial_calls] == ["t.read"] and len(llm.replies) == 1


def test_overflow_before_any_call_is_not_retried(tmp_path):
    ex, _ = make(tmp_path)
    llm = Overflowing([None, {"content": "should not get here"}])
    with pytest.raises(LLMUnavailable) as e:
        ask(llm, ex)
    assert e.value.partial_calls == [] and len(llm.replies) == 1
