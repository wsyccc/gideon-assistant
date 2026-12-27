# -*- coding: utf-8 -*-
"""Connection and registry for LangGraph checkpoints in the NAS PG (design: docs/design/graph-checkpoint.md).

For `flowgraph.pg_checkpointer` / `run_thread` / `prune_done` only, business code ⛔ calls it directly; this module doesn't import langgraph.
- Connection: parameters only from [db] / [transport] of `config/backlog.toml` (same DB as the backlog); passwords only in each machine's ~/.pgpass (read by libpq,
  ⛔ in conninfo / logs); only machines with `local:` transport connect directly (ssh ones like mac → refused; graphs with checkpoints run on server / rusty / friday).
- Separate schema (default gideon_graph, `[graph].schema`): schema, langgraph's four tables (copied from PostgresSaver.MIGRATIONS)
  and the registry are created by migration 0032 (in gideon.schema_migrations); ⛔ no table creation at runtime, only the checkpoint_migrations version is checked.
- Thread registry `<schema>.thread`: thread_id = `<flow>:<business id>`, status running / interrupted / done / pruned;
  pruning deletes only checkpoints of threads done ≥N days with none newer (unfinished / awaiting decision are never pruned); the row stays as a pruned tombstone.
- ⛔ Keys / tokens in state: `secret_problem` checks before checkpointing (key names + value shapes); a hit rejects the whole write.
"""
from __future__ import annotations

import dataclasses
import re
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..dev.backlogdb import CONFIG, Conf, load_conf

# always fullmatch: re.match's `$` lets a trailing newline through ("id\n" would start another thread / hit the DB CHECK)
SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
FLOW_RE = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
BIZ_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$")
STATUSES = ("running", "interrupted", "done")      # written by run_thread; pruned is written only by the cleanup (tombstone)
LOCK_NS = 0x67726166                       # 'graf': namespace for two-arg advisory locks, no clash with single-arg hashtext locks elsewhere
CONNECT_TIMEOUT = 5


class GraphPgError(RuntimeError):
    """Can't connect / bad config / invalid thread id / secret in state. Message ⛔ carries secret values."""


@dataclass(frozen=True)
class GraphConf:
    db: Conf
    schema: str = "gideon_graph"
    keep_done_days: int = 14


def load(root: Path) -> GraphConf:
    """config/backlog.toml → GraphConf; not db mode / missing config → GraphPgError (⛔ guessing connection parameters)."""
    try:
        db = load_conf(root)
    except RuntimeError as e:
        raise GraphPgError(str(e)) from e
    if db is None:
        raise GraphPgError(f"{root / CONFIG} is not store = \"db\" (or env forced file): checkpoints only live in the NAS PG; tests use memory_checkpointer")
    raw = tomllib.loads((root / CONFIG).read_text(encoding="utf-8")).get("graph", {})
    schema = str(raw.get("schema", "gideon_graph"))
    days = raw.get("keep_done_days", 14)
    if not SCHEMA_RE.fullmatch(schema):
        raise GraphPgError(f"[graph].schema is not a valid identifier: {schema!r}")
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        raise GraphPgError(f"[graph].keep_done_days must be an integer ≥1: {days!r}")
    return GraphConf(db=db, schema=schema, keep_done_days=days)


def conn_kwargs(gc: GraphConf, host: str, *, app: str = "gideon-graph") -> dict:
    """psycopg.connect arguments (no password: libpq reads ~/.pgpass). Only machines with transport = local: connect directly."""
    t = gc.db.transport.get(host, "")
    kind, _, _ = t.partition(":")
    if kind != "local":
        raise GraphPgError(f"this host {host!r} can't reach the NAS PG (config/backlog.toml [transport] = {t or 'unregistered'!r}): "
                           "run graphs with checkpoints on server / rusty / friday")
    return {"host": gc.db.host, "port": gc.db.port, "dbname": gc.db.dbname, "user": gc.db.user,
            "connect_timeout": CONNECT_TIMEOUT, "application_name": app[:63],
            "options": f"-c search_path={gc.schema}"}


# ---------------- thread_id format ----------------

