# -*- coding: utf-8 -*-
"""The only entry to LangGraph (rule code.langgraph-for-flows; spec docs/design/langgraph-flows.md).

Multi-step flows (≥3 steps with branches / fallback tiers / retry-repair loops / resume / waiting for Alex) are written as StateGraph, via this module only:
- `build(...)`: nodes = small functions, branches = named router + explicit exit table, compiled into a graph with `invoke` / `stream`;
- `mermaid(app)`: stable diagram text (edges sorted, independent of langgraph version styling); `doc_problem` reconciles the spec;
- `route` / `trace` / `missing_edges`: conditional-edge test tools, tests lock every edge.
- Checkpoints (spec docs/design/graph-checkpoint.md): graphs with interrupt / resume always use `pg_checkpointer()`
  (separate schema in the NAS PG, PostgresSaver JSONB), run / resume always via `run_thread(app, flow, business id, …)`
  (thread_id = `<flow>:<business id>`, a repeat trigger resumes the same thread), cleanup `prune_done`; tests use `memory_checkpointer()`.
Business code must not `import langgraph` / `langchain*` (tests/test_flowgraph.py scans the repo); model calls still go through
`gideon.agents.runner`, this module touches no model client. LangSmith tracing is forced off on import (secrets / chats never leave the machine).
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import hashlib
import inspect
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver   # the package __init__ has already disabled LangSmith tracing
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import _CHANNEL_BRANCH_TO      # node trigger channel name branch:to:<node> (resume-point criterion)
from langgraph.types import Command, interrupt

from . import TRACING_ENV
from . import graphpg as GP

__all__ = ["START", "END", "Command", "interrupt", "FlowError", "build", "mermaid", "doc_problem", "route",
           "trace", "missing_edges", "memory_checkpointer", "pg_checkpointer", "run_thread", "prune_done", "Run",
           "invoke_detached",
           "thread_config", "NODE_MAX_LINES", "TRACING_ENV", "Walk", "aroute", "atrace", "graph_sig", "compat_problem",
           "SIG_KEY"]

log = logging.getLogger(__name__)

NODE_MAX_LINES = 150          # max lines of a node / router function (same number as the function cap in code.third-party-via-adapters)
_EDGE_NAMES = {START: "START", END: "END"}     # how graph start / end appear in mermaid
_BAD_NODE_NAMES = {*_EDGE_NAMES.values(), "end"}   # business nodes must not use these: confused with start / end; end is a mermaid keyword (ids are case-sensitive)
_TAKEN: contextvars.ContextVar[list | None] = contextvars.ContextVar("flowgraph_taken", default=None)


class FlowError(ValueError):
    """Invalid graph definition (lambda router, missing exit table, node too long, pointing to a missing node)."""


def _named(fn: Callable, what: str) -> None:
    name = getattr(fn, "__name__", "")
    if not name or name == "<lambda>":
        raise FlowError(f"{what} must be a named function (tests lock each one; no lambda): {fn!r}")
    try:
        lines = len(inspect.getsourcelines(fn)[0])
    except (OSError, TypeError):
        return                                   # no source (builtin / generated): length not checked
    if lines > NODE_MAX_LINES:
        raise FlowError(f"{what} {name} has {lines} lines, over {NODE_MAX_LINES}: split into smaller nodes")


def build(state: type, nodes: Mapping[str, Callable], *, entry: str,
          edges: Iterable[tuple[str, str]] = (),
          branches: Mapping[str, tuple[Callable, Mapping[str, str]]] | None = None,
          checkpointer: Any = None, name: str = "flow") -> Any:
    """Compile a graph.

    state: TypedDict (fields listed explicitly); nodes: {name: fn(state) -> update dict}; entry: first step;
    edges: unconditional [(from, to)], to = node name or END; branches: {from: (router, {return value: destination})},
    routers must be named and the exit table complete (drawing and tests rely on it). checkpointer: for resume / interrupt pass the one from
    `pg_checkpointer()` (NAS PG; tests use `memory_checkpointer()`) and run with `run_thread`.
    """
    if entry not in nodes:
        raise FlowError(f"entry {entry} is not a node")
    g = StateGraph(state)
    for n, fn in nodes.items():
        if n in _BAD_NODE_NAMES:
            raise FlowError(f"node name {n} collides with graph START / END (merged in mermaid; end is a mermaid keyword): rename it")
        _named(fn, f"node {n}")
        g.add_node(n, fn)
    g.add_edge(START, entry)
    known = set(nodes) | {END}
    out: set[str] = set()
    for src, dst in edges:
        if src not in nodes or dst not in known:
            raise FlowError(f"edge {src} → {dst} points to a missing node")
        if src in out or src in (branches or {}):
            raise FlowError(f"{src} has more than one exit: one path per step (no parallel fan-out, trace / missing_edges rely on it)")
        out.add(src)
        g.add_edge(src, dst)
    for src, (router, ends) in (branches or {}).items():
        _named(router, f"router {src}")
        bad = [d for d in ends.values() if d not in known]
        if src not in nodes or not ends or bad:
            raise FlowError(f"branch {src}: exit table missing or points to missing nodes: {bad or dict(ends)}")
        g.add_conditional_edges(src, _single_exit(router, src, dict(ends), g), dict(ends))
    return g.compile(checkpointer=checkpointer, name=name)


def invoke_detached(app: Any, state: Mapping) -> dict:
    """Run a graph that has **no checkpoint and finishes within one message**, for call sites that may sit inside another graph's node: empty context = no inherited run config.
    A direct `app.invoke` inherits the parent's checkpointer (callbacks / objects in state can't be stored, TypeError) and `durability="sync"`
    (langgraph 1.3.3 raises on a subgraph without checkpoints). Not for graphs with interrupt / resume."""
    return contextvars.Context().run(app.invoke, dict(state))


def _single_exit(router: Callable, src: str, ends: dict, graph: Any) -> Callable:
    """Enforce "one path per step" at runtime too: a router returning a list / Send / a label outside the exit table → FlowError (never let langgraph schedule in parallel).
    Async routers are wrapped as async (not sync: under ainvoke langgraph uses afunc = runs the sync wrapper in a thread and gets an un-awaited coroutine).
    Labels taken are recorded into `trace`'s recorder (with several labels to one destination, missing_edges reconciles by label); graph (= app.builder) is passed so
    other graphs run inside a node (subgraph / helper) with the same source + label don't leak into the outer one."""
    def check(label):
        try:
            ok = isinstance(label, str) and label in ends
        except TypeError:
            ok = False
        if not ok:
            raise FlowError(f"router {src} must return a label from the exit table, got {label!r}")
        rec = _TAKEN.get()
        if rec is not None:
            rec.append((graph, src, label))
        return label

    if inspect.iscoroutinefunction(router) or inspect.iscoroutinefunction(getattr(router, "__call__", None)):
        @functools.wraps(router)
        async def apick(state):
            return check(await router(state))
        return apick

    @functools.wraps(router)
    def pick(state):
        label = router(state)
        if inspect.isawaitable(label):
            getattr(label, "close", lambda: None)()
            raise FlowError(f"router {src} is sync but returned an awaitable: write it as async def (the adapter wraps it as async)")
        return check(label)
    return pick


