# -*- coding: utf-8 -*-
"""DB source of truth for dispatch state (manual docs/design/dispatch-state-db.md; tables and functions in backlog_sql/0031_dispatch_state.sql).

Queue order / drain / current item / dispatch history / events used to be files in the dispatch machine's state dir, while the backlog lives in the NAS gideon DB: the two could disagree.
Now they share the backlog's DB:

- **Switch point** = a row in `dispatch_mode`. The dispatch machine's first tick (nothing running locally) imports the old files once: one transaction writes all rows +
  in-DB row count check (mismatch RAISEs and rolls back) + writes `dispatch_mode`; read back once after commit, and only if it matches are the old files renamed `*.imported-<batch>` read-only as backup.
  Without that row (not imported yet / test temp dirs) everything reads and writes files as before.
- **Claim / release** = DB functions `dispatch_claim` / `dispatch_release` (one call = one transaction): backlog open → doing and the current item change together.
- **DB unreachable**: `StateDown`; dispatch stops and alerts, ⛔ no falling back to local files each writing its own (handled at the dispatch.py entry points).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import backlogdb as BD

ID_RE = re.compile(r"^bl-[0-9a-f]{8}$")
#: old files to import (relative to the dispatch state dir); current.json is not imported (import only runs when nothing runs locally, one present = leftover)
FILES = {"order": "order.txt", "drain": "drain", "history": "history.jsonl", "events": "events.jsonl"}
IMPORTED_SUFFIX = ".imported-"
ACTIVE_TTL_S = 30.0                 # how long "not imported yet" is cached (once imported it is DB forever, a cached True never expires)


class StateDown(BD.DbError):
    """Dispatch-state DB unreachable / result unknown: dispatch must stop (⛔ no fallback to local files)."""


def _arr(ids: list[str] | None) -> str:
    if ids is None:
        return "NULL"
    return "ARRAY[" + ",".join(BD.lit(i) for i in ids) + "]::text[]"


def _j(obj) -> str:
    return BD.lit(json.dumps(obj, ensure_ascii=False, default=str)) + "::jsonb"


def _missing_table(e: Exception) -> bool:
    return isinstance(e, BD.SqlError) and "does not exist" in str(e)


def parse_order(text: str) -> list[str]:
    """order.txt format: one backlog id per line, # starts a comment; anything not looking like an id is ignored."""
    ids = [ln.split("#")[0].strip() for ln in text.splitlines()]
    return [i for i in ids if ID_RE.fullmatch(i)]


def _iso(at) -> str | None:
    try:
        d = datetime.fromisoformat(str(at))
    except (TypeError, ValueError):
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).isoformat()


@dataclass
class ImportReport:
    state: str                         # imported / already / dry-run / nothing
    batch: str = ""
    counts: dict = field(default_factory=dict)
    renamed: list[str] = field(default_factory=list)
    problem: str = ""


