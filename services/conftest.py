# -*- coding: utf-8 -*-
"""Shared fixtures for tests under services/: the plain-language output gate is off by default (same as tests/conftest.py;
tests that exercise it delenv it themselves), and model-account calibration env vars are removed to keep tests sealed."""
import pytest


@pytest.fixture(autouse=True)
def _plain_gate_off(monkeypatch, tmp_path):
    monkeypatch.setenv("GIDEON_PLAIN", "off")
    for k in ("MODEL_ACCOUNTS_CALIBRATION_DIR", "MODEL_ACCOUNTS_LEDGER_DIR", "MODEL_ACCOUNTS_CLAUDE_STATE",
              "MODEL_ACCOUNTS_TASKCOST_STATE", "MODEL_ACCOUNTS_KEY_STATE", "MODEL_ACCOUNTS_AGY_STATE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GIDEON_MODEL_ACCOUNTS_ENV", str(tmp_path / "no-model-accounts.env"))
    monkeypatch.setenv("AGENTKIT_HOST_ROOT", str(tmp_path / "model-accounts-host"))
    monkeypatch.setenv("GIDEON_MISTAKEBOOK_PATH", str(tmp_path / "mistakebook" / "samples.jsonl"))
    monkeypatch.setenv("GIDEON_MISTAKEBOOK_OFF", "1")
