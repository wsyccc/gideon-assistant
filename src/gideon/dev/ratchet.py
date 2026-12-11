# -*- coding: utf-8 -*-
"""Shared read-only git helpers for the three gate self-hardening ratchets (idea borrowed from another repo's
`tools/rules/lib/`, read-only reference, no import): `exemptions.py` (exemption ratchet), `rulestrength.py` (rule
strength ratchet) and `fixtures.py` (deliberate-violation fixture list) all compare the merge-base version against
HEAD; how to fetch them is written once here.

Everything reads history only (`git show` / `git grep` / `git log`): no worktree access, no file writes, no verdicts —
the verdict logic stays in each module.
"""
from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

from . import envreg as ER
from .pushgate import GitFn, default_git

#: How the push base is computed: same rule as the env-registry gate (`origin/main` first, else `main`); not reinvented.
resolve_base = ER.resolve_base


class RatchetError(RuntimeError):
    """The git read itself failed unexpectedly (not "no match") — callers must treat it as "undecidable", never as a silent pass."""


def show(root: Path, rev: str, relpath: str, git: GitFn = default_git) -> str | None:
    """`git show <rev>:<relpath>` -> file content at that revision; None if the file does not exist there."""
    rc, out = git(root, "show", f"{rev}:{relpath}")
    return out if rc == 0 else None


def ls_tree(root: Path, rev: str, pathspec: str, git: GitFn = default_git) -> list[str]:
    """Relative paths of files in the `<rev>` tree matching the pathspec (no match -> empty list, not an error)."""
    rc, out = git(root, "ls-tree", "-r", "--name-only", rev, "--", pathspec)
    if rc != 0:
        return []
    return [ln for ln in out.splitlines() if ln]


def grep(root: Path, rev: str, pattern: str, pathspecs: tuple[str, ...],
         git: GitFn = default_git) -> list[tuple[str, int, str]]:
    """`git grep -n -I -P <pattern> <rev> -- <pathspecs>` -> `[(relpath, lineno, line)]`.

    `rc == 1` (no match at all) is an empty result, not an error; any other non-zero rc (e.g. git built without PCRE)
    -> `RatchetError`. Unreadable infrastructure must never silently pass as "no exemptions" — that would disable the ratchet.
    """
    rc, out = git(root, "grep", "-n", "-I", "-P", "-e", pattern, rev, "--", *pathspecs)
    if rc == 1:
        return []
    if rc != 0:
        raise RatchetError(f"git grep failed (rc={rc}): {out[:200]}")
    rows: list[tuple[str, int, str]] = []
    prefix = rev + ":"
    for ln in out.splitlines():
        if not ln.startswith(prefix):
            continue
        parts = ln[len(prefix):].split(":", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            continue
        path, lineno, content = parts
        rows.append((path, int(lineno), content))
    return rows


def commit_messages(root: Path, base: str, head: str, git: GitFn = default_git) -> str:
    """Full commit messages of every commit in the push range (`base..head`), concatenated — an approval trailer may
    sit in any commit of the range, not only the newest."""
    rc, out = git(root, "log", "--format=%B", f"{base}..{head}")
    return out if rc == 0 else ""


_TRAILER_TMPL = r"^{key}:\s*(?P<why>.{{6,}})\s*$"


def trailer(msg: str, key: str) -> str:
    """Reason part of a `<Key>: <reason>` trailer (>= 6 chars); empty string if absent. Deliberately not the same
    shape as the one-to-one skip escape hatch in `commitgate.trailer()` — this is not "skip the check" but "what was
    added this time was reviewed and approved", so it keeps its own simple `key: reason` regex."""
    m = re.search(_TRAILER_TMPL.format(key=re.escape(key)), msg or "", re.M)
    return m.group("why").strip() if m else ""


def sha256_concat(texts: list[str]) -> str:
    """sha256 over several texts in the given order (NUL-separated, so "AB" and "A"+"B" never hash the same).
    Output is urlsafe base64 (43 chars), not hex: the public export's leak scanner flags 32+ consecutive hex chars."""
    h = hashlib.sha256()
    for t in texts:
        h.update(t.encode("utf-8", "replace"))
        h.update(b"\0")
    return base64.urlsafe_b64encode(h.digest()).decode().rstrip("=")
