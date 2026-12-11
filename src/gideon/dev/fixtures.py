# -*- coding: utf-8 -*-
"""Deliberate-violation fixture gate for machine rules (check 3 of the self-hardening trio; idea from another repo's
`fixtures.mjs` known-violation + `missing.tsv` + `check_hash`).

## What counts as "has a fixture"
A test function marked `@pytest.mark.rule_fixture("<rule id>")` demonstrating "deliberately violating this rule really
turns its check red" — found by an AST scan of `tests/` and `services/**/test_*.py` (same trick as
`agentuse.call_sites_in_text`, no need to run pytest). One or more fixtures per rule is enough.

## Missing list (`docs/features/rule-fixtures-missing.txt`)
Format: one `<rule id>\\t<check_hash>` per line, `#` starts a comment. `check_hash` = sha256 over the concatenated
contents of every file in the rule's `enforced_by` — once the enforcing code / tests change, the hash no longer matches,
forcing re-verification (not a debt left to sleep forever): `problems()` recomputes the current hash for every entry and
goes red on mismatch; confirm "still no fixture" manually and update the hash, or add a fixture and delete the entry.

Only shrinks (same shape as `docs/features/uncovered.txt`): the push adding entries over the merge-base -> red. No escape
hatch — new rules land with a fixture, or aren't written as `enforcement = "machine"` yet; no temporary IOUs.

Wiring: `bin/gideon-dev prepush` (`gatecheck.py`), together with the other two ratchets.
"""
from __future__ import annotations

import ast
import hashlib
from pathlib import Path

from . import ratchet as RT
from . import rules as RL
from .pushgate import GitFn, default_git

MISSING_FILE = "docs/features/rule-fixtures-missing.txt"
MARKER_ROOTS = ("tests", "services")
RC_UNDECIDABLE = 2
RC_FIXTURE = 7


def _fixture_ids_in_text(text: str) -> set[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            f = dec.func
            if not (isinstance(f, ast.Attribute) and f.attr == "rule_fixture"):
                continue
            if not (isinstance(f.value, ast.Attribute) and f.value.attr == "mark"):
                continue
            if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                out.add(dec.args[0].value)
    return out


def fixture_ids(root: Path) -> set[str]:
    """Set of rule ids currently marked by `@pytest.mark.rule_fixture(...)` in the worktree (static scan, no pytest run)."""
    out: set[str] = set()
    for base in MARKER_ROOTS:
        d = root / base
        if not d.is_dir():
            continue
        for p in d.rglob("test_*.py"):
            if "__pycache__" in p.parts:
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except OSError:
                continue
            out |= _fixture_ids_in_text(text)
    return out


def enforced_hash(root: Path, rule: RL.Rule) -> str:
    """sha256 over the concatenated current contents of every file (code / test) in the rule's `enforced_by`. Paths with `::`
    (a specific test function) use only the file part — what matters is "did this code / test file change", not which function."""
    texts: list[str] = []
    for rel in sorted(rule.enforced_by):
        p = root / rel.split("::")[0]
        texts.append(rel)
        texts.append(p.read_bytes().decode("utf-8", "replace") if p.is_file() else "")
    return RT.sha256_concat(texts)


def parse_missing(text: str) -> dict[str, str]:
    out = {}
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split("\t")
        if len(parts) != 2:
            continue
        out[parts[0]] = parts[1]
    return out


def problems(root: Path) -> list[str]:
    """Worktree state: every `enforcement = machine` rule either has a `@pytest.mark.rule_fixture` fixture, or is listed in
    the missing list with a hash matching its current `enforced_by` contents."""
    machine_rules = [r for r in RL.load_rules(root) if r.enforcement == "machine"]
    have = fixture_ids(root)
    missing_path = root / MISSING_FILE
    missing = parse_missing(missing_path.read_text(encoding="utf-8")) if missing_path.is_file() else {}
    out: list[str] = []
    for r in machine_rules:
        if r.id in have:
            continue
        stored = missing.get(r.id)
        if stored is None:
            out.append(f"rule {r.id} (enforcement=machine) has no @pytest.mark.rule_fixture deliberate-violation fixture "
                       f"and isn't registered in {MISSING_FILE} (add a fixture test, or register it as missing with a check_hash)")
            continue
        cur = enforced_hash(root, r)
        if stored != cur:
            out.append(f"the check_hash of {r.id} in {MISSING_FILE} is stale (its enforced_by code / tests changed, "
                       f"needs re-verification) — add a fixture and delete the entry; if there's still no fixture, update the hash to {cur}")
    stale = sorted(set(missing) - {r.id for r in machine_rules})
    if stale:
        out.append(f"these ids in {MISSING_FILE} are no longer enforcement=machine rules; delete them: {stale}")
    return out


def missing_ids_at_rev(root: Path, rev: str, git: GitFn = default_git) -> set[str] | None:
    """Set of ids in the missing list at version `<rev>`; if the list file doesn't exist at that version -> `None` (not the
    same as "exists but empty" — `check()` relies on this to tell "the list lands for the first time" from "the list existed and grew")."""
    text = RT.show(root, rev, MISSING_FILE, git=git)
    if text is None:
        return None
    return set(parse_missing(text))


def check(root: Path, *, base: str = "", git: GitFn = default_git) -> tuple[int, str]:
    """-> (rc, message). rc 0 = fine; 2 = diff base not computable; 7 = blocked (the list grew, or the worktree has gaps).

    If the list doesn't exist at the merge-base (this push lands it for the first time) -> "did it grow" isn't checked,
    there's no previous state; from the next push on, the merge-base carries the list and "only shrinks" really applies —
    this isn't an escape hatch: a ratchet needs a starting point, and the starting point itself doesn't violate "only shrinks"."""
    b = base or RT.resolve_base(root, git)
    if not b:
        return RC_UNDECIDABLE, "⛔ fixture-list ratchet undecidable: cannot compute a diff base (no origin/main / main)"
    try:
        before = missing_ids_at_rev(root, b, git)
        after = missing_ids_at_rev(root, "HEAD", git) or set()
        grown = sorted(after - before) if before is not None else []
    except RT.RatchetError as e:
        return RC_UNDECIDABLE, f"⛔ fixture-list ratchet undecidable: {e}"
    probs = problems(root)
    if not grown and not probs:
        return 0, ""
    lines = []
    if grown:
        lines.append(f"⛔ {MISSING_FILE} gained entries (only shrinks; new rules must come with a fixture): {grown}")
    if probs:
        lines.append("⛔ deliberate-violation fixture check:\n  - " + "\n  - ".join(probs))
    return RC_FIXTURE, "\n".join(lines)