class _Guard:
    """Check for secrets before persisting a checkpoint (no secrets / tokens in state): hit → FlowError, nothing written (message gives only the location).
    Shared by the memory / PG savers; thread registry / lock / cleanup methods have the same names (run_thread / prune_done use only those)."""

    def put(self, config, checkpoint, metadata, new_versions):
        _no_secret(checkpoint.get("channel_values", {}), "checkpoint")
        return super().put(config, checkpoint, metadata, new_versions)

    def put_writes(self, config, writes, task_id, task_path=""):
        _no_secret([{str(ch): v} for ch, v in writes], "writes")
        return super().put_writes(config, writes, task_id, task_path)


def _no_secret(obj: Any, where: str) -> None:
    why = GP.secret_problem(obj, where)
    if why:
        raise FlowError(f"no secrets / tokens in state: {why}")


class _MemSaver(_Guard, InMemorySaver):
    """In-process checkpoints + in-process thread registry (tests / single-process trials)."""

    def __init__(self):
        super().__init__()
        self.threads: dict[str, dict] = {}
        self._locks: dict[str, threading.Lock] = {}

    def mark(self, tid: str, status: str, checkpoint_id: str | None, *, keep_checkpoint: bool = False) -> None:
        old = self.threads.get(tid)
        if old is not None and keep_checkpoint and old["status"] in ("done", "pruned"):
            checkpoint_id = old["checkpoint_id"]
        done_at = ((old or {}).get("done_at") or time.time()) if status == "done" else None
        self.threads[tid] = {"status": status, "checkpoint_id": checkpoint_id, "done_at": done_at}

    def status(self, tid: str) -> str | None:
        return (self.threads.get(tid) or {}).get("status")

    @contextmanager
    def thread_lock(self, tid: str) -> Iterator[None]:
        lk = self._locks.setdefault(tid, threading.Lock())
        if not lk.acquire(blocking=False):
            raise FlowError(f"{tid} is running elsewhere (one run per thread at a time)")
        try:
            yield
        finally:
            lk.release()

    def open_threads(self, flow: str) -> list[str]:
        """Registered running / interrupted + those with checkpoints but no registry row (SIGKILLed during the first run, _settle never ran)."""
        reg = {t for t, r in self.threads.items() if r["status"] in ("running", "interrupted")}
        orphan = {t for t, ns in list(self.storage.items()) if t not in self.threads and any(ns.values())   # get_tuple leaves empty entries
                  and not (t in self._locks and self._locks[t].locked())}     # first run in progress (lock held) is not an orphan
        return sorted(t for t in reg | orphan if t.startswith(f"{flow}:"))

    def prunable(self, days: int, now: float | None = None) -> list[str]:
        cut = (time.time() if now is None else now) - days * 86400
        return sorted(t for t, r in self.threads.items() if r["status"] == "done" and r["done_at"] < cut
                      and _latest_id(self, t) <= (r["checkpoint_id"] or ""))

    def forget(self, tid: str, *, any_status: bool = False) -> int:
        left = sum(1 for _ in self.list({"configurable": {"thread_id": tid}})) + sum(
            1 for k in self.blobs if k[0] == tid) + sum(1 for k in self.writes if k[0] == tid)
        if left == 0 and any_status:
            self.threads.pop(tid, None)
        elif left == 0 and self.status(tid) == "done":
            self.threads[tid].update(status="pruned", checkpoint_id=None)
        return left


