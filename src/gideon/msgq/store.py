# -*- coding: utf-8 -*-
"""Read / write of queue table gideon.msg_queue (migration 0035). One psycopg connection per thread; can't connect → `Unreachable`.

Only the scheduler and worker threads touch the DB (the receiving callback thread only writes local disk). Conversation exclusion: writes and claims first take a transaction-level
advisory lock on (channel, lane), claims then take rows with `FOR UPDATE SKIP LOCKED`; a partial unique index backs it up (only one running batch head per conversation).
"Superseded by a new message while processing / sealed" isn't in the DB; it is decided in `pool`'s memory."""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from .envelope import ROOT, Envelope

LOCK_NS = 0x6D736771          # 'msgq': namespace of the two-argument advisory lock
NOTIFY = "gideon_msgq"
STATEMENT_TIMEOUT_MS = 8000
#: don't let one statement hang for minutes when the network is down (there is only one scheduler thread)
KEEPALIVE = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
             "tcp_user_timeout": 15000}
OPEN = "state IN ('queued', 'running')"


class Unreachable(RuntimeError):
    """Can't reach the DB / statement timeout: not done this time (writes are single transactions; if the commit result is unknown, replay is covered by the unique key and owner conditions)."""


class BadRecord(ValueError):
    """This data itself can't go into the DB (no matter how many tries)."""


def connector(root: Path = ROOT, host: str | None = None) -> tuple[Callable, str]:
    """→ (connect(), schema): connection parameters as for the LangGraph checkpoint (config/backlog.toml + local ~/.pgpass)."""
    import psycopg
    from psycopg.rows import dict_row

    from ..adapters import graphpg
    from ..hostid import host_id

    gc = graphpg.load(root)
    kw = graphpg.conn_kwargs(gc, host or host_id(), app="gideon-msgq")
    kw["options"] = f"-c statement_timeout={STATEMENT_TIMEOUT_MS}"
    kw.update(KEEPALIVE)

    def connect():
        return psycopg.connect(autocommit=True, row_factory=dict_row, **kw)
    return connect, gc.db.schema


