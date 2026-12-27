# -*- coding: utf-8 -*-
"""Unified message table `gideon.inbox_msg` (migration 0030).

Write: a batch `INSERT … ON CONFLICT (source, ext_id) DO NOTHING RETURNING id` (the text first received is kept), then read back by ext_id —
any row not read back = `UnknownWrite` (the caller doesn't advance the watermark; rerun is idempotent, one message never becomes two rows). An explicit DB refusal (SqlError) propagates = not written.
Retention: `archive` sets archived_at on rows with sent_at older than the limit (no deletion); queries exclude archived by default."""
from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..dev import backlogdb as BD
from ..dev.backlogdb import lit

CHUNK = 50
COLS = ("source", "account", "ext_id", "thread", "direction", "sender", "sender_actor", "owner_actor", "participants",
        "subject", "body", "attachments", "ref", "sent_at", "fetched_at")


class UnknownWrite(RuntimeError):
    """No reply after the write statement was sent / read-back failed: result unknown, don't advance the watermark."""


def _clean(v):
    """PG text / jsonb cannot store NUL; U+2028 / U+2029 break when psql output is split into lines (same as deals/raw._nul)."""
    if isinstance(v, str):
        return v.replace("\x00", "").replace(" ", " ").replace(" ", " ").replace("\x85", " ")
    if isinstance(v, dict):
        return {_clean(k): _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    return v


def _sv(col: str, v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, datetime):
        return f"{lit(v.isoformat())}::timestamptz"
    v = _clean(v)
    if col == "participants":
        return ("ARRAY[" + ", ".join(lit(str(x)) for x in v) + "]::text[]") if v else "'{}'::text[]"
    if col in ("attachments", "ref"):
        return f"{lit(json.dumps(v, ensure_ascii=False, sort_keys=True, default=str))}::jsonb"
    return lit(str(v))


def _ids(out: str) -> int:
    return len([x for x in out.split() if x.strip().isdigit()])


@dataclass
class MsgStore:
    pg: BD.Pg
    schema: str = "gideon"

    @property
    def t(self) -> str:
        return f"{self.schema}.inbox_msg"

    def _rows(self, sql: str) -> list:
        return json.loads(self.pg.run(sql) or "[]")

    def _write(self, sql: str, what: str) -> str:
        """Write statement; no reply / ssh dropped midway = result unknown (same as deals/raw.RawStore._write); an explicit DB refusal propagates (= not written)."""
        try:
            return (self.pg.run(sql) or "").strip()
        except BD.UnknownOutcome as e:
            raise UnknownWrite(f"inbox table {what}: no reply from the database after the write statement was sent, result unknown") from e
        except BD.Unreachable as e:
            if getattr(self.pg, "via_ssh", False):
                raise UnknownWrite(f"inbox table {what}: ssh dropped during the write statement, result unknown") from e
            raise

    def put(self, rows: list[dict], *, mutable: bool = False) -> tuple[int, int]:
        """Receive a batch → (rows newly inserted, rows already there). Counts only if each row reads back from the table; else UnknownWrite.
        mutable (plugin MUTABLE, e.g. Klasso preview first, full text later): changed body / subject of an existing row is updated to the latest; other sources keep the text first received."""
        new = 0
        conflict = ("DO UPDATE SET body = EXCLUDED.body, subject = EXCLUDED.subject, fetched_at = EXCLUDED.fetched_at "
                    f"WHERE ({self.t}.body, {self.t}.subject) IS DISTINCT FROM (EXCLUDED.body, EXCLUDED.subject)"
                    if mutable else "DO NOTHING")
        for i in range(0, len(rows), CHUNK):
            part = rows[i:i + CHUNK]
            vals = ", ".join("(" + ", ".join(_sv(c, r.get(c)) for c in COLS) + ")" for r in part)
            what = f"{sorted({r['source'] for r in part})} {len(part)} rows"
            out = self._write(f"INSERT INTO {self.t} AS m ({', '.join(COLS)}) VALUES {vals} "
                              f"ON CONFLICT (source, ext_id) {conflict.replace(self.t + '.', 'm.')} "
                              f"RETURNING (xmax = 0) AS inserted;", what)
            new += sum(1 for x in out.split() if x.strip() == "t")        # updated rows return f, not counted as new
            self._readback(part, check_body=mutable)
        return new, len(rows) - new

    def _readback(self, part: list[dict], *, check_body: bool = False) -> None:
        """Every row is in the table; with check_body (updatable sources) the body must also equal what was just written (md5 compare, body not read back)."""
        want: dict[str, dict[str, str]] = {}
        for r in part:
            want.setdefault(r["source"], {})[_clean(r["ext_id"])] = hashlib.md5(_clean(str(r.get("body") or "")).encode()).hexdigest()
        for src, ids in want.items():
            arr = "ARRAY[" + ", ".join(lit(x) for x in sorted(ids)) + "]::text[]"
            try:
                got = self._rows(f"SELECT coalesce(jsonb_object_agg(ext_id, md5(body)), '{{}}'::jsonb) FROM {self.t} "
                                 f"WHERE source = {lit(src)} AND ext_id = ANY({arr});")
            except (BD.DbError, ValueError) as e:
                raise UnknownWrite(f"inbox table {src}: read-back after write failed ({type(e).__name__}), result unknown") from e
            got = got if isinstance(got, dict) else {}
            miss = [k for k in ids if k not in got or (check_body and got[k] != ids[k])]
            if miss:
                raise UnknownWrite(f"inbox table {src}: {len(miss)} rows not read back after write, result unknown")

    def recent(self, *, source: str = "", thread: str = "", grep: str = "", since: datetime | None = None,
               limit: int = 50, archived: bool = False) -> list[dict]:
        """Read-only query (newest first). grep is a case-insensitive search in subject / body / sender only."""
        w = []
        if source:
            w.append(f"source = {lit(source)}")
        if thread:
            w.append(f"thread = {lit(thread)}")
        if grep:
            esc = grep.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            w.append(f"(subject || ' ' || body || ' ' || sender || ' ' || array_to_string(participants, ' ')) "
                     f"ILIKE {lit('%' + esc + '%')}")
        if since is not None:
            w.append(f"sent_at >= {lit(since.isoformat())}::timestamptz")
        if not archived:
            w.append("archived_at IS NULL")
        where = (" WHERE " + " AND ".join(w)) if w else ""
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(r) ORDER BY r.sent_at DESC, r.id DESC), '[]'::jsonb) FROM "
                          f"(SELECT * FROM {self.t}{where} ORDER BY sent_at DESC, id DESC LIMIT {int(limit)}) r;")

    def counts(self) -> dict[str, dict]:
        got = self._rows(f"SELECT coalesce(jsonb_agg(r), '[]'::jsonb) FROM (SELECT source, count(*) AS n, "
                         f"count(*) FILTER (WHERE archived_at IS NOT NULL) AS archived, max(sent_at) AS last "
                         f"FROM {self.t} GROUP BY source ORDER BY source) r;")
        return {r["source"]: r for r in got}

    def archive(self, source: str, before: datetime) -> int:
        """Set archived_at on rows past retention (idempotent: archived ones untouched); returns the number changed."""
        return _ids(self._write(f"UPDATE {self.t} SET archived_at = now() WHERE source = {lit(source)} "
                                f"AND sent_at < {lit(before.isoformat())}::timestamptz AND archived_at IS NULL RETURNING id;",
                                f"{source} archive"))


def default_store() -> MsgStore | None:
    """This machine's unified message table; file mode / pytest → None (⛔ tests touching the real DB)."""
    from ..hostid import host_id
    if "pytest" in sys.modules:
        return None
    conf = BD.load_conf(Path(__file__).resolve().parents[3])
    if conf is None:
        return None
    return MsgStore(BD.pg_for(conf, host_id(), appname="gideon-inbox"), conf.schema)
