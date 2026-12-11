# -*- coding: utf-8 -*-
"""Gideon injects every host slot of the pool package (`model_accounts.host`).

Per the pool package integration notes (`docs/integration/gideon.md` §1):
- Inject all `host.SLOTS` (lazy loaders, zero import cost):
  `host_root` / `project_name` ("gideon") / `machine_name` / `notifier` (Gideon's own push) /
  `pgcli` & `sqltext` (the NAS `devharness` DB as `dev_harness_token`; the MacBook goes via `ssh server-remote psql`) /
  `secret_fetch` (read-only `dev_harness_secret.service_keys`, memory only) / `unreachable_is_failure`, etc.
- Gideon never runs its own codex refresh or `quota collect` / `task calibrate`;
  env `MODEL_ACCOUNTS_LEDGER_DIR` and `MODEL_ACCOUNTS_CALIBRATION_DIR` can point at shared local dirs via the process env or
  `~/.config/gideon/model-accounts.env` (overridable with `GIDEON_MODEL_ACCOUNTS_ENV`).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .base import Run, default_run, state_dir, which

PROJECT_NAME = "gideon"
ENV_FILE_VAR = "GIDEON_MODEL_ACCOUNTS_ENV"
DEFAULT_ENV_FILE = Path.home() / ".config" / "gideon" / "model-accounts.env"
LEDGER_DIR_ENV = "MODEL_ACCOUNTS_LEDGER_DIR"
CALIB_DIR_ENV = "MODEL_ACCOUNTS_CALIBRATION_DIR"
DEV_HARNESS_PG = {"host": "10.0.1.5", "port": "5433", "db": "devharness", "user": "dev_harness_token"}
SSH_VIA = {"mac": "server-remote"}
PSQL_DIRS = ("/usr/bin", "/opt/homebrew/bin", "/usr/local/bin")
DEFAULT_TIMEOUT_S = 30.0
RESULT_SEP = "|"

_install_lock = threading.Lock()
_installed = False

_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_TRANSIENT_RE = re.compile(
    r"\b(?:529|503|502|504)\b|overloaded(?:_error)?|service unavailable|attention required!?\s*\|\s*cloudflare"
    r"|cloudflare\s*临时拦截|temporarily unavailable",   # matches upstream error text (one variant is Chinese)
    re.IGNORECASE,
)


# ---------------------------------------------------------------- host metadata and env

def machine_name() -> str:
    """This host's name in the fleet (hostid -> hostname). Never raises."""
    try:
        from ..hostid import host_id
        return host_id()
    except (OSError, ValueError, RuntimeError, ImportError, LookupError):
        return socket.gethostname() or "unknown"


def project_name() -> str:
    return PROJECT_NAME