def thread_id(flow: str, biz_id: str) -> str:
    """`<flow>:<business id>` (e.g. idle-publish:idle-941539d0). Same business id = same thread (re-triggers resume, ⛔ start another)."""
    if not FLOW_RE.fullmatch(flow or ""):
        raise GraphPgError(f"flow name must start with a lowercase letter and contain only lowercase letters, digits and -: {flow!r}")
    if not BIZ_RE.fullmatch(biz_id or ""):
        raise GraphPgError(f"business id allows only letters, digits and ._@- (≤128): {biz_id!r}")
    return f"{flow}:{biz_id}"


def split_thread(tid: str) -> tuple[str, str]:
    flow, sep, biz = (tid or "").partition(":")
    if not sep:
        raise GraphPgError(f"thread_id must be <flow>:<business id>: {tid!r}")
    thread_id(flow, biz)
    return flow, biz


# ---------------- ⛔ secrets in state ----------------

SECRET_KEY_RE = re.compile(r"(?i)(pass(word|wd|phrase|code)?$|secret|token|api[_-]?key|authorization|cookie|"
                           r"credential|private[_-]?key)")
SECRET_KEY_OK = re.compile(r"(?i)(_name|_ref|_id|_path|_file|_count|_kind)$")   # a secret's "name / location" isn't a secret
SECRET_VALUE_RES = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{12,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)


def secret_problem(obj: Any, where: str = "state") -> str | None:
    """Secret shape in state / writes → problem text (location only, ⛔ the value); else None. bytes are leniently utf-8 decoded first."""
    for path, key, val, under in _walk(obj, where, 0):
        if val is TOO_DEEP:
            return f"{path}: nested deeper than {MAX_DEPTH} levels, can't be checked, ⛔ into checkpoint (flatten the state)"
        if isinstance(val, (bytes, bytearray)):
            val = bytes(val).decode("utf-8", errors="ignore")
        if not isinstance(val, str) or not val.strip():
            continue
        if under:
            return f"{path}: under {under}, a key name that looks secret, ⛔ into checkpoint (store the key name / file path, read the value locally)"
        for i, rx in enumerate(SECRET_VALUE_RES):
            if rx.search(val):
                return f"{path}: value looks like a key / token (shape #{i}), ⛔ into checkpoint"
    return None


TOO_DEEP = object()          # nesting beyond MAX_DEPTH: not fully checked = not allowed
MAX_DEPTH = 40


def _secret_key(key: str | None) -> bool:
    return key is not None and bool(SECRET_KEY_RE.search(key)) and not SECRET_KEY_OK.search(key)


def _walk(obj: Any, path: str, depth: int, key: str | None = None, seen: dict | None = None,
          under: str | None = None) -> Iterator[tuple[str, str | None, Any, str | None]]:
    """Descends into dict / sequence / dataclass / pydantic / objects with __dict__ / langgraph Interrupt (.value) and Command (.resume);
    each object visited once (mutual refs / shared children ⛔ exponential blowup); too deep yields TOO_DEEP (caller rejects).
    under = nearest ancestor (or self) with a secret-looking key: values in {"password": ["x"]}, {"api_key": {"value": "x"}} count too."""
    under = key if (under is None and _secret_key(key)) else under
    if depth > MAX_DEPTH:
        yield path, key, TOO_DEEP, under
        return
    yield path, key, obj, under
    if isinstance(obj, (str, bytes, bytearray, int, float, bool)) or obj is None:
        return
    seen = {} if seen is None else seen
    if (id(obj), under) in seen:  # keyed by object + whether under a secret key: seen under a plain key, it's walked again under password
        return
    seen[(id(obj), under)] = obj  # keep a reference: temporary model_dump() dicts get collected and their addresses reused
    if isinstance(obj, dict):
        kids = [(str(k), v) for k, v in obj.items()]
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]", depth + 1, None, seen, under)
        return
    elif dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        kids = [(f.name, getattr(obj, f.name, None)) for f in dataclasses.fields(obj)]
    elif callable(getattr(obj, "model_dump", None)):
        try:
            kids = list(obj.model_dump().items())
        except Exception:  # broad on purpose — if it can't dump, walk attributes
            kids = list(vars(obj).items()) if hasattr(obj, "__dict__") else []
    elif hasattr(obj, "__dict__"):
        kids = list(vars(obj).items())
    else:
        kids = [(a, getattr(obj, a)) for a in ("value", "resume") if hasattr(obj, a)]
    for k, v in kids:
        yield from _walk(v, f"{path}.{k}", depth + 1, str(k), seen, under)


