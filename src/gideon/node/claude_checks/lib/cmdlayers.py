# -*- coding: utf-8 -*-
"""cmdlayers —— inner scripts in a command string that "are handed to another shell" (`bash -lc '…'` / `ssh <host> '…'`), pure functions.

bl-ca444dc9 extracted from `owneraskgate.command_layers` + `sshcommit.ssh_invocations` of dev-harness (a836e90a), criteria unchanged.
Lexical recognition only, ⛔ not by "does the quoted text contain some word"; `python3 -c` / `xargs` / `eval $VAR` / `$(…)` are not covered (errs toward missing).
Lexing failure → return what it can, never raises.
"""
from __future__ import annotations

import os
import re
from typing import Any, List

import shelllex as _SL

#: Shells whose "next argument is a script to execute" (literal basename match: `shellcheck` / `sha256sum` do not count).
SHELL_NAMES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh"})
_C_OPT_RE = re.compile(r"^-[A-Za-z]*c$")
#: How many levels of inner script to peel (the command string is external input, ⛔ no unbounded recursion).
MAX_NEST_DEPTH = 3
#: ssh options that take a value (the value is the next token and cannot be the destination).
SSH_VAL_OPTS = frozenset("-b -c -D -E -e -F -I -i -J -L -l -m -O -o -p -Q -R -S -W -w".split())
#: These usages are not "run one command on that host".
SSH_NO_REMOTE_CMD = frozenset({"-N", "-O", "-W"})


def _host_of(dest: Any) -> str:
    if not isinstance(dest, str) or not dest or "://" in dest:
        return ""
    return dest.rsplit("@", 1)[-1]


def ssh_remote_commands(cmd: Any) -> List[str]:
    """Remote command of each `ssh <destination> <remote command…>` segment (args after the destination joined by spaces, as ssh does)."""
    stream = _SL.segment_stream(cmd if isinstance(cmd, str) else "")
    if stream is None:
        return []
    out: List[str] = []
    for kind, seg in stream:
        if kind != "seg":
            continue
        s = _SL.strip_prefix(seg)
        if not s or os.path.basename(s[0]) != "ssh":
            continue
        i, dest, rest, skip_next, no_cmd = 1, None, [], False, False
        while i < len(s):
            t = s[i]
            if skip_next:
                skip_next = False
                i += 1
                continue
            if dest is None and t.startswith("-") and t != "-":
                if t in SSH_NO_REMOTE_CMD:
                    no_cmd = True
                if t in SSH_VAL_OPTS:
                    skip_next = True
                i += 1
                continue
            if dest is None:
                dest = t
                i += 1
                continue
            rest.append(t)
            i += 1
        if no_cmd or not _host_of(dest) or not rest:
            continue
        out.append(" ".join(rest))
    return out


def inner_scripts(cmd: Any) -> List[str]:
    """One level: substrings of this command string that would be handed to another shell (ordered, may be empty)."""
    out: List[str] = []
    try:
        segs = _SL.segments(str(cmd or "")) or []
    except Exception:
        segs = []
    for seg in segs:
        try:
            s = [str(t) for t in _SL.strip_prefix(list(seg or []))]
        except Exception:
            continue
        if not s or os.path.basename(s[0]) not in SHELL_NAMES:
            continue
        for i in range(1, len(s) - 1):
            if _C_OPT_RE.match(s[i]):
                out.append(s[i + 1])
                break
    try:
        out.extend(ssh_remote_commands(str(cmd or "")))
    except Exception:  # if this leg breaks, only it is lost
        pass
    return [x for x in out if x]


def command_layers(cmd: Any, max_depth: int = MAX_NEST_DEPTH) -> List[str]:
    """`cmd` itself + inner scripts peeled level by level (ordered, deduplicated)."""
    seen: List[str] = []
    layer = [str(cmd or "")]
    for _ in range(max(0, int(max_depth)) + 1):
        nxt: List[str] = []
        for c in layer:
            if c and c not in seen:
                seen.append(c)
                nxt.extend(inner_scripts(c))
        if not nxt:
            break
        layer = nxt
    return seen
