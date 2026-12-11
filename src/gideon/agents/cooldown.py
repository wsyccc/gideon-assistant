# -*- coding: utf-8 -*-
"""Local, non-pool cooldown state (e.g. cooldowns for remote agy hosts), stored at `<state dir>/agents/cooldown.json` (0600).

Per the pool package integration notes (`docs/integration/gideon.md` §3):
- **The codex half is gone**: codex cooldowns and zero-token reads moved to `model_accounts.codexpool`; never write them here
  (`kind="codex"` raises `ValueError`; legacy `codex:*` entries are ignored when reading).
- Claude account switching also moved to the pool (`model_accounts.claudepool`); this module remains for local state such as remote agy hosts.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path

from .base import agents_dir, write_private

#: Rate-limit cooldown when the reset time cannot be parsed / auth-failure cooldown / rate-limit cooldown cap
DEFAULT_LIMIT_S = 3600
AUTH_COOLDOWN_S = 6 * 3600
MAX_COOLDOWN_S = 8 * 24 * 3600
#: Backends already managed by the pool (never read or write their cooldowns in this file)
POOL_MANAGED_KINDS = frozenset({"codex"})


def _check_kind(kind: str) -> None:
    if str(kind or "").strip().lower() in POOL_MANAGED_KINDS:
        raise ValueError(f"{kind} cooldowns moved to the model_accounts pool; agents/cooldown.py is no longer used for them")


class Cooldowns:
    def __init__(self, path: Path | None = None, now=time.time):
        self._path = path
        self.now = now

    @property
    def path(self) -> Path:
        return self._path or (agents_dir() / "cooldown.json")

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(d, dict):
            return {}
        return {k: v for k, v in d.items() if not str(k).startswith("codex:")}

    def active(self, kind: str, account: str, fp: str = "") -> dict | None:
        """Whether this target is cooling down right now; expired records, or records whose fingerprint changed, do not count."""
        _check_kind(kind)
        e = self._load().get(f"{kind}:{account}")
        if not isinstance(e, dict) or float(e.get("until", 0)) <= self.now():
            return None
        if e.get("fp") and fp and e["fp"] != fp:
            return None
        return e

    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def set(self, kind: str, account: str, until: float, reason: str, fp: str = "") -> None:
        _check_kind(kind)
        until = min(float(until), self.now() + MAX_COOLDOWN_S)
        # Hold the file lock for the whole read-modify-write so two concurrent crons don't clobber each other's records; reads need no lock (writes are atomic renames)
        fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            d = self._load()
            d = {k: v for k, v in d.items() if isinstance(v, dict) and float(v.get("until", 0)) > self.now()}
            d[f"{kind}:{account}"] = {"until": until, "reason": reason[:200], "fp": fp,
                                      "at": self.now()}
            write_private(self.path, json.dumps(d, ensure_ascii=False, indent=1))
        finally:
            os.close(fd)

    def clear_if_older(self, kind: str, account: str, before: float) -> bool:
        """Delete this cooldown only if it was recorded before `before` (check and delete under one lock so a fresh concurrent record survives). -> whether it was deleted."""
        _check_kind(kind)
        fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            d = self._load()
            e = d.get(f"{kind}:{account}")
            if not isinstance(e, dict) or float(e.get("at") or 0) > before:
                return False
            d.pop(f"{kind}:{account}")
            write_private(self.path, json.dumps(d, ensure_ascii=False, indent=1))
            return True
        finally:
            os.close(fd)

    def all(self) -> dict:
        return {k: v for k, v in self._load().items()
                if isinstance(v, dict) and float(v.get("until", 0)) > self.now()}