def host_root() -> str:
    """Gideon host root (the state dir; the pool creates `state/model-accounts-*.json` under it)."""
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def unreachable_is_failure() -> bool:
    """A travelling MacBook that cannot reach the NAS is not a failure; always-on hosts (server/rusty/friday) are. Never raises."""
    try:
        return machine_name() != "mac"
    except (OSError, ValueError, RuntimeError, ImportError, LookupError):
        return True


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("#") or "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def env_file_path(env: Mapping[str, str] | None = None) -> Path:
    m = os.environ if env is None else env
    raw = str(m.get(ENV_FILE_VAR) or "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_ENV_FILE


def load_shared_env(*, env: dict[str, str] | None = None) -> dict[str, str]:
    """Fill keys from ~/.config/gideon/model-accounts.env (LEDGER_DIR / CALIB_DIR, etc.) that are not set in the process env.
    Only missing keys are filled; explicit process settings always win. Test fixtures point ENV_FILE_VAR at a missing path for full sealing."""
    target = os.environ if env is None else env
    vals = _parse_env_file(env_file_path(target))
    applied: dict[str, str] = {}
    for k in (LEDGER_DIR_ENV, CALIB_DIR_ENV, "ACCOUNT_ORDER"):
        if not str(target.get(k) or "").strip() and vals.get(k):
            target[k] = vals[k]
            applied[k] = vals[k]
    return applied


# ---------------------------------------------------------------- sqltext slot

class _SqlText:
    RESULT_SEP = RESULT_SEP
    READ_ONLY_SQL = "SET default_transaction_read_only = on;"

    @staticmethod
    def nonce() -> str:
        return "r" + secrets.token_hex(8)

    @staticmethod
    def lit(value: Any) -> str:
        if value is None:
            return "NULL"
        s = value if isinstance(value, str) else str(value)
        if "\x00" in s:
            raise ValueError(f"value contains a NUL byte, which PG cannot store (length {len(s)})")
        for _ in range(16):
            tag = "q" + secrets.token_hex(6)
            if ("$" + tag) not in s:
                return f"${tag}${s}${tag}$"
        raise ValueError("cannot generate a safe dollar-quote tag")

    @classmethod
    def jlit(cls, obj: Any) -> str:
        return f"{cls.lit(json.dumps(obj, ensure_ascii=False, separators=(',', ':')))}::jsonb"

    @staticmethod
    def ident(name: str) -> str:
        if not isinstance(name, str) or not _IDENT_RE.match(name):
            raise ValueError(f"invalid identifier: {name!r}")
        return name

    @classmethod
    def emit(cls, tag: str, select_sql: str) -> str:
        body = select_sql.strip().rstrip(";")
        return f"SELECT {cls.lit(tag + RESULT_SEP + 'B')};\n{body};\nSELECT {cls.lit(tag + RESULT_SEP + 'E')};"

    @staticmethod
    def parse_rows(stdout: str, tag: str) -> list[dict]:
        begin, end = tag + RESULT_SEP + "B", tag + RESULT_SEP + "E"
        lines = (stdout or "").splitlines()
        try:
            i = lines.index(begin)
            j = lines.index(end, i + 1)
        except ValueError:
            raise ValueError(f"no matching result sentinels in psql output ({tag})") from None
        return [json.loads(ln) for ln in lines[i + 1:j] if ln != ""]

    @classmethod
    def script(cls, statements: Iterable[str], *, statement_timeout_ms: int = 15000,
               transactional: bool = True, read_only: bool = False) -> str:
        head = [
            "\\set ON_ERROR_STOP on",
            "\\set VERBOSITY verbose",
            "SET client_min_messages = warning;",
            f"SET statement_timeout = {int(statement_timeout_ms)};",
        ]
        if read_only:
            head.append(cls.READ_ONLY_SQL)
        body = list(statements)
        if transactional:
            body = ["BEGIN;"] + body + ["COMMIT;"]
        return "\n".join(head + body) + "\n"


sqltext = _SqlText()


# ---------------------------------------------------------------- pgcli slot

class DatastoreError(RuntimeError):
    def __init__(self, msg: str, detail: str = ""):
        super().__init__(msg + (("\n" + detail) if detail else ""))
        self.msg = msg
        self.detail = detail


class Unreachable(DatastoreError):
    pass


class UnknownOutcome(DatastoreError):
    pass


class SqlError(DatastoreError):
    pass


class Conflict(SqlError):
    def __init__(self, msg: str, detail: str = "", keys=()):
        super().__init__(msg, detail)
        self.keys = list(keys)


class PgCli:
    """psql subprocess wrapper for the NAS devharness DB (matches the pool `pgcli` slot contract; the MacBook goes via ssh server-remote psql)."""

    def __init__(self, *, repo: str = "", machine: str | None = None, env: Mapping[str, str] | None = None,
                 run: Run | None = None, read_only: bool = False):
        self.env = dict(os.environ if env is None else env)
        self.repo = repo
        self.machine = machine_name() if machine is None else machine
        self._run = run or default_run
        self.read_only = read_only
        self.target = {
            "host": self.env.get("DEV_HARNESS_PG_HOST") or DEV_HARNESS_PG["host"],
            "port": self.env.get("DEV_HARNESS_PG_PORT") or DEV_HARNESS_PG["port"],
            "db": self.env.get("DEV_HARNESS_PG_DB") or DEV_HARNESS_PG["db"],
            "user": self.env.get("DEV_HARNESS_PG_USER") or DEV_HARNESS_PG["user"],
        }

    def argv(self) -> list[str]:
        flags = [
            "-X", "-w", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1",
            "-h", self.target["host"], "-p", self.target["port"],
            "-U", self.target["user"], "-d", self.target["db"], "-f", "-",
        ]
        via = SSH_VIA.get(self.machine, "")
        if via:
            return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", via, shlex.join(["psql", *flags])]
        psql = which("psql", "GIDEON_PSQL_BIN", PSQL_DIRS)
        if not psql:
            raise Unreachable("psql not found on this host (install postgresql-client or set GIDEON_PSQL_BIN)")
        return [psql, *flags]

    def run_script(self, statements: Iterable[str], *, transactional: bool = True,
                   timeout: float | None = None) -> str:
        text = sqltext.script(statements, transactional=transactional, read_only=self.read_only)
        argv = self.argv()
        t = float(timeout if timeout is not None else DEFAULT_TIMEOUT_S)
        try:
            p = self._run(argv, input=text, capture_output=True, text=True, timeout=t)
        except subprocess.TimeoutExpired as e:
            raise UnknownOutcome(f"no result after {t}s", str(e.stderr or "")[-600:]) from None
        except OSError as e:
            raise Unreachable(f"failed to start process: {type(e).__name__}: {e}") from None
        if p.returncode == 0:
            return p.stdout or ""
        err = (p.stderr or "").strip()[-800:]
        if p.returncode in (2, 255) or "could not connect" in err.lower() or "connection refused" in err.lower():
            raise Unreachable(f"cannot reach NAS PG (rc={p.returncode})", err)
        if "DEV_HARNESS_CONFLICT" in err:
            raise Conflict("lost the race (DEV_HARNESS_CONFLICT)", err)
        raise SqlError(f"psql rc={p.returncode}", err)

    def query(self, statements_before: Iterable[str], select_json_sql: str, *,
              transactional: bool = True, timeout: float | None = None) -> list[dict]:
        tag = sqltext.nonce()
        stmts = list(statements_before) + [sqltext.emit(tag, select_json_sql)]
        out = self.run_script(stmts, transactional=transactional, timeout=timeout)
        return sqltext.parse_rows(out, tag)

    def describe(self) -> dict:
        via = SSH_VIA.get(self.machine, "")
        return {
            "machine": self.machine,
            "transport": f"ssh:{via}" if via else "direct",
            **self.target,
        }


class _PgCliModule:
    PgCli = PgCli
    DatastoreError = DatastoreError
    Unreachable = Unreachable
    UnknownOutcome = UnknownOutcome
    SqlError = SqlError
    Conflict = Conflict


pgcli_module = _PgCliModule()


# ---------------------------------------------------------------- remaining host slots

def secret_fetch(name: str, *, cli: PgCli | None = None) -> str:
    """Read-only lookup of plaintext in the NAS `dev_harness_secret.service_keys` (memory only; never written to disk or printed)."""
    if not str(name or "").strip():
        return ""
    c = cli or PgCli(read_only=True)
    sql = (f"SELECT json_build_object('secret', secret) FROM dev_harness_secret.service_keys "
           f"WHERE name = {sqltext.lit(name)} LIMIT 1")
    rows = c.query([], sql, transactional=True)
    if not rows:
        return ""
    val = rows[0].get("secret") if isinstance(rows[0], dict) else ""
    return str(val or "")


def secret_put(name: str, secret: str) -> dict:
    raise NotImplementedError(f"Gideon has read-only access to dev_harness_secret.service_keys; add keys ({name}) from the pool admin host")


def transient_model_error(text: str) -> bool:
    return bool(_TRANSIENT_RE.search(text or ""))


def project_dir_name(abs_path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(abs_path or ""))


def ledger_path(default_path: str) -> str:
    return default_path


def text_redact(text: str) -> str:
    from .high import scrub_for_cloud
    return scrub_for_cloud(text or "")


def transcript_flow(jsonl_text: str) -> list[dict]:
    out: list[dict] = []
    for line in (jsonl_text or "").splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict) or d.get("type") not in ("user", "assistant"):
            continue
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, str):
            txt = content
        elif isinstance(content, list):
            txt = "\n".join(str(x.get("text") or "") for x in content if isinstance(x, dict) and x.get("type") == "text")
        else:
            txt = ""
        if txt.strip():
            out.append({"role": d["type"], "kind": "text", "text": text_redact(txt)})
    return out