class PgStore:
    def __init__(self, connect: Callable, schema: str = "gideon"):
        if not schema.isidentifier():
            raise ValueError(f"invalid schema: {schema!r}")
        self._connect, self.t = connect, f"{schema}.msg_queue"
        self._local = threading.local()

    def conn(self):
        import psycopg
        c = getattr(self._local, "conn", None)
        if c is None or c.closed:
            try:
                c = self._local.conn = self._connect()
            except psycopg.Error as e:
                raise Unreachable(f"cannot connect to the queue DB: {type(e).__name__}") from e
        return c

    @contextmanager
    def tx(self):
        import psycopg
        c = self.conn()
        try:
            with c.transaction():
                yield c
        except (psycopg.OperationalError, psycopg.InterfaceError) as e:
            self._local.conn = None
            try:
                c.close()
            except psycopg.Error:
                pass
            raise Unreachable(f"queue DB connection lost: {type(e).__name__}") from e
        except (psycopg.DataError, psycopg.IntegrityError) as e:
            raise BadRecord(f"data cannot be stored: {type(e).__name__}") from e

    def _lock(self, c, channel: str, lane: str, wait: bool = True) -> bool:
        fn = "pg_advisory_xact_lock" if wait else "pg_try_advisory_xact_lock"
        row = c.execute(f"SELECT {fn}(%s, hashtext(%s)) AS ok", (LOCK_NS, f"{channel}/{lane}")).fetchone()
        return True if wait else bool(row["ok"])

    def ready(self) -> bool:
        with self.tx() as c:
            return bool(c.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (self.t,)).fetchone()["ok"])

    # ---------------- writes ----------------

    def enqueue(self, env: Envelope, quiet_s: float, defer_s: float = 0.0, doc: dict | None = None
                ) -> tuple[int | None, str]:
        """→ (row id, "queued"); source message already in the DB → (None, its current status). If doc is given, store it (credentials masked).

        solo (confirm / cancel words, replay): what was accumulating is finalized before it and claimable at once; otherwise everything accumulating in this topic is pushed back by the quiet window."""
        key = (env.channel, env.lane)
        with self.tx() as c:
            self._lock(c, *key)
            wait = 0.0 if env.solo else quiet_s + defer_s
            row = c.execute(
                f"INSERT INTO {self.t} (channel, source_msg_id, lane, sender, person, private, priority, solo, envelope, "
                "not_before, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, "
                "clock_timestamp() + make_interval(secs => %s), "
                "least(coalesce(to_timestamp(nullif(%s::float8, 0)), clock_timestamp()), clock_timestamp())) "
                "ON CONFLICT (channel, source_msg_id) DO NOTHING RETURNING id",
                (env.channel, env.source_msg_id, env.lane, env.sender, env.person, env.private, env.priority, env.solo,
                 json.dumps(doc or env.doc(), ensure_ascii=False), wait, env.received)).fetchone()
            if row is None:
                old = c.execute(f"SELECT state FROM {self.t} WHERE channel = %s AND source_msg_id = %s",
                                (env.channel, env.source_msg_id)).fetchone()
                return None, old["state"] if old else "done"
            if env.solo:
                c.execute(f"UPDATE {self.t} SET frozen = true, not_before = clock_timestamp() "
                          "WHERE channel = %s AND lane = %s AND state = 'queued' AND id < %s", (*key, row["id"]))
            else:
                c.execute(f"UPDATE {self.t} SET not_before = clock_timestamp() + make_interval(secs => %s) "
                          "WHERE channel = %s AND lane = %s AND state = 'queued' AND NOT frozen AND NOT solo",
                          (wait, *key))
            c.execute("SELECT pg_notify(%s, %s)", (NOTIFY, env.channel))
            return row["id"], "queued"

    def recent(self, channel: str, person: str, seconds: float = 60) -> int:
        with self.tx() as c:
            return c.execute(f"SELECT count(*) AS n FROM {self.t} WHERE channel = %s AND person = %s "
                             "AND created_at > clock_timestamp() - make_interval(secs => %s)",
                             (channel, person, seconds)).fetchone()["n"]

    def open_rows(self, channel: str) -> list[dict]:
        """Rows not wrapped up yet (loaded into memory at start)."""
        with self.tx() as c:
            return c.execute(f"SELECT id, source_msg_id, lane, person, private, solo FROM {self.t} "
                             f"WHERE channel = %s AND {OPEN} ORDER BY id", (channel,)).fetchall()

    # ---------------- claim / wrap up ----------------

    def claim(self, channel: str, owner: str, lease_s: float, skip: tuple = (), max_priority: int = 2,
              person_cap: int = 0) -> list[dict]:
        """Claim one batch → rows (in arrival order); nothing claimable → []. A batch = consecutive non-solo rows by one speaker from a conversation's queue head, or one solo row."""
        with self.tx() as c:
            lanes = c.execute(
                f"SELECT q.lane, min(q.priority) AS p, min(q.id) AS head FROM {self.t} q WHERE q.channel = %s "
                "AND q.state = 'queued' AND NOT (q.lane = ANY(%s)) "
                f"AND NOT EXISTS (SELECT 1 FROM {self.t} r WHERE r.channel = q.channel AND r.lane = q.lane "
                "AND r.state = 'running') GROUP BY q.lane HAVING min(q.priority) <= %s ORDER BY p, head",
                (channel, list(skip), max_priority)).fetchall()
            for cand in lanes:
                got = self._claim_lane(c, channel, cand["lane"], owner, lease_s, person_cap)
                if got:
                    return got
        return []

    def _claim_lane(self, c, channel, lane, owner, lease_s, person_cap) -> list[dict]:
        if not self._lock(c, channel, lane, wait=False):
            return []
        if c.execute(f"SELECT 1 FROM {self.t} WHERE channel = %s AND lane = %s AND state = 'running' LIMIT 1",
                     (channel, lane)).fetchone():
            return []
        rows = c.execute(f"SELECT *, not_before <= clock_timestamp() AS ready FROM {self.t} WHERE channel = %s "
                         "AND lane = %s AND state = 'queued' ORDER BY id FOR UPDATE SKIP LOCKED",
                         (channel, lane)).fetchall()
        if not rows:
            return []
        head, run = rows[0], [rows[0]]
        same = ("sender", "frozen", "attempts")            # ⛔ don't mix attempted and never-attempted in a batch (interruption handling would be misattributed)
        for r in rows[1:]:
            if head["solo"] or r["solo"] or any(r[k] != head[k] for k in same) or bool(r["sends"]) != bool(head["sends"]):
                break
            run.append(r)
        if not all(r["ready"] for r in run):
            return []
        if person_cap and head["priority"] > 0 and c.execute(
                f"SELECT count(*) AS n FROM {self.t} WHERE channel = %s AND person = %s AND state = 'running' "
                "AND id = batch", (channel, head["person"])).fetchone()["n"] >= person_cap:
            return []
        out = c.execute(
            f"UPDATE {self.t} SET state = 'running', batch = %s, owner = %s, "
            "lease_until = clock_timestamp() + make_interval(secs => %s), attempts = attempts + 1 "
            "WHERE id = ANY(%s) RETURNING *", (head["id"], owner, lease_s, [r["id"] for r in run])).fetchall()
        return sorted(out, key=lambda r: r["id"])

    def _mine(self, c, ids: list[int], owner: str, attempt: int) -> list[dict]:
        """Rows of this claim: after the same process releases on timeout and reclaims, attempts differ, so the old thread's wrap-up can't touch the new claim."""
        rows = c.execute(f"SELECT * FROM {self.t} WHERE id = ANY(%s) AND owner = %s AND state = 'running' "
                         "ORDER BY id FOR UPDATE", (ids, owner)).fetchall()
        return rows if rows and max(r["attempts"] for r in rows) == attempt else []

    def _requeue(self, c, ids, channel, lane, *, delay: float | None, keep_attempt: bool) -> None:
        """delay None = superseded by a new message: due together with what is accumulating in this topic (to merge into one batch); if a confirm word is queued behind, it must be finalized before it."""
        barrier = ("EXISTS (SELECT 1 FROM {t} s WHERE s.channel = %(ch)s AND s.lane = %(lane)s AND s.state = 'queued' "
                   "AND s.solo AND s.id > q.id)").format(t=self.t)
        when = (f"CASE WHEN {barrier} THEN clock_timestamp() ELSE coalesce((SELECT max(not_before) FROM {self.t} "
                "WHERE channel = %(ch)s AND lane = %(lane)s AND state = 'queued' AND NOT frozen AND NOT solo), "
                "clock_timestamp()) END" if delay is None else "clock_timestamp() + make_interval(secs => %(delay)s)")
        frozen = barrier if delay is None else "true"
        c.execute(
            f"UPDATE {self.t} AS q SET state = 'queued', owner = NULL, lease_until = NULL, batch = NULL, "
            f"frozen = {frozen}, attempts = greatest(q.attempts - %(back)s, 0), not_before = {when}, "
            "sends = CASE WHEN %(back)s = 1 THEN 0 ELSE q.sends END WHERE q.id = ANY(%(ids)s)",
            {"ids": ids, "ch": channel, "lane": lane, "delay": delay, "back": 0 if keep_attempt else 1})
        c.execute("SELECT pg_notify(%s, %s)", (NOTIFY, channel))

    def _close(self, c, ids, state: str, result: str) -> None:
        """Delete the body on wrap-up (keep only the dedup key and metadata)."""
        c.execute(f"UPDATE {self.t} SET state = %s, result = %s, done_at = clock_timestamp(), owner = NULL, "
                  "lease_until = NULL, batch = NULL, envelope = envelope - 'payload' - 'text' - 'attachments' "
                  "WHERE id = ANY(%s)", (state, result[:200], ids))

    def complete(self, channel: str, lane: str, ids: list[int], owner: str, attempt: int, result: str,
                 superseded: bool = False) -> str:
        """→ done / requeued (superseded while processing, re-batched) / lost (no longer mine, nothing changed)."""
        with self.tx() as c:
            self._lock(c, channel, lane)
            mine = [r["id"] for r in self._mine(c, ids, owner, attempt)]
            if not mine:
                return "lost"
            if superseded:
                self._requeue(c, mine, channel, lane, delay=None, keep_attempt=False)
                return "requeued"
            self._close(c, mine, "done", result)
            return "done"

    def fail(self, channel: str, lane: str, ids: list[int], owner: str, attempt: int, error: str, max_attempts: int,
             backoff_s: float = 5.0) -> str:
        with self.tx() as c:
            self._lock(c, channel, lane)
            rows = self._mine(c, ids, owner, attempt)
            if not rows:
                return "lost"
            mine = [r["id"] for r in rows]
            attempts = max(r["attempts"] for r in rows)
            if attempts >= max_attempts:
                self._close(c, mine, "dead", error)
                return "dead"
            self._requeue(c, mine, channel, lane, delay=backoff_s * attempts, keep_attempt=True)
            return "retry"

    def mark_send(self, ids: list[int], owner: str, attempt: int) -> bool:
        """→ False = this batch no longer belongs to this claim (⛔ send nothing)."""
        with self.tx() as c:
            return c.execute(f"UPDATE {self.t} SET sends = sends + 1 WHERE id = ANY(%s) AND owner = %s "
                             "AND state = 'running' AND attempts = %s", (ids, owner, attempt)).rowcount > 0

    def mark_sent_sources(self, channel: str, sources: list[str]) -> None:
        """Replies sent while the DB was down and not recorded: record by source message id (so a reclaim doesn't redo them)."""
        with self.tx() as c:
            c.execute(f"UPDATE {self.t} SET sends = sends + 1 WHERE channel = %s AND source_msg_id = ANY(%s) "
                      "AND state = 'running'", (channel, sources))

    def heartbeat(self, owner: str, ids: list[int], lease_s: float) -> None:
        if not ids:
            return
        with self.tx() as c:
            c.execute(f"UPDATE {self.t} SET lease_until = clock_timestamp() + make_interval(secs => %s) "
                      "WHERE owner = %s AND state = 'running' AND batch = ANY(%s)", (lease_s, owner, ids))

    def reap(self, channel: str, max_attempts: int, dead: Callable[[str], bool]) -> tuple[int, list[dict]]:
        """Batches with expired lease / dead claiming process: release for reclaim (attempts still count); attempts exhausted → dead. → (number released, dead rows)."""
        with self.tx() as c:
            open_ = c.execute(f"SELECT batch, lane, owner, attempts, lease_until < clock_timestamp() AS expired "
                              f"FROM {self.t} WHERE channel = %s AND state = 'running' AND id = batch",
                              (channel,)).fetchall()
        back, gone = 0, []
        for b in open_:
            if not (b["expired"] or dead(b["owner"])):
                continue
            with self.tx() as c:
                self._lock(c, channel, b["lane"])
                rows = c.execute(f"SELECT *, lease_until < clock_timestamp() AS expired FROM {self.t} "
                                 "WHERE batch = %s AND owner = %s AND state = 'running' ORDER BY id FOR UPDATE",
                                 (b["batch"], b["owner"])).fetchall()
                if not rows or not (dead(b["owner"]) or any(r["expired"] for r in rows)):     # lease just renewed
                    continue
                ids = [r["id"] for r in rows]
                if max(r["attempts"] for r in rows) >= max_attempts:
                    self._close(c, ids, "dead", "lease-expired")
                    gone.extend(rows)
                else:
                    self._requeue(c, ids, channel, b["lane"], delay=0, keep_attempt=True)
                    back += 1
        return back, gone

    def _lock_lanes(self, c, channel: str, where: str, args: tuple) -> None:
        """Take locks in conversation-key order first, then touch those rows (exclusive with claim / wrap-up, ⛔ deadlock)."""
        for row in c.execute(f"SELECT DISTINCT lane FROM {self.t} WHERE channel = %s AND {where} ORDER BY lane",
                             (channel, *args)).fetchall():
            self._lock(c, channel, row["lane"])

    def expire(self, channel: str, stale_s: float) -> list[dict]:
        """Drop ones received too long ago that were never attempted."""
        where = "state = 'queued' AND attempts = 0 AND created_at < clock_timestamp() - make_interval(secs => %s)"
        with self.tx() as c:
            self._lock_lanes(c, channel, where, (stale_s,))
            rows = c.execute(f"SELECT * FROM {self.t} WHERE channel = %s AND {where} ORDER BY id FOR UPDATE",
                             (channel, stale_s)).fetchall()
            if rows:
                self._close(c, [r["id"] for r in rows], "dead", "stale")
            return rows

    def mark_done_sources(self, channel: str, sources: list[str], result: str) -> None:
        """Processed while the DB was down and not recorded: record by source message id. Rows of the same batch not named are released."""
        where = f"source_msg_id = ANY(%s) AND {OPEN}"
        with self.tx() as c:
            self._lock_lanes(c, channel, where, (sources,))
            rows = c.execute(f"SELECT * FROM {self.t} WHERE channel = %s AND {where} FOR UPDATE",
                             (channel, sources)).fetchall()
            if not rows:
                return
            self._close(c, [r["id"] for r in rows], "done", result)
            for batch, lane in {(r["batch"], r["lane"]) for r in rows if r["state"] == "running"}:
                rest = [r["id"] for r in c.execute(
                    f"SELECT id FROM {self.t} WHERE batch = %s AND state = 'running' FOR UPDATE", (batch,)).fetchall()]
                if rest:
                    self._requeue(c, rest, channel, lane, delay=0, keep_attempt=True)

    # ---------------- reads ----------------

    def next_due(self, channel: str) -> float | None:
        with self.tx() as c:
            row = c.execute(f"SELECT extract(epoch FROM min(not_before) - clock_timestamp()) AS s FROM {self.t} "
                            "WHERE channel = %s AND state = 'queued' AND not_before > clock_timestamp()",
                            (channel,)).fetchone()
            return None if row["s"] is None else max(float(row["s"]), 0.0)

    def stats(self, channel: str) -> dict:
        with self.tx() as c:
            row = c.execute(
                f"SELECT count(*) FILTER (WHERE state = 'queued') AS queued, count(*) FILTER (WHERE state = 'running') "
                "AS running, coalesce(extract(epoch FROM clock_timestamp() - min(created_at) FILTER (WHERE state = "
                f"'queued')), 0) AS oldest_s FROM {self.t} WHERE channel = %s AND {OPEN}", (channel,)).fetchone()
            return {"queued": row["queued"], "running": row["running"], "oldest_s": float(row["oldest_s"])}

    def prune(self, days: int) -> int:
        with self.tx() as c:
            return c.execute(f"DELETE FROM {self.t} WHERE state IN ('done', 'dead') "
                             "AND done_at < clock_timestamp() - make_interval(days => %s)", (days,)).rowcount