@dataclass
class Store:
    pg: BD.Pg
    schema: str = "gideon"
    host: str = ""

    def _run(self, sql: str) -> str:
        try:
            return self.pg.run(sql)
        except (BD.Unreachable, BD.UnknownOutcome) as e:
            raise StateDown(str(e)) from e

    def _read(self, sql: str) -> str:
        """Read-only query: a DB refusal (permissions / broken function) also means no real state → StateDown (dispatch stops, ⛔ not treated as empty)."""
        try:
            return self._run(sql)
        except BD.SqlError as e:
            raise StateDown(f"dispatch-state DB refused: {str(e)[:200]}") from e

    # ---------------- mode ----------------
    def active(self) -> bool:
        """Imported (`dispatch_mode` has a row) → True; tables not created (not migrated) → False. Unreachable → StateDown."""
        try:
            return self._run(f"SELECT count(*) FROM {self.schema}.dispatch_mode;").strip() == "1"
        except BD.SqlError as e:
            if _missing_table(e):
                return False
            raise

    def migrated(self) -> bool:
        """Are the 0031 tables there (before migrate: no import, file mode as before). Unreachable → StateDown."""
        return self._run(f"SELECT to_regclass({BD.lit(self.schema + '.dispatch_mode')}) IS NOT NULL;").strip() == "t"

    def mode(self) -> dict | None:
        out = self._read(f"SELECT coalesce((SELECT jsonb_build_object('host', host, 'batch', batch, 'counts', counts, "
                        f"'imported_at', imported_at) FROM {self.schema}.dispatch_mode), 'null'::jsonb);").strip()
        return json.loads(out or "null")

    # ---------------- queue order ----------------
    def order(self) -> list[str]:
        out = self._read(f"SELECT item FROM {self.schema}.dispatch_queue ORDER BY pos, item;")
        return [x.strip() for x in out.splitlines() if x.strip()]

    def set_order(self, ids: list[str], base: list[str] | None = None) -> bool:
        """Replace the whole table; base given = what was read for read-modify-write, if the DB has changed since → False (not written)."""
        bad = [i for i in ids if not ID_RE.fullmatch(i)]
        if bad:
            raise ValueError(f"not backlog ids: {bad}")
        out = self._run(f"SELECT {self.schema}.dispatch_set_order({_arr(list(ids))}, {_arr(base)});").strip()
        if out not in ("ok", "conflict"):
            raise StateDown(f"dispatch_set_order returned something unreadable: {out[:80]}")
        return out == "ok"

    # ---------------- drain ----------------
    def drain_note(self) -> str | None:
        """Draining → the marker text ("<time> <reason>", same as the old drain file); not draining → None."""
        out = self._read(f"SELECT coalesce((SELECT to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS') || '+00:00 ' "
                        f"|| note FROM {self.schema}.dispatch_flag WHERE name = 'drain'), '<none>');")
        out = out.strip()
        return None if out == "<none>" else out

    def set_drain(self, on: bool, note: str = "") -> None:
        if on:
            self._run(f"INSERT INTO {self.schema}.dispatch_flag (name, note, host) VALUES ('drain', {BD.lit(note)}, "
                      f"{BD.lit(self.host)}) ON CONFLICT (name) DO UPDATE SET note = EXCLUDED.note, "
                      f"host = EXCLUDED.host, at = now();")
        else:
            self._run(f"DELETE FROM {self.schema}.dispatch_flag WHERE name = 'drain';")

    # ---------------- current item ----------------
    def current(self) -> dict | None:
        out = self._read(f"SELECT coalesce((SELECT rec || jsonb_build_object('item', item, 'session_id', session_id, "
                        f"'host', host, 'claimed_at', claimed_at) FROM {self.schema}.dispatch_current "
                        f"WHERE slot = 'main' AND item IS NOT NULL), 'null'::jsonb);").strip()
        return json.loads(out or "null")

    def claim(self, item: str, session: str, rec: dict, *, expect: str, uid: str | None = None, base_rev: int = 0,
              row: dict | None = None, takeover: bool = False, new: bool = False) -> str:
        """→ claimed / busy / busy:<item> / drained / taken / conflict:<…> (see the SQL function comments)."""
        out = self._run(
            f"SELECT {self.schema}.dispatch_claim({BD.lit(item)}, {BD.lit(session)}, {BD.lit(self.host)}, {_j(rec)}, "
            f"{BD.lit(expect)}, {BD.lit(uid) if uid else 'NULL'}, {int(base_rev)}, "
            f"{_j(row) if row is not None else 'NULL'}, {'true' if takeover else 'false'}, {'true' if new else 'false'});").strip()
        if not (out in ("claimed", "busy", "drained", "taken") or out.startswith(("busy:", "conflict:"))):
            raise StateDown(f"dispatch_claim returned something unreadable: {out[:80]}")
        return out

    def release(self, item: str, session: str, hist: dict | None) -> str:
        out = self._run(f"SELECT {self.schema}.dispatch_release({BD.lit(item)}, {BD.lit(session)}, {BD.lit(self.host)}, "
                        f"{_j(hist) if hist is not None else 'NULL'});").strip()
        if out not in ("released", "not_current"):
            raise StateDown(f"dispatch_release returned something unreadable: {out[:80]}")
        return out

    # ---------------- history / events ----------------
    def add_history(self, rec: dict) -> None:
        self._run(f"INSERT INTO {self.schema}.dispatch_history (item, host, rec) VALUES ({BD.lit(str(rec.get('item', '')))}, "
                  f"{BD.lit(self.host)}, {_j(rec)});")

    def history(self, n: int = 5, item: str = "") -> list[dict]:
        where = f"WHERE item = {BD.lit(item)} " if item else ""
        out = self._read(f"SELECT coalesce(jsonb_agg(r ORDER BY id), '[]'::jsonb) FROM (SELECT id, "
                        f"jsonb_build_object('at', to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS') || '+00:00', 'item', item, "
                        f"'host', host) || rec AS r FROM {self.schema}.dispatch_history {where}ORDER BY id DESC LIMIT {int(n)}) t;")
        return json.loads(out or "[]")

    def add_event(self, kind: str, rec: dict) -> None:
        self._run(f"INSERT INTO {self.schema}.dispatch_event (kind, host, rec) VALUES ({BD.lit(kind)}, {BD.lit(self.host)}, "
                  f"{_j(rec)});")

    def events(self, n: int = 20) -> list[dict]:
        out = self._read(f"SELECT coalesce(jsonb_agg(r ORDER BY id), '[]'::jsonb) FROM (SELECT id, "
                        f"jsonb_build_object('at', to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS') || '+00:00', "
                        f"'event', kind, 'host', host) || rec AS r FROM {self.schema}.dispatch_event "
                        f"ORDER BY id DESC LIMIT {int(n)}) t;")
        return json.loads(out or "[]")

    def holder(self) -> str:
        """Who holds the cross-machine single-flight lock (dblock; empty = nobody dispatching)."""
        from .dblock import HOLDER_SQL
        return self._read(HOLDER_SQL).strip()

    # ---------------- one-time import ----------------
    def import_files(self, sd: Path, *, execute: bool) -> ImportReport:
        """Dispatch machine's old local files → DB (one transaction). Already imported → already (⛔ never again, leftovers on other machines don't count)."""
        if self.active():
            m = self.mode() or {}
            return ImportReport("already", batch=str(m.get("batch", "")), counts=dict(m.get("counts") or {}))
        data, counts = read_files(sd)
        batch = time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3)
        if not execute:
            return ImportReport("dry-run", batch=batch, counts=counts)
        s = self.schema
        hist = [{"at": r["at"], "item": r["item"], "rec": r["rec"]} for r in data["history"]]
        evs = [{"at": r["at"], "kind": r["kind"], "rec": r["rec"]} for r in data["events"]]
        drain = data["drain"]
        sql = [
            "BEGIN;",
            f"INSERT INTO {s}.dispatch_mode (host, batch, counts) VALUES ({BD.lit(self.host)}, {BD.lit(batch)}, {_j(counts)});",
            f"SELECT {s}.dispatch_set_order({_arr(data['order'])}, NULL);",
            (f"INSERT INTO {s}.dispatch_flag (name, note, host, at) VALUES ('drain', {BD.lit(drain[1])}, {BD.lit(self.host)}, "
             f"{BD.lit(drain[0]) + '::timestamptz' if drain[0] else 'now()'}) ON CONFLICT (name) DO UPDATE SET note = EXCLUDED.note;"
             if drain else f"DELETE FROM {s}.dispatch_flag WHERE name = 'drain';"),
            f"INSERT INTO {s}.dispatch_history (at, item, host, rec, batch) SELECT coalesce((e->>'at')::timestamptz, now()), "
            f"e->>'item', {BD.lit(self.host)}, e->'rec', {BD.lit(batch)} FROM jsonb_array_elements({_j(hist)}) "
            f"WITH ORDINALITY AS t(e, n) ORDER BY n;",
            f"INSERT INTO {s}.dispatch_event (at, kind, host, rec, batch) SELECT coalesce((e->>'at')::timestamptz, now()), "
            f"e->>'kind', {BD.lit(self.host)}, e->'rec', {BD.lit(batch)} FROM jsonb_array_elements({_j(evs)}) "
            f"WITH ORDINALITY AS t(e, n) ORDER BY n;",
            # in-DB row count check: mismatch rolls back the whole transaction (the dispatch_mode row too → next tick imports again as is)
            f"DO $chk$ BEGIN IF (SELECT count(*) FROM {s}.dispatch_history WHERE batch = {BD.lit(batch)}) <> {len(hist)} "
            f"OR (SELECT count(*) FROM {s}.dispatch_event WHERE batch = {BD.lit(batch)}) <> {len(evs)} "
            f"OR (SELECT count(*) FROM {s}.dispatch_queue) <> {len(data['order'])} "
            f"THEN RAISE EXCEPTION 'dispatch import readback mismatch'; END IF; END $chk$;",
            "COMMIT;",
        ]
        try:
            self._run("\n".join(sql))
        except BD.SqlError as e:
            if "dispatch_mode_pkey" in str(e):
                m = self.mode() or {}
                return ImportReport("already", batch=str(m.get("batch", "")), counts=dict(m.get("counts") or {}))
            raise
        got = self.readback(batch)
        want = {"order": data["order"], "history": len(hist), "events": len(evs), "drain": bool(drain)}
        if got != want:
            return ImportReport("imported", batch=batch, counts=counts,
                                problem=f"read-back after commit mismatches: DB {got}, files {want}; old files untouched, a human should look first")
        return ImportReport("imported", batch=batch, counts=counts, renamed=freeze_files(sd, batch))

    def readback(self, batch: str) -> dict:
        s = self.schema
        out = self._run(
            f"SELECT jsonb_build_object('order', (SELECT coalesce(jsonb_agg(item ORDER BY pos), '[]'::jsonb) FROM {s}.dispatch_queue), "
            f"'history', (SELECT count(*) FROM {s}.dispatch_history WHERE batch = {BD.lit(batch)}), "
            f"'events', (SELECT count(*) FROM {s}.dispatch_event WHERE batch = {BD.lit(batch)}), "
            f"'drain', EXISTS (SELECT 1 FROM {s}.dispatch_flag WHERE name = 'drain'));").strip()
        return json.loads(out)