# ---------------- thread registry (conn = psycopg connection, autocommit + dict_row) ----------------

def _q(schema: str) -> str:
    if not SCHEMA_RE.fullmatch(schema):
        raise GraphPgError(f"invalid schema: {schema!r}")
    return schema


def schema_ready(conn, schema: str) -> bool:
    """Schema and registry exist (migration 0032 ran)."""
    row = conn.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (f"{_q(schema)}.thread",)).fetchone()
    return bool(row and row["ok"])


def schema_version(conn, schema: str) -> int:
    """Highest version in checkpoint_migrations (migration 0032 = 9); no table → -1."""
    s = _q(schema)
    if not conn.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (f"{s}.checkpoint_migrations",)).fetchone()["ok"]:
        return -1
    row = conn.execute(f"SELECT coalesce(max(v), -1) AS v FROM {s}.checkpoint_migrations").fetchone()
    return int(row["v"])


def try_lock_thread(conn, tid: str) -> bool:
    """One process per thread at a time (session-level two-arg advisory lock, released on disconnect)."""
    row = conn.execute("SELECT pg_try_advisory_lock(%s, hashtext(%s)) AS ok", (LOCK_NS, tid)).fetchone()
    return bool(row and row["ok"])


def holds_thread_lock(conn, tid: str) -> bool:
    """This connection still holds the lock (checked after the run: a dropped lock connection = another process may have run meanwhile)."""
    row = conn.execute("SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                       "AND granted AND classid = (%s::bigint & 4294967295)::oid "
                       "AND objid = (hashtext(%s)::bigint & 4294967295)::oid AND objsubid = 2", (LOCK_NS, tid)).fetchone()
    return bool(row and row["n"])


def mark(conn, schema: str, tid: str, status: str, checkpoint_id: str | None, *, keep_checkpoint: bool = False) -> None:
    """Record / update thread status (upsert): done sets done_at (first time); checkpoint_id = latest checkpoint now
    (compared at prune time: newer checkpoints = someone ran bypassing run_thread, don't delete; ids, not times, so clock skew is harmless).
    keep_checkpoint: a re-trigger (graph not run) corrects status from the snapshot (last run didn't get to record); rows already done ⛔ change checkpoint_id
    (else one re-trigger would launder checkpoints written after done); not-yet-done rows (recording failed after resume) get the latest."""
    if status not in STATUSES:
        raise GraphPgError(f"thread status must be one of {STATUSES}: {status!r}")
    flow, biz = split_thread(tid)
    tail = ("DO UPDATE SET status = EXCLUDED.status, updated_at = now(), "
            + ("last_checkpoint_id = CASE WHEN t.status IN ('done', 'pruned') THEN t.last_checkpoint_id "
               "ELSE EXCLUDED.last_checkpoint_id END, " if keep_checkpoint else
               "last_checkpoint_id = EXCLUDED.last_checkpoint_id, ")
            + "done_at = CASE WHEN EXCLUDED.status = 'done' THEN coalesce(t.done_at, now()) END")
    conn.execute(
        f"INSERT INTO {_q(schema)}.thread AS t (thread_id, flow, biz_id, status, last_checkpoint_id, done_at) "
        "VALUES (%s, %s, %s, %s, %s, CASE WHEN %s = 'done' THEN now() END) "
        f"ON CONFLICT (thread_id) {tail}",
        (tid, flow, biz, status, checkpoint_id, status))


def status_of(conn, schema: str, tid: str) -> str | None:
    row = conn.execute(f"SELECT status FROM {_q(schema)}.thread WHERE thread_id = %s", (tid,)).fetchone()
    return row["status"] if row else None


