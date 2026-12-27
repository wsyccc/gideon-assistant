# -*- coding: utf-8 -*-
"""codex `hooks/list` simulator for tests: same signature as `codexhooks.query`, judges trust from config.toml under CODEX_HOME in env.

Mimics measured behaviour of codex 0.174 (`docs/design/codex-hook-trust-mechanism.md`, section on dispatched sessions):
- project not trusted in config.toml (`[projects."<wt>"] trust_level = "trusted"`) → the whole `.codex/` layer is not loaded, no hooks at all;
- each hook key = `<hooks.json path>:<snake_case event>:<group index>:<handler index>`, currentHash depends only on the declaration;
  a linked worktree (`.git` is a file) reports the main clone's hooks.json path (that is what codex loads);
- `[hooks.state."<key>"] trusted_hash` equals currentHash → trusted; present but different → modified; absent → untrusted.

No `.codex/hooks.json` in the worktree (most tests' fake worktrees) → this repo's one is used as its own (reporting the worktree path),
i.e. "codex sees this repo's standard hooks". conftest swaps `codexdev.default_hook_query` for this by default; tests of failures inject their own.
"""
from __future__ import annotations

import hashlib
import json
import re
import tomllib
from pathlib import Path

from gideon.dev import codexhooks as CH

REPO = Path(__file__).resolve().parents[1]


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _camel(name: str) -> str:
    return name[:1].lower() + name[1:]


def _main_clone(wt: Path) -> Path:
    dotgit = wt / ".git"
    try:
        line = dotgit.read_text(encoding="utf-8").strip() if dotgit.is_file() else ""
    except OSError:
        line = ""
    if not line.startswith("gitdir:"):
        return wt
    gitdir = Path(line[len("gitdir:"):].strip())
    common = gitdir / "commondir"
    cdir = gitdir / common.read_text(encoding="utf-8").strip() if common.is_file() else gitdir.parent.parent
    return cdir.resolve().parent


def digest(event: str, group: dict, handler: dict) -> str:
    raw = json.dumps({"event": event, "matcher": group.get("matcher"), "handler": handler}, sort_keys=True)
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


def query(cwd: str, *, codex_bin: str = "codex", env: dict | None = None, **_kw) -> CH.QueryResult:
    home = Path((env or {}).get("CODEX_HOME") or "")
    try:
        cfg = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return CH.QueryResult(ok=False, error=f"simulated: cannot read {home}/config.toml")
    wt = Path(cwd).resolve()
    if ((cfg.get("projects") or {}).get(str(wt)) or {}).get("trust_level") != "trusted":
        return CH.QueryResult(ok=True)
    own = wt / ".codex" / "hooks.json"
    src = own if own.is_file() else REPO / ".codex" / "hooks.json"
    shown = _main_clone(wt) / ".codex" / "hooks.json"
    hooks = json.loads(src.read_text(encoding="utf-8")).get("hooks") or {}
    state = (cfg.get("hooks") or {}).get("state") or {}
    entries = []
    for event, groups in hooks.items():
        for gi, group in enumerate(groups):
            for hi, handler in enumerate(group.get("hooks") or []):
                key = f"{shown}:{_snake(event)}:{gi}:{hi}"
                cur = digest(event, group, handler)
                got = (state.get(key) or {}).get("trusted_hash")
                status = "trusted" if got == cur else ("modified" if got else "untrusted")
                entries.append(CH.HookEntry(key=key, event_name=_camel(event), command=str(handler.get("command")),
                                            matcher=group.get("matcher"), current_hash=cur, trust_status=status,
                                            source_path=str(shown)))
    return CH.QueryResult(ok=True, entries=tuple(entries))
