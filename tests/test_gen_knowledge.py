# -*- coding: utf-8 -*-
"""Generated files are decoupled from the knowledge store."""
from __future__ import annotations

from pathlib import Path

from gideon import config as C
from gideon.dev import gen
from gideon.dev import knowledge as K

ROOT = Path(__file__).resolve().parents[1]


def test_generated_agent_md_does_not_depend_on_knowledge_store(monkeypatch):
    # Fails if generated files embed the card list → any session's knowledge add without gen turns others' pre-push red.
    reg = C.load(ROOT / "config")
    before = gen.outputs(reg, ROOT)

    def boom(*a, **k):
        raise AssertionError("gen must not read the knowledge store")

    monkeypatch.setattr(K, "load", boom)
    assert gen.outputs(reg, ROOT) == before
    assert any("knowledge list --expert" in t for t in before.values())
