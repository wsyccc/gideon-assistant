# -*- coding: utf-8 -*-
"""noderuntime —— "is this a Node runtime / a process title rewritten by vitest" (pure functions).
bl-ca444dc9 took over maintenance from dev-harness (a836e90a), criteria unchanged; manual: docs/design/claude-checks.md.
"""
from __future__ import annotations

import os
import re
from typing import NamedTuple, Optional

__all__ = ["NODE_RUNTIME_NAMES", "is_node_runtime", "RewrittenTitle", "rewritten_title",
           "is_title_rewritten_worker", "is_numbered_vitest_worker", "is_vitest_main_title"]

#: Node runtime names without a version number.
NODE_RUNTIME_NAMES = frozenset({"node", "nodejs"})
#: nvm / asdf / distros install versioned runtime binaries: `node20`, `node-22.11.0`. ⛔ `node-gyp` / `nodemon` are not.
_NODE_VERSIONED_RE = re.compile(r"node-?\d[\w.+-]*")


def is_node_runtime(executable: str) -> bool:
    """Is `executable` (any path or bare name) a Node runtime binary —— looks at the basename only.

    Matched by **kind**, ⛔ not `== shutil.which("node")`: pods legitimately run nvm / homebrew / `~/.local/bin` node,
    not necessarily the one on the reaper's own PATH (pm2 / launchd / non-interactive ssh each resolve their own).
    """
    if not executable:
        return False
    name = os.path.basename(str(executable))
    return name in NODE_RUNTIME_NAMES or bool(_NODE_VERSIONED_RE.fullmatch(name))


#: After tinypool / vite rewrite `process.title`, `ps -ww -o command=` reads exactly this —— the original argv is gone:
#: `node (vitest)` = vitest main process; `node (vitest 3)` = its fork worker; `node (vite)` = vite.
_TITLE_RE = re.compile(r"(?P<exe>\S+) \((?P<tool>vite|vitest)(?: (?P<n>\d+))?\)")


class RewrittenTitle(NamedTuple):
    exe: str                  # the exe in the title (path or bare name; confirmed to be a Node runtime)
    tool: str                 # "vite" | "vitest"
    worker: Optional[int]     # numbered = fork worker id; None = main process


def rewritten_title(command: str) -> Optional[RewrittenTitle]:
    """Is the `ps` command column a rewritten title `<Node runtime> (vite|vitest[ N])`; if not → None.

    Whole-string fullmatch (strip first), exe must be a Node runtime: `claude (vitest 1)`, `node (vitest 1) --extra`,
    `node (jest)` are all rejected —— all that can be confirmed here is "it claims to be vite/vitest run by node";
    ownership / kernel exe / liveness are other constraints of each caller, ⛔ do not loosen to "name contains vitest".
    """
    m = _TITLE_RE.fullmatch((command or "").strip())
    if not m or not is_node_runtime(m.group("exe")):
        return None
    n = m.group("n")
    return RewrittenTitle(m.group("exe"), m.group("tool"), None if n is None else int(n))


def is_title_rewritten_worker(command: str) -> bool:
    """vite/vitest process whose title was rewritten and argv evidence erased (main process and workers)."""
    return rewritten_title(command) is not None


def is_numbered_vitest_worker(command: str) -> bool:
    """A vitest **fork worker** (`node (vitest 3)`); the unnumbered `node (vitest)` is the main process and does not count."""
    t = rewritten_title(command)
    return t is not None and t.tool == "vitest" and t.worker is not None


def is_vitest_main_title(command: str) -> bool:
    """Rewritten title of the vitest **main process** (`node (vitest)`); numbered ones are workers and do not count."""
    t = rewritten_title(command)
    return t is not None and t.tool == "vitest" and t.worker is None
