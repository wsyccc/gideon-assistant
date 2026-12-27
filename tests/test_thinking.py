# -*- coding: utf-8 -*-
"""Thinking-effort policy (the local Inkling 2 Mini server accepts minimal / low / medium / high / xhigh).
User messages in parametrized inputs are Chinese family I/O by design."""
from __future__ import annotations

import pytest

from gideon.gateway import thinking
from gideon.gateway.llm import LocalLLM


@pytest.mark.parametrize("text", ["现在几点", "今天天气", "家里几度", "客厅空调开着吗"])
def test_instant_is_medium_not_off(text):
    # Red if: instant read-only short queries go back to off / low (with thinking off Qwen is practically unusable)
    assert thinking.decide(text)[0] == "medium" == thinking.WORK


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


def test_normalize_accepts_medium_up_and_rejects_low_and_unknown():
    # Red if: normalize changes high to another level (the old Qwen-era high->xhigh), or lets minimal / low / unknown levels through
    for e in ("medium", "high", "xhigh"):
        assert thinking.normalize(f" {e.upper()} ") == e
    assert thinking.normalize("") is None and thinking.normalize(None) is None      # not given = the caller fills in WORK
    for bad in ("minimal", "low", " LOW ", "ultra", "off"):
        with pytest.raises(ValueError):
            thinking.normalize(bad)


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


def test_fit_goes_down_to_medium_then_up_never_off_and_warns(caplog):
    # Red if: an unsupported high is raised to xhigh (much slower) instead of lowered to medium, lowered silently (no warning),
    # or thinking is turned off when medium is not accepted (it now looks upward for an accepted level)
    with caplog.at_level("WARNING", logger="gideon.thinking"):
        assert thinking.fit("high", _Caps.thinking_efforts) == "medium"
    assert "high" in caplog.text and "medium" in caplog.text
    caplog.clear()
    with caplog.at_level("WARNING", logger="gideon.thinking"):
        assert thinking.fit("medium", ("high", "xhigh")) == "high"       # nearest level above
        assert thinking.fit("medium", ("xhigh",)) == "xhigh"
    assert "medium" in caplog.text and "xhigh" in caplog.text
    assert thinking.fit(None, _Inkling.thinking_efforts) == "medium"     # not given = WORK, not off
    with pytest.raises(LookupError):                                    # no level >= medium accepted: raise, ⛔ no turning thinking off
        thinking.fit("medium", ("minimal", "low"))


def test_thinking_for_uses_server_caps():
    # Fails if: thinking_for ignores caps (Inkling supports high but it gets lowered / raised)
    ink, old = _llm(_Inkling), _llm(_Caps)
    assert [ink.thinking_for(e) for e in ("medium", "high", "xhigh")] == ["medium", "high", "xhigh"]
    assert old.thinking_for("high") == "medium" and old.thinking_for("medium") == "medium"
    assert ink.thinking_for(None) == "medium"        # no level passed = medium, not thinking off
    for bad in ("minimal", "low"):
        with pytest.raises(ValueError):
            ink.thinking_for(bad)


def test_thinking_for_caps_unreadable_still_not_off():
    # Red if: unreadable caps make thinking=None go out (thinking off)
    class Boom:
        def capabilities(self):
            raise RuntimeError("cannot read")
    llm = LocalLLM.__new__(LocalLLM)
    llm.client = Boom()
    assert llm.thinking_for(None) == "medium" and llm.thinking_for("high") == "high"


def test_thinking_for_no_acceptable_effort_raises_unavailable():
    # Red if: thinking is silently turned off when the server accepts no level >= medium
    from gideon.gateway.llm import LLMUnavailable

    class OnlyLow:
        thinking_efforts = ("minimal", "low")
    with pytest.raises(LLMUnavailable):
        _llm(OnlyLow).thinking_for("medium")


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
    llm.chat([{"role": "user", "content": "你好"}], [])                       # no effort passed = medium, not thinking off
    for e in ("medium", "high", "xhigh"):
        llm.chat([{"role": "user", "content": "你好"}], [], effort=e)
    got = [c["max_tokens"] for c in cl.calls]
    assert [c["thinking"] for c in cl.calls] == ["medium", "medium", "high", "xhigh"]
    assert got == [DEFAULT_MAX_TOKENS + THINK_TOKENS[e] for e in ("medium", "medium", "high", "xhigh")]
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


def test_multi_intent_action_plus_backlog_or_rule_uses_high_effort():
    # Red if: multi-intent (cancel an event + file a backlog item / set a rule) is misjudged as drafting by the word "写" or lands on medium; a repeated "写排期" does not go xhigh
    q = "对 取消 然后得写排期啊 以后得收到这种邮件开思考更新日历啊 日历要作为唯一真源存在的"
    eff, why = thinking.decide(q)
    assert eff == thinking.HIGH and "multi-intent" in why
    assert not thinking.is_writing("写排期")
    assert thinking.decide("写排期", escalate_why="repeat")[0] == thinking.XHIGH


def test_chat_default_effort_is_medium_never_none(monkeypatch):
    # Red if: LocalLLM.chat without effort sends thinking=None (off) to the server (llms built directly by cli / listener take this path)
    monkeypatch.setattr("gideon.gateway.capcatalog.inject", lambda m, **kw: m)
    llm, cl = _rec_llm()
    llm.chat([{"role": "user", "content": "现在几点"}], [])
    llm.chat([{"role": "user", "content": "现在几点"}], [], effort=None)
    llm.chat([{"role": "user", "content": "现在几点"}], [], effort="")
    assert [c["thinking"] for c in cl.calls] == ["medium"] * 3
    for bad in ("low", "minimal"):
        with pytest.raises(ValueError):
            llm.chat([{"role": "user", "content": "x"}], [], effort=bad)
    assert len(cl.calls) == 3