class _Notifier:
    """Gideon implementation of the pool `notifier` slot: uses Gideon's own `notifyclient.push`, never touches dev-harness."""
    RUN_MARK = "▶"

    def should_dm(self, kind: str) -> bool:
        return kind in ("auth_failed", "urgent", "owner_ask")

    def stamp(self, md: str) -> str:
        return str(md or "")

    def machine_name(self) -> str:
        return machine_name()

    def fleet_repo(self, name: str) -> str | None:
        return None

    def run_line(self, cmd: str, *, on=None) -> str:
        return f"{self.RUN_MARK} {cmd}" + (f" (on {on})" if on else "")

    def bark(self, title: str, text: str, *, group: str = "dev.session") -> dict:
        from .. import notifyclient
        st = notifyclient.push(title, text, "dev.session")
        return {"ok": st == "succeeded", "status": st}

    def lark(self, text: str, *, timeout: float = 30.0) -> dict:
        from .. import notifyclient
        st = notifyclient.push("号池告警", text, "dev.session")   # title is shown to the owner in Feishu ("account pool alert")
        return {"ok": st == "succeeded", "status": st}

    def digest(self, text: str, *, event: str = "", source: str = "", path: str | None = None) -> dict:
        p = Path(path) if path else (state_dir() / "agents" / "pool-digest.jsonl")
        p.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": int(time.time()), "event": event, "source": source, "text": text_redact(text)[:800]}
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return {"ok": True, "path": str(p)}


