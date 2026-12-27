# -*- coding: utf-8 -*-
"""Worker pool: one scheduler thread does insert + claim + lease renewal + reclaim, N ordinary worker threads + 1 that takes only urgent ones (confirm / cancel / button taps
don't wait for slow questions to free a slot). Only one thing in progress per conversation at a time (message batches and button jobs counted together).

Each of the three kinds of thread has its job: the receiving callback thread only writes local disk + memory (⛔ touching the DB); "busy or not / superseded by a new message / may it commit" is all
decided in memory (same idea as `burst.Burst`), `gate` only guards memory, ⛔ no network requests while holding it; only the scheduler and worker threads access the DB.
One channel is consumed by one process only. Outlets and handlers are given by the caller (`Handlers`); this module knows nothing about Feishu."""
from __future__ import annotations

import os
import queue
import socket
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..core import turnlock
from .envelope import URGENT, Cfg, Envelope
from .flow import BatchFlow
from .spool import Spool
from .store import BadRecord, Unreachable

MAINTAIN_S = 5.0          # how often to check reclaim, expiry, backlog
PRUNE_S = 3600.0
IDLE_WAIT_S = 5.0         # scheduler sleep when idle (enqueue / wrap-up / NOTIFY wake it early)
ALERT_EVERY_S = 3600.0
SPOOL_NOTICE_S = 30.0     # buffer not inserted for longer than this: tell the sender
CLOSED_KEEP = 2000        # recently wrapped-up message ids remembered (redeliveries recognised at once)
FROM_SPOOL, FROM_DB = -10**6, -10**12     # arrival sequence of messages present before start (earlier than any newly received)


class Abandoned(RuntimeError):
    """This batch no longer belongs to this thread (abandoned on timeout / claim lost): ⛔ send anything more."""


@dataclass
class Batch:
    rows: list
    cancel: threading.Event = field(default_factory=threading.Event)    # tell the outlet not to send (superseded / abandoned)
    superseded: bool = False     # superseded by a new message in the same topic: put back to re-batch
    sealed: bool = False         # action already committed / a confirm word queued behind: later messages can't supersede it
    lost: bool = False           # abandoned on timeout / claim lost
    closed: bool = False         # already at wrap-up
    replied: bool = False        # a reply has been sent
    damaged: bool = False        # original not preserved locally, only the masked version in the DB
    seq: int = 0                 # arrival sequence of the batch's last message
    replayed: bool = False       # received before start, or attempted once and unfinished

    @property
    def id(self) -> int:
        return self.rows[0]["batch"]

    @property
    def ids(self) -> list[int]:
        return [r["id"] for r in self.rows]

    @property
    def sources(self) -> list[str]:
        return [r["source_msg_id"] for r in self.rows]

    @property
    def lane(self) -> str:
        return self.rows[0]["lane"]

    @property
    def head(self) -> dict:
        return self.rows[0]

    @property
    def solo(self) -> bool:
        return any(r["solo"] for r in self.rows)

    @property
    def frozen(self) -> bool:
        return any(r.get("frozen") for r in self.rows)

    @property
    def urgent(self) -> bool:
        return min(r["priority"] for r in self.rows) == URGENT

    @property
    def attempts(self) -> int:
        return max(r["attempts"] for r in self.rows)

    @property
    def sends(self) -> int:
        return sum(r["sends"] for r in self.rows)

    @property
    def envelopes(self) -> list[Envelope]:
        return [Envelope.of(r["envelope"]) for r in self.rows]


@dataclass
class Handlers:
    handle: Callable          # (Batch) -> result label; raising = retry
    interrupted: Callable     # (Batch): interrupted again after having replied
    give_up: Callable         # (Batch): attempts used up
    notice: Callable          # (Envelope): DB down, message buffered locally
    alert: Callable           # (title, body, key)
    expired: Callable = lambda batch: None     # (Batch): queued too long, dropped
    damaged: Callable = lambda batch: None     # (Batch): original lost, dropped


@dataclass
class _Msg:
    """A message in memory not wrapped up yet."""
    lane: str
    person: str
    private: bool
    solo: bool
    seq: int


