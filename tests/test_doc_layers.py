# -*- coding: utf-8 -*-
"""Doc layering size lock: the entry layer must be readable in one go (a sibling harness's AGENTS.md once grew to 1MB). Move detail down; never raise these numbers."""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIMITS = {                       # file -> (max bytes, max chars per line)
    "AGENTS.md": (12_000, 600),
    "REVIEW_GUIDE.md": (8_000, 400),
    "CLAUDE.md": (1_000, 200),
    "QWEN.md": (1_000, 300),
}
RULE_MAX_BYTES, RULE_MAX_LINE = 4_000, 500
DEV_DOC_MAX_BYTES = 10_000
INJECT_MAX_CHARS = 9_000         # measured Claude Code SessionStart injection cap is 10000; beyond it only a preview survives


@pytest.mark.parametrize("name", sorted(LIMITS))
def test_entry_docs_fit(name):
    max_bytes, max_line = LIMITS[name]
    text = (ROOT / name).read_text(encoding="utf-8")
    assert len(text.encode()) <= max_bytes, f"{name} exceeds {max_bytes} bytes: move detail into docs/"
    long = [i + 1 for i, ln in enumerate(text.splitlines()) if len(ln) > max_line]
    assert not long, f"{name} lines {long} are too long"


def test_rule_files_fit():
    for p in (ROOT / "rules").glob("*/*.md"):
        text = p.read_text(encoding="utf-8")
        assert len(text.encode()) <= RULE_MAX_BYTES, p
        assert all(len(ln) <= RULE_MAX_LINE for ln in text.splitlines()), p


def test_dev_handbook_pages_fit():
    for p in (ROOT / "docs" / "dev").glob("*.md"):
        assert len(p.read_bytes()) <= DEV_DOC_MAX_BYTES, f"{p} too large: split the page or move detail into docs/design/"


def test_session_injection_fits():
    from gideon.dev import hooks
    assert len(hooks.session_context()) <= INJECT_MAX_CHARS


def test_navigation_links_exist():
    # Red when: navigation points at a doc that does not exist
    import re
    for name in ("AGENTS.md", "REVIEW_GUIDE.md"):
        for ref in re.findall(r"`((?:docs|rules|services|config)/[^`\s]+\.(?:md|toml|json))`", (ROOT / name).read_text()):
            if "*" in ref or "<" in ref:
                continue
            assert (ROOT / ref).exists(), f"{name} references missing {ref}"