class _ModelRouteStub:
    class PolicyViolation(RuntimeError):
        pass

    @staticmethod
    def require(task_type: str, executor: str) -> None:
        return None


class _TierTableAdapter:
    """Gideon adapter for the pool `tiertable` slot: resolves concrete models / families only and enforces the high cap."""
    ENGINE_CLAUDE = "claude"
    ENGINE_CODEX = "codex"
    BUILTIN_DEFAULT_TIER = "default"
    CLAUDE_FAMILIES = ("opus", "sonnet", "haiku", "fable", "mythos")
    CELLS = ("default", "review", "dev")

    @staticmethod
    def model_family(model: str) -> str:
        low = str(model or "").strip().lower()
        for fam in _TierTableAdapter.CLAUDE_FAMILIES:
            if fam in low:
                return fam
        return ""

    @staticmethod
    def parse_spec(spec: str) -> tuple[str, str]:
        parts = str(spec or "").strip().split()
        if len(parts) >= 2:
            return parts[0], parts[1]
        return str(spec or "").strip(), "high"

    @staticmethod
    def resolve(engine: str, spec: str) -> str:
        s = str(spec or "").strip()
        if s.startswith(("claude-", "gpt-", "codex-", "gemini-")):
            return s
        from . import modeltiers as MT
        try:
            t = MT.resolve(engine, s or "default")
            return t.model or s
        except (OSError, ValueError, RuntimeError, ImportError, LookupError):
            return s


def _quota_observed(account: str, unified: dict, http_status: Any, ts: float) -> dict:
    return {"recorded": False, "reason": "gideon_readonly"}


def _api_ledger(doc: dict, uid: str) -> dict:
    return {"uid": uid, "landed": False, "why": "gideon"}


def _reauth_link(tool: str, account: str, reason: str, detected_on: str) -> str | None:
    return None


def _fleet_run(machine: str, argv: list[str], *, timeout: float = 30.0) -> dict:
    return {"rc": None, "stdout": "", "stderr": "", "error": "Gideon does not run cross-host fleet_run", "routed": False}


LOADERS: dict[str, Callable[[], Any]] = {
    "pgcli": lambda: pgcli_module,
    "sqltext": lambda: sqltext,
    "notifier": _Notifier,
    "transient_model_error": lambda: transient_model_error,
    "project_dir_name": lambda: project_dir_name,
    "ledger_path": lambda: ledger_path,
    "model_route": lambda: _ModelRouteStub,
    "tiertable": lambda: _TierTableAdapter,
    "host_root": lambda: host_root,
    "project_name": lambda: project_name,
    "machine_name": lambda: machine_name,
    "reauth_link": lambda: _reauth_link,
    "secret_fetch": lambda: secret_fetch,
    "secret_put": lambda: secret_put,
    "quota_observed": lambda: _quota_observed,
    "api_ledger": lambda: _api_ledger,
    "unreachable_is_failure": lambda: unreachable_is_failure,
    "transcript_flow": lambda: transcript_flow,
    "text_redact": lambda: text_redact,
    "fleet_run": lambda: _fleet_run,
}


def ensure_installed(*, force: bool = False) -> None:
    """Idempotently inject all `model_accounts.host.SLOTS` and load the shared env config."""
    global _installed
    with _install_lock:
        if _installed and not force:
            return
        load_shared_env()
        from model_accounts import host
        for name, loader in LOADERS.items():
            host.provide(name, loader)
        _installed = True