def test_agent_task_rejects_low_think():
    # Red if: AgentTask(think="low") is accepted and only fails at run time (or never)
    from gideon.agents.base import AgentTask
    for bad in ("low", "minimal", "LOW"):
        with pytest.raises(ValueError):
            AgentTask(name="a", prompt="p", think=bad)
    for ok in ("", "medium", "high", "xhigh"):
        assert AgentTask(name="a", prompt="p", think=ok).think == ok


def test_search_tier_sends_thinking_not_none(monkeypatch, tmp_path):
    # Red if: the search tier calls the library's websearch.run without thinking (library default None = off)
    from types import SimpleNamespace
    from local_llm.agent import websearch as WS
    from gideon.agents.base import AgentTask
    from gideon.agents.qwen_tools import run_tools
    got = []
    ans = SimpleNamespace(ok=True, text="见 https://x", searches={"ok": 1}, failure="", why="")
    monkeypatch.setattr(WS, "run", lambda c, m, **kw: got.append((kw.get("thinking"), kw.get("max_tokens"))) or ans)
    monkeypatch.setattr("gideon.gateway.capcatalog.inject", lambda m, **kw: m)
    llm, _ = _rec_llm()
    run_tools(llm, AgentTask(name="s", prompt="p", expect="text", tools="search"), tmp_path)
    from gideon.agents.qwen_tools import SEARCH_MAX_TOKENS
    from gideon.gateway.llm import THINK_TOKENS
    # thinking tokens count inside max_tokens: no thinking budget = medium is on but cut off before the answer
    assert got == [("medium", SEARCH_MAX_TOKENS + THINK_TOKENS["medium"])]


def test_search_tier_max_tokens_shrinks_to_window_and_thinking_failure_is_attempt(monkeypatch, tmp_path):
    # Red if: the search tier reserves a fixed full thinking budget and a long prompt overflows the window; run_tools raises instead of returning a failed Attempt when no level >= medium is accepted
    from types import SimpleNamespace
    from local_llm.agent import websearch as WS
    from local_llm.client import context as X
    from gideon.agents.base import AgentTask
    from gideon.agents.qwen_tools import SEARCH_MAX_TOKENS, run_tools
    got = []
    ans = SimpleNamespace(ok=True, text="见 https://x", searches={"ok": 1}, failure="", why="")
    monkeypatch.setattr(WS, "run", lambda c, m, **kw: got.append(kw["max_tokens"]) or ans)
    monkeypatch.setattr("gideon.gateway.capcatalog.inject", lambda m, **kw: m)
    monkeypatch.setattr("gideon.gateway.capcatalog.catalog_text", lambda: "")
    prompt = "字" * 40000
    est, _ = X.message_tokens([{"role": "user", "content": prompt}])
    llm, _ = _rec_llm(window=est + 1024 + 3000)           # only 3000 of window left for output: not enough for 2048 + 4000
    run_tools(llm, AgentTask(name="s", prompt=prompt, expect="text", tools="search"), tmp_path)
    assert SEARCH_MAX_TOKENS <= got[0] <= 3000
    llm2, cl2 = _rec_llm()
    cl2.capabilities = lambda: type("C", (), {"thinking_efforts": ("low",), "context_window": 65536})()
    att = run_tools(llm2, AgentTask(name="s", prompt="p", expect="text", tools="search"), tmp_path)
    assert att.status == "failed" and "thinking level" in att.detail


def test_doctor_turn_text_marks_legacy_off_and_missing_effort():
    # Red if: an old record with effort="off" is rendered as "minimum medium, thinking never off" (contradicting the evidence); a missing level is reported as off
    from gideon.doctor import run as DR
    assert "old record" in DR._turn_text({"effort": "off", "calls": []})
    assert "not recorded" in DR._turn_text({"effort": "", "calls": []}) and "old record" not in DR._turn_text({"effort": "medium", "calls": []})


def _capture_tasks(monkeypatch):
    from types import SimpleNamespace
    seen = []
    monkeypatch.setattr("gideon.agents.runner.run_agent",
                        lambda task, *a, **kw: seen.append(task) or SimpleNamespace(ok=False, data=None, attempts=[], summary=lambda: "x"))
    return seen


def test_school_follow_judge_uses_medium(monkeypatch):
    # Red if: judge_real writes think="low" again
    from gideon.connectors import school_follow as F
    seen = _capture_tasks(monkeypatch)
    F.judge_real({"title": "图书课", "days": ["Mon"], "start": "10:00", "end": "11:00"}, "exs")
    assert [t.think for t in seen] == ["medium"]


def test_course_conflict_parse_reply_uses_medium(monkeypatch):
    # Red if: clash reply parsing writes think="low" again
    import sys
    from datetime import date
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))
    from course_change import conflict as X
    seen = _capture_tasks(monkeypatch)
    X.parse_reply_real("旧的停到 12-18", {"new": {}, "clashes": []}, date(2026, 12, 20))
    assert [t.think for t in seen] == ["medium"]


def test_no_low_or_minimal_thinking_written_in_source():
    # static check: ⛔ no think="low" / thinking="minimal" / chat(..., effort="low") written in the repo again (the local model's minimum is medium)
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    pat = re.compile(r"""\bthink(?:ing)?\s*=\s*["'](?:low|minimal)["']|\.chat\([^)]*\beffort\s*=\s*["'](?:low|minimal)["']""", re.I)
    bad = []
    for base in ("src", "services"):
        for p in (root / base).rglob("*.py"):
            if p.name.startswith("test_") or "/tests/" in str(p):
                continue
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if pat.search(line):
                    bad.append(f"{p.relative_to(root)}:{i}: {line.strip()[:80]}")
    assert not bad, bad
