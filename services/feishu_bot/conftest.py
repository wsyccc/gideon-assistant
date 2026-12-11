# -*- coding: utf-8 -*-
"""Shared feishu_bot test fixtures: the system-topic investigation agent is off by default (returns None = falls back to the Qwen path).
Never start a real model; tests that exercise it monkeypatch bot.SYS_AGENT themselves."""
import pytest


@pytest.fixture(autouse=True)
def _doctor_state_in_tmp(monkeypatch, tmp_path):
    """The gideon-doctor hook writes <state dir>/doctor/ every turn; never write to the real ~/.local/state/gideon (cron on the server would act on it)."""
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "gideon-state"))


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
