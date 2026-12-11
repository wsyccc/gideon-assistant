# -*- coding: utf-8 -*-
"""Deals KB -- raw messages and inbox of the extraction pipeline (design doc docs/design/deals-extract.md;
table 0025_deals_raw.sql).

- `RawStore`: table `deals_raw` in the NAS `gideon` database. One row per source message (deduped by
  `source_id + item_key`): raw text (body / meta), extraction result (result), enrichment sources (enrich), offers it
  fed (offer_refs). Raw text lives only here (chat-group text too); never store it elsewhere.
  Status new -> extracted -> done / skipped; extraction failure -> failed (tries counted, capped -> gave_up); unknown
  ingest outcome -> unknown (never re-run). Status changes use a version number (optimistic lock) and are read back;
  a write with no reply = `kb.UnknownWrite` (same as `KB._write`).
- Inbox `<state dir>/deals/kb-inbox.jsonl` (0600): deals-watch drops in heating-up threads and offers judged from
  mail (with mail content) via `inbox_put`; ingest takes them (`inbox_take` renames the file to `.taking`,
  `inbox_return` puts back unprocessed items). The lock is held only while touching the file (never while reading
  threads for minutes, which would block deals-watch pushes).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..dev import backlogdb as BD
from ..dev.backlogdb import lit
from . import kb as K

STATUSES = ("new", "extracted", "done", "skipped", "failed", "gave_up", "unknown")
TODO = ("new", "extracted", "failed")          # still to process (failed until the tries cap)
BODY_MAX = 200_000                             # max stored chars per raw message (a hot thread's OP + 25 replies is ~20-30k)
UPDATABLE = ("status", "tries", "result", "enrich", "offer_refs", "note")


class RawConflict(RuntimeError):
    """Version changed (another process just updated the row): not written; retry next round."""


def _nul(v):
    """PG text / jsonb cannot store NUL (\\u0000), which occasionally appears in forum / chat messages: strip it (so the
    row can still be written). U+2028 / U+2029 become spaces: psql output is split with splitlines and rejoined, which
    would corrupt JSON read-back."""
    if isinstance(v, str):
        return v.replace("\x00", "").replace("\u2028", " ").replace("\u2029", " ").replace("\x85", " ")
    if isinstance(v, dict):
        return {_nul(k): _nul(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_nul(x) for x in v]
    return v


KEY_MAX = 300


def _aware(t: datetime | None) -> datetime | None:
    return t if t is None or t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def key_of(item_key) -> str:
    """Dedup key: overlong keys (long URLs) become prefix + hash of the full string; plain truncation would merge two
    items sharing a prefix."""
    k = _nul(str(item_key or ""))
    if len(k) <= KEY_MAX:
        return k
    return k[:KEY_MAX - 25] + "#" + hashlib.sha256(k.encode()).hexdigest()[:24]


def _sv(v) -> str:
    v = _nul(v)
    if isinstance(v, (list, tuple)) and v and all(isinstance(x, str) for x in v):
        return "ARRAY[" + ", ".join(lit(x) for x in v) + "]::text[]"
    if isinstance(v, list) and not v:
        return "'[]'::jsonb"
    if isinstance(v, (list, dict)):
        return f"{lit(json.dumps(v, ensure_ascii=False, sort_keys=True, default=str))}::jsonb"
    return K._sv(v)


@dataclass
class RawStore:
    pg: BD.Pg
    schema: str = "gideon"

    def _rows(self, sql: str) -> list[dict]:
        return json.loads(self.pg.run(sql) or "[]")

    def _write(self, sql: str, what: str) -> str:
        """Run a write; no reply / ssh dropped mid-way = unknown outcome (same as KB._write); an explicit DB rejection is re-raised (= not written)."""
        try:
            return (self.pg.run(sql) or "").strip()
        except BD.UnknownOutcome as e:
            raise K.UnknownWrite(f"raw message {what}: no reply from DB after write, outcome unknown") from e
        except BD.Unreachable as e:
            if getattr(self.pg, "via_ssh", False):
                raise K.UnknownWrite(f"raw message {what}: ssh dropped during write, outcome unknown") from e
            raise

    def rows(self, where: str = "", limit: int = 0) -> list[dict]:
        lim = f" LIMIT {int(limit)}" if limit else ""
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(r) ORDER BY r.id), '[]'::jsonb) FROM "
                          f"(SELECT * FROM {self.schema}.deals_raw{where} ORDER BY id{lim}) r;")

    def get(self, rid: int) -> dict | None:
        got = self.rows(f" WHERE id = {int(rid)}")
        return got[0] if got else None

    def recent(self, prefix: str, since: datetime, limit: int = 40) -> list[dict]:
        """Rows whose source id starts with prefix and whose post (else receive) time is after since, newest first (used by
        want-to-buy / live search over chats and RFD; read-only). Never returns body or other meta (chat text and the
        member-nickname map contain real names) -- only the scrubbed meta.chat and RFD's meta.entry. Ordered by post
        time so backfilled old posts don't crowd out new ones."""
        esc = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return self._rows("SELECT coalesce(jsonb_agg(to_jsonb(r) ORDER BY coalesce(r.posted_at, r.fetched_at) DESC, r.id DESC), '[]'::jsonb) FROM "
                          f"(SELECT id, source_id, kind, url, title, jsonb_build_object('chat', meta->'chat', 'entry', meta->'entry') AS meta, "
                          f"posted_at, fetched_at FROM {self.schema}.deals_raw "
                          f"WHERE source_id LIKE {lit(esc + '%')} AND coalesce(posted_at, fetched_at) >= {lit(since.isoformat())}::timestamptz "
                          f"ORDER BY coalesce(posted_at, fetched_at) DESC, id DESC LIMIT {int(limit)}) r;")

    def by_key(self, source_id: str, item_key: str) -> dict | None:
        got = self.rows(f" WHERE source_id = {lit(source_id)} AND item_key = {lit(key_of(item_key))}")
        return got[0] if got else None

    def add(self, *, source_id: str, kind: str, item_key: str, url: str, title: str = "", body: str = "", meta: dict | None = None,
            posted_at: datetime | None = None, fetched_at: datetime | None = None) -> tuple[dict, bool]:
        """Store one raw message -> (row, newly stored?). Existing source_id + item_key -> returned as is, never overwritten (first copy wins)."""
        for name, v in (("source_id", source_id), ("kind", kind), ("item_key", item_key), ("url", url)):
            if not str(v or "").strip():
                raise K.KBError(f"raw message: {name} is required")
        fetched = _aware(fetched_at) or datetime.now(timezone.utc)
        posted_at = _aware(posted_at)                   # naive timestamps (some feeds) are UTC; comparing with aware ones would raise TypeError and abort the round
        cols = {"source_id": source_id, "kind": kind, "item_key": key_of(item_key), "url": str(url)[:1000],
                "title": str(title or "")[:300], "body": str(body or "")[:BODY_MAX], "meta": meta or {},
                "posted_at": min(posted_at, fetched) if posted_at else None, "fetched_at": fetched}
        sql = (f"INSERT INTO {self.schema}.deals_raw ({', '.join(cols)}) VALUES ({', '.join(_sv(v) for v in cols.values())}) "
               f"ON CONFLICT (source_id, item_key) DO NOTHING RETURNING id;")
        new_id = self._write(sql, f"{source_id}:{item_key}")
        got = self.by_key(source_id, item_key)
        if got is None:
            raise K.UnknownWrite(f"raw message {source_id}:{item_key}: not readable after write, outcome unknown")
        return got, bool(new_id)

    def todo(self, limit: int, max_tries: int) -> list[dict]:
        """Pending rows: extracted (result saved, only ingest left) first, then by receive order; failed only below the tries cap."""
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(r) ORDER BY r.status <> 'extracted', r.id), '[]'::jsonb) FROM "
                          f"(SELECT * FROM {self.schema}.deals_raw WHERE status IN ('new', 'extracted') "
                          f"OR (status = 'failed' AND tries < {int(max_tries)}) "
                          f"ORDER BY status <> 'extracted', id LIMIT {int(limit)}) r;")

    def update(self, row: dict, **fields) -> dict:
        """Update a row by version (status / result / enrich / offer refs / note) and read back; version changed = RawConflict (not written)."""
        bad = set(fields) - set(UPDATABLE)
        if bad:
            raise K.KBError(f"raw message fields not updatable: {sorted(bad)}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise K.KBError(f"unknown raw message status: {fields['status']}")
        if "note" in fields:
            fields["note"] = str(fields["note"] or "")[:2000]
        sets = ", ".join(f"{k} = {_sv(v) if k != 'offer_refs' else _refs(v)}" for k, v in fields.items())
        rid, ver = int(row["id"]), int(row["version"])
        sql = (f"UPDATE {self.schema}.deals_raw SET {sets}, version = version + 1, updated_at = now() "
               f"WHERE id = {rid} AND version = {ver} RETURNING id;")
        if not self._write(sql, f"#{rid}"):
            raise RawConflict(f"raw message #{rid}: version changed (another process updated it), not written")
        try:
            got = self.get(rid)
        except BD.DbError as e:
            raise K.UnknownWrite(f"raw message #{rid}: updated but read-back failed ({type(e).__name__}), outcome unknown") from e
        if got is None or int(got["version"]) != ver + 1 or any(_norm(got.get(k)) != _norm(_nul(v)) for k, v in fields.items()):
            raise K.UnknownWrite(f"raw message #{rid}: read-back mismatch after update, outcome unknown")
        return got


def _refs(v) -> str:
    v = [_nul(str(x)) for x in (v or [])]
    return "ARRAY[" + ", ".join(lit(x) for x in v) + "]::text[]" if v else "'{}'::text[]"


def _norm(v):
    """For read-back comparison: the value after a JSON round trip (tuple -> list, date -> str)."""
    return json.loads(json.dumps(v, ensure_ascii=False, sort_keys=True, default=str))


def default_store() -> RawStore | None:
    """This host's raw-message store; file mode / pytest -> None (same as kb.default_kb)."""
    kb = K.default_kb()
    return RawStore(kb.pg, kb.schema) if kb is not None else None


# ---------------------------------------------------------------- inbox (local jsonl, deals-watch -> ingest)

def inbox_path() -> Path:
    from ..agents.base import state_dir
    return state_dir() / "deals" / "kb-inbox.jsonl"


@contextmanager
def _locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def _append(path: Path, entries: list[dict]) -> None:
    """One item per line; ensure_ascii (U+2028 etc. become \\u escapes instead of being split as newlines). If the file ends
    with a half-written line, add a newline first so the new item isn't glued onto the broken line and lost."""
    if not entries:
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)                 # open mode 0600 only applies on create: also tighten an existing 0644 queue (items carry mail bodies)
    with os.fdopen(fd, "r+b") as f:
        f.seek(0, os.SEEK_END)
        head = b""
        if f.tell():
            f.seek(-1, os.SEEK_END)
            head = b"" if f.read(1) == b"\n" else b"\n"
        f.write(head + "".join(json.dumps(e, ensure_ascii=True, sort_keys=True) + "\n" for e in entries).encode())
        f.flush()
        os.fsync(f.fileno())