@dataclass
class _Job:
    fn: Callable
    lanes: tuple = ()
    exclusive: bool = False


@dataclass(eq=False)
class _Work:
    run: Callable
    lanes: tuple = ()
    urgent: bool = False
    exclusive: bool = False
    batch: Batch | None = None   # button jobs / startup recovery have no batch
    released: bool = False       # session key given up early on timeout abandonment, ⛔ don't decrement again at wrap-up
    ident: int | None = None     # thread running it
    started: float | None = None     # when it got the processing lock and started (waiting for the lock doesn't count toward timeout)


def mem_available_mb() -> float:
    """Linux reads MemAvailable; unreadable (macOS) counts as enough."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        pass
    return float("inf")


def dead_owner(owner: str) -> bool:
    """The claimer is a process on this machine that no longer exists → no need to wait for lease expiry. Other machines / can't tell → False."""
    host, _, rest = (owner or "").partition(":")
    pid = rest.partition(":")[0]
    if host != socket.gethostname() or not pid.isdigit():
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except (PermissionError, OSError):
        return False
    return False


def mask_credentials(value):
    """⛔ No raw credentials in bodies stored in the DB (the original stays local). Over-mask rather than under: the handler gets the original."""
    from ..adapters.graphpg import SECRET_VALUE_RES
    from ..agents.high import scrub_for_cloud
    if isinstance(value, str):
        out = scrub_for_cloud(value)
        for rx in SECRET_VALUE_RES:
            out = rx.sub("<打码>", out)
        return out
    if isinstance(value, dict):
        return {k: mask_credentials(v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_credentials(v) for v in value]
    return value


def _by_lane(channel_rows: list[dict]) -> list[Batch]:
    groups: dict[str, list[dict]] = {}
    for row in channel_rows:
        groups.setdefault(row["lane"], []).append(row)
    return [Batch([{**r, "batch": rows[0]["id"]} for r in rows]) for rows in groups.values()]


class Pool:
    def __init__(self, store, channel: str, cfg: Cfg, handlers: Handlers, spool: Spool, *,
                 mem_fn: Callable[[], float] = mem_available_mb, clock: Callable[[], float] = time.monotonic,
                 owner: str | None = None, mask: Callable = mask_credentials):
        self.store, self.channel, self.cfg, self.h, self.spool = store, channel, cfg, handlers, spool
        self.mem_fn, self.clock, self.mask = mem_fn, clock, mask
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.gate = threading.RLock()          # guards memory only; card claims happen inside it (no same-topic message can slip in before the claim)
        self.flow = BatchFlow(self)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._jobs: list[_Job] = []
        self._running: dict[int, _Work] = {}              # batch id → batch in progress
        self._active: set[_Work] = set()                  # currently running (batches and in-memory urgent ones)
        self._lanes: dict[str, int] = {}
        self._exclusive = 0
        self._idle = {False: cfg.workers, True: 1}        # urgent -> free slots
        self._queues: dict[bool, queue.Queue] = {False: queue.Queue(), True: queue.Queue()}
        self._threads: list[threading.Thread] = []
        self._next_maintain = self._next_beat = self._next_prune = 0.0
        self._alerted: dict[str, float] = {}
        self._spooled_since: float | None = None
        self._noticed: set[str] = set()
        self._open: dict[str, _Msg] = {}                  # source message id → message not wrapped up
        self._closed: OrderedDict[str, None] = OrderedDict()
        self._private_last: dict[str, int] = {}           # person → arrival sequence of their last direct message
        self._last_seq = 0
        self._flushed = 0                                  # this sequence and earlier are already in the DB
        self._loaded = False                               # whether unfinished DB rows are loaded into memory
        self._load_spool()

    # ---------------- in-memory bookkeeping ----------------

    def _remember(self, source: str, lane: str, person: str, private: bool, solo: bool, seq: int) -> _Msg:
        msg = self._open.get(source)
        if msg is None:
            msg = self._open[source] = _Msg(lane, person, private, solo, seq)
            if private and person:
                self._private_last[person] = max(self._private_last.get(person, seq), seq)
        return msg

    def _forget(self, sources) -> None:
        """Call inside gate: these messages are wrapped up."""
        for source in sources:
            self._open.pop(source, None)
            self._closed[source] = None
            self.spool.drop(source)
        while len(self._closed) > CLOSED_KEEP:
            self._closed.popitem(last=False)

    def _load_spool(self) -> None:
        for n, (_, rec) in enumerate(self.spool.items()):
            try:
                if rec["op"] == "enqueue":
                    env = Envelope.of(rec["env"])
                    self._remember(env.source_msg_id, env.lane, env.person, env.private, env.solo, FROM_SPOOL + n)
                elif rec["op"] == "done":
                    for source in rec["sources"]:
                        self._open.pop(source, None)
            except (KeyError, TypeError):
                continue          # picked out at insert time

    def _affect(self, batch: Batch, msg: _Msg) -> None:
        """Call inside gate: a newer message arrived in the same topic, what to do with this batch."""
        if batch.superseded:
            return
        if msg.solo:
            batch.sealed = True
        elif not (batch.sealed or batch.solo or batch.frozen):
            batch.superseded = True
            batch.cancel.set()

    def load(self) -> bool:
        if self._loaded:
            return True
        try:
            rows = self.store.open_rows(self.channel)
        except Unreachable as e:
            print(f"msgq: {e}", flush=True)
            return False
        with self.gate:
            for r in rows:
                self._remember(r["source_msg_id"], r["lane"], r["person"], r["private"], r["solo"], FROM_DB + r["id"])
            self._loaded = True
        return True

    # ---------------- in ----------------

    def enqueue(self, env: Envelope) -> str:
        """Called by the receiving thread: only write local disk and memory → queued / dup. Raise if it can't be written (⛔ pretend it was received)."""
        with self.gate:
            source = env.source_msg_id
            if source in self._open or source in self._closed:
                return "dup"
            self.spool.put({"op": "enqueue", "env": env.doc()})
            self._last_seq += 1
            msg = self._remember(source, env.lane, env.person, env.private, env.solo, self._last_seq)
            for work in self._running.values():
                if work.batch.lane == msg.lane:
                    self._affect(work.batch, msg)
        self._wake.set()
        return "queued"

    def submit_job(self, fn: Callable, lanes: tuple = (), *, exclusive: bool = False) -> None:
        """In-memory urgent job (execution after a card button claim, startup recovery): not in the DB (each has its own on-disk recovery). exclusive = nothing else starts until it finishes."""
        with self.gate:
            self._jobs.append(_Job(fn, tuple(x for x in lanes if x), exclusive))
        self._wake.set()

    # ---------------- queries ----------------

    def busy(self, lanes=None) -> bool:
        """These sessions (None = any) still have something queued / in progress. Before old DB rows are read at start, always count as busy."""
        if isinstance(lanes, str):
            lanes = (lanes,)
        with self.gate:
            if not self._loaded:
                return True
            if lanes is None:
                return bool(self._open or self._jobs or self._lanes)
            held = set(self._lanes) | {x for j in self._jobs for x in j.lanes} | {m.lane for m in self._open.values()}
            return bool(held & set(lanes))

    def when_idle(self, lanes, fn: Callable):
        """Run fn inside the lock only when idle (card claim) → (True, fn()); busy → (False, None)."""
        with self.gate:
            if self.busy(lanes):
                return False, None
            return True, fn()

    def seal(self, batch: Batch, preview: str | None = None) -> bool:
        """Lock this batch before committing an action. If preview is given (may be empty) also require: the same person hasn't said anything in direct chat since, and the preview topic has nothing unprocessed."""
        with self.gate:
            if batch.superseded or batch.lost:
                return False
            if preview is not None:
                person = batch.head["person"]
                if batch.head["private"] and person and self._private_last.get(person, batch.seq) > batch.seq:
                    return False
                if preview and preview != batch.lane and self.busy(preview):
                    return False
            batch.sealed = True
            return True

    def sent(self, batch: Batch) -> None:
        """The outlet adapter records before sending each reply (so a reclaim doesn't redo it). Batch no longer mine → `Abandoned`, ⛔ send."""
        if batch.lost or turnlock.dead():
            raise Abandoned(f"queue rows {batch.ids} abandoned")
        batch.replied = True
        if batch.closed:
            return
        try:
            if self.store.mark_send(batch.ids, self.owner, batch.attempts):
                return
        except Unreachable as e:
            print(f"msgq: failed to record the send, recording locally first {batch.id} {e}", flush=True)
            self.spool.put({"op": "sent", "sources": batch.sources})     # if it can't be recorded it raises, and this isn't sent
            return
        batch.lost = True
        batch.cancel.set()
        raise Abandoned(f"queue rows {batch.ids} no longer belong to this thread")

    # ---------------- graph actions ----------------
    # Chinese by design: the titles / bodies passed to self._alert below are pushed to the owner

    def handle(self, batch: Batch) -> str:
        if batch.damaged:
            self._tell(self.h.damaged, batch, "lost-original notice")
            return "damaged"
        return self.h.handle(batch)

    def interrupted(self, batch: Batch) -> None:
        try:
            self.h.interrupted(batch)
        except Exception as e:  # wrap up even if it can't be said, ⛔ reclaiming over and over
            print(f"msgq: failed to send interruption notice {batch.id} {type(e).__name__}", flush=True)

    def finish(self, batch: Batch, tag: str) -> str:
        if batch.lost:
            return "lost"
        batch.closed = True
        # reply already sent and the handler didn't accept being superseded: start a new batch for the new words, ⛔ answering the answered one again
        again = batch.superseded and (tag == "superseded" or not batch.replied)
        try:
            got = self.store.complete(self.channel, batch.lane, batch.ids, self.owner, batch.attempts, tag,
                                      superseded=again)
        except Unreachable:
            if not again:          # superseded ones aren't marked done: reclaimed after lease expiry once the DB is back
                with self.gate:
                    self.spool.put({"op": "done", "sources": batch.sources, "result": tag})
                    self._forget(batch.sources)
            return "spooled"
        if got == "done":
            with self.gate:
                self._forget(batch.sources)
        return got

    def fail(self, batch: Batch, error: str) -> str:
        if batch.superseded and not batch.lost and not batch.replied:    # an error on a superseded one doesn't count: it will be re-batched anyway
            return self.finish(batch, "superseded")
        try:
            got = self.store.fail(self.channel, batch.lane, batch.ids, self.owner, batch.attempts, error,
                                  self.cfg.max_attempts)
        except Unreachable:
            return "lost"
        if got == "dead":
            with self.gate:
                self._forget(batch.sources)
        return got

    def give_up(self, batch: Batch) -> None:
        self._alert(f"dead-{batch.id}", "一条消息一直处理失败", f"试了 {self.cfg.max_attempts} 次,已放下(队列行 {batch.id})。")
        self._tell(self.h.give_up, batch, "give-up notice")

    # ---------------- scheduling ----------------

    def _tell(self, fn: Callable, arg, what: str) -> None:
        try:
            fn(arg)
        except Exception as e:
            print(f"msgq: failed to send {what} {type(e).__name__}", flush=True)

    def _alert(self, key: str, title: str, body: str) -> None:
        kind = key.split("-")[0]
        now = self.clock()
        if now - self._alerted.get(kind, float("-inf")) < ALERT_EVERY_S:
            return
        self._alerted[kind] = now
        try:
            self.h.alert(title, body, f"msgq-{self.channel}-{kind}-{int(time.time() // ALERT_EVERY_S)}")
        except Exception as e:
            print(f"msgq: failed to send alert {type(e).__name__}", flush=True)

    def _store_put(self, env: Envelope) -> None:
        doc = env.doc()
        masked = self.mask(doc)
        if masked != doc:
            self.spool.keep(env.source_msg_id, doc)
            doc = {**masked, "local": True}
        defer = 0.0
        if not env.solo and env.person and self.store.recent(self.channel, env.person) >= self.cfg.rate_per_min:
            defer = self.cfg.rate_defer_s
            self._alert("rate", "消息发得太快", f"同一个人一分钟超过 {self.cfg.rate_per_min} 条,后面的延后处理(不丢)。")
        rid, state = self.store.enqueue(env, self.cfg.quiet_s, defer, doc=doc)
        if rid is None and state in ("done", "dead"):
            with self.gate:
                self._forget([env.source_msg_id])

    def _apply(self, rec: dict) -> None:
        if rec["op"] == "enqueue":
            self._store_put(Envelope.of(rec["env"]))
            return
        if rec["op"] == "sent":
            self.store.mark_sent_sources(self.channel, rec["sources"])
            return
        self.store.mark_done_sources(self.channel, rec["sources"], rec.get("result", ""))
        with self.gate:
            self._forget(rec["sources"])

    def flush_spool(self) -> bool:
        """Insert into the DB in order (scheduler thread only) → whether all were inserted."""
        with self.gate:
            mark = self._last_seq
        for path, rec in self.spool.items():
            try:
                self._apply(rec)
            except (BadRecord, KeyError, TypeError, ValueError) as e:   # this record itself is broken: move aside for a human, ⛔ blocking later ones
                bad = path.with_suffix(".bad")
                path.replace(bad)
                env = rec.get("env")
                if isinstance(env, dict) and env.get("source_msg_id"):
                    with self.gate:
                        self._forget([env["source_msg_id"]])
                self._alert("bad", "一条消息进不了队列", f"{type(e).__name__};原件留在 {bad.name}。")
                continue
            except Exception as e:  # DB problem (down / permissions / schema): keep as is for next time
                print(f"msgq: DB insert failed {type(e).__name__}", flush=True)
                if not isinstance(e, Unreachable):
                    self._alert("flush", "消息投不进队列库", f"{type(e).__name__};消息攒在本机。")
                self._spool_notice()
                return False
            path.unlink(missing_ok=True)
        if self.spool.blocked:
            return False
        self._flushed = mark
        self._spooled_since = None
        self._noticed.clear()
        return True

    def _spool_notice(self) -> None:
        waiting = [rec for _, rec in self.spool.items() if rec["op"] == "enqueue"]
        if not waiting:
            return
        if self._spooled_since is None:
            self._spooled_since = self.clock()
        if self.clock() - self._spooled_since < SPOOL_NOTICE_S:
            return
        for rec in waiting:
            env = Envelope.of(rec["env"])
            if env.lane not in self._noticed:
                self._noticed.add(env.lane)
                self._tell(self.h.notice, env, "buffering notice")

    def _expire(self) -> None:
        rows = self.store.expire(self.channel, self.cfg.stale_s)
        if not rows:
            return
        with self.gate:
            self._forget([r["source_msg_id"] for r in rows])
        self._alert("stale", "有消息排太久没处理", f"{len(rows)} 条收到超过 {self.cfg.stale_s / 3600:g} 小时还没处理,已放下。")
        for batch in _by_lane(rows):
            self._tell(self.h.expired, batch, "expiry notice")

    def beat(self) -> None:
        """Abandon timed-out ones + renew leases of ones in progress."""
        now = self.clock()
        if now < self._next_beat:
            return
        self._next_beat = now + self.cfg.lease_s / 3
        with self.gate:
            stuck = [self._abandon(w) for w in list(self._active)
                     if not w.released and now - w.started >= self.cfg.hard_timeout_s]
            alive = list(self._running)
        for batch in stuck:
            if batch is None:
                self._alert("stuck-job", "一个按钮操作卡住",
                            f"跑了超过 {self.cfg.hard_timeout_s / 60:.0f} 分钟,已让出它占的话题;结果要自己核对。")
                continue
            self._alert(f"stuck-{batch.id}", "一条消息处理卡住",
                        f"跑了超过 {self.cfg.hard_timeout_s / 60:.0f} 分钟,已停掉它的回复并放回队列(队列行 {batch.id})。")
            if self.fail(batch, "hard-timeout") == "dead":
                self.give_up(batch)
        try:
            self.store.heartbeat(self.owner, alive, self.cfg.lease_s)
        except Unreachable as e:
            print(f"msgq: lease renewal failed {e}", flush=True)

    def sweep(self) -> None:
        """Reclaim orphans, drop expired ones, check backlog, purge old rows."""
        now = self.clock()
        if now < self._next_maintain:
            return
        self._next_maintain = now + MAINTAIN_S
        _, dead = self.store.reap(self.channel, self.cfg.max_attempts, dead_owner)
        for batch in _by_lane(dead):
            with self.gate:
                self._forget(batch.sources)
            self.give_up(batch)
        self._expire()
        s = self.store.stats(self.channel)
        if s["queued"] > self.cfg.backlog_n or s["oldest_s"] > self.cfg.backlog_age_s:
            self._alert("backlog", "消息队列积压",
                        f"排队 {s['queued']} 条,最老的等了 {s['oldest_s'] / 60:.0f} 分钟,在办 {s['running']} 条。")
        if now >= self._next_prune:
            self._next_prune = now + PRUNE_S
            self.store.prune(self.cfg.keep_done_days)

    def _abandon(self, work: _Work) -> Batch | None:
        """Timeout (inside gate): void its reply, give up the session key, take back the processing lock; the stuck thread can't be reclaimed and keeps a slot."""
        batch = work.batch
        if batch is not None:
            batch.lost = True
            batch.cancel.set()
            self._running.pop(batch.id, None)
        self._release(work)
        turnlock.revoke(work.ident)
        return batch

    def _release(self, work: _Work) -> None:
        """Call inside gate: give up the session key and exclusivity (only once)."""
        if work.released:
            return
        work.released = True
        self._exclusive -= work.exclusive
        for lane in work.lanes:
            self._lanes[lane] -= 1
            if not self._lanes[lane]:
                del self._lanes[lane]

    def _start(self, work: _Work) -> None:
        """Call inside gate: take a slot and the session key, hand to a worker thread."""
        self._idle[work.urgent] -= 1
        self._exclusive += work.exclusive
        for lane in work.lanes:
            self._lanes[lane] = self._lanes.get(lane, 0) + 1
        self._queues[work.urgent].put(work)

    def _take_job(self) -> _Work | None:
        for i, job in enumerate(self._jobs):
            if job.exclusive and (self._running or self._busy_workers()):
                return None
            if any(x in self._lanes for x in job.lanes):
                continue
            urgent = self._idle[True] > 0
            if not urgent and self._idle[False] <= 0:
                return None
            del self._jobs[i]
            return _Work(job.fn, job.lanes, urgent, job.exclusive)
        return None

    def _busy_workers(self) -> int:
        return self.cfg.workers + 1 - self._idle[False] - self._idle[True]

    def _admit(self, rows: list) -> Batch:
        """Call inside gate: claimed rows → batch; re-judge here new messages that arrived during the claim."""
        damaged = False
        for r in rows:
            if r["envelope"].get("local"):
                full = self.spool.recall(r["source_msg_id"])
                damaged = damaged or full is None
                r["envelope"] = full or r["envelope"]
            self._remember(r["source_msg_id"], r["lane"], r["person"], r["private"], r["solo"], FROM_DB + r["id"])
        batch = Batch(rows, damaged=damaged)
        seqs = [self._open[s].seq for s in batch.sources]
        batch.seq = max(seqs)
        batch.replayed = batch.attempts > 1 or min(seqs) < 0
        mine = set(batch.sources)
        later = sorted((m.seq, s) for s, m in self._open.items()
                       if m.lane == batch.lane and m.seq > self._flushed and s not in mine)
        for _, source in later:
            self._affect(batch, self._open[source])
        return batch

    def _take_batch(self) -> bool:
        with self.gate:
            normal = self._idle[False] > 0
            if normal and self._busy_workers() and self.mem_fn() < self.cfg.min_free_mb:
                normal = False
            if not normal and self._idle[True] <= 0:
                return False
            skip = tuple(set(self._lanes) | {x for j in self._jobs for x in j.lanes})
        self._expire()
        rows = self.store.claim(self.channel, self.owner, self.cfg.lease_s, skip=skip,
                                max_priority=2 if normal else URGENT,
                                person_cap=max(2, self.cfg.workers - 1))
        if not rows:
            return False
        with self.gate:
            batch = self._admit(rows)

            def run():
                try:
                    self.flow.run(batch)
                finally:
                    with self.gate:
                        if self._running.get(batch.id) is work:
                            del self._running[batch.id]
            # with only the urgent slot free, what gets claimed (the queue head may be what accumulated before a confirm word) also goes to the urgent thread
            work = _Work(run, (batch.lane,), not normal or (batch.urgent and self._idle[True] > 0), batch=batch)
            self._running[batch.id] = work
            self._start(work)
        return True

    def dispatch(self) -> int:
        """Insert (regardless of free slots), then claim until no free slot / no work → number dispatched. In-memory urgent jobs don't need the DB."""
        ready = self.load()
        if ready:
            ready = self.flush_spool()
        else:
            self._spool_notice()
        n = 0
        while True:
            with self.gate:
                if self._exclusive or (self._idle[False] <= 0 and self._idle[True] <= 0):
                    break
                job = self._take_job()
                if job is not None:
                    self._start(job)
                    n += 1
                    continue
                if any(j.exclusive for j in self._jobs):
                    break
            if not ready:
                break
            try:
                ready = self.flush_spool()
                if not ready or not self._take_batch():
                    break
            except Unreachable as e:
                print(f"msgq: {e}", flush=True)
                break
            n += 1
        return n

    def _execute(self, work: _Work) -> None:
        work.ident = threading.get_ident()
        try:
            with turnlock.hold():
                with self.gate:
                    work.started = self.clock()
                    self._active.add(work)
                work.run()
        except Exception as e:  # one failing item doesn't take down the worker thread
            print(f"msgq: task error {type(e).__name__}: {str(e)[:200]}", flush=True)
        finally:
            with self.gate:
                self._active.discard(work)
                self._idle[work.urgent] += 1
                self._release(work)
            self._wake.set()

    def _worker(self, urgent: bool) -> None:
        q = self._queues[urgent]
        while not self._stop.is_set():
            try:
                work = q.get(timeout=0.5)
            except queue.Empty:
                continue
            self._execute(work)

    def step(self) -> float:
        """One scheduler round → how many seconds to sleep at most."""
        wait = IDLE_WAIT_S
        try:
            self.beat()
            self.dispatch()
            if not self._loaded or self.spool.pending():
                wait = 1.0
            else:
                self.sweep()
                due = self.store.next_due(self.channel)
                if due is not None:
                    wait = min(wait, due + 0.05)
        except Unreachable as e:
            print(f"msgq: {e}", flush=True)
            wait = 3.0
        except Exception as e:  # scheduler thread dying = the whole bot goes mute
            print(f"msgq: scheduler error {type(e).__name__}: {str(e)[:200]}", flush=True)
            wait = 3.0
        return wait

    def _dispatcher(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            self._wake.wait(self.step())

    def _listen(self, connect: Callable) -> None:
        """Woken by NOTIFY when another process enqueues; reconnect on drop, the scheduler's timed round covers meanwhile."""
        from .store import NOTIFY
        while not self._stop.is_set():
            try:
                with connect() as conn:
                    conn.execute(f"LISTEN {NOTIFY}")
                    while not self._stop.is_set():
                        for _ in conn.notifies(timeout=2.0, stop_after=1):
                            self._wake.set()
            except Exception as e:
                print(f"msgq: LISTEN dropped {type(e).__name__}", flush=True)
                self._stop.wait(5.0)

    def start(self, connect: Callable | None = None) -> None:
        specs = [(self._dispatcher, ())] + [(self._worker, (False,))] * self.cfg.workers + [(self._worker, (True,))]
        if connect is not None:
            specs.append((self._listen, (connect,)))
        for i, (fn, args) in enumerate(specs):
            t = threading.Thread(target=fn, args=args, daemon=True, name=f"msgq-{i}")
            t.start()
            self._threads.append(t)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout)
        self._threads = []
