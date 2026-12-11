# -*- coding: utf-8 -*-
"""In-repo lock for "every feature needs tests": every implemented capability, connector module, remote script and scheduled job must be mentioned by a test.

The commit gate (githooks/commit-msg) covers "did this commit include tests"; this covers "did anything in the repo slip through".
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import deploy as D

ROOT = Path(__file__).resolve().parents[1]


def _test_text() -> str:
    files = list((ROOT / "tests").glob("test_*.py")) + list((ROOT / "services").glob("*/test_*.py"))
    return "\n".join(p.read_text(encoding="utf-8") for p in files if p.name != Path(__file__).name)


TESTS = _test_text()
REG = C.load(ROOT / "config")


@pytest.mark.parametrize("cap", [c for c in REG.capabilities if c.status != "proposed"], ids=lambda c: c.id)
def test_every_implemented_capability_is_tested(cap):
    # Red when: a new capability (handler) is added without any test calling it
    names = {cap.id, cap.handler.split(":")[1]}
    if cap.verify:
        names.add(cap.verify.split(":")[1])
    missing = [n for n in names if n not in TESTS]
    assert len(missing) < len(names), f"{cap.id} has no test (none of {sorted(names)} found in tests)"
    if cap.verify:
        assert cap.verify.split(":")[1] in TESTS or cap.id in TESTS, f"{cap.id}'s read-back verify is not tested"


@pytest.mark.parametrize("mod", sorted(p.stem for p in (ROOT / "src/gideon/connectors").glob("[!_]*.py")))
def test_every_connector_module_is_tested(mod):
    assert f"connectors import" in TESTS and (f" {mod}" in TESTS or f"connectors.{mod}" in TESTS), \
        f"connector {mod} has no test"


@pytest.mark.parametrize("script", sorted(p.name for p in (ROOT / "src/gideon/node").glob("[!_]*.py")))
def test_every_node_script_is_tested(script):
    assert script in TESTS or script[:-3] in TESTS, f"remote script {script} has no test"


@pytest.mark.parametrize("sv", [s for s in D.load_services(ROOT) if s.kind != "external"], ids=lambda s: s.id)
def test_every_scheduled_service_is_tested(sv):
    assert sv.id in TESTS, f"scheduled job {sv.id} is not mentioned by any test"


@pytest.mark.parametrize("mod", sorted(p.stem for p in (ROOT / "src/gideon/dev").glob("[!_]*.py")))
def test_every_dev_tool_module_is_tested(mod):
    assert f"gideon.dev import" in TESTS and (mod in TESTS), f"dev tool {mod} has no test"
