# -*- coding: utf-8 -*-
"""Privileges of the interactive main session: the session the owner is talking to may proxy-commit leftover paths whose
owning session has ended and may ssh to managed hosts to make changes; every use is recorded. NOT relaxed: editing code
directories (still dispatch-only), --no-verify / force push, secrets, the commit gate's test/docs requirements.

## Identity (code, not declarations)
`is_interactive_main(data, env)` requires all of:
- hook input has no `agent_type` / `agent_id` (not an `--agent` session, not a subagent) and has a `session_id`;
- `CLAUDE_CODE_ENTRYPOINT == "cli"` (interactive TUI; dispatch / ask / relay sessions via `claude -p` are `sdk-cli`);
- no `GIDEON_DISPATCH_SESSION` in the environment.
All of these come from the **hook process's environment** (= the claude process env), which in-session Bash cannot
change; anything unrecognized is treated as a sub-session (fail-closed).
Codex / Qwen hook input lacks these -> never the main session. agy (`_agy_native`) never is either: measured on agy
1.5.18, a subagent's (`invoke_subagent`) hook input has the same shape as the main session's (only conversationId
differs, same parent agy process, SessionStart fires for each); there is no unforgeable "subagent" marker, so
fail-closed (`docs/design/agent-hook-inputs.md`).

## Proxy commit
The commit gate (commit-msg) does not trust env vars: the trusted `pre-bash` hook drops a 2-minute token at
`.rules-gate/maincommit/<session>` when the main session runs `git commit`; commit-msg uses it to let through leftover
claims whose owning session's heartbeat has been gone > ALIVE_S, appends `Proxy-commit: <original session id>` to the commit
message, and records it. Owner still alive -> blocked as before. A non-main session's command touching
`.rules-gate/maincommit` -> blocked (anti-forgery).
Heartbeat = every hook call touches `.rules-gate/alive/<session>`.

## Ledger
`.rules-gate/main-ledger.jsonl`: {ts, session, kind: commit-proxy|ssh, detail}; detail is redacted (token / password / key shapes).
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

ALIVE_S = 30 * 60
TOKEN_TTL_S = 120
GATE = ".rules-gate"
TOKEN_DIR = f"{GATE}/maincommit"
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

_SECRET_RES = (
    re.compile(r"(?i)((?:--?)?(?:pass(?:word|wd)?|token|secret|api[-_]?key|key|auth)[=\s:]+)(\"[^\"]*\"|'[^']*'|\S+)"),
    re.compile(r"(?i)(bearer\s+)\S+"),
    re.compile(r"(?i)(\s-p)(?=\S{3,})\S+"),
)
_TOKEN_SHAPE_RE = re.compile(r"\b(?:sk|ghp|gho|xox[a-z])[-_][A-Za-z0-9_-]{10,}")
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S)
_URL_PASS_RE = re.compile(r"(\w[\w+.-]*://[^/\s:@]*:)[^@\s/]+(@)")


def redact(text: str, limit: int = 400) -> str:
    """Redact: secret-shaped values become *** (best effort; then truncate to limit chars, the block ledger uses a longer limit to record whole commands)."""
    text = _PEM_RE.sub("-----PRIVATE KEY ***-----", text)          # whole private key block in a heredoc
    text = _URL_PASS_RE.sub(lambda m: m.group(1) + "***" + m.group(2), text)   # postgres://u:password@host
    for rx in _SECRET_RES:
        text = rx.sub(lambda m: m.group(1) + "***", text)
    return _TOKEN_SHAPE_RE.sub("***", text)[:limit]


def is_interactive_main(data: dict, env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    if not isinstance(data, dict) or data.get("agent_type") or data.get("agent_id"):
        return False
    if not _SID_RE.match(str(data.get("session_id") or "")):
        return False
    if env.get("GIDEON_DISPATCH_SESSION"):
        return False
    if data.get("_agy_native"):                 # agy: subagents indistinguishable from the main session -> never privileged; do not look at Claude's vars either
        return False                            # (an `agy -p` started inside interactive Claude inherits CLAUDE_CODE_ENTRYPOINT=cli)
    return str(env.get("CLAUDE_CODE_ENTRYPOINT", "")).strip() == "cli"


def _p(root: Path, sub: str, session: str) -> Path | None:
    return root / sub / session if _SID_RE.match(session or "") else None


def heartbeat(root: Path, session: str, now: float | None = None) -> None:
    f = _p(root, f"{GATE}/alive", session)
    if f is None:
        return
    t = time.time() if now is None else now
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(str(t))
    os.utime(f, (t, t))


def is_alive(root: Path, session: str, now: float | None = None) -> bool:
    f = _p(root, f"{GATE}/alive", session)
    if f is None or not f.is_file():
        return False
    t = time.time() if now is None else now
    return t - f.stat().st_mtime <= ALIVE_S


def grant_commit(root: Path, session: str, now: float | None = None) -> None:
    f = _p(root, TOKEN_DIR, session)
    if f is None:
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(str(time.time() if now is None else now))


def has_commit_grant(root: Path, session: str, now: float | None = None) -> bool:
    f = _p(root, TOKEN_DIR, session)
    if f is None or not f.is_file():
        return False
    try:
        ts = float(f.read_text())
    except (OSError, ValueError):
        return False
    return (time.time() if now is None else now) - ts <= TOKEN_TTL_S


def record(root: Path, session: str, kind: str, detail: str, now: float | None = None) -> None:
    f = root / GATE / "main-ledger.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": time.time() if now is None else now, "session": session, "kind": kind, "detail": redact(detail)}
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def split_proxyable(root: Path, session: str, foreign: list[tuple[str, str, float]],
                    now: float | None = None) -> tuple[list, list]:
    """Foreign claims -> (proxy-committable, still blocked). Proxy-committable = this session holds a main-session token and the owner's heartbeat is gone."""
    if not has_commit_grant(root, session, now):
        return [], list(foreign)
    ok, no = [], []
    for item in foreign:
        (no if is_alive(root, item[1], now) else ok).append(item)
    return ok, no


def proxy_trailer(proxied: list[tuple[str, str, float]]) -> str:
    return "Proxy-commit: " + ", ".join(sorted({o for _, o, _ in proxied}))


def forges_token(cmd: str) -> bool:
    """A non-main session's command touching the token dir / ledger / heartbeats -> forgery suspected."""
    return "maincommit" in cmd or "main-ledger" in cmd or f"{GATE}/alive" in cmd


def toplevel(d: Path, default: Path) -> Path:
    """Root of the repo containing the dir (commit-msg's root is the repo root, where the token must land); default if unrecognized."""
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(d), "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, check=True, timeout=10).stdout.strip()
        return Path(out) if out else default
    except (OSError, subprocess.SubprocessError):
        return default