def _latest_id(saver: Any, tid: str) -> str:
    return max((c.config["configurable"].get("checkpoint_id") or "" for c in saver.list(
        {"configurable": {"thread_id": tid}})), default="")


def memory_checkpointer() -> Any:
    """In-process checkpoints: tests / single-process trials only (lost on exit); production always uses `pg_checkpointer()` (tests/test_flowgraph_pg.py scans the repo)."""
    return _MemSaver()


def _pg_saver_cls() -> type:
    from langgraph.checkpoint.postgres import PostgresSaver      # lazy: machines using only memory graphs don't need psycopg

    class _PgSaver(_Guard, PostgresSaver):
        """PostgresSaver (connection pool) + thread registry table / advisory lock (gideon_graph.thread, graphpg)."""
        schema = "gideon_graph"
        lock_kw: dict = {}

        def mark(self, tid: str, status: str, checkpoint_id: str | None, *, keep_checkpoint: bool = False) -> None:
            with self.conn.connection() as c:
                GP.mark(c, self.schema, tid, status, checkpoint_id, keep_checkpoint=keep_checkpoint)

        def status(self, tid: str) -> str | None:
            with self.conn.connection() as c:
                return GP.status_of(c, self.schema, tid)

        @contextmanager
        def thread_lock(self, tid: str) -> Iterator[None]:
            """The lock lives on its own connection outside the pool (else concurrent threads exhaust the pool with locks and invoke gets none); closing it releases the lock.
            After the run check the lock is still held: connection dropped midway (network blip / PG restart) → FlowError (another process may have run too; a human checks).
            hashtext is 32-bit: a collision between thread_ids only falsely reports "running elsewhere", never lets two run together."""
            import psycopg
            with psycopg.connect(**self.lock_kw) as c:
                if not GP.try_lock_thread(c, tid):
                    raise FlowError(f"{tid} is running elsewhere (one run per thread at a time)")
                yield
                try:
                    held = GP.holds_thread_lock(c, tid)
                except psycopg.Error:
                    held = False
                if not held:
                    raise FlowError(f"{tid} lost its thread lock midway (lock connection dropped): another process may have run it meanwhile, check the result")

        def open_threads(self, flow: str) -> list[str]:
            with self.conn.connection() as c:
                return GP.open_threads(c, self.schema, flow)

        def prunable(self, days: int) -> list[str]:
            with self.conn.connection() as c:
                return GP.prunable(c, self.schema, days)

        def forget(self, tid: str, *, any_status: bool = False) -> int:
            with self.conn.connection() as c:
                return GP.forget(c, self.schema, tid, any_status=any_status)

        def readback(self, tid: str) -> dict:
            with self.conn.connection() as c:
                return GP.readback(c, self.schema, tid)

        def counts(self) -> dict:
            with self.conn.connection() as c:
                return GP.counts(c, self.schema)
    return _PgSaver


