# -*- coding: utf-8 -*-
"""Backlog source of truth = the NAS gideon DB (schema gideon; same idea as dev-harness's tool-backlog in a DB).

- Connection: one psql subprocess per call, SQL via stdin (every value dollar-quoted with a random tag; never argv /
  psql variables). server / rusty connect directly; the MacBook cannot reach PG (pg_hba) -> `ssh server-remote psql ...`.
  Connection parameters in `config/backlog.toml`, passwords only in each host's ~/.pgpass.
- No lost updates: every row has a rev; one write = DB function `gideon.backlog_apply(uid, base_rev, row, ...)`; rev
  mismatch -> nothing written, returns conflict.
- Replay-safe: every write carries an op uid recorded in `backlog_ops`; outbox replays / resends after unknown outcomes
  never write twice.
- Offline: unreachable (or unknown outcome) -> the op goes to the host outbox (state dir, shared by worktrees on the
  host); any later backlog command replays it first. Reads when unreachable -> local cache + pending outbox ops, loudly flagged.
- Three error classes: `Unreachable` (definitely not connected = nothing written) / `UnknownOutcome` (may have written) /
  `SqlError` (refused by the DB).

This module only handles the DB, connections and outbox storage; the item state machine (add / start / done ...) exists
once, in backlog.py.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

CONFIG = Path("config") / "backlog.toml"
STORE_ENV = "GIDEON_BACKLOG_STORE"          # file | db: overrides config (tests pin file)
SQL_DIR = Path(__file__).with_name("backlog_sql")
COLUMNS = ("id", "title", "kind", "status", "priority", "expert", "feature", "cards", "depends_on", "created",
           "updated", "acceptance", "notes", "evidence", "auto", "log")
# stderr signatures of psql failing before connecting (= nothing written); only these mean Unreachable, any other rc!=0 means "may have written"
PRE_CONNECT = ("connection to server", "could not connect", "could not translate host name", "no password supplied",
               "password authentication failed", "pg_hba.conf", "Connection refused", "timeout expired",
               "No route to host", "Network is unreachable")


class DbError(RuntimeError):
    pass


class Unreachable(DbError):
    """Definitely not connected (no write was sent)."""


class UnknownOutcome(DbError):
    """Connected but no result (timeout / dropped): the write may have taken effect."""


class SqlError(DbError):
    """Explicitly refused by the DB (syntax / constraint / permission)."""


@dataclass(frozen=True)
class Conf:
    host: str
    port: int
    dbname: str
    user: str
    admin_user: str
    schema: str = "gideon"
    timeout_sec: float = 20
    transport: dict = field(default_factory=dict)


def load_conf(root: Path) -> Conf | None:
    """config/backlog.toml under root says store = "db" and env does not force file -> Conf; else None (= file mode)."""
    env = os.environ.get(STORE_ENV, "").strip()
    if env == "file":
        return None
    p = root / CONFIG
    if not p.is_file():
        if env == "db":
            raise DbError(f"{STORE_ENV}=db but {p} is missing")
        return None
    d = tomllib.loads(p.read_text(encoding="utf-8"))
    if d.get("store", "file") != "db" and env != "db":
        return None
    db = d.get("db", {})
    try:
        return Conf(host=db["host"], port=int(db["port"]), dbname=db["dbname"], user=db["user"],
                    admin_user=db.get("admin_user", db["user"]), schema=db.get("schema", "gideon"),
                    timeout_sec=float(db.get("timeout_sec", 20)), transport=dict(d.get("transport", {})))
    except KeyError as e:
        raise DbError(f"{p}: [db] is missing {e}") from e


def lit(s: str) -> str:
    """Any string -> dollar-quoted literal (random tag that does not occur in the value)."""
    s = str(s)
    while True:
        tag = "q" + secrets.token_hex(4)
        if f"${tag}$" not in s:
            return f"${tag}${s}${tag}$"


@dataclass
class Pg:
    """One psql command (with connection params; SQL via stdin). runner is injectable (tests)."""
    argv: list[str]
    via_ssh: bool = False
    timeout: float = 20
    env: dict | None = None
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run

    def run(self, sql: str) -> str:
        nonce = secrets.token_hex(6)
        script = f"SELECT 'BEGIN-{nonce}';\n{sql}\nSELECT 'END-{nonce}';\n"
        try:
            p = self.runner(self.argv, input=script, capture_output=True, text=True, timeout=self.timeout,
                            env=self.env)
        except FileNotFoundError as e:
            raise Unreachable(f"{self.argv[0]} not found: {e}") from e
        except subprocess.TimeoutExpired as e:
            raise UnknownOutcome(f"psql did not return within {self.timeout:g}s") from e
        err = (p.stderr or "").strip()
        if p.returncode == 0:
            lines = (p.stdout or "").splitlines()
            try:
                a, b = lines.index(f"BEGIN-{nonce}"), lines.index(f"END-{nonce}")
            except ValueError as e:
                raise UnknownOutcome(f"result markers missing from psql output: {(p.stdout or '')[-200:]}") from e
            return "\n".join(lines[a + 1:b])
        head = err.splitlines()[0] if err else f"rc={p.returncode}"
        if self.via_ssh and p.returncode == 255:
            raise Unreachable(f"ssh unreachable: {head}")
        if p.returncode == 127 or any(k in err for k in PRE_CONNECT) and "ERROR:" not in err:
            raise Unreachable(f"database unreachable: {head}")
        if p.returncode == 3 or "ERROR:" in err:
            raise SqlError(err[:500])
        raise UnknownOutcome(f"psql rc={p.returncode}:{head}")


def psql_args(conf: Conf, user: str) -> list[str]:
    return ["-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-h", conf.host, "-p", str(conf.port), "-U", user,
            "-d", conf.dbname]


def pg_for(conf: Conf, host: str, *, admin: bool = False, runner=subprocess.run, appname: str = "gideon-backlog") -> Pg:
    """Pick the transport for this host (config/backlog.toml [transport]). Unregistered hosts: never guess.
    appname shows up in pg_stat_activity (dispatch's cross-host lock uses it to report the holder, dblock.py)."""
    t = conf.transport.get(host, "")
    user = conf.admin_user if admin else conf.user
    kind, _, target = t.partition(":")
    if kind == "local" and target:
        env = {**os.environ, "PGCONNECT_TIMEOUT": "5", "PGAPPNAME": appname}
        return Pg([target, *psql_args(conf, user)], timeout=conf.timeout_sec, env=env, runner=runner)
    if kind == "ssh" and target:
        remote = f"PGCONNECT_TIMEOUT=5 PGAPPNAME={shlex.quote(appname)} " + shlex.join(["psql", *psql_args(conf, user)])
        return Pg(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", target, remote], via_ssh=True,
                  timeout=conf.timeout_sec, runner=runner)
    raise DbError(f"config/backlog.toml [transport] has no entry for host {host!r} (local:<psql> or ssh:<alias>)")


# ---------------- read / write ----------------

def _row_sql(schema: str, where: str = "") -> str:
    cols = ", ".join(f"'{c}', b.{c}" for c in COLUMNS)
    return (f"SELECT coalesce(jsonb_agg(jsonb_build_object({cols}, 'rev', b.rev) ORDER BY b.id), '[]'::jsonb) "
            f"FROM {schema}.backlog b{where};")


@dataclass
class Db:
    pg: Pg
    schema: str = "gideon"
    host: str = ""

    def rows(self) -> list[dict]:
        """All backlog rows (dicts, including rev)."""
        return json.loads(self.pg.run(_row_sql(self.schema)) or "[]")

    def row(self, item_id: str) -> dict | None:
        got = json.loads(self.pg.run(_row_sql(self.schema, f" WHERE b.id = {lit(item_id)}")) or "[]")
        return got[0] if got else None

    def apply(self, uid: str, base_rev: int, row: dict, verb: str) -> tuple[str, int | None]:
        """-> ("applied", new rev) / ("dup", None) / ("conflict", DB rev or None)."""
        data = {c: row[c] for c in COLUMNS}
        out = self.pg.run(f"SELECT {self.schema}.backlog_apply({lit(uid)}, {int(base_rev)}, "
                          f"{lit(json.dumps(data, ensure_ascii=False))}::jsonb, {lit(verb)}, {lit(self.host)});").strip()
        kind, _, n = out.partition(":")
        if kind not in ("applied", "dup", "conflict"):
            raise UnknownOutcome(f"unrecognized backlog_apply result: {out[:120]}")
        return kind, (int(n) if n.isdigit() else None)

    def applied(self, uid: str) -> bool:
        return self.pg.run(f"SELECT count(*) FROM {self.schema}.backlog_ops WHERE uid = {lit(uid)};").strip() == "1"


# ---------------- migrations ----------------

def migrations(sql_dir: Path = SQL_DIR) -> list[tuple[str, str, str]]:
    """[(file name, sha256, content)] sorted by name; grants.sql is not a migration (runs every time)."""
    out = []
    for p in sorted(sql_dir.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        body = p.read_text(encoding="utf-8")
        out.append((p.name, hashlib.sha256(body.encode()).hexdigest(), body))
    return out


def migrate_plan(pg: Pg, schema: str = "gideon", sql_dir: Path = SQL_DIR) -> tuple[list[str], list[str]]:
    """-> (pending file names, problems); non-empty problems (applied file edited / DB has files the repo lacks) = refuse. Read-only."""
    done: dict = {}
    if pg.run(f"SELECT to_regclass({lit(schema + '.schema_migrations')}) IS NOT NULL;").strip() == "t":
        raw = pg.run(f"SELECT coalesce(jsonb_object_agg(name, sha256), '{{}}'::jsonb) FROM {schema}.schema_migrations;")
        done = json.loads(raw or "{}")
    files = migrations(sql_dir)
    names = {n for n, _, _ in files}
    problems = [f"{n} was applied but the repo file changed (sha256 mismatch)" for n, h, _ in files if n in done and done[n] != h]
    problems += [f"DB applied {n}, but the repo has no such file" for n in done if n not in names]
    return [n for n, _, _ in files if n not in done], problems


def migrate(pg: Pg, *, execute: bool, schema: str = "gideon", sql_dir: Path = SQL_DIR) -> tuple[list[str], list[str]]:
    """Dry-run (execute=False) returns the plan only; executing runs each file in its own transaction (with its record), then re-runs grants.sql."""
    pending, problems = migrate_plan(pg, schema, sql_dir)
    if problems or not execute:
        return pending, problems
    files = {n: (h, b) for n, h, b in migrations(sql_dir)}
    pg.run(f"CREATE TABLE IF NOT EXISTS {schema}.schema_migrations (name text PRIMARY KEY, sha256 text NOT NULL, "
           f"applied_at timestamptz NOT NULL DEFAULT now());")
    for n in pending:
        h, body = files[n]
        pg.run(f"BEGIN;\n{body}\nINSERT INTO {schema}.schema_migrations (name, sha256) VALUES ({lit(n)}, {lit(h)});\nCOMMIT;")
    grants = sql_dir / "grants.sql"
    if grants.is_file():
        pg.run(grants.read_text(encoding="utf-8"))
    return pending, []


# ---------------- outbox (host-local queue, shared by worktrees on the host) ----------------

def state_dir() -> Path:
    from ..agents.base import state_dir as sd
    return sd()


@dataclass
class Outbox:
    dir: Path

    @classmethod
    def default(cls) -> "Outbox":
        return cls(state_dir() / "backlog" / "outbox")

    @property
    def failed_dir(self) -> Path:
        return self.dir.parent / "outbox-failed"

    def put(self, op: dict) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self.dir / f"{time.time_ns():020d}-{op['uid']}.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(op, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
        return p

    def pending(self) -> list[tuple[Path, dict]]:
        if not self.dir.is_dir():
            return []
        out = []
        for p in sorted(self.dir.glob("*.json")):
            try:
                out.append((p, json.loads(p.read_text(encoding="utf-8"))))
            except (OSError, json.JSONDecodeError):
                self.fail(p, None, "outbox file unreadable")
        return out

    def done(self, p: Path) -> None:
        p.unlink(missing_ok=True)

    def fail(self, p: Path, op: dict | None, why: str) -> Path:
        """Unreplayable (forbidden by the state machine / refused by the DB) -> move to outbox-failed (kept, not deleted) with the reason; needs a human."""
        self.failed_dir.mkdir(parents=True, exist_ok=True)
        dst = self.failed_dir / p.name
        rec = {"why": why, "op": op}
        if op is None:
            try:
                rec["raw"] = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        dst.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        p.unlink(missing_ok=True)
        return dst

    def failed(self) -> list[Path]:
        return sorted(self.failed_dir.glob("*.json")) if self.failed_dir.is_dir() else []


def new_uid() -> str:
    return "op-" + secrets.token_hex(8)


ID_RE = re.compile(r"^bl-[0-9a-f]{8}$")
