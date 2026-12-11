# -*- coding: utf-8 -*-
"""Env / out-of-code config registry gate (aligned with a sibling harness's `deploy_todos.yaml` + `lib/deploytodo.py`;
design decision: port that harness's battle-tested hard gates in full).

## Problem
"A new env key must be registered with name, purpose, example, consequence if unset and manual steps, or deployment
won't know to set it." Without a gate, a new `os.environ.get("X")` goes unnoticed until a real machine lacks the key and
the feature silently does nothing.

## Rules (four legs, all fail-closed, same shape as `deploytodo.py`)
1. **Only added lines in this push**: `git diff origin/main...HEAD`; the whole history is not scanned — existing env
   reads are not "new" and are not chased retroactively.
2. **Skip paths that cannot affect deployment** (`tests/`, `docs/`, `knowledge/`, `planning/`): env mentions there are
   mostly examples; forcing registration only creates noise.
3. **A key with a non-empty literal default is a tunable and is not forced**: `os.getenv("K", "15")` works when unset and
   should not block a push; `os.getenv("K", "")` (empty default) / `os.environ["K"]` have no usable default and must be registered.
4. **Registered = the key name appears literally anywhere in `config/env_registry.toml`** (not only a `key = "..."` line):
   people mention related keys inside `purpose` / `manual_steps`; matching structured fields only would misreport them.

**No `config/env_registry.toml` in the repo -> pass, but say so**: "no ledger" must not look the same as "checked, all fine".

## Wiring
`bin/gideon-dev prepush` (pushgate.prepush) runs this cheap check before taking the lock for the full suite; missing
keys -> print a paste-ready entry skeleton and fail the push before the lock / test phase. Escape hatch
`GIDEON_ENV_REGISTRY_ALLOW=K1,K2` (logged to `.rules-gate/env-registry-allow.log`; state the reason in the delivery report).
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Iterable

from .pushgate import GitFn, default_git

MANIFEST_REL = "config/env_registry.toml"
ESCAPE_ENV = "GIDEON_ENV_REGISTRY_ALLOW"
ALLOW_LOG = ".rules-gate/env-registry-allow.log"

#: Three Python read forms (do not write the exact self-matching shape os + dot + environ.get(quote + UPPERCASE key)
#: in this comment — it once blocked itself; use a lowercase `key` placeholder for key names):
#: `os.environ.get(key[, default])` / `os.getenv(key[, default])` / `os.environ[key]` (no default)
_PY_GET_RE = re.compile(r"""os\.(?:environ\.get|getenv)\(\s*["']([A-Z][A-Z0-9_]{2,})["'](?:\s*,\s*(.*?))?\s*\)""")
_PY_SUBSCRIPT_RE = re.compile(r"""os\.environ\[\s*["']([A-Z][A-Z0-9_]{2,})["']\s*\]""")
#: node/js: `process.env.key`, common default shape `process.env.key || 'x'` (same lowercase placeholder)
_JS_RE = re.compile(r"""process\.env\.([A-Z][A-Z0-9_]{2,})""")
_JS_DEFAULT_RE = re.compile(r"""process\.env\.([A-Z][A-Z0-9_]{2,})\s*\|\|\s*(['"])(.+?)\2""")

#: Generic runtime / CI-injected keys — obviously not "deployment settings"; never force entries for them.
IGNORE_KEYS = frozenset({
    "PATH", "HOME", "PWD", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TZ", "TMPDIR",
    "PYTHONPATH", "NODE_ENV", "CI", "GITHUB_TOKEN", "GH_TOKEN", "XDG_STATE_HOME",
})

SKIP_PATH_PREFIXES = ("tests/", "docs/", "knowledge/", "planning/")
SKIP_PATH_SUFFIXES = (".md", ".markdown", ".toml", ".lock", ".txt")


def _has_nonempty_default(raw: str | None) -> bool:
    if raw is None:
        return False
    v = raw.strip()
    return bool(v) and v not in ("''", '""')


def keys_in_line(line: str) -> tuple[list[str], list[str]]:
    """One line -> (candidate keys, the subset with a non-empty default)."""
    text = line or ""
    cands: list[str] = []
    defaulted: list[str] = []
    for m in _PY_GET_RE.finditer(text):
        cands.append(m.group(1))
        if _has_nonempty_default(m.group(2)):
            defaulted.append(m.group(1))
    for m in _PY_SUBSCRIPT_RE.finditer(text):
        cands.append(m.group(1))
    for m in _JS_RE.finditer(text):
        cands.append(m.group(1))
    for m in _JS_DEFAULT_RE.finditer(text):
        defaulted.append(m.group(1))
    return cands, defaulted


def path_is_scanned(path: str) -> bool:
    p = (path or "").replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p:
        return False
    if any(p.startswith(x) for x in SKIP_PATH_PREFIXES):
        return False
    if any(p.endswith(x) for x in SKIP_PATH_SUFFIXES):
        return False
    return True


def added_lines_by_file(diff_text: str) -> list[tuple[str, str]]:
    """unified diff -> [(file path, added line)]. Path comes from `+++ b/<path>`; empty string if unavailable."""
    out: list[tuple[str, str]] = []
    cur = ""
    for ln in (diff_text or "").splitlines():
        if ln.startswith("+++ "):
            tail = ln[4:].strip()
            cur = "" if tail == "/dev/null" else tail[2:] if tail[:2] in ("a/", "b/") else tail
            continue
        if ln.startswith("--- ") or ln.startswith("diff --git"):
            continue
        if ln.startswith("+") and not ln.startswith("+++"):
            out.append((cur, ln[1:]))
    return out


def scan(diff_text: str, *, ignore: Iterable[str] = ()) -> dict:
    """diff -> `{"candidates": [...], "tunable": [...]}` (both deduplicated and sorted)."""
    skip = set(IGNORE_KEYS) | {str(k).strip() for k in (ignore or ()) if str(k).strip()}
    seen: dict[str, None] = {}
    hits: dict[str, int] = {}
    defaulted: dict[str, int] = {}
    for path, line in added_lines_by_file(diff_text):
        if path and not path_is_scanned(path):
            continue
        cands, defs = keys_in_line(line)
        for k in cands:
            if k in skip:
                continue
            seen[k] = None
            hits[k] = hits.get(k, 0) + 1
        for k in defs:
            if k not in skip:
                defaulted[k] = defaulted.get(k, 0) + 1
    tunable = sorted(k for k in seen if defaulted.get(k, 0) >= hits.get(k, 0) > 0)
    return {"candidates": sorted(seen), "tunable": tunable}


def registered(manifest_text: str, key: str) -> bool:
    """Is this key mentioned anywhere in the ledger (whole-word match, not substring: FOO must not pass as registered via FOO_BAR)."""
    k = (key or "").strip()
    if not k:
        return False
    return re.search(r"(?<![A-Za-z0-9_])" + re.escape(k) + r"(?![A-Za-z0-9_])", manifest_text or "") is not None


def missing_keys(found: dict, manifest_text: str, *, allow: Iterable[str] = ()) -> list[str]:
    allow_set = {str(k).strip() for k in (allow or ()) if str(k).strip()}
    tun = set(found.get("tunable") or ())
    out = []
    for k in found.get("candidates") or ():
        if k in allow_set or k in tun:
            continue
        if registered(manifest_text, k):
            continue
        out.append(k)
    return out


def skeleton(key: str) -> str:
    """Paste-ready `config/env_registry.toml` entry skeleton for a missing key."""
    return ('\n[[entry]]\n'
            f'key = "{key}"\n'
            'purpose = "TODO: who uses it and for what"\n'
            'example = "TODO: example value"\n'
            'if_unset = "TODO: what happens if unset (error? silent failure? feature inactive?)"\n'
            'manual_steps = "TODO: which console / machine and how to set it; if none, write \'none, goes in the off-repo secrets file\'"\n')


def resolve_base(root: Path, git: GitFn = default_git) -> str:
    for cand in ("origin/main", "main"):
        rc, _ = git(root, "rev-parse", "--verify", "-q", cand)
        if rc == 0:
            return cand
    return ""


def diff_against_base(root: Path, base: str, git: GitFn = default_git) -> str:
    rc, out = git(root, "diff", f"{base}...HEAD")
    return out if rc == 0 else ""


def check(root: Path, *, base: str = "", allow: Iterable[str] = (), git: GitFn = default_git) -> tuple[int, str]:
    """-> (rc, message). rc 0 = fine (or this repo does not use the gate); 2 = diff base not computable; 3 = new keys unregistered."""
    man = Path(root) / MANIFEST_REL
    if not man.is_file():
        return 0, f"(no {MANIFEST_REL}; this repo does not use the env registry gate)"
    b = base or resolve_base(root, git)
    if not b:
        return 2, "⛔ env registry gate undecidable: cannot compute a diff base (no origin/main / main)"
    diff = diff_against_base(root, b, git)
    found = scan(diff)
    manifest_text = man.read_text(encoding="utf-8")
    missing = missing_keys(found, manifest_text, allow=allow)
    if not missing:
        return 0, ""
    lines = [f"⛔ New env keys / out-of-code config not registered in {MANIFEST_REL}: {', '.join(missing)}",
             "   -> append entries (key, purpose, example, consequence if unset, manual steps); paste-ready:"]
    for k in missing:
        lines.append(skeleton(k))
    lines.append(f"   Genuinely no registration needed (local debug knob etc.) -> set {ESCAPE_ENV}={','.join(missing)}"
                 f" (logged to {ALLOW_LOG}; state the reason in the delivery report)")
    return 3, "\n".join(lines)


def record_allow(root: Path, keys: list[str]) -> None:
    """Escape hatch used -> leave a trace (a pass-through gate with zero trace is no gate). Failures only print; never change the verdict."""
    p = Path(root) / ALLOW_LOG
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "keys": list(keys),
            "user": os.environ.get("USER") or os.environ.get("LOGNAME") or "?"}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass
