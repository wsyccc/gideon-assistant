# -*- coding: utf-8 -*-
"""Exemption ratchet (check 1 of the gate self-hardening trio; idea from another repo's `shrink.mjs` + `exemptions.mjs`):
gate exemptions — inline relaxation markers, "ignore this for now" markers in tests, allowlists such as
`docs/features/uncovered.txt` — may only shrink, never grow silently. Exemptions added in the push range
(`origin/main...HEAD`) relative to the merge-base are blocked unless a commit message carries an
`Exemption: <reason>` trailer; fixing one elsewhere does not offset a new one (individual exemption texts are
compared, not totals).

## What is scanned (three kinds)
1. Inline relaxation comments in `*.py`: `hash noqa` / `hash type:ignore` (writing the literal tokens here would make
   the scanner match this very docstring, hence the paraphrase).
2. "Skip for now / expect failure" markers in test files (`tests/**`, `services/**/test_*.py`):
3. New non-comment, non-empty lines in the allowlists listed in `ALLOWLIST_FILES` (currently only `docs/features/uncovered.txt`).

## Rule
Exemption identity = `(file, kind, stripped line text)`. Occurrences are counted in the merge-base and HEAD snapshots;
HEAD's excess over merge-base = new. Approval is an `Exemption: <reason>` (>= 6 chars) trailer in any commit message
of the push range (`merge-base..HEAD`) — one approval covers the whole batch (per-item approvals add ceremony, not
value). The trailer itself is the audit trail (it lives in the pushed git history); no separate local ledger.

There is no default escape hatch: "should this gate get looser" deserves more visibility than a `Tests: n/a`-style "no time to add it".

Wiring: `bin/gideon-dev prepush` (`gatecheck.py`) runs this before taking the lock for the full suite (cheap; git history only).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import ratchet as RT
from .pushgate import GitFn, default_git

ALLOWLIST_FILES = ("docs/features/uncovered.txt",)
TEST_PATH_PREFIXES = ("tests/",)

#: Written with `\s` / `\(` escapes rather than a literal space or parenthesis — otherwise these source lines would
#: themselves be counted as a new exemption by the scanner below (same trap as knowledge card "envreg-docstring-self-match").
_NOQA_PATTERN = r"#\s*noqa\b"
_TYPE_IGNORE_PATTERN = r"#\s*type:\s*ignore\b"
_SKIP_XFAIL_PATTERN = r"pytest\.(mark\.skip\b|mark\.xfail\b|skip\(|xfail\()"

TRAILER_KEY = "Exemption"
RC_UNDECIDABLE = 2
RC_NEW_EXEMPTION = 5


def _is_test_path(path: str) -> bool:
    if path.startswith(TEST_PATH_PREFIXES):
        return True
    parts = path.split("/")
    return len(parts) >= 2 and parts[-1].startswith("test_") and "services" in parts


@dataclass(frozen=True)
class Exemption:
    file: str
    kind: str
    detail: str


def scan_rev(root: Path, rev: str, git: GitFn = default_git) -> Counter:
    """How many times each exemption occurs in the `<rev>` tree."""
    hits: Counter = Counter()
    for path, _, content in RT.grep(root, rev, _NOQA_PATTERN, ("*.py",), git=git):
        hits[Exemption(path, "noqa", content.strip())] += 1
    for path, _, content in RT.grep(root, rev, _TYPE_IGNORE_PATTERN, ("*.py",), git=git):
        hits[Exemption(path, "type-ignore", content.strip())] += 1
    for path, _, content in RT.grep(root, rev, _SKIP_XFAIL_PATTERN, ("*.py",), git=git):
        if not _is_test_path(path):
            continue
        hits[Exemption(path, "skip-xfail", content.strip())] += 1
    for f in ALLOWLIST_FILES:
        text = RT.show(root, rev, f, git=git)
        if text is None:
            continue
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            hits[Exemption(f, "allowlist", s)] += 1
    return hits


def new_exemptions(before: Counter, after: Counter) -> list[tuple[Exemption, int]]:
    """Exemptions that `after` has more of than `before` (one text decreasing does not offset another increasing)."""
    out = []
    for exemption, count in after.items():
        prev = before.get(exemption, 0)
        if count > prev:
            out.append((exemption, count - prev))
    return sorted(out, key=lambda t: (t[0].file, t[0].kind, t[0].detail))


def render(new: list[tuple[Exemption, int]]) -> str:
    lines = [f"⛔ New exemptions without approval (this push adds {len(new)} noqa / "
             "type:ignore / skip / xfail / allowlist entries over merge-base):"]
    for exemption, n in new[:10]:
        lines.append(f"   {exemption.file} [{exemption.kind}] ×{n}:{exemption.detail[:80]}")
    if len(new) > 10:
        lines.append(f"   … ({len(new)} total)")
    lines.append(f"   -> If truly needed: add a `{TRAILER_KEY}: <real reason>` line to a commit message (>= 6 chars, approves "
                  "the whole batch, recorded in this push's git history); prefer fixing them — never force an approval just to push")
    return "\n".join(lines)


def check(root: Path, *, base: str = "", git: GitFn = default_git) -> tuple[int, str]:
    """-> (rc, message). rc 0 = no new exemptions (or approved by trailer); 2 = diff base not computable; 5 = blocked."""
    b = base or RT.resolve_base(root, git)
    if not b:
        return RC_UNDECIDABLE, "⛔ Exemption ratchet undecidable: cannot compute a diff base (no origin/main / main)"
    try:
        before = scan_rev(root, b, git)
        after = scan_rev(root, "HEAD", git)
    except RT.RatchetError as e:
        return RC_UNDECIDABLE, f"⛔ Exemption ratchet undecidable: {e}"
    new = new_exemptions(before, after)
    if not new:
        return 0, ""
    reason = RT.trailer(RT.commit_messages(root, b, "HEAD", git), TRAILER_KEY)
    if reason:
        return 0, f"(exemption ratchet: {len(new)} new, approved with `{TRAILER_KEY}: {reason}`)"
    return RC_NEW_EXEMPTION, render(new)
