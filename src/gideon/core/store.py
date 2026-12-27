# -*- coding: utf-8 -*-
"""Persistence of execution receipts. The first version uses local SQLite (`~/.local/state/gideon/gideon.db`);
the design's task source of truth is the gideon schema in the Synology personal DB, to be swapped for a PG implementation of the same interface on Friday.

States: running -> succeeded / failed / unknown.
- unknown = the side effect **may** have happened but couldn't be confirmed -- ⛔ never rerun automatically; only re-judged after read-back (`regrade`,
  `bin/gideon readback recheck`).
- Writes through the executor write graph (`core/writeflow.py`) also record `phase`: prepare (handler untouched) → effect (handler called,
  side effect may happen) → readback (handler returned, result persisted, reading back) → handover (read-back errored, executor handing to a PG thread;
  tick never touches) → wait (tick reads again at `next_at`) → done. Empty `phase` = old row / begun without the write graph (handled the old way).
  Pre-write failure (`writeretry`): handler raised a "temporary" failure before the side effect → rhandover (executor handing to a PG thread) → retry
  (tick redoes the whole thing at `next_at`; no side effect happened, so redo is safe); `retries` counts retries.
- running left behind by a crash: `recover_stale` decides by phase: prepare → failed (before side effect); effect / old row → unknown;
  with a readback tick here: readback / handover (crashed during read-back / hand-off) → wait for tick (never rerun the handler), wait is left alone
  (after the deadline tick closes it as unknown via the graph and tells Alex; never closed silently here); no tick: those three → unknown. Read capabilities → failed.
"""
from __future__ import annotations

import hashlib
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

#: columns added by the write graph (added when an old DB is opened; empty value = old handling).
FLOW_COLUMNS = (("phase", "text"), ("attempts", "integer not null default 0"), ("next_at", "text"),
                ("deadline_at", "text"), ("effect_at", "text"), ("origin_json", "text"),
                ("retries", "integer not null default 0"))     # retries: pre-write-failure retries so far (attempts counts only read-back errors)
PHASES = ("prepare", "effect", "readback", "handover", "wait", "rhandover", "retry", "done")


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
    phase: str | None = None
    attempts: int = 0
    retries: int = 0
    next_at: str | None = None
    deadline_at: str | None = None
    effect_at: str | None = None
    origin: dict | None = None

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        return d


def default_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "gideon.db"