def pg_official_setup(conn: Any) -> None:
    """For the reconciliation test only: build tables in conn's search_path with langgraph's official `PostgresSaver.setup()` and compare item by item with migration 0032.
    Never call in production (creating tables at runtime needs DDL rights; only migrations create them)."""
    _pg_saver_cls()(conn).setup()


ROOT = Path(__file__).resolve().parents[3]


@contextmanager
def pg_checkpointer(flow: str = "flow", *, root: Path | None = None, host: str | None = None) -> Iterator[Any]:
    """NAS PG checkpoints (the only outlet for graphs with interrupt / resume): `with FG.pg_checkpointer("idle-publish") as cp:
    app = FG.build(..., checkpointer=cp); FG.run_thread(app, "idle-publish", item_id, state)`。
    Connects only via config/backlog.toml + local ~/.pgpass (only transport = local: machines); schema = [graph].schema
    (migration 0032 creates langgraph's tables too; runtime never creates, only checks the version). Unreachable / unmigrated → FlowError (never silently fall back to memory)."""
    from ..hostid import host_id
    try:
        gc = GP.load(root or ROOT)
        kw = GP.conn_kwargs(gc, host or host_id(), app=f"gideon-graph:{flow}")
    except GP.GraphPgError as e:
        raise FlowError(str(e)) from e
    with open_pg(kw, gc.schema) as saver:
        yield saver


