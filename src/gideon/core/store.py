# -*- coding: utf-8 -*-
"""Persistence of execution receipts. The first version uses local SQLite (`~/.local/state/gideon/gideon.db`);
the design's task source of truth is the gideon schema in the Synology personal DB, to be swapped for a PG implementation of the same interface on Friday.

States: running -> succeeded / failed / unknown.
- unknown = the side effect **may** have happened but couldn't be confirmed -- ⛔ never rerun automatically; only re-judged by a human / code after read-back.
- running left behind by a crash is re-judged at next start by `recover_stale` as unknown (write capabilities) or failed (read capabilities).
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

RUNNING, SUCCEEDED, FAILED, UNKNOWN = "running", "succeeded", "failed", "unknown"

SCHEMA = """
create table if not exists receipts (
  request_id   text primary key,
  capability   text not null,
  kind         text not null,
  params_hash  text not null,
  params_json  text not null,
  actor        text not null,
  principal    text not null,
  status       text not null,
  created_at   text not null,
  updated_at   text not null,
  result_json  text,
  verify_json  text,
  error        text
);
create index if not exists receipts_created on receipts(created_at);
create table if not exists capability_attempts (
  id           integer primary key autoincrement,
  capability   text not null,
  tag          text not null,
  created_at   text not null
);
create index if not exists capability_attempts_lookup on capability_attempts(capability, tag, created_at);
"""


@dataclass
class Receipt:
    request_id: str
    capability: str
    kind: str
    params: dict
    actor: str
    principal: str
    status: str
    created_at: str
    updated_at: str
    result: object = None
    verify: object = None
    error: str = ""
    replayed: bool = False

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        return d


def default_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "gideon.db"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def get(self, request_id: str) -> Receipt | None:
        r = self.db.execute("select * from receipts where request_id = ?", (request_id,)).fetchone()
        return _row(r) if r else None

    def begin(self, *, request_id: str, capability: str, kind: str, params: dict, params_hash: str,
              actor: str, principal: str) -> tuple[Receipt, bool]:
        """Atomically register a request. -> (receipt, created?). An existing request_id is returned as-is (idempotent)."""
        now = _now()
        try:
            self.db.execute(
                "insert into receipts(request_id, capability, kind, params_hash, params_json, actor, principal,"
                " status, created_at, updated_at) values (?,?,?,?,?,?,?,?,?,?)",
                (request_id, capability, kind, params_hash, json.dumps(params, ensure_ascii=False),
                 actor, principal, RUNNING, now, now))
            return self.get(request_id), True
        except sqlite3.IntegrityError:
            return self.get(request_id), False

    def finish(self, request_id: str, status: str, *, result=None, verify=None, error: str = "") -> Receipt:
        self.db.execute(
            "update receipts set status=?, updated_at=?, result_json=?, verify_json=?, error=? where request_id=?",
            (status, _now(), json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
             json.dumps(verify, ensure_ascii=False, default=str) if verify is not None else None, error, request_id))
        return self.get(request_id)

    def recent(self, limit: int = 20) -> list[Receipt]:
        rows = self.db.execute("select * from receipts order by created_at desc limit ?", (limit,)).fetchall()
        return [_row(r) for r in rows]

    def recent_for_capability(self, capability: str, *, since_iso: str) -> list[Receipt]:
        """Receipts of a capability with `created_at >= since_iso` (newest first), for capabilities' own content dedupe / rate limits
        (`notify.owner_push`'s 24h same title+body dedupe and once-per-dev-session real-push cap both query these persisted receipts,
        not a connector-owned local json that could be `rm`ed)."""
        rows = self.db.execute("select * from receipts where capability=? and created_at>=? order by created_at desc",
                               (capability, since_iso)).fetchall()
        return [_row(r) for r in rows]

    def mark_attempt(self, capability: str, tag: str) -> None:
        """Record "about to do something with side effects; counts as used whether it succeeds or not". `notify.owner_push` used to
        record "this dispatch session already pushed once" in the handler's returned `result`, but if `send()` raised after the real
        call (transport error / killed process) the handler never returned, `Executor._run`'s `finish()` cleared `result_json`, and the
        attempt silently didn't count -- allowing another real push. This is a separate table written **before** the real `send()`;
        whatever happens afterwards, the row is persisted and never overwritten by later `finish()` calls on `receipts`."""
        self.db.execute("insert into capability_attempts(capability, tag, created_at) values (?,?,?)",
                        (capability, tag, _now()))

    def count_attempts(self, capability: str, tag: str, *, since_iso: str) -> int:
        row = self.db.execute(
            "select count(*) as n from capability_attempts where capability=? and tag=? and created_at>=?",
            (capability, tag, since_iso)).fetchone()
        return int(row["n"])

    def recover_stale(self, older_than_iso: str) -> int:
        """running left by a crash: write capabilities -> unknown (may have taken effect, no rerun); read capabilities -> failed."""
        n = 0
        for r in self.db.execute("select request_id, kind from receipts where status=? and updated_at < ?",
                                 (RUNNING, older_than_iso)).fetchall():
            st = UNKNOWN if r["kind"] == "write" else FAILED
            self.finish(r["request_id"], st, error="process interrupted, outcome unconfirmed" if st == UNKNOWN else "process interrupted")
            n += 1
        return n


def _row(r: sqlite3.Row) -> Receipt:
    return Receipt(request_id=r["request_id"], capability=r["capability"], kind=r["kind"],
                   params=json.loads(r["params_json"]), actor=r["actor"], principal=r["principal"],
                   status=r["status"], created_at=r["created_at"], updated_at=r["updated_at"],
                   result=json.loads(r["result_json"]) if r["result_json"] else None,
                   verify=json.loads(r["verify_json"]) if r["verify_json"] else None, error=r["error"] or "")
