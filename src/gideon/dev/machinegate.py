# -*- coding: utf-8 -*-
"""Non-dev-host write gate (mirrors dev-harness's `block-mirror-harness-write` / `mirrorcommit.py`;
design decision: copy dev-harness's battle-tested hard gate in full).

## Problem it solves
`docs/dev/placement.md`: "edit code only on the MacBook (later Friday); clones on other machines only `git pull --ff-only`" —
this rule used to be prose only, with no gate. The main worktrees on server / Rusty are `git pull --ff-only`'d by `autosync.py` every 5 minutes,
which requires a clean worktree; as soon as someone (or a runaway agent) edits one character or commits in the main worktree, autosync reports `dirty` or
`pull --ff-only failed`, the machine never catches up with main again, and **the owner is not notified** (only visible by reading `autosync.json`).

## Criteria (same shape as dev-harness; a single role criterion)
- **Machine identity**: `hostid.is_dev_host()` — only mac / friday are dev hosts (unrecognized = non-dev, fail-closed).
- **Is this repo a dedicated dispatch worktree**: `is_linked_worktree` — a linked worktree's `.git` is a file
  (content `gitdir: <main repo>/.git/worktrees/<name>`), the main worktree's `.git` is a directory. Every dispatched item gets
  a linked worktree outside the repo at `~/.local/state/gideon/worktrees/<id>` (`dispatch.py::worktree_dir`);
  sessions edit, commit and push **there**; the main worktree is only touched by autosync's `git pull --ff-only` — exactly what this gate protects.
  So: **linked worktrees are always allowed** (on any machine); **the main worktree on a non-dev host is always blocked** (writes + commits).
- **Escape hatch** `GIDEON_ALLOW_REPO_WRITE_ON_NONDEV=1`: for a genuine emergency that requires hand-editing the main worktree on a non-dev host;
  every use leaves a trace (`record_escape` appends to `.rules-gate/machine-gate-allow.log`) — never a silent pass.

## Two layers (matching the three CLI hooks + git's native pre-commit)
1. **Claude / Codex / Qwen write gate** (the commit leg of `hooks.pre_write` / `hooks.bash_violation`): blocks Write/Edit/
   shell file writes (`bashwrite.write_targets`) and `git commit` (including `--amend`, `GIT_INDEX_FILE=… git -C <dir> commit`).
2. **git pre-commit** (`githooks/pre-commit` → `precommit_check`, channel-independent backstop): manual
   `git commit` that bypasses the three hooks (typed in a terminal or invoked by another program) is still blocked. ⛔ The only way past it is `--no-verify` (globally forbidden).

Backstop of the backstop: even if both layers are bypassed (e.g. plumbing like `git commit-tree` + `update-ref`), a dirty /
diverged main worktree still leaves a trace via autosync's `dirty` / `pull --ff-only failed` in `~/.local/state/gideon/deploy/autosync.json`
— just later than the first two layers and without notifying the owner. The goal of this gate is to make that **almost never happen**, not to be the only line of defense.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .. import hostid as H

#: Escape hatch for a genuine emergency that requires hand-editing the main worktree on a non-dev host (every use is logged, see record_escape).
ESCAPE_ENV = "GIDEON_ALLOW_REPO_WRITE_ON_NONDEV"
ALLOW_LOG = ".rules-gate/machine-gate-allow.log"


def is_linked_worktree(root: Path) -> bool:
    """Is `root` a git linked worktree (the kind dedicated to dispatched items)? Not a git repo (no `.git`) → False."""
    g = Path(root) / ".git"
    return g.is_file()


def escape_active(env: dict | None = None) -> bool:
    v = str((env if env is not None else os.environ).get(ESCAPE_ENV, "")).strip()
    return v not in ("", "0", "false", "False")


def _would_block(root: Path, *, host_file: Path | None = None) -> bool:
    """Ignores the escape hatch: only the factual criterion "non-dev host + main worktree" (shared by blocked() and "did the escape hatch actually matter")."""
    if is_linked_worktree(root):
        return False
    return not H.is_dev_host(host_file)


def blocked(root: Path, *, host_file: Path | None = None, env: dict | None = None) -> bool:
    """Should this repo (`root`) be blocked by this gate right now? Only "non-dev host + main worktree"; linked worktrees, dev hosts and the escape hatch pass."""
    if not _would_block(root, host_file=host_file):
        return False
    return not escape_active(env)


def refusal_text(root: Path) -> str:
    return "\n".join([
        f"⛔ Non-dev-host write gate: this machine is not a dev host (mac / friday) and {root} is the main worktree (not a dispatch worktree) —",
        "   writing repo files / git commit here is not allowed. autosync needs this main worktree clean to `git pull --ff-only`;",
        "   a single hand edit makes it stall (dirty / non-fast-forward), and nobody is notified.",
        "   Correct path: route every change through `bin/gideon-dev dispatch` (runs in a separate worktree, allowed on any machine).",
        f"   Genuine emergency requiring a hand edit in this machine's main worktree: set {ESCAPE_ENV}=1 (logged to {ALLOW_LOG}; ⛔ not for routine use).",
    ])


def record_escape(root: Path, *, note: str = "") -> None:
    """Escape hatch used → leave a trace (⛔ a pass-through gate with no trace is no gate). Failures are only printed and don't change the verdict."""
    p = Path(root) / ALLOW_LOG
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "user": os.environ.get("USER") or os.environ.get("LOGNAME") or "?", "note": note}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass


def precommit_check(root: Path) -> int:
    """Entry point for `githooks/pre-commit`: block → print the reason, return 1; pass → 0 (only an escape hatch that actually mattered is logged)."""
    root = Path(root)
    if _would_block(root) and escape_active():
        record_escape(root, note="git commit (pre-commit escape hatch)")
    if blocked(root):
        print(refusal_text(root))
        return 1
    return 0
