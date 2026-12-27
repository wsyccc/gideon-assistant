# -*- coding: utf-8 -*-
"""Registration of the test-only PostgreSQL on 1.4: the patrol port and daily cleanup task must match the ops script."""
from __future__ import annotations

import importlib.util
import shlex
from pathlib import Path

from gideon import config as C
from gideon.dev import deploy as D

ROOT = Path(__file__).resolve().parents[1]


def _ops():
    spec = importlib.util.spec_from_file_location("gideon_test_pg_ops_reg", ROOT / "services/test_pg/ops.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ubuntu4_probe_covers_test_pg_port():
    # Red if: the ops script changes IP / port and machines.toml doesn't follow, or the patrol ports miss it / lose the original 22, 81
    ops = _ops()
    ubuntu4 = next(m for m in C.load(ROOT / "config").machines if m.id == "ubuntu4")
    assert ubuntu4.ip == ops.HOST_IP
    assert {22, 81, ops.PORT} <= set(ubuntu4.probe_ports)
    assert any(ops.CONTAINER in r and str(ops.PORT) in r for r in ubuntu4.roles)


def test_cleanup_service_runs_the_cleanup_subcommand(monkeypatch):
    # Red if: test-pg-cleanup is removed / moved / its command written in a form ops.py rejects (the timer prints help and cleans nothing)
    sv = {s.id: s for s in D.load_services(ROOT)}["test-pg-cleanup"]
    assert (sv.host, sv.kind, sv.owner, sv.success) == ("server", "cron", "gideon-ubuntu", "exit0")
    assert (sv.schedule, sv.max_silence) == ("H 5 * * *", "50h")          # once a day, alert after two missed days
    exe, script, *args = shlex.split(sv.command)
    assert exe == "bin/gideon-python" and (ROOT / script).is_file()
    ops = _ops()
    seen = []
    monkeypatch.setattr(ops, "cleanup", lambda hours=24: seen.append(hours) or 0)
    assert ops.main(args) == 0 and seen == [24]