def _read(path: Path) -> list[dict]:
    """Skip broken lines (writer killed mid-way) so one bad line never blocks the inbox. Split on \\n only (splitlines would split at U+2028)."""
    out = []
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except FileNotFoundError:
        return []
    for ln in lines:
        try:
            e = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(e, dict) and e.get("source") and e.get("link"):
            out.append(e)
    return out


MAIL_TEXT_MAX = 20_000                         # max body chars carried by a mail item (the watch's mail store keeps only 6000)


def _mail(v) -> dict | None:
    """Content of a mail item (an offer judged from mail by deals-watch): sender / address / sent time / body (links already replaced by the 〔链接〕 (link) placeholder)."""
    if not isinstance(v, dict) or not str(v.get("text") or "").strip():
        return None
    sent = v.get("sent_at")
    return {"from": str(v.get("from") or "")[:200], "from_addr": str(v.get("from_addr") or "")[:200],
            "sent_at": float(sent) if isinstance(sent, (int, float)) and not isinstance(sent, bool) else None,
            "text": str(v["text"])[:MAIL_TEXT_MAX]}


def inbox_put(path: Path, source_id: str, items: list[dict], *, feed: str, now: float) -> int:
    """Put heating-up threads / mail offers from deals-watch into the inbox -> number added. Items need id / title / link
    (the _heat_item shape); mail items also carry `mail` (content inline, so ingest never re-reads the mailbox; the
    inbox file is 0600)."""
    entries = []
    for it in items:
        if not (it.get("link") and it.get("id")):
            continue
        e = {"source": source_id, "id": str(it["id"]), "title": str(it.get("title") or "")[:300],
             "link": str(it["link"]), "feed": feed, "at": now, "tries": 0}
        mail = _mail(it.get("mail"))
        if mail:
            e["mail"] = mail
        elif "mail" in it:                               # mail item without a body: nothing to extract
            continue
        entries.append(e)
    with _locked(path):
        _append(path, entries)
    return len(entries)


def inbox_take(path: Path) -> list[dict]:
    """Take all inbox items: first merge a leftover .taking (process exited mid-way), then rename the inbox to .taking."""
    taking = path.with_name(path.name + ".taking")
    with _locked(path):
        if path.exists():
            _append(taking, _read(path))
            path.unlink()
        return _dedupe(_read(taking))


def _dedupe(entries: list[dict]) -> list[dict]:
    """Keep one item per thread (source + id) with the larger retry count: an exit between append and deleting the old file
    leaves several copies of a thread."""
    out: dict[tuple, dict] = {}
    for e in entries:
        k = (e.get("source"), e.get("id") or e.get("link"))
        if k not in out or int(e.get("tries") or 0) > int(out[k].get("tries") or 0):
            out[k] = e
    return list(out.values())


def inbox_return(path: Path, entries: list[dict]) -> None:
    """After processing: put unprocessed items (to retry next round) back into the inbox and delete .taking."""
    taking = path.with_name(path.name + ".taking")
    with _locked(path):
        _append(path, entries)
        taking.unlink(missing_ok=True)
