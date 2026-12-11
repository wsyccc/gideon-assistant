# -*- coding: utf-8 -*-
"""Thinking-effort policy (the local Inkling 2 Mini server accepts minimal / low / medium / high / xhigh).
User messages in parametrized inputs are Chinese family I/O by design."""
from __future__ import annotations

import pytest

from gideon.gateway import thinking
from gideon.gateway.llm import LocalLLM


@pytest.mark.parametrize("text", ["现在几点", "今天天气", "家里几度", "客厅空调开着吗"])
def test_instant_off(text):
    assert thinking.decide(text)[0] is None


@pytest.mark.parametrize("text", ["帮我回老师邮件", "为什么告警", "把这段翻译成英文", "帮我查下为什么家里几度这么高", "今天学校有课吗"])
def test_default_is_work_effort(text):
    # Fails if: drafting / diagnosis / school questions run without thinking, or not at the WORK level
    assert thinking.decide(text)[0] == thinking.WORK


def test_unsure_defaults_work_effort():
    assert thinking.decide("嗯")[0] == thinking.WORK


def test_repeat_is_xhigh_and_reason():
    eff, why = thinking.decide("现在几点", escalate_why="repeat")
    assert eff == "xhigh" and "repeat" in why
    assert thinking.decide("x", level="high")[0] == "xhigh"


def test_normalize_accepts_all_five_and_rejects_unknown():
    # Fails if: normalize maps high to another level (the old Qwen-era high->xhigh), or accepts an unknown level
    for e in ("minimal", "low", "medium", "high", "xhigh"):
        assert thinking.normalize(f" {e.upper()} ") == e
    assert thinking.normalize("") is None and thinking.normalize(None) is None
    with pytest.raises(ValueError):
        thinking.normalize("ultra")


class _Caps:
    thinking_efforts = ("low", "medium", "xhigh")       # old Qwen caps: no high / minimal


class _Inkling:
    thinking_efforts = ("minimal", "low", "medium", "high", "xhigh")


class _Client:
    def __init__(self, caps=_Caps):
        self.caps = caps

    def capabilities(self):
        return self.caps()


def _llm(caps=_Caps):
    llm = LocalLLM.__new__(LocalLLM)
    llm.client = _Client(caps)
    return llm


def test_fit_goes_down_never_up_and_warns(caplog):
    # Fails if: unsupported high is raised to xhigh (much slower), or lowered silently (no warning)
    with caplog.at_level("WARNING", logger="gideon.thinking"):
        assert thinking.fit("high", _Caps.thinking_efforts) == "medium"
    assert "high" in caplog.text and "medium" in caplog.text
    assert thinking.fit("minimal", _Caps.thinking_efforts) is None       # nothing supported below = thinking off
    assert thinking.fit("medium", ("xhigh",)) is None                    # never step up
    assert thinking.fit(None, _Inkling.thinking_efforts) is None


def test_thinking_for_uses_server_caps():
    # Fails if: thinking_for ignores caps (Inkling supports high but it gets lowered / raised)
    ink, old = _llm(_Inkling), _llm(_Caps)
    assert [ink.thinking_for(e) for e in ("minimal", "high", "xhigh")] == ["minimal", "high", "xhigh"]
    assert old.thinking_for("high") == "medium" and old.thinking_for("medium") == "medium"
    assert ink.thinking_for(None) is None


def test_work_effort_is_single_source():
    # Fails if: the runner default and Elsa's default / drafting level are defined separately (drift risk)
    from gideon.agents import runner
    assert runner.THINK_EFFORT == thinking.WORK
    assert thinking.decide("帮我回老师邮件")[0] == thinking.WORK and thinking.decide("嗯")[0] == thinking.WORK


class _RecClient:
    """Fake local_llm.Client: records max_tokens / thinking passed to chat; caps include the context window."""
    def __init__(self, window=65536):
        self.calls, self.window = [], window

    def capabilities(self):
        class C:
            thinking_efforts = _Inkling.thinking_efforts
            context_window = self.window
        return C()

    def chat(self, messages, **kw):
        from local_llm.client import Result
        self.calls.append(kw)
        return Result(ok=True, text="x", finish_reason="stop")


