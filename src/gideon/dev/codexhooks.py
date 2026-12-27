# -*- coding: utf-8 -*-
"""Codex hook trust status.

## Problem
Codex requires explicit trust for project-level `.codex/hooks.json` hooks (a `[hooks.state."<key>"]` table in
`~/.codex/config.toml` whose `trusted_hash` equals Codex's own `current_hash`). Without trust `codex exec`
**does not error, does not block, and silently skips the hook** — the hook is never invoked. Observed: Mac trusted,
server / rusty untrusted (codex app-server `hooks/list` reports `trustStatus=untrusted`). Details, evidence and why trust
is not written automatically: `docs/design/agent-gate-parity.md`.

## How we check (no hash recomputation)
Codex's own `codex app-server` (JSON-RPC over stdio, method `hooks/list`; `hooks` is stable in
`codex features list`) returns `currentHash` / `trustStatus` precomputed; this module starts that subprocess once and asks.
Codex's hash algorithm (`fingerprint.rs::version_for_toml` sha256 +
`discovery.rs::hook_hash`) was cross-checked once but is not reimplemented here, so a Codex algorithm change cannot break us.

## How worktree paths are covered
Observed on server from a dispatch worktree: with cwd = a dispatch linked worktree, `hooks/list`
returns `sourcePath` = the **main clone's** `.codex/hooks.json` (Codex resolves the project to the main worktree, not
the worktree's own file) — so once the main clone is trusted every dispatch worktree is covered; no
per-worktree trust needed.
"""
from __future__ import annotations

import json
import queue
import shutil
import subprocess
import threading
import time
from collections import Counter
from dataclasses import dataclass

DEFAULT_TIMEOUT = 20.0
#: trustStatus values that are not problems: hooks Codex itself provides (builtin) / approved by managed policy such as MDM (managed)
OK_STATUSES = ("trusted", "managed")


@dataclass(frozen=True)
class HookEntry:
    key: str
    event_name: str
    command: str
    matcher: str | None
    current_hash: str
    trust_status: str
    source_path: str


@dataclass(frozen=True)
class QueryResult:
    ok: bool
    entries: tuple[HookEntry, ...] = ()
    error: str = ""


def _reader(stream, q: "queue.Queue[str | None]") -> None:
    try:
        for line in stream:
            q.put(line)
    except (OSError, ValueError):
        pass
    finally:
        q.put(None)          # stream closed: downstream must not wait forever


def _send(proc: subprocess.Popen, obj: dict) -> bool:
    try:
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()
        return True
    except (OSError, ValueError, BrokenPipeError):
        return False


def _talk(proc: subprocess.Popen, q: "queue.Queue[str | None]", cwd: str, timeout: float) -> QueryResult:
    if not _send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                         "params": {"clientInfo": {"name": "gideon-fleet-probe", "version": "1"}}}):
        return QueryResult(ok=False, error="failed to write initialize (app-server did not start)")
    _send(proc, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
    if not _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {"cwds": [cwd]}}):
        return QueryResult(ok=False, error="failed to write hooks/list")
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            line = q.get(timeout=remaining)
        except queue.Empty:
            break
        if line is None:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict) or msg.get("id") != 2:
            continue
        if "error" in msg:
            return QueryResult(ok=False, error=f"hooks/list error: {msg['error']}")
        data = ((msg.get("result") or {}).get("data")) or []
        hooks = next((e.get("hooks") for e in data if isinstance(e, dict) and e.get("cwd") == cwd), None)
        if hooks is None and data and isinstance(data[0], dict):
            hooks = data[0].get("hooks")               # cwd not matched exactly (symlink / case): fall back to the first entry
        entries = tuple(
            HookEntry(key=str(h.get("key") or ""), event_name=str(h.get("eventName") or ""),
                      command=str(h.get("command") or ""), matcher=h.get("matcher"),
                      current_hash=str(h.get("currentHash") or ""), trust_status=str(h.get("trustStatus") or ""),
                      source_path=str(h.get("sourcePath") or ""))
            for h in (hooks or []) if isinstance(h, dict))
        return QueryResult(ok=True, entries=entries)
    return QueryResult(ok=False, error="timeout (app-server did not answer hooks/list as expected)")


