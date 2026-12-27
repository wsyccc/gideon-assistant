# -*- coding: utf-8 -*-
"""Shared parts for agent calls: task / result data structures, output validation, subprocess env, state directory.

Every tier (`codex.py`, `claude.py`, `runner.QwenBackend`) and the unified entry `runner.run_agent` share this module; callers should only
`from gideon.agents.runner import AgentTask, run_agent` (runner re-exports these names unchanged).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


@dataclass
class AgentTask:
    name: str                              # short id used for session names and logs (e.g. netsec-triage)
    prompt: str
    expect: str = "json"                   # json / marker / text
    required_keys: tuple[str, ...] = ()
    marker: str = ""
    tools: str = "none"                    # none / read / inspect / write / device / search (see docs/design/agents.md)
    timeout_sec: int = 600
    cwd: Path | None = None                # default: a temp empty dir under the state dir (read-only investigation needs no repo)
    tier: str = "default"                  # tier purpose (default / review): model name and effort come from Gideon's tier table (modeltiers.py)
    claude_model: str = ""                 # empty = tier table (claude.<tier>); explicit values only for callers with a real reason to override
    codex_model: str = ""                  # empty = tier table (codex.<tier>); runner always passes -m to codex
    codex_effort: str = ""                 # empty = tier table
    claude_effort: str = ""                # empty = tier table (effort of claude.<tier> -> `claude -p --effort`; empty there too = not passed)
    max_claude_attempts: int = 3
    add_dirs: tuple[str, ...] = ()         # device: extra read-write dirs outside cwd; inspect: extra read-only dirs (Claude --add-dir / Codex read)
    deny_paths: tuple[str, ...] = ()       # inspect: files inside readable dirs that must NOT be read (secret-like: PIN / token / cookie ...; Codex deny / Claude Read deny)
    images: tuple[str, ...] = ()           # image paths: Qwen sends image_url; on fallback to Codex (-i) / Claude (Read) images are copied to a throwaway dir and deleted after
    priority: str = "interactive"          # local_llm priority for the Qwen tier: someone waiting = interactive; batch / offline = background (preempted by interactive)
    max_steps: int = 0                     # Qwen tool-loop step cap; 0 = default (qwen_tools.MAX_STEPS, request cap)
    cmd_timeout_sec: int = 0               # Qwen per-bash-command wait; 0 = default (no longer supported by the Pi tier, ignored)
    level: str = "normal"                  # normal = unchanged path; high = Qwen (xhigh) drafts -> Codex/Claude review -> revise -> re-review (see high.py)
    think: str = ""                        # Qwen thinking-level override (empty = THINK_EFFORT); only medium / high / xhigh (minimal / low raise); if the server rejects it, step down then up to one it accepts
    consults: int | None = None            # consult cap for the tool-less Qwen tier: None = consult.MAX_CONSULTS, 0 = no consult tool
    web: bool = False                      # read-only web for cloud tiers (Codex web_search=live, Claude only WebSearch/WebFetch); only with tools=none
    consult_web: bool | None = None        # may cloud consults go online: None = only jargon consults, sending just the term, not the source text (privacy default);
                                           # True = content is public (caller vouches), all consults go online with source text; False = never online (gmail-watch)
    json_schema: dict | None = None        # constrain local Qwen output by a JSON schema (response_format; `run_structured` fills it, callers rarely do); only for the Qwen tier without tools or consult tool, ignored by cloud tiers
    no_search: bool = False                # this task may not even search (agy's built-in search_web can't be turned off → agy tier skipped; set by offline consults,
                                           # and tasks with consult_web=False skip agy too)

    def __post_init__(self) -> None:
        if self.think:       # local model thinking floor is medium: minimal / low / unknown levels raise here, not at run time
            from ..gateway.thinking import normalize
            self.think = normalize(self.think) or ""

    @property
    def read_only(self) -> bool:
        return self.tools not in ("write", "device")


@dataclass
class Attempt:
    backend: str
    status: str                            # ok / skipped / unavailable / failed / rate_limited / auth / timeout / invalid_output / unknown (account pool decision API unreachable; runner escalates as usual)
    detail: str = ""
    seconds: float = 0.0


@dataclass
class AgentResult:
    ok: bool
    backend: str = ""
    text: str = ""
    data: dict | None = None
    attempts: list[Attempt] = field(default_factory=list)

    def summary(self) -> str:
        return " → ".join(f"{a.backend}:{a.status}" for a in self.attempts)


# ---------------------------------------------------------------- output validation

def extract_json(text: str, required: tuple[str, ...] = ()) -> dict | None:
    """Take the last valid JSON object (models often explain first, or wrap it in ```json)."""
    cands = []
    for m in re.finditer(r"\{", text):
        depth, i = 0, m.start()
        for j in range(i, len(text)):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    cands.append(text[i:j + 1])
                    break
    for raw in reversed(cands):
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and all(k in d for k in required):
            return d
    return None


def judge(task: AgentTask, text: str) -> tuple[bool, dict | None, str]:
    if task.expect == "json":
        d = extract_json(text, task.required_keys)
        return (d is not None), d, ("" if d is not None else f"no JSON containing {list(task.required_keys)}")
    if task.expect == "marker":
        ok = any(ln.strip().strip("*`") == task.marker for ln in text.splitlines())
        return ok, None, ("" if ok else f"missing completion marker {task.marker}")
    return bool(text.strip()), None, ("" if text.strip() else "empty output")


# ---------------------------------------------------------------- subprocess / paths

Run = Callable[..., subprocess.CompletedProcess]

#: Strip variables injected by the parent session (otherwise a child claude thinks it is nested / inherits the wrong account / the wrong codex home)
STRIP_PREFIXES = ("CLAUDE_CODE_", "CLAUDECODE")
STRIP_EXACT = {"CLAUDE_PID", "AI_AGENT", "CLAUDE_EFFORT", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "OPENAI_API_KEY",
               "ANTHROPIC_API_KEY"}


def default_run(argv, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, **kw)


def clean_env(base: dict | None = None) -> dict:
    env = dict(base if base is not None else os.environ)
    for k in list(env):
        if k in STRIP_EXACT or k.startswith(STRIP_PREFIXES):
            env.pop(k)
    env.setdefault("USER", os.environ.get("LOGNAME", ""))
    return env


def which(name: str, env_key: str, extra_dirs: tuple[str, ...] = ()) -> str:
    """Executable: env var override -> PATH -> ~/.local/bin -> extra_dirs (cron does not source the profile)."""
    cands = [os.environ.get(env_key, ""), shutil.which(name) or "", str(Path.home() / ".local/bin" / name),
             *(str(Path(d) / name) for d in extra_dirs)]
    return next((c for c in cands if c and Path(c).exists()), "")


def state_dir() -> Path:
    """Gideon's state dir (same root as the receipts DB): GIDEON_STATE_DIR -> $XDG_STATE_HOME/gideon -> ~/.local/state/gideon."""
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base)


def agents_dir() -> Path:
    """Private dir for the account layer (0700): credential copies, cooldown state, throwaway CODEX_HOME, Claude config dirs."""
    d = state_dir() / "agents"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def write_private(path: Path, text: str) -> None:
    """Atomic 0600 write (temp file in the same dir, then rename; created as 0600 so there is never a readable window)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")   # unique every time: threads in one process don't clobber each other
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