def open_threads(conn, schema: str, flow: str) -> list[str]:
    """Thread ids of this flow not finished (running / interrupted): for cleanup of threads parked after their object is gone.
    Includes "has checkpoints, not registered" ones (SIGKILL mid first run: registration happens after invoke returns);
    run_thread resume / return-as-is then registers via _settle. Threads holding the lock (first run in progress) are excluded.
    Prefix uses left(), not a range: with a non-C collation the ':' / ';' range isn't the prefix; checkpoints are pruned by age, so the table is small."""
    s = _q(schema)
    rows = conn.execute(
        f"SELECT thread_id FROM {s}.thread WHERE flow = %s AND status IN ('running', 'interrupted') "
        f"UNION SELECT DISTINCT c.thread_id FROM {s}.checkpoints c WHERE c.checkpoint_ns = '' "
        "AND left(c.thread_id, length(%s) + 1) = %s || ':' "
        f"AND NOT EXISTS (SELECT 1 FROM {s}.thread t WHERE t.thread_id = c.thread_id) "
        "AND NOT EXISTS (SELECT 1 FROM pg_locks l WHERE l.locktype = 'advisory' AND l.granted "
        "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "   # first run in progress (lock held) isn't an orphan
        "AND l.classid = (%s::bigint & 4294967295)::oid AND l.objid = (hashtext(c.thread_id)::bigint & 4294967295)::oid "
        "AND l.objsubid = 2) ORDER BY 1",
        (flow, flow, flow, LOCK_NS)).fetchall()
    return [r["thread_id"] for r in rows]


def prunable(conn, schema: str, days: int) -> list[str]:
    """Threads done ≥ days with no checkpoint newer than at registration (ids are time-ordered); unrecorded ids aren't deleted. Unfinished never included."""
    s = _q(schema)
    rows = conn.execute(
        f"SELECT t.thread_id FROM {s}.thread t WHERE t.status = 'done' "
        "AND t.done_at < now() - make_interval(days => %s) "
        f"AND NOT EXISTS (SELECT 1 FROM {s}.checkpoints c WHERE c.thread_id = t.thread_id "
        "AND c.checkpoint_id > coalesce(t.last_checkpoint_id, '')) ORDER BY t.done_at",
        (int(days),)).fetchall()
    return [r["thread_id"] for r in rows]


def forget(conn, schema: str, tid: str, *, any_status: bool = False) -> int:
    """Checkpoints deleted → row becomes a pruned tombstone (done rows only; run_thread on the same id recognizes it, no rerun);
    any_status only for graph selftest removing its threads (row deleted). Returns rows left in the three tables (readback; delete_thread is three separate
    DELETEs; counting only checkpoints would miss leftover blobs / writes; ≠0 = not fully deleted, row untouched)."""
    s = _q(schema)
    left = int(conn.execute(
        f"SELECT (SELECT count(*) FROM {s}.checkpoints WHERE thread_id = %s) "
        f"+ (SELECT count(*) FROM {s}.checkpoint_blobs WHERE thread_id = %s) "
        f"+ (SELECT count(*) FROM {s}.checkpoint_writes WHERE thread_id = %s) AS n", (tid, tid, tid)).fetchone()["n"])
    if left == 0 and any_status:
        conn.execute(f"DELETE FROM {s}.thread WHERE thread_id = %s", (tid,))
    elif left == 0:
        conn.execute(f"UPDATE {s}.thread SET status = 'pruned', last_checkpoint_id = NULL, updated_at = now() "
                     "WHERE thread_id = %s AND status = 'done'", (tid,))
    return left


def readback(conn, schema: str, tid: str) -> dict:
    """Registry row + checkpoint count of the thread (for live test / selftest readback)."""
    s = _q(schema)
    row = conn.execute(f"SELECT thread_id, flow, biz_id, status, last_checkpoint_id, done_at IS NOT NULL AS done "
                       f"FROM {s}.thread WHERE thread_id = %s", (tid,)).fetchone()
    n = conn.execute(f"SELECT count(*) AS n FROM {s}.checkpoints WHERE thread_id = %s", (tid,)).fetchone()["n"]
    return {"thread": dict(row) if row else None, "checkpoints": int(n)}


def counts(conn, schema: str) -> dict:
    s = _q(schema)
    rows = conn.execute(f"SELECT status, count(*) AS n FROM {s}.thread GROUP BY status").fetchall()
    out = {st: 0 for st in (*STATUSES, "pruned")}
    out.update({r["status"]: int(r["n"]) for r in rows})
    out["checkpoint_threads"] = int(conn.execute(
        f"SELECT count(DISTINCT thread_id) AS n FROM {s}.checkpoints").fetchone()["n"])
    return out