def _rec_llm(window=65536):
    from gideon.gateway.llm import LLMConfig
    cl = _RecClient(window)
    return LocalLLM(LLMConfig(base_url="http://x/v1"), client=cl), cl


def test_thinking_adds_tokens_by_effort(monkeypatch):
    monkeypatch.setattr("gideon.gateway.capcatalog.inject", lambda m, **kw: m)
    # Fails if: thinking is on but no thinking tokens are added (Inkling high on one letter uses ~3800 tokens for thinking +
    # answer; a 4000 cap truncates and falls back to the cloud)
    from gideon.gateway.llm import DEFAULT_MAX_TOKENS, THINK_TOKENS
    llm, cl = _rec_llm()
    for e in (None, "medium", "high", "xhigh"):
        llm.chat([{"role": "user", "content": "你好"}], [], effort=e)
    got = [c["max_tokens"] for c in cl.calls]
    assert got == [DEFAULT_MAX_TOKENS] + [DEFAULT_MAX_TOKENS + THINK_TOKENS[e] for e in ("medium", "high", "xhigh")]
    assert got[1] < got[2] < got[3]


def test_thinking_tokens_shrink_to_fit_window_never_below_answer_budget(monkeypatch):
    # Fails if: a large prompt plus thinking budget exceeds the window -> the client rejects it as context_overflow (breaking
    # requests that used to fit with 4000); or it shrinks below the answer budget
    from local_llm.client import context as X
    monkeypatch.setattr("gideon.gateway.capcatalog.inject", lambda m, **kw: m)     # catalog injection is tested separately; only the body counts here
    from gideon.gateway.llm import DEFAULT_MAX_TOKENS
    msgs = [{"role": "user", "content": "字" * 40000}]
    est, _ = X.message_tokens(msgs)
    llm, cl = _rec_llm(window=est + 1024 + 9000)          # only 9000 left in the window for output
    llm.chat(msgs, [], effort="xhigh")
    assert cl.calls[-1]["max_tokens"] == 9000 and X.input_budget(9000, window=est + 1024 + 9000) >= est
    llm2, cl2 = _rec_llm(window=est + 1024 + 100)         # not even the answer budget fits: still pass the answer budget (the library reports overflow)
    llm2.chat(msgs, [], effort="xhigh")
    assert cl2.calls[-1]["max_tokens"] == DEFAULT_MAX_TOKENS


def test_runner_background_defaults_to_batch_interactive_to_work(monkeypatch):
    # Fails if: background tool-less jobs don't default to BATCH (high, accuracy first), interactive jobs are raised to high
    # (the 90 s interactive cap would time out), or an explicit think from the caller is overridden by the default
    from gideon.agents import runner as R
    from gideon.agents.base import AgentTask
    monkeypatch.setattr("gideon.gateway.capcatalog.inject", lambda m, **kw: m)
    llm, cl = _rec_llm()
    for t in (AgentTask(name="a", prompt="p", expect="text", priority="background"),
              AgentTask(name="b", prompt="p", expect="text"),
              AgentTask(name="c", prompt="p", expect="text", priority="background", think="medium")):
        R.QwenBackend(llm).run(t)
    assert [c["thinking"] for c in cl.calls] == [thinking.BATCH, thinking.WORK, "medium"]
    assert thinking.BATCH == "high" and thinking.WORK == "medium"


def test_thinking_tokens_still_added_when_window_unknown():
    # Fails if: an unknown window yields only the answer budget -- xhigh thinking then eats all 4000 tokens and gets truncated
    from gideon.gateway.llm import DEFAULT_MAX_TOKENS, THINK_TOKENS
    llm, cl = _rec_llm()

    def boom():
        raise RuntimeError("caps unavailable")
    cl.capabilities = boom
    assert llm.max_tokens_for([{"role": "user", "content": "x"}], [], "xhigh") == DEFAULT_MAX_TOKENS + THINK_TOKENS["xhigh"]
