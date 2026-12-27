# -*- coding: utf-8 -*-
"""Elsa ask-an-expert: alias normalization, read-only specialists only, agent tool loop. Fake runner / fake LLM, no network.

Questions and answers are Chinese by design."""
from __future__ import annotations

from pathlib import Path

from gideon import config as C
from gideon.agents.base import AgentResult
from gideon.gateway import agent, expertask as EA
from tests.test_gateway import NOW, ScriptedLLM, call, make

ROOT = Path(__file__).resolve().parents[1]


def _reg():
    return C.load(ROOT / "config")


def test_resolve_expert_aliases():
    # fails if: the alias table is lost / prefix handling breaks -> expert=ha is "not registered"
    reg = _reg()
    for n in ("ha", "HA", "gideon-ha", "Home Assistant", "gideon_ha"):
        assert reg.resolve_expert(n)[0].id == "gideon-ha", n
    assert reg.resolve_expert("群晖")[0].id == "gideon-nas"
    assert reg.resolve_expert("")[0] is None


def test_unknown_expert_returns_registry_choices_not_crash():
    exp, hint = _reg().resolve_expert("火星专家")
    assert exp is None and "gideon-ha" in hint and "pick one of" in hint


def test_backlog_add_normalizes_expert_alias(tmp_path):
    from gideon.connectors import coord
    seen = {}

    class Ctx:
        actor = "alex"
        backlog = object()
    from gideon.coord import ops
    orig = ops.add
    from gideon.coord import filing
    ops.add = lambda bl, **k: seen.update(k) or filing.Filed(type("I", (), {"id": "bl-x", "title": k["title"], "auto": False})(), True)
    try:
        coord.backlog_add({"title": "t", "expert": "ha"}, Ctx())
        assert seen["expert"] == "gideon-ha"
        try:
            coord.backlog_add({"title": "t", "expert": "火星"}, Ctx())
            raise AssertionError("should be rejected")
        except coord.BeforeEffectError as e:
            assert "gideon-ha" in str(e)
    finally:
        ops.add = orig


def test_ask_expert_runs_read_only_specialist_and_rejects_dev():
    reg = _reg()
    got = {}

    def run(task):
        got["task"] = task
        return AgentResult(ok=True, backend="qwen", text="HA 有 1 条告警:Nest 凭据过期(原文:Reauthentication needed)。需要重新授权。")
    r = EA.ask_expert(reg, "ha", "HA 上有告警", "ctx", run=run)
    assert r["status"] == "ok" and r["expert"] == "gideon-ha" and "Nest" in r["content"]
    assert got["task"].tools == "read" and "不修改" in got["task"].prompt and "HA 上有告警" in got["task"].prompt
    # negative check: gideon-dev writes, so it can't be asked as an expert
    assert EA.ask_expert(reg, "gideon-dev", "q", run=run)["status"] == "rejected"
    assert EA.ask_expert(reg, "火星", "q", run=run)["status"] == "rejected"


def test_ask_expert_failure_and_write_claim_are_failed():
    reg = _reg()
    assert EA.ask_expert(reg, "nas", "q", run=lambda t: AgentResult(ok=False))["status"] == "failed"
    bad = lambda t: AgentResult(ok=True, backend="qwen", text="我已经重启了 HA,告警消失。")
    assert EA.ask_expert(reg, "ha", "q", run=bad)["status"] == "failed"


def test_agent_calls_ask_expert_and_answers_in_thread(tmp_path):
    ex, _ = make(tmp_path)
    asked = []
    llm = ScriptedLLM([call("ask_expert", {"expert": "ha", "question": "HA 告警"}),
                       {"content": "HA 有告警:Nest 要重新授权。"}])
    r = agent.handle("HA 上有告警,你去看看", principal_kind="cli", principal_id="alex", message_id="m1", llm=llm, executor=ex,
                     now=NOW, expert_asker=lambda e, q: asked.append((e, q)) or {"status": "ok", "content": "Nest 要重新授权"})
    assert asked == [("ha", "HA 告警")] and "Nest" in r.text
    assert "ask_expert" in llm.seen[0][1]
    assert "ask_expert" in llm.seen[0][0][0]["content"]
    # negative check: no expert_asker -> no such tool
    llm2 = ScriptedLLM([{"content": "好"}])
    agent.handle("HA 告警", principal_kind="cli", principal_id="alex", message_id="m2", llm=llm2, executor=ex, now=NOW)
    assert "ask_expert" not in llm2.seen[0][1]


def test_ask_expert_plans_read_caps_runs_them_and_feeds_evidence():
    # fails if: evidence isn't fetched by code via run_cap and fed to the answer (expert sessions have no executor); or capabilities of other experts / non-read ones get executed
    reg = _reg()
    ran, prompts = [], []

    def run(task):
        prompts.append(task.prompt)
        if task.name.endswith("-plan"):
            return AgentResult(ok=True, backend="qwen", text="", data={"calls": [
                {"cap": "ha.find_entities", "args": {"query": "alert"}},
                {"cap": "ha.climate_set", "args": {"entity_id": "x"}},          # write capability: must be dropped
                {"cap": "nas.health", "args": {}}]})                            # another expert's: dropped
        return AgentResult(ok=True, backend="qwen", text="HA 有告警:binary_sensor.nest_alert 为 on,Nest 凭据需重新授权。")
    r = EA.ask_expert(reg, "ha", "HA 上有告警", "", run=run, run_cap=lambda c, a: ran.append(c) or {"entities": [{"entity_id": "binary_sensor.nest_alert", "state": "on"}]})
    assert ran == ["ha.find_entities"] and r["status"] == "ok"
    assert "binary_sensor.nest_alert" in prompts[-1] and "证据" in prompts[-1]