def query(cwd: str, *, codex_bin: str = "codex", timeout: float = DEFAULT_TIMEOUT,
          popen=subprocess.Popen, env: dict | None = None) -> QueryResult:
    """Start one `codex app-server --stdio`, ask `hooks/list`, and get this cwd's hook list (real currentHash /
    trustStatus, computed by Codex). Any failure (codex missing, fails to start, timeout, unparsable) → ok=False; ⛔ callers
    must not treat that as "fine". `popen` is injected by tests (network / subprocess seal); production uses `subprocess.Popen`.
    `env` given = the child uses this environment (dispatch sessions point at their own CODEX_HOME, and trust follows
    CODEX_HOME); None = inherit this process (default ~/.codex)."""
    exe = shutil.which(codex_bin) or codex_bin
    kw = {} if env is None else {"env": env}
    try:
        proc = popen([exe, "app-server", "--stdio"], stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1, **kw)
    except OSError as e:
        return QueryResult(ok=False, error=f"codex failed to start: {type(e).__name__}: {e}")
    q: "queue.Queue[str | None]" = queue.Queue()
    t = threading.Thread(target=_reader, args=(proc.stdout, q), daemon=True)
    t.start()
    try:
        return _talk(proc, q, cwd, timeout)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _remedy(e: HookEntry) -> str:
    return (f'[hooks.state.{json.dumps(e.key)}]\ntrusted_hash = {json.dumps(e.current_hash)}')


def problems(result: QueryResult) -> list[str]:
    """Problem list for deploy check / fleet probe; each item carries a fix TOML snippet ready to paste into ~/.codex/config.toml
    (real currentHash, not guessed by this module)."""
    if not result.ok:
        return [f"Codex hook trust status unreadable: {result.error} (undecidable; ⛔ not treated as fine)"]
    bad = [e for e in result.entries if e.trust_status not in OK_STATUSES]
    return [
        f"{e.event_name} hook ({e.command}) trust status is {e.trust_status}"
        " (codex exec silently skips this hook: no error, no block). Fix either way: (1) add to ~/.codex/config.toml:\n"
        f"{_remedy(e)}\n(2) run codex interactively once on this machine, trigger a tool call in the repo, and approve the trust prompt."
        for e in bad]


def remedy_toml(result: QueryResult) -> str:
    """Concatenate the fix snippets of all untrusted / hash-mismatched entries into one block to paste into ~/.codex/config.toml."""
    bad = [e for e in result.entries if e.trust_status not in OK_STATUSES]
    return "\n\n".join(_remedy(e) for e in bad)


def status_line(result: QueryResult) -> str:
    """One machine-readable status line (embedded by fleet probe; no secrets / newlines)."""
    if not result.ok:
        reason = result.error.splitlines()[0][:80].replace(" ", "_") if result.error else "unknown"
        return f"error:{reason}"
    if not result.entries:
        return "none"
    bad = [e.trust_status for e in result.entries if e.trust_status not in OK_STATUSES]
    if not bad:
        return "trusted"
    counts = Counter(bad)
    return "mixed:" + ",".join(f"{k}={v}" for k, v in sorted(counts.items()))


def event_label(name: str) -> str:
    """Event name from hooks.json (`PreToolUse`) / eventName from hooks/list (`preToolUse`) → compared as `pretooluse`."""
    return str(name or "").replace("_", "").lower()


#: hooks a dispatch session must at least have: PreToolUse is the write / shell gate; without it the session starts ungated
REQUIRED_EVENTS = ("PreToolUse",)


def session_status(result: QueryResult, required: tuple[str, ...] = REQUIRED_EVENTS) -> tuple[str, str]:
    """Pre-start check for a dispatch session: → (one-line status, problem); empty problem = may start.
    Unreadable / no hooks at all / any hook not trusted|managed / an event in `required` missing → problem (⛔ silently degrade to no gate)."""
    line = status_line(result)
    if not result.ok:
        return line, f"cannot read Codex hook trust status: {result.error}"
    if not result.entries:
        return line, "Codex loaded no hooks (project not trusted / no hooks.json)"
    bad = [f"{e.event_name}={e.trust_status}" for e in result.entries if e.trust_status not in OK_STATUSES]
    if bad:
        return line, "Codex hooks not trusted (codex exec skips them silently): " + ", ".join(bad)
    have = {event_label(e.event_name) for e in result.entries}
    missing = [ev for ev in required if event_label(ev) not in have]
    if missing:
        return "missing:" + ",".join(missing), "Codex did not load these hooks: " + ", ".join(missing)
    return line, ""
