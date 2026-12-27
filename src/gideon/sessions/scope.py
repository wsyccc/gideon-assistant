# -*- coding: utf-8 -*-
"""Which working directories count as personal projects (ownership rule for session archiving). Doc: docs/design/sessions.md, ownership section.

Besides `~/Personal/…`, these are also the owner's personal projects (overriding the "`~/Work` = company" default; the rest of `~/Work` / `~/code` stays company):
- `~/Work/android` (the Android check-in project);
- repos in `config/extrepos.toml`: the main clone, every worktree its `git worktree list` shows right now, and the
  `wt-…-*` ones the old dispatcher made next to the main clone (deleted ones too, by directory name prefix);
- the dispatcher's worktrees (`<state dir or scratch_root>/worktrees/bl-xxxxxxxx`): it only creates them for Gideon and the repos above, all personal.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import config as C
from ..dev import extrepo as EX

#: personal projects under the home directory listed explicitly (exceptions inside the company directory `Work/`)
PERSONAL_DIRS = ("Work/android",)
#: name prefixes of worktree directories the old dev-harness dispatcher made next to external repos' main clones. Historical fact, ⛔ delete:
#: `legacy_prefix` in extrepos.toml (for in-flight checks) is cleared after handover; old sessions must still be recognised.
LEGACY_PREFIXES = {"model_accounts": "wt-accounts-dev-", "local_llm": "wt-llm-dev-",
                   "agent-dev-harness": "wt-oss-dev-"}
_DISPATCH_NAME = re.compile(r"bl-[0-9a-f]{8}")
GIT_TIMEOUT_S = 30


def encode(path: str) -> str:
    """Absolute path → Claude Code projects directory name (every non-alphanumeric becomes `-`)."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


@dataclass(frozen=True)
class Roots:
    dirs: tuple[str, ...] = ()          # this directory and below
    prefixes: tuple[str, ...] = ()      # path starts with it (sibling wt-…-*)
    worktrees: tuple[str, ...] = ()     # <here>/bl-xxxxxxxx and below

    def matches(self, cwd: str) -> bool:
        # judged by the recorded path only (no resolve): result unchanged if the worktree is deleted or a symlink swapped
        p = os.path.normpath(cwd)
        if any(p == d or p.startswith(d + "/") for d in self.dirs):
            return True
        if any(p.startswith(x) for x in self.prefixes):
            return True
        return any(p.startswith(w + "/") and _DISPATCH_NAME.fullmatch(p[len(w) + 1:].split("/")[0])
                   for w in self.worktrees)

    def maybe_key(self, key: str) -> bool:
        """This projects directory name **may** be a personal project (lossy encoding; read cwd to decide)."""
        return (any(key == encode(d) or key.startswith(encode(d) + "-") for d in self.dirs)
                or any(key.startswith(encode(x)) for x in self.prefixes)
                or any(key.startswith(encode(w) + "-bl-") for w in self.worktrees))


def git_worktrees(checkout: Path) -> list[str]:
    """All worktree paths this repo has registered now; not a repo / git fails to start / timeout → empty (path rules still cover main clone and dispatch worktrees)."""
    if not (checkout / ".git").exists():       # ⛔ directory only: without .git, git climbs to a parent repo and would admit another (company) repo
        return []
    try:
        p = subprocess.run(["git", "-C", str(checkout), "worktree", "list", "--porcelain"],
                           capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return []
    if p.returncode != 0:
        return []
    return [ln[len("worktree "):] for ln in p.stdout.splitlines() if ln.startswith("worktree ")]


def personal_roots(home: Path, *, config_dir: Path | None = None,
                   worktrees_fn: Callable[[Path], list[str]] = git_worktrees) -> Roots:
    """Personal project directories on this machine. Unreadable `extrepos.toml` / `machines.toml` raises: ⛔ treating it as "no external repos" silently stops archiving them."""
    h = os.path.normpath(str(home))
    dirs = [os.path.join(h, d) for d in PERSONAL_DIRS]
    prefixes: list[str] = []
    repos = EX.load(config_dir)
    if not repos:                                                 # load returns empty without error if the file is gone
        raise EX.ExtRepoError(f"no repos in {EX.REGISTRY}: ⛔ archiving with this would silently drop external repos")
    for repo in repos:
        checkout = repo.checkout
        if checkout.startswith("~/"):
            checkout = os.path.join(h, checkout[2:])
        checkout = os.path.normpath(checkout)
        dirs.append(checkout)
        for prefix in {repo.legacy_prefix, LEGACY_PREFIXES.get(repo.id, "")} - {""}:
            prefixes.append(os.path.join(os.path.dirname(checkout), prefix))
        for wt in worktrees_fn(Path(checkout)):
            wt = os.path.normpath(wt)
            if not (h == wt or h.startswith(wt.rstrip("/") + "/")):      # home or its parent ⛔ as a personal root
                dirs.append(wt)
    worktrees = [os.path.join(h, ".local/state/gideon/worktrees")]
    for m in C.load(config_dir or C.config_dir(), check_handlers=False).machines:
        if m.scratch_root:
            worktrees.append(os.path.join(os.path.normpath(m.scratch_root), "worktrees"))
    return Roots(dirs=tuple(dict.fromkeys(dirs)), prefixes=tuple(sorted(prefixes)), worktrees=tuple(worktrees))