def _jsonl(p: Path, key: str) -> list[dict]:
    out = []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for ln in lines:
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            rec = None
        if not isinstance(rec, dict):
            rec = {"raw": ln[:4000]}               # keep bad lines as is (⛔ no dropping, counts must match the file)
        row = {"at": _iso(rec.get("at")), "rec": {k: v for k, v in rec.items() if k != "at"}}
        row[key] = str(rec.get("item" if key == "item" else "event", "") or "")
        out.append(row)
    return out


def read_files(sd: Path) -> tuple[dict, dict]:
    """Old files in the state dir → (data to import, counts)."""
    try:
        order = list(dict.fromkeys(parse_order((sd / FILES["order"]).read_text(encoding="utf-8"))))   # ids are unique in the DB
    except OSError:
        order = []
    drain = None
    p = sd / FILES["drain"]
    if p.exists():
        raw = p.read_text(encoding="utf-8").strip()
        head, _, rest = raw.partition(" ")
        drain = (_iso(head), rest) if _iso(head) else ("", raw)
    data = {"order": order, "drain": drain, "history": _jsonl(sd / FILES["history"], "item"),
            "events": _jsonl(sd / FILES["events"], "kind")}
    counts = {"order": len(order), "history": len(data["history"]), "events": len(data["events"]), "drain": bool(drain)}
    return data, counts


def freeze_files(sd: Path, batch: str) -> list[str]:
    """After import and read-back: rename old files to `<name>.imported-<batch>` and make them read-only (backup, ⛔ not deleted)."""
    done = []
    for name in FILES.values():
        p = sd / name
        if p.exists():
            dst = p.with_name(name + IMPORTED_SUFFIX + batch)
            p.rename(dst)
            os.chmod(dst, 0o444)
            done.append(dst.name)
    return done


def for_root(root: Path, host: str | None = None) -> Store | None:
    """DB mode → Store; file mode → None. No transport registered → BD.DbError."""
    conf = BD.load_conf(root)
    if conf is None:
        return None
    if host is None:
        from ..hostid import host_id
        host = host_id()
    return Store(BD.pg_for(conf, host, appname="gideon-dispatch-state"), conf.schema, host)
