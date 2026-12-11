# -*- coding: utf-8 -*-
"""Claude / Codex credentials: read-only from the single source of truth on the NAS via the pool's `model_accounts.creds.Creds`, cached as 0600 copies.

Per the pool package integration notes (`docs/integration/gideon.md` §3):
- Source of truth: `dev_harness_secret.claude_tokens` / `dev_harness_secret.codex_auth` in the NAS PG `devharness` (10.0.1.5:5433).
  Login / mint / refresh are not Gideon's job; Gideon never writes the source and never creates a parallel one.
- Production delegates to `model_accounts.creds.Creds` (DB access via the `pgcli` / `sqltext` slots injected by `poolhost`);
  Codex never reads the `refresh_token` column.
- Identity is resolved by token: `account_of_token` delegates to `model_accounts.claudepool.account_of_token`.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import poolhost as PH
from .base import Run, agents_dir, default_run, which, write_private

CACHE_TTL_S = 3600
PG = dict(PH.DEV_HARNESS_PG)
#: Hosts that cannot reach the NAS PG directly (pg_hba only allows server / rusty / friday) -> which ssh alias runs psql
SSH_VIA = dict(PH.SSH_VIA)
PSQL_DIRS = PH.PSQL_DIRS
FETCH_TIMEOUT_S = 40

#: Columns read from each table. Never add the refresh-token column on the codex side (locked by tests/test_agents.py).
CLAUDE_COLS = ("account", "token", "fingerprint", "check_state", "rev")
CODEX_COLS = ("account", "id_token", "access_token", "account_id", "last_refresh", "refresh_state", "rev")


def _obj(cols, extra: str = "") -> str:
    return "json_build_object(%s%s)" % (", ".join(f"'{c}', {c}" for c in cols), extra)


_EXP = ", 'access_exp', extract(epoch FROM access_exp)::bigint"

SQL = (
    "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;\n"
    "BEGIN READ ONLY;\n"
    "SELECT json_build_object(\n"
    f"  'claude', (SELECT coalesce(json_agg({_obj(CLAUDE_COLS)} ORDER BY account), '[]'::json)"
    " FROM dev_harness_secret.claude_tokens),\n"
    f"  'codex', (SELECT coalesce(json_agg({_obj(CODEX_COLS, _EXP)} ORDER BY account), '[]'::json)"
    " FROM dev_harness_secret.codex_auth)\n"
    ");\n"
    "COMMIT;\n"
)

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*")
_SECRETISH_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{6,}|\brt\.[A-Za-z0-9_\-.]{16,}")


class CredsError(RuntimeError):
    pass


def fingerprint(value: str) -> str:
    """First 16 hex chars of sha256 (same convention as the fingerprint column in the source table); empty -> "". Only this appears in state and logs."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16] if value else ""


def scrub(text: str) -> str:
    PH.ensure_installed()
    from model_accounts import creds as MC
    out = MC.scrub(text or "")
    return _SECRETISH_RE.sub("<打码>", _JWT_RE.sub("<打码>", out))


def shape_ok(token: str) -> bool:
    return bool(token) and not any(c.isspace() for c in token)


def psql_argv(host: str, run_via: str | None = None) -> list[str]:
    flags = ["-X", "-w", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1",
             "-h", PG["host"], "-p", PG["port"], "-U", PG["user"], "-d", PG["db"], "-f", "-"]
    via = run_via if run_via is not None else SSH_VIA.get(host, "")
    if via:
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", via, shlex.join(["psql", *flags])]
    psql = which("psql", "GIDEON_PSQL_BIN", PSQL_DIRS)
    if not psql:
        raise CredsError("psql not found on this host (install postgresql-client, or set GIDEON_PSQL_BIN)")
    return [psql, *flags]


def _host() -> str:
    from ..hostid import HostUnknown, host_id
    try:
        return host_id()
    except HostUnknown:
        return ""


def parse(stdout: str) -> dict:
    """psql output -> {"claude": {acct: {...}}, "codex": {acct: {...}}}; invalid rows are dropped (never run with a bad token)."""
    line = next((ln for ln in (stdout or "").splitlines() if ln.startswith("{")), "")
    try:
        raw = json.loads(line)
        if not isinstance(raw, dict):
            raise ValueError("top-level not object")
        return _parse_rows(raw)
    except (ValueError, TypeError, KeyError, AttributeError) as e:
        raise CredsError(f"source returned an unexpected structure ({type(e).__name__})") from None


