# -*- coding: utf-8 -*-
"""There is a single entry for creating backlog items: scan all repo code; calling `Backlog.add` outside `coord/filing.py` = red.

Detection (syntax tree): `x.add(...)` with backlog-only arguments, or a receiver named like the backlog (bl / backlog / …Backlog())."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRANCE = "src/gideon/coord/filing.py"
BACKLOG_KWARGS = {"priority", "acceptance", "depends_on"}      # arguments only the backlog has (other stores use kind / notes too)
RECEIVERS = {"bl", "backlog", "_bl"}
WRAPPERS = {"ops"}                  # coord.ops.add: the coordinator entry, which is filing.file inside (its own bl.add is still scanned)


def direct_adds(source: str) -> list[int]:
    out = []
    for n in ast.walk(ast.parse(source)):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "add"):
            continue
        who = n.func.value
        if isinstance(who, ast.Call):
            who = who.func
        name = who.attr if isinstance(who, ast.Attribute) else getattr(who, "id", "")
        if name not in WRAPPERS and ({k.arg for k in n.keywords} & BACKLOG_KWARGS or name in RECEIVERS or name.endswith("Backlog")):
            out.append(n.lineno)
    return out


def test_detector_sees_the_ways_code_used_to_add():
    # Red if: the scanner misses these spellings → the test below is always green
    for src in ("bl.add('t')", "deps.bl.add(title, kind='bug')", "it = self.bl.add(x)", "B.Backlog().add('t')", "store.add(t, priority='P1')",
                "_bl(ctx).add('t')"):
        assert direct_adds(src) == [1], src
    assert direct_adds("seen.add(x)\nops.add(bl, title=t, priority='P1')\nstore.add(kind='web', notes='x')") == []


def test_only_the_filing_entrance_adds_to_the_backlog():
    # Red if: any source of new items bypasses filing.file (= no duplicate check)
    bad = []
    for base in ("src", "services", "bin", "githooks"):
        for p in sorted((ROOT / base).rglob("*")):
            rel = p.relative_to(ROOT).as_posix()
            if not p.is_file() or p.name.startswith("test_") or rel == ENTRANCE or "__pycache__" in rel:
                continue
            if p.suffix != ".py":            # script without a suffix: check whether the first line is Python
                head = b"" if p.suffix else p.read_bytes()[:80].split(b"\n", 1)[0]
                if not (head.startswith(b"#!") and b"python" in head):
                    continue
            bad += [f"{rel}:{line}" for line in direct_adds(p.read_text(encoding="utf-8"))]
    assert bad == [], "create backlog items only through gideon.coord.filing.file (duplicate check first):" + ", ".join(bad)
