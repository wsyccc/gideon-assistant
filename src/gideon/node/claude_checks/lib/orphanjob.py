# -*- coding: utf-8 -*-
"""orphanjob: the single rule for "started processes with & and reaps them with the always-empty `jobs -p`" (pure functions).
Taken over from dev-harness, rule unchanged; manual docs/design/claude-checks.md.
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, List

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))

import cmdlayers as _OA
import shelllex as _SL

#: Out of scope = team repos Alex develops by hand (same table as dev-harness; same-named dirs inside pods are still in scope).
TEAM_REPOS = frozenset({"acme", "acme-backend"})
#: When it appears deeper, a shallower segment named like a team repo doesn't count (the harness repo may sit in a dir called acme).
HARNESS_REPO_DIRNAMES = frozenset({"dev_harness"})
_POD_ROOT_RE = re.compile(r"^(?P<pod>.*/pods/p\d+)(?:/.*)?$", re.IGNORECASE)


def under_pod(path: str) -> str:
    m = _POD_ROOT_RE.match(os.path.normpath(path)) if path else None
    return m.group("pod") if m else ""


def team_repo_for_path(path: str) -> str:
    """Judged by path segments (not substring): which team repo it is in; none → ""."""
    found = ""
    for part in os.path.normpath(os.path.expanduser(path or "")).split(os.sep):
        if part in TEAM_REPOS:
            found = part
        elif part in HARNESS_REPO_DIRNAMES:
            found = ""
    return found

#: This shell builtin is what the gate watches (by basename: `builtin jobs -p` / `nohup jobs -p` count).
JOBS_BUILTIN = "jobs"


def _pid_flag(tok: Any) -> bool:
    """Is this token the **`-p`** of `jobs` (incl. short-option clusters like `-lp` / `-pr`).

    ⛔ Deliberately **not** long options: zsh/bash `jobs` has none, accepting them would only widen false blocks.
    ⛔ Nor "`-p` anywhere in the command": that would sweep in `ps -p …` / `grep -p`.
    """
    t = str(tok or "")
    if not t.startswith("-") or t.startswith("--") or len(t) < 2:
        return False
    return "p" in t[1:]


def is_jobs_p(seg: Any) -> bool:
    """Does this **segment** run `jobs -p` in **command position**.

    `strip_keywords` first skips reserved words like `if`/`then`/`do` (else `if jobs -p; then` slips through),
    `strip_prefix` then strips wrappers like `VAR=` / `env` / `nohup` / `timeout` (else `nohup jobs -p` slips).
    ⚠ Compares the **basename**, not the whole token.
    """
    try:
        toks = [str(t) for t in _SL.strip_prefix(_SL.strip_keywords(list(seg or [])))]
    except Exception:
        return False
    if not toks or os.path.basename(toks[0]) != JOBS_BUILTIN:
        return False
    return any(_pid_flag(t) for t in toks[1:])


def jobs_p_calls(cmd: Any) -> List[Dict[str, Any]]:
    """**Every `jobs -p` in command position** of the command → `[{"layer": n, "cmd": "jobs -p"}…]` (ordered).

    Lexing failure / exception → `[]` (caller fails open). `echo "jobs -p"` / `grep -r "jobs -p" .` /
    `jobs -p` in a heredoc body **don't count**: not in command position.
    """
    out: List[Dict[str, Any]] = []
    for n, layer in enumerate(_layers(cmd)):
        try:
            segs = _SL.segments(layer)
        except Exception:
            continue
        if segs is None:
            continue
        for seg in segs:
            if not is_jobs_p(seg):
                continue
            try:
                shown = " ".join(str(t) for t in _SL.strip_prefix(_SL.strip_keywords(list(seg))))
            except Exception:
                shown = JOBS_BUILTIN
            out.append({"layer": n, "cmd": shown})
    return out


def background_spawns(cmd: Any) -> List[Dict[str, Any]]:
    """**Every time `&` backgrounds something** in the command → `[{"layer": n, "what": "<that segment>"}…]` (ordered).

    Rule = the **`&` operator** in `shelllex.segment_stream` with something before it that can be backgrounded
    (a command, or a just-closed `( … )` subshell).
    ⛔ Don't use "is there a `&` character": `&&` (tokenize already splits it as its own operator), `2>&1`, `&>`
      redirects and quoted `&` would all trip it.
    """
    out: List[Dict[str, Any]] = []
    for n, layer in enumerate(_layers(cmd)):
        try:
            stream = _SL.segment_stream(layer)
        except Exception:
            continue
        if not stream:
            continue
        prev_seg: List[str] = []
        prev_kind = ""
        prev_op = ""
        for kind, payload in stream:
            if kind == "op" and payload == "&":
                if prev_kind == "seg":
                    out.append({"layer": n, "what": " ".join(str(t) for t in prev_seg)})
                elif prev_kind == "op" and prev_op == ")":
                    out.append({"layer": n, "what": "( … )"})
            if kind == "seg":
                prev_seg = [str(t) for t in payload]
                prev_kind = "seg"
            else:
                prev_op = str(payload)
                prev_kind = "op"
    return out


def owner_manual_repo(path: Any) -> str:
    """Is this directory an **owner's hand-developed team repo** → repo name (`acme` / `acme-backend`); else `""`.

    ⚠ **Judge pods first**: pod paths contain team repo names too, without excluding them the whole fleet leaves scope.
    """
    p = str(path or "").strip()
    if not p:
        return ""
    p = os.path.normpath(os.path.abspath(os.path.expanduser(p)))
    try:
        if under_pod(p):
            return ""
        return team_repo_for_path(p)
    except Exception:
        return ""


def in_scope(cwd: Any) -> bool:
    """Is this command in the gate's scope (= not an owner's manual repo).

    **No cwd → in scope** (fail-closed): `jobs -p` is a bug wherever it runs,
    and "allow when unsure" would let a whole `cd $D && …` bypass it.
    """
    return not owner_manual_repo(cwd)


def hits(cmd: Any, cwd: Any = ".") -> List[Dict[str, Any]]:
    """Command + payload cwd → the gate's hit records; `[]` = allow.

    Hit = `[{"jobs": [{"layer","cmd"}…], "bg": [{"layer","what"}…]}]` (at most one: it is a verdict on the
    **whole command**, not per segment). Lexing failure / exception → `[]` (caller fails open + leaves a trace).
    """
    try:
        if not in_scope(cwd):
            return []
        jobs = jobs_p_calls(cmd)
        if not jobs:
            return []
        bg = background_spawns(cmd)
        if not bg:
            return []
        return [{"jobs": jobs, "bg": bg}]
    except Exception:  # can't tell → no hit (caller fails open)
        return []


def _layers(cmd: Any) -> List[str]:
    """`cmd` itself + inner scripts peeled layer by layer (`bash -lc '…'` / `ssh <host> '…'`).

    ⛔ Don't write another peeling logic here: `cmdlayers.command_layers` already handles the nesting bound,
      `ssh` options taking values, `-N`/`-W` not running remote commands and other traps (knowledge card
      `primitive-already-exists-in-another-domain-module`)。
    """
    try:
        return [str(x) for x in _OA.command_layers(str(cmd or ""))]
    except Exception:
        return [str(cmd or "")]