def _parse_rows(raw: dict) -> dict:
    claude_raw = raw.get("claude")
    codex_raw = raw.get("codex")
    if claude_raw is not None and not isinstance(claude_raw, list):
        raise ValueError("claude rows must be list")
    if codex_raw is not None and not isinstance(codex_raw, list):
        raise ValueError("codex rows must be list")
    for r in (claude_raw or []) + (codex_raw or []):
        if not isinstance(r, dict) or "account" not in r:
            raise ValueError("row must be object with account")
    PH.ensure_installed()
    from model_accounts import creds as MC
    return MC.parse_rows(claude_raw or [], codex_raw or [])


def account_of_token(token: str, *, tokens: dict[str, str] | None = None, creds: "Creds | None" = None) -> str:
    """Identify the account by setup-token (delegates to `model_accounts.claudepool.account_of_token`). Unknown -> ""."""
    if not token:
        return ""
    PH.ensure_installed()
    from model_accounts import claudepool as CP
    if hasattr(CP, "account_of_token"):
        tok_map = tokens if tokens is not None else (creds.claude_tokens() if creds else Creds().claude_tokens())
        try:
            got = CP.account_of_token(token, tokens=tok_map)
            return str(got or "")
        except TypeError:
            pass
    fp = fingerprint(token)
    tok_map = tokens if tokens is not None else (creds.claude_tokens() if creds else Creds().claude_tokens())
    for name, tok in tok_map.items():
        if tok and fingerprint(tok) == fp:
            return name
    return ""


class Creds:
    """Local copy + refetch from the source on demand (delegates to `model_accounts.creds.Creds`; an injected custom `run` routes to unit-test stubs)."""

    def __init__(self, run: Run | None = None, path: Path | None = None, now=time.time, host: str | None = None,
                 cli_factory=None):
        self._custom_run = run is not None
        self.run_ = run or default_run
        self._path = path
        self.now = now
        self.host = host
        self.cli_factory = cli_factory
        self.note = ""

    @property
    def path(self) -> Path:
        return self._path or (agents_dir() / "credentials.json")

    def _pool_creds(self):
        PH.ensure_installed()
        from model_accounts import creds as MC
        return MC.Creds(path=str(self.path), ttl=CACHE_TTL_S, cli_factory=self.cli_factory, now=self.now)

    def load(self) -> dict | None:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return d if isinstance(d, dict) and "fetched_at" in d else None

    def fetch(self) -> dict:
        if not self._custom_run:
            mc = self._pool_creds()
            try:
                data = mc.fetch()
                self.note = mc.note
                return data
            except Exception as e:
                raise CredsError(scrub(str(e))) from None
        host = self.host if self.host is not None else _host()
        argv = psql_argv(host)
        try:
            p = self.run_(argv, input=SQL, capture_output=True, text=True, timeout=FETCH_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise CredsError(f"NAS query timed out ({FETCH_TIMEOUT_S}s)") from None
        except OSError as e:
            raise CredsError(f"cannot start {argv[0]}: {type(e).__name__}") from None
        if p.returncode != 0:
            tail = scrub((p.stderr or "").strip())[-200:]
            raise CredsError(f"psql rc={p.returncode}:{tail}")
        data = parse(p.stdout)
        data["fetched_at"] = self.now()
        write_private(self.path, json.dumps(data, ensure_ascii=False))
        return data

    def get(self, force: bool = False) -> dict:
        """Current credentials. Stale copy / force -> refetch first; if that fails use the existing copy (may be empty), reason recorded in self.note."""
        if not self._custom_run:
            mc = self._pool_creds()
            data = mc.get(force=force)
            self.note = mc.note
            return data
        cache = self.load()
        if not force and cache and self.now() - float(cache["fetched_at"]) < CACHE_TTL_S:
            return cache
        try:
            data = self.fetch()
            self.note = ""
            return data
        except CredsError as e:
            self.note = f"NAS query failed ({e}), using local copy" if cache else f"NAS query failed ({e}), and no local copy"
            return cache or {"claude": {}, "codex": {}, "fetched_at": 0}

    def claude_tokens(self, force: bool = False) -> dict[str, str]:
        """`{account: setup-token}` (for `claudepool` / `pool.pick_for`). Never print it."""
        return {n: str((r or {}).get("token") or "") for n, r in (self.get(force=force).get("claude") or {}).items()}