def confirm_request_id(src_mid: str, cap: str, args: dict) -> str:
    """Idempotency key of a Lark write awaiting confirmation = source message + capability + params (used by the bot; doctor finds receipts by it)."""
    blob = json.dumps({"c": cap, "a": args}, sort_keys=True, ensure_ascii=False)
    return f"fs-{hashlib.sha256((src_mid + blob).encode()).hexdigest()[:32]}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        have = {r["name"] for r in self.db.execute("pragma table_info(receipts)").fetchall()}
        for col, decl in FLOW_COLUMNS:
            if col not in have:
                try:
                    self.db.execute(f"alter table receipts add column {col} {decl}")
                except sqlite3.OperationalError as e:      # another process is adding the same column
                    if "duplicate column" not in str(e):
                        raise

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

    def finish(self, request_id: str, status: str, *, result=None, verify=None, error: str = "",
               only_running: bool = False) -> Receipt:
        """Set the final state. only_running: change only rows still running (write graph wrap-up: never overwrite what another process closed)."""
        self.db.execute(
            "update receipts set status=?, updated_at=?, result_json=?, verify_json=?, error=? where request_id=?"
            + (" and status='running'" if only_running else ""),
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

    def set_flow(self, request_id: str, **fields) -> Receipt:
        """Write graph records progress (phase / attempts / next_at / deadline_at / effect_at / origin_json); only the given columns change."""
        bad = set(fields) - {c for c, _ in FLOW_COLUMNS}
        if bad or ("phase" in fields and fields["phase"] not in PHASES):
            raise ValueError(f"set_flow does not accept: {sorted(bad) or fields.get('phase')}")
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            self.db.execute(f"update receipts set {cols}, updated_at=? where request_id=?",
                            (*fields.values(), _now(), request_id))
        return self.get(request_id)

    def save_result(self, request_id: str, result) -> None:
        """Persist the result after the handler returns and before read-back (read-back needs it if it crashes / runs again later)."""
        self.db.execute("update receipts set result_json=?, updated_at=? where request_id=?",
                        (json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
                         _now(), request_id))

    def save_verify(self, request_id: str, verify) -> None:
        """Persist read-back evidence first (settle writes the verdict; a re-entry after a crash still has the evidence)."""
        self.db.execute("update receipts set verify_json=?, updated_at=? where request_id=?",
                        (json.dumps(verify, ensure_ascii=False, default=str) if verify is not None else None,
                         _now(), request_id))

    def regrade(self, request_id: str, status: str, *, verify=None, error: str = "") -> Receipt:
        """unknown → succeeded / failed (later read-back judgment; only unknown rows, result kept). Other statuses are never changed, returned as is."""
        if status not in (SUCCEEDED, FAILED, UNKNOWN):
            raise ValueError(status)
        self.db.execute("update receipts set status=?, updated_at=?, verify_json=?, error=?, phase='done' "
                        "where request_id=? and status=?",
                        (status, _now(), json.dumps(verify, ensure_ascii=False, default=str) if verify is not None else None,
                         error, request_id, UNKNOWN))
        return self.get(request_id)

    def waiting(self, *, now_iso: str, stuck_before_iso: str) -> list[Receipt]:
        """Due for tick: running with phase=wait / retry and due (next_at ≤ now), or phase=readback stalled too long (crashed during read-back)."""
        rows = self.db.execute(
            "select * from receipts where status=? and ((phase in ('wait','retry') and next_at<=?)"
            " or (phase='readback' and updated_at<?)) order by next_at", (RUNNING, now_iso, stuck_before_iso)).fetchall()
        return [_row(r) for r in rows]

    def recover_stale(self, older_than_iso: str, *, now: datetime | None = None, tick: bool = False) -> int:
        """running left by a crash, decided by phase (see module docstring); tick = this machine registers a readback tick. Returns how many were re-judged (moved to wait counts too)."""
        n = 0
        now = now or datetime.now(timezone.utc)
        for r in self.db.execute("select request_id, kind, phase from receipts where status=? and updated_at < ?",
                                 (RUNNING, older_than_iso)).fetchall():
            rid, phase = r["request_id"], r["phase"]
            if r["kind"] != "write":
                self.finish(rid, FAILED, error="process interrupted", only_running=True)
            elif phase == "prepare":
                self.finish(rid, FAILED, error="process interrupted before the handler was called (no side effect)", only_running=True)
                self.set_flow(rid, phase="done")
            elif phase in ("retry", "rhandover"):         # pre-write failure queued for retry: the handler had no side effect
                if tick:
                    if phase == "retry":
                        continue              # tick owns retry (when exhausted it closes via the graph and tells Alex)
                    self.set_flow(rid, phase="retry", next_at=now.isoformat(timespec="seconds"))   # crashed in hand-off: tick continues it as retry
                    n += 1
                    continue
                self.finish(rid, FAILED, error="process interrupted while a pre-write-failure retry was queued; no tick here, not retried (nothing written)", only_running=True)
                self.set_flow(rid, phase="done")
            elif phase in ("readback", "handover", "wait") and tick:
                if phase == "wait":
                    continue                  # tick owns it (past the deadline it closes via the graph and tells Alex)
                self.set_flow(rid, phase="wait", next_at=now.isoformat(timespec="seconds"))   # crashed in read-back / hand-off: give to tick
            else:
                self.finish(rid, UNKNOWN, result=self._result(rid), error="process interrupted, outcome unconfirmed", only_running=True)
                if phase:
                    self.set_flow(rid, phase="done")
            n += 1
        return n

    def _result(self, request_id: str):
        rec = self.get(request_id)
        return rec.result if rec else None


def _row(r: sqlite3.Row) -> Receipt:
    return Receipt(request_id=r["request_id"], capability=r["capability"], kind=r["kind"],
                   params=json.loads(r["params_json"]), actor=r["actor"], principal=r["principal"],
                   status=r["status"], created_at=r["created_at"], updated_at=r["updated_at"],
                   result=json.loads(r["result_json"]) if r["result_json"] else None,
                   verify=json.loads(r["verify_json"]) if r["verify_json"] else None, error=r["error"] or "",
                   phase=r["phase"], attempts=int(r["attempts"] or 0), retries=int(r["retries"] or 0), next_at=r["next_at"], deadline_at=r["deadline_at"],
                   effect_at=r["effect_at"], origin=json.loads(r["origin_json"]) if r["origin_json"] else None)
