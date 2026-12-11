# -*- coding: utf-8 -*-
"""Qwen tool calls: Gideon has no home-grown loop; everything goes through local_llm's Pi loop / search run. PL.run / WS.run are faked: no Pi, no network."""
from __future__ import annotations

import pathlib
from types import SimpleNamespace

import pytest
from local_llm.agent import websearch as WS
from local_llm.agent.pi import loop as PL

from gideon.agents import runner as AR
from gideon.agents.base import AgentTask
from gideon.agents.qwen_tools import run_tools

TASK = dict(name="t", prompt="read a.txt and search", expect="text")


class LLM:
    client = object()


def _out(ok=True, text="answer", failure="", why="", calls=()):
    return PL.Outcome(ok=ok, text=text if ok else "", failure=failure, why=why, stage="run", calls=list(calls),
                      used_chars=0, stats={}, relay={}, workdir="")


@pytest.fixture
def seen(monkeypatch):
    rec = {}
    monkeypatch.setattr(AR, "qwen_call_kw", lambda t, b=None: {"budget_s": 30.0})
    monkeypatch.setattr("gideon.gateway.capcatalog.catalog_text", lambda: "")
    return rec


def test_read_tier_passes_whitelist_sandbox_and_limits(seen, monkeypatch, tmp_path):
    # Fails if: no allowlist / sandbox dirs / output caps / require_tool_success
    def fake(client, **kw):
        seen.update(kw)
        return _out(calls=[{"name": "read", "ok": True}, {"name": "grep", "ok": True}])
    monkeypatch.setattr(PL, "run", fake)
    att, text = run_tools(LLM(), AgentTask(**TASK, tools="read", add_dirs=(tmp_path,)), tmp_path)
    assert att.status == "ok" and text == "answer" and "read✓" in att.detail          # tool-call record read back
    assert seen["tools"] == PL.TIERS["read"] and seen["cwd"] == str(tmp_path) and seen["add_dirs"] == [str(tmp_path)]
    assert seen["limits"].tool_output_chars > 0 and seen["require_tool_success"] is True and seen["max_requests"] > 0


def test_pi_loop_thinking_follows_task_think_and_caps(seen, monkeypatch, tmp_path):
    # Fails if: the Pi loop's thinking level is hard-coded (task.think swallowed), or not downgraded via server caps
    class Caps:
        thinking_efforts = ("low", "medium", "xhigh")

    class CapLLM:
        client = SimpleNamespace(capabilities=lambda: Caps())

        def thinking_for(self, e):
            from gideon.gateway.thinking import fit
            return fit(e, Caps.thinking_efforts)
    got = []
    monkeypatch.setattr(PL, "run", lambda c, **kw: got.append(kw["thinking"]) or _out())
    run_tools(CapLLM(), AgentTask(**TASK, tools="read", think="xhigh"), tmp_path)
    run_tools(CapLLM(), AgentTask(**TASK, tools="read", think="high"), tmp_path)       # server lacks high → downgrade
    run_tools(CapLLM(), AgentTask(**TASK, tools="read"), tmp_path)                     # unset = runner.THINK_EFFORT
    assert got == ["xhigh", "medium", CapLLM().thinking_for(AR.THINK_EFFORT)]


@pytest.mark.parametrize("failure,status", [("model_unavailable", "failed"), ("deadline", "timeout"),
                                            ("no_tool_success", "invalid_output"), ("pi_unavailable", "failed")])
def test_failure_is_named_and_text_empty(seen, monkeypatch, tmp_path, failure, status):
    # Fails if: text is still returned on failure / the library's failure class is dropped
    monkeypatch.setattr(PL, "run", lambda c, **kw: _out(ok=False, failure=failure, why="broken"))
    out = run_tools(LLM(), AgentTask(**TASK, tools="read"), tmp_path)
    assert not isinstance(out, tuple) and out.status == status and failure in out.detail


def test_unknown_tier_and_raise_are_failed(seen, monkeypatch, tmp_path):
    assert run_tools(LLM(), AgentTask(**TASK, tools="bogus"), tmp_path).status == "failed"

    def boom(c, **kw):
        raise ValueError("x")
    monkeypatch.setattr(PL, "run", boom)
    assert run_tools(LLM(), AgentTask(**TASK, tools="read"), tmp_path).status == "failed"


def test_search_tier_uses_library_search(seen, monkeypatch, tmp_path):
    ans = SimpleNamespace(ok=True, text="see https://x", searches={"ok": 1}, failure="", why="")
    monkeypatch.setattr(WS, "run", lambda c, m, **kw: ans)
    att, text = run_tools(LLM(), AgentTask(**TASK, tools="search"), tmp_path)
    assert att.status == "ok" and "https://x" in text
    bad = SimpleNamespace(ok=False, text="", searches={}, failure="invalid_output", why="uncited")
    monkeypatch.setattr(WS, "run", lambda c, m, **kw: bad)
    out = run_tools(LLM(), AgentTask(**TASK, tools="search"), tmp_path)
    assert out.status == "invalid_output" and "uncited" in out.detail


def test_no_own_tool_loop_left():
    # Fails if: the repo grows its own file-tool loop again (run_loop / Toolbox / read_file tool spec).
    # gateway/agent.py is Elsa's separate loop for calling Gideon capabilities (via the executor), not a file / search tool loop; excluded.
    root = pathlib.Path(__file__).resolve().parents[1] / "src"
    txt = "\n".join(p.read_text(encoding="utf-8") for p in root.rglob("*.py"))
    assert "def run_loop" not in txt and "class Toolbox" not in txt and '_fn("read_file"' not in txt