@contextmanager
def open_pg(kw: Mapping, schema: str) -> Iterator[Any]:
    """Open a pool from psycopg connection args + build the saver (used by pg_checkpointer; tests call it with a throwaway local PG unix socket)."""
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool, PoolTimeout
    full = {**kw, "autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}   # langgraph requires these three
    pool = ConnectionPool("", kwargs=full, min_size=1, max_size=4, open=False, name="gideon-graph",
                          check=ConnectionPool.check_connection)
    try:
        pool.open(wait=True, timeout=float(kw.get("connect_timeout", 5)) * 2)
    except PoolTimeout as e:
        pool.close()
        raise FlowError(f"cannot connect to PG {kw.get('host')}:{kw.get('port')} (checkpoints unusable; check local ~/.pgpass and network)") from e
    try:
        cls = _pg_saver_cls()
        saver = cls(pool)
        saver.schema = GP._q(schema)
        saver.lock_kw = full
        want = len(cls.MIGRATIONS) - 1
        with pool.connection() as c:
            if not GP.schema_ready(c, schema):
                raise FlowError(f"PG has no {schema}.thread: first bin/gideon-dev backlog db migrate --execute (migration 0032)")
            got = GP.schema_version(c, schema)
        if got < want:
            raise FlowError(f"{schema}.checkpoint_migrations version {got} < {want} required by langgraph-checkpoint-postgres: "
                            "after upgrading, write a new migration copying the added MIGRATIONS, then backlog db migrate (no table creation at runtime)")
        yield saver
    finally:
        pool.close()


# ---------------- threads: run / resume / cleanup ----------------

@dataclass
class Run:
    thread_id: str
    status: str                       # done / interrupted (awaiting decision) / running (last run unfinished, the next trigger continues)
    values: dict = field(default_factory=dict)
    interrupts: list = field(default_factory=list)   # interrupt(...) payloads (card content), awaiting resume
    ran: bool = False                 # the graph actually ran; False = repeat trigger (awaiting / done), returned as is
    interrupt_ids: list = field(default_factory=list)   # interrupt ids matching interrupts one to one (for resume by id)
    checkpoint_id: str = ""           # latest checkpoint now (drop_thread re-checks it under lock: not deleted if another process wrote after)


_NOTHING = object()


def thread_config(flow: str, biz_id: str) -> dict:
    """`{"configurable": {"thread_id": "<flow>:<business id>"}}` (the spec lives only in graphpg.thread_id)."""
    try:
        return {"configurable": {"thread_id": GP.thread_id(flow, biz_id)}}
    except GP.GraphPgError as e:
        raise FlowError(str(e)) from e


def run_thread(app: Any, flow: str, biz_id: str, state: Mapping | None = None, *, resume: Any = _NOTHING,
               interrupt_id: str | None = None, update: Mapping | None = None) -> Run:
    """Run / resume a thread (same business id is always the same thread, one process at a time):
    - new thread: start from state;
    - process died midway last time (has next, no interrupt): continue from the last checkpoint (re-enter at node boundary, state ignored);
    - awaiting decision (interrupt) or done: don't run, return `ran=False` as is (a repeat trigger must not start anew / rerun side effects);
    - resume=…: `Command(resume=…)` continues an awaiting thread; `interrupt_id` = only that interrupt (carried in the button payload).
      Repeated resume (same card tapped twice / webhook redelivery) always returns `ran=False`, never raises: no longer waiting / not waiting on
      this interrupt_id / another process running it (status=running). No such thread → FlowError; several interrupts pending and no id → FlowError.
    - update=…: only for threads that stopped midway; under the lock write these fields into state first, then continue (facts from external events, e.g. message_id from a tap).
    Afterwards the status goes into the thread registry (cleanup deletes only done). Side-effect nodes still use request_id + readback; checkpoints only track progress."""
    saver = app.checkpointer
    if not hasattr(saver, "thread_lock"):
        raise FlowError("run_thread only accepts graphs compiled with pg_checkpointer() / memory_checkpointer()")
    cfg = thread_config(flow, biz_id)
    tid = cfg["configurable"]["thread_id"]
    if resume is not _NOTHING:
        return _resume(app, saver, cfg, tid, resume, interrupt_id)
    with saver.thread_lock(tid):
        snap = app.get_state(cfg)
        fresh = snap.created_at is None
        if fresh and (was := saver.status(tid)) in ("done", "pruned"):
            return Run(tid, "done", {}, [], False)       # done and checkpoints pruned: same business id must not rerun from scratch
        elif fresh and was is not None:
            raise FlowError(f"{tid} is registered as {was} but its checkpoints are gone (deleted by something other than prune?): not rerunning side effects, a human must check first")
        elif fresh:
            if state is None:
                raise FlowError(f"{tid} is a new thread, initial state required")
            inp: Any = dict(state)
        else:
            _check_compat(app, cfg, tid)              # resume point not in the current graph (wait node renamed) → FlowError, never judged done below
            if snap.interrupts or not snap.next:
                return _settle(saver, tid, snap, ran=False)
            inp = None
            if update:
                app.update_state(_signed(app, cfg), dict(update))
        return _invoke(app, saver, cfg, tid, inp)


def _resume(app: Any, saver: Any, cfg: dict, tid: str, value: Any, iid: str | None) -> Run:
    """run_thread(resume=…) branch: lock held / no longer waiting / not waiting on iid → return ran=False as is."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(saver.thread_lock(tid))
        except FlowError:                                 # another process is running it (most likely the previous tap): return the current state
            snap = app.get_state(cfg)
            ints, ids = _ints(snap)
            return Run(tid, "running", dict(snap.values or {}), ints, False, ids)
        snap = app.get_state(cfg)
        if snap.created_at is None:
            if saver.status(tid) in ("done", "pruned"):
                return Run(tid, "done", {}, [], False)    # done and pruned: tapping an old card must not start over
            raise FlowError(f"{tid}: no such thread (so no interrupt awaiting a decision), cannot resume")
        _check_compat(app, cfg, tid)
        ids = [getattr(i, "id", "") for i in (snap.interrupts or ())]
        if not ids or (iid is not None and iid not in ids):
            return _settle(saver, tid, snap, ran=False)
        if iid is None and len(ids) > 1:
            raise FlowError(f"{tid} is awaiting {len(ids)} interrupts at once: resume by interrupt_id (Run.interrupt_ids)")
        return _invoke(app, saver, cfg, tid, Command(resume={iid: value} if iid else value))


def _ints(snap: Any) -> tuple[list, list]:
    its = list(snap.interrupts or ())
    return [getattr(i, "value", i) for i in its], [getattr(i, "id", "") for i in its]


def _invoke(app: Any, saver: Any, cfg: dict, tid: str, inp: Any) -> Run:
    try:
        app.invoke(inp, _signed(app, cfg), durability="sync")
    except BaseException:
        with contextlib.suppress(Exception):         # failing to record (DB down) must not mask the original exception
            _settle(saver, tid, app.get_state(cfg), ran=True)
        raise
    return _settle(saver, tid, app.get_state(cfg), ran=True)


def _settle(saver: Any, tid: str, snap: Any, *, ran: bool) -> Run:
    """Record the registry from the snapshot; no checkpoint written at all (first step failed) → don't register. Without running (ran=False) correct status from the snapshot, leave checkpoint_id."""
    ints, ids = _ints(snap)
    status = "interrupted" if ints else ("running" if snap.next else "done")
    cid = ((snap.config or {}).get("configurable") or {}).get("checkpoint_id")
    if snap.created_at is not None:
        saver.mark(tid, status, cid, keep_checkpoint=not ran)
    return Run(tid, status, dict(snap.values or {}), ints, ran, ids, cid or "")


# ---------------- graph version: threads record a signature; resume point not in the current graph → refuse ----------------

SIG_KEY = "gideon_graph_sig"      # each checkpoint's metadata records the signature of the graph that wrote it (set by run_thread)


def graph_sig(app: Any) -> str:
    """Graph signature = hash of node names + unconditional edges + branch exit tables (label → destination); stable across compiles, changes on rename / add / remove / rewire."""
    b = getattr(app, "builder", None)
    if b is None:                     # not compiled by build (test double): no structure to sign
        return ""
    br = sorted(f"{src}>{lab}>{dst}" for src, specs in b.branches.items() for spec in specs.values()
                for lab, dst in (spec.ends or {}).items())
    raw = json.dumps([sorted(b.nodes), sorted(f"{a}>{z}" for a, z in b.edges), br], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _signed(app: Any, cfg: dict) -> dict:
    sig = graph_sig(app)
    return {**cfg, "metadata": {**(cfg.get("metadata") or {}), SIG_KEY: sig}} if sig else cfg


def _pending_nodes(checkpoint: Mapping) -> set[str]:
    """Nodes still pending in the checkpoint (trigger channel branch:to:<node> has a value = not consumed; includes interrupted and half-run nodes),
    read from the raw checkpoint, not get_state().next (computed from the current graph, so after a rename the old resume point vanishes → judged done).
    Scope: graphs compiled by this adapter (`build` allows single-exit edges, routers reject Send / lists → no Send tasks, no multi-source waiting edges),
    so resume points are only on branch:to channels; allowing parallel fan-out requires adding TASKS / join channels here and in graph_sig."""
    pre = _CHANNEL_BRANCH_TO.format("")
    return {ch[len(pre):] for ch in (checkpoint.get("channel_values") or {}) if ch.startswith(pre)}


def compat_problem(app: Any, cfg: dict) -> str | None:
    """Is the thread's resume point still in the current graph: no (wait node renamed / removed) → problem text (never treat as done or skip silently); yes → None.
    Signature differs but resume points all exist → warn and run (code changes are normal, don't kill pending cards); old threads without signature: check resume points only."""
    tup = app.checkpointer.get_tuple(cfg)
    if tup is None:
        return None
    old, cur = (tup.metadata or {}).get(SIG_KEY), graph_sig(app)
    if not cur:
        return None
    gone = sorted(n for n in _pending_nodes(tup.checkpoint) if n not in app.builder.nodes)
    tid = cfg["configurable"]["thread_id"]
    if gone:
        return (f"{tid} is stopped at node {gone}, not in the current graph (graph changed: signature {old or 'unrecorded'} → {cur}): not treating as done / resuming; "
                "a human must migrate (restore the node name / write a migration) or clean up the thread")
    if old and old != cur:
        log.warning("graph of %s changed (signature %s → %s), resume point %s still there, running", tid, old, cur, sorted(_pending_nodes(tup.checkpoint)))
    return None


def _check_compat(app: Any, cfg: dict, tid: str) -> None:
    why = compat_problem(app, cfg)
    if why:
        log.error("incompatible graph version: %s", why)
        raise FlowError(why)


def prune_done(saver: Any, days: int, *, execute: bool = False) -> dict:
    """Delete checkpoints of threads done for days days, leaving the registry row as tombstone pruned (never delete unfinished / awaiting ones, nor ones with newer checkpoints,
    re-checked under lock); execute=False only lists. After deleting read back the remaining count, ≠0 → left (registry untouched, retried next round)."""
    if days < 1:
        raise FlowError(f"retention days must be ≥1: {days}")
    ids = saver.prunable(days)
    out: dict = {"candidates": ids, "deleted": [], "left": {}, "busy": [], "changed": [], "errors": {}}
    if not execute:
        return out
    for tid in ids:
        left: int | None = None
        try:
            with saver.thread_lock(tid):
                if tid not in saver.prunable(days):         # re-check under lock: someone ran it after the list was made
                    out["changed"].append(tid)
                    continue
                saver.delete_thread(tid)
                left = saver.forget(tid)
        except Exception as e:  # broad catch on purpose — one failure (DB down / refused / lock lost) is recorded and the next is deleted; don't abort the round
            if left is None and isinstance(e, FlowError) and "is running elsewhere" in str(e):
                out["busy"].append(tid)
                continue
            out["errors"][tid] = f"{type(e).__name__}: {str(e)[:200]}"
            if left is None:
                continue                                    # failed before / during delete; errors after delete (lock lost) still record the result
        if left:
            out["left"][tid] = left
        else:
            out["deleted"].append(tid)
    return out


def _label(n: str) -> str:
    return _EDGE_NAMES.get(n, n)


def mermaid(app: Any) -> str:
    """Stable diagram: `graph TD` + one line per edge (solid = fixed, dashed with label = conditional), lexicographic."""
    rows = set()
    for src, br in app.builder.branches.items():
        for spec in br.values():
            for label, dst in (spec.ends or {}).items():
                tag = "" if label == dst else f"|{label}|"
                rows.add(f"    {_label(src)} -.->{tag} {_label(dst)}")
    for src, dst in app.builder.edges:
        rows.add(f"    {_label(src)} --> {_label(dst)}")
    return "graph TD\n" + "\n".join(sorted(rows)) + "\n"


def doc_problem(app: Any, doc: Path, name: str) -> str | None:
    """The ```mermaid block right after `<!-- flowgraph:<name> -->` in the spec must match the graph; mismatch → problem text (with the expected block)."""
    text = doc.read_text(encoding="utf-8") if doc.exists() else ""
    m = re.search(rf"<!-- flowgraph:{re.escape(name)} -->\s*```mermaid\n(.*?)```", text, re.S)
    want = mermaid(app)
    if m and m.group(1) == want:
        return None
    where = "block differs from the graph" if m else f"missing `<!-- flowgraph:{name} -->` + mermaid block"
    return f"{doc}: diagram {name} {where}, expected:\n```mermaid\n{want}```"


def _branch(app: Any, src: str) -> Any:
    specs = app.builder.branches.get(src)
    if not specs:
        raise FlowError(f"{src} has no conditional edges")
    (spec,) = specs.values()
    return spec


@contextmanager
def _not_recorded() -> Iterator[None]:
    """route / aroute aren't really taken by the graph, don't count them in the outer trace's label coverage."""
    tok = _TAKEN.set(None)
    try:
        yield
    finally:
        _TAKEN.reset(tok)


def route(app: Any, src: str, state: Mapping) -> str:
    """Run src's router directly and return the destination node (tests lock each conditional edge without running the graph).
    Async routers work in sync tests; inside an event loop (async tests) use `await aroute(...)` (no nested loop: resources bound to this loop would break)."""
    spec = _branch(app, src)
    with _not_recorded():
        label = (spec.path.func or spec.path.afunc)(dict(state))
        if inspect.isawaitable(label):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                label = asyncio.run(label)
            else:
                label.close()
                raise FlowError(f"already in an event loop: use await aroute(...) for async router {src}") from None
    return spec.ends[label]   # _single_exit from build already rejected labels outside the table / multiple exits


async def aroute(app: Any, src: str, state: Mapping) -> str:
    """Async `route` (for async tests; awaits the router on the current loop)."""
    spec = _branch(app, src)
    with _not_recorded():
        label = (spec.path.func or spec.path.afunc)(dict(state))
        if inspect.isawaitable(label):
            label = await label
    return spec.ends[label]


class Walk(list):
    """The node sequence from `trace` (a list, directly comparable); `.labels` = conditional edges taken [(from, label)]."""
    labels: list[tuple[str, str]]


class _Trace:
    """Shared by trace / atrace: collect stream updates / values, record nodes visited, final state and this graph's router labels."""

    def __init__(self, app: Any, state: Mapping, config: Mapping | None):
        self.app, self.seen, self.final, self.taken = app, Walk(), dict(state), []
        self.cfg = dict(config) if config else None
        # the default async checkpointing: under load, reading next right after interrupt returns the old one (seen in full test runs)
        self.kw = {"stream_mode": ["updates", "values"], "durability": "sync" if self.cfg and app.checkpointer else None}

    def wants_next(self, mode: str, chunk: Any) -> bool:
        return mode == "updates" and "__interrupt__" in chunk and bool(self.cfg and self.app.checkpointer)

    def feed(self, mode: str, chunk: Any, nxt: Iterable[str] = ()) -> None:
        if mode != "updates":
            self.final = dict(chunk)
            return
        self.seen.extend(n for n in nxt if n not in chunk)   # node stopped by interrupt (no update; taken from checkpoint next)
        self.seen.extend(chunk.keys())

    def result(self) -> tuple[dict, Walk]:
        self.seen.labels = [(src, label) for g, src, label in self.taken if g is self.app.builder]
        return self.final, self.seen


def trace(app: Any, state: Mapping, config: Mapping | None = None, *, resume: Any = _NOTHING) -> tuple[dict, Walk]:
    """Run once, return (final state, nodes visited in order). On interrupt stop there: record the stopped node first (it produced no update,
    stream only has `__interrupt__`, taken from the checkpoint's next), then `__interrupt__`.
    resume=… = continue from the interrupt the config thread stopped at (test the post-decision half; pass state {}).
    Runs the graph only once (nodes have side effects, never rerun to get the final state). Conditional labels taken are in `.labels` (for missing_edges).
    Graphs with async routers / nodes use `await atrace(...)`."""
    t = _Trace(app, state, config)
    tok = _TAKEN.set(t.taken)
    inp = Command(resume=resume) if resume is not _NOTHING else dict(state)
    try:
        for mode, chunk in app.stream(inp, t.cfg, **t.kw):
            t.feed(mode, chunk, app.get_state(t.cfg).next if t.wants_next(mode, chunk) else ())
    finally:
        _TAKEN.reset(tok)
    return t.result()


async def atrace(app: Any, state: Mapping, config: Mapping | None = None) -> tuple[dict, Walk]:
    """Async `trace` (`astream`; for graphs with async routers / nodes)."""
    t = _Trace(app, state, config)
    tok = _TAKEN.set(t.taken)
    try:
        async for mode, chunk in app.astream(dict(state), t.cfg, **t.kw):
            t.feed(mode, chunk, (await app.aget_state(t.cfg)).next if t.wants_next(mode, chunk) else ())
    finally:
        _TAKEN.reset(tok)
    return t.result()


def missing_edges(app: Any, paths: Iterable[list[str]]) -> list[tuple[str, str]]:
    """Given node sequences from several `trace` runs, return conditional edges none took [(from, to)] (test coverage reconciliation).
    When several labels from one source go to the same destination, reconcile by label (merging by (from, to) would report full coverage after testing one label):
    such edges only count via `trace`'s `.labels`; a hand-written sequence can't prove which label was taken; uncovered ones are reported as (from, "to [label]").
    Pass the `Walk` from `trace` as is: slices / list(p) copies are plain lists without labels (all such edges reported uncovered)."""
    walked, labels = set(), set()
    for p in paths:
        steps = [n for n in p if n != "__interrupt__"]
        tail = [] if "__interrupt__" in p else [END]     # stopped at an interrupt, did not reach END
        walked |= set(zip([START, *steps], [*steps, *tail]))
        labels |= set(getattr(p, "labels", ()))
    out = []
    for src, br in app.builder.branches.items():
        for spec in br.values():
            ends = spec.ends or {}
            for label, dst in ends.items():
                if sum(d == dst for d in ends.values()) == 1:
                    if (src, dst) not in walked:
                        out.append((src, dst))
                elif (src, label) not in labels:
                    out.append((src, f"{dst} [{label}]"))
    return sorted(set(out))
