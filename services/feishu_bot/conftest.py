# -*- coding: utf-8 -*-
"""Shared feishu_bot test fixtures: the system-topic investigation agent is off by default (returns None = falls back to the Qwen path).
Never start a real model; tests that exercise it monkeypatch bot.SYS_AGENT themselves."""
import pytest


@pytest.fixture(autouse=True)
def _fake_remote_reads(monkeypatch):
    """Replayed bots use local state, seeded tiers and an empty credentials directory; no database."""
    from gideon.agents import modeltiers
    from gideon.dev import dispatch
    from gideon.gateway import capcatalog

    secret_names = capcatalog.secret_names
    monkeypatch.setattr(capcatalog, "secret_names", lambda: secret_names(fetch=list))
    monkeypatch.setattr(dispatch, "_shared", lambda: None)
    monkeypatch.setattr(modeltiers, "_db", lambda root: None)


@pytest.fixture(autouse=True)
def _legacy_turn_fixture(monkeypatch):
    """Legacy tests keep pinning the fallback chain. Tests for model-first understanding inject a runner explicitly."""
    from feishu_bot import bot
    monkeypatch.setattr(bot, "TURN_RUNNER", False)


@pytest.fixture(autouse=True)
def _no_sys_agent(monkeypatch):
    from feishu_bot import bot
    monkeypatch.setattr(bot, "SYS_AGENT", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_deep_agent(monkeypatch):
    """Elsa answer escalation is off by default (returns None = Qwen reply + sources checked); tests that exercise it monkeypatch bot.DEEP_AGENT."""
    from feishu_bot import bot
    monkeypatch.setattr(bot, "DEEP_AGENT", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_lan_hint(monkeypatch):
    """System-topic device hints are off by default: never read the real local network-patrol data; tests that exercise it monkeypatch bot.LAN_HINT."""
    from feishu_bot import bot
    from feishu_bot import lanhint
    monkeypatch.setattr(bot, "LAN_HINT", lambda q: lanhint.Hint())


@pytest.fixture(autouse=True)
def _no_elsa_inv(monkeypatch):
    """Elsa notification-topic investigation tier is off by default (returns None = back to the normal conversation); no real model, no real directory scans. Tests that exercise it monkeypatch bot.ELSA_INV."""
    from feishu_bot import bot
    monkeypatch.setattr(bot, "ELSA_INV", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _gap_decide_memory(monkeypatch):
    """In tests, capability-gap decision threads use an in-memory checkpointer (one per case, shared by card / typed reply / button); ⛔ no NAS PG.
    No system bot by default for card edits (a failed edit only logs, the result still lands). Cases testing card edits inject a patcher."""
    import contextlib
    from feishu_bot import gapdecide
    from gideon.adapters import flowgraph as FG
    cp = FG.memory_checkpointer()
    monkeypatch.setattr(gapdecide, "CHECKPOINTS", lambda flow: contextlib.nullcontext(cp))
    monkeypatch.setattr(gapdecide, "system_fs", lambda: None)
    return cp


@pytest.fixture(autouse=True)
def _coord_plan_memory(monkeypatch):
    """Coordinator plan threads use an in-memory checkpointer in tests (one per case); ⛔ no NAS PG."""
    import contextlib
    from feishu_bot import coordplanflow
    from gideon.adapters import flowgraph as FG
    cp = FG.memory_checkpointer()
    monkeypatch.setattr(coordplanflow, "CHECKPOINTS", lambda flow: contextlib.nullcontext(cp))
    return cp


@pytest.fixture(autouse=True)
def _ask_card_memory(monkeypatch):
    """Topic button cards use an in-memory checkpointer in tests (one per case, shared by card / typing / button); ⛔ no NAS PG."""
    import contextlib
    from feishu_bot import askcard
    from gideon.adapters import flowgraph as FG
    cp = FG.memory_checkpointer()
    monkeypatch.setattr(askcard, "CHECKPOINTS", lambda flow: contextlib.nullcontext(cp))
    return cp
