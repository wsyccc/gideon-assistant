# -*- coding: utf-8 -*-
"""Unified message intake queue: real SQL on a throwaway local PG from tests/pgtmp.py (⛔ never the real NAS), fake handlers.

Covers: order within a thread / parallel across threads / slow requests not blocking others / confirmations jumping the queue / crash recovery without double replies / duplicates handled once /
PG outage buffering and redelivery / batching after being superseded mid-processing / timeouts releasing the session / card jobs and messages mutually exclusive per session."""
from __future__ import annotations

import dataclasses
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.core import turnlock
from gideon.dev import backlogdb as BD
from gideon.msgq import store as ST
from gideon.msgq.envelope import NORMAL, URGENT, Cfg, Envelope, load_cfg
from gideon.msgq.flow import BatchFlow
from gideon.msgq.pool import Abandoned, Batch, Handlers, Pool, _Work, dead_owner
from gideon.msgq.spool import Spool

ROOT = Path(__file__).resolve().parents[1]
CH = "feishu:elsa"
FAST = Cfg(bots=("elsa",), workers=2, quiet_s=0.15, lease_s=30, max_attempts=3, rate_per_min=1000)


@pytest.fixture
def connect(pgdb):
    import psycopg
    from psycopg.rows import dict_row
    cluster, db = pgdb
    assert cluster.bin is not None, "needs local PG binaries: a temporary PG in docker has no local socket for psycopg"
    BD.migrate(cluster.pg("gideon_admin", db), execute=True)

    def make():
        return psycopg.connect(host=cluster.dir, dbname=db, user="gideon_rw", autocommit=True, row_factory=dict_row)
    return make


class Gate:
    """Fake handler: records start / end order; a body with slow waits to be released (yielding the processing lock meanwhile, like the real bot waiting on the model)."""

    def __init__(self):
        self.log: list = []
        self.release = threading.Event()
        self.interrupted: list = []
        self.gave_up: list = []
        self.notices: list = []
        self.alerts: list = []
        self.active: dict = {}
        self.overlap: list = []
        self.boom: set = set()

    def handle(self, batch):
        texts = [e.text for e in batch.envelopes]
        lane = batch.lane
        if self.active.get(lane):
            self.overlap.append(lane)
        self.active[lane] = True
        self.log.append(("start", lane, tuple(texts)))
        try:
            if any(t in self.boom for t in texts):
                raise RuntimeError("boom")
            if any("slow" in t for t in texts):
                with turnlock.released():
                    assert self.release.wait(10)
            return "superseded" if batch.cancel.is_set() else "ok"
        finally:
            self.active[lane] = False
            self.log.append(("end", lane, tuple(texts)))

    def handlers(self):
        return Handlers(handle=self.handle, interrupted=self.interrupted.append, give_up=self.gave_up.append,
                        notice=self.notices.append, alert=lambda *a: self.alerts.append(a))

    def starts(self):
        return [x[2] for x in self.log if x[0] == "start"]

    def ended(self, text):
        return any(x[0] == "end" and text in x[2] for x in self.log)


def env(mid, text, lane="t1", *, solo=False, urgent=False, person="ou_w", private=True, channel=CH):
    return Envelope(source="feishu", channel=channel, source_msg_id=mid, lane=lane, sender=lane, person=person,
                    text=text, solo=solo, private=private, priority=URGENT if urgent else NORMAL, payload={"text": text})


def until(cond, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def mk(connect, tmp_path):
    pools = []

    def make(gate, cfg=FAST, *, start=True, conn=None, owner=None):
        p = Pool(ST.PgStore(conn or connect), CH, cfg, gate.handlers(), Spool(tmp_path / "spool"), owner=owner)
        pools.append((p, gate))
        if start:
            p.start(conn or connect)
        return p
    yield make
    for p, g in pools:
        g.release.set()
        p.stop()


def rows(connect, cols="source_msg_id, state, result"):
    with connect() as c:
        return c.execute(f"SELECT {cols} FROM gideon.msg_queue ORDER BY id").fetchall()


def test_duplicate_source_message_handled_once(mk, connect):
    # Red if: the same source message id delivered twice is processed twice
    g = Gate()
    p = mk(g)
    assert p.enqueue(env("m1", "hi")) == "queued"
    assert p.enqueue(env("m1", "hi")) == "dup"
    assert until(lambda: g.ended("hi"))
    assert p.enqueue(env("m1", "hi")) == "dup"          # a redelivery after processing (body already deleted) is still recognised
    time.sleep(0.4)
    assert g.starts() == [("hi",)]
    assert [(r["state"], r["result"]) for r in rows(connect)] == [("done", "ok")]
    assert rows(connect, "envelope")[0]["envelope"].get("payload") is None      # body deleted on close


def test_same_lane_runs_in_order_never_concurrent(mk):
    # Red if: two batches of one thread run in parallel, or out of order
    g = Gate()
    p = mk(g)
    for i, t in enumerate(("slow-1", "2", "3")):
        p.enqueue(env(f"m{i}", t, solo=True))
    assert until(lambda: g.starts() == [("slow-1",)])
    time.sleep(0.4)
    assert g.starts() == [("slow-1",)]                  # head not finished, the next ones do not start
    g.release.set()
    assert until(lambda: g.ended("3"))
    assert g.starts() == [("slow-1",), ("2",), ("3",)] and not g.overlap


def test_slow_lane_does_not_block_other_lanes(mk):
    # Red if: a slow question blocks other threads (only one worker, or the processing lock is not yielded while waiting on the model)
    g = Gate()
    p = mk(g)
    p.enqueue(env("m1", "slow question", "t1"))
    assert until(lambda: len(g.starts()) == 1)
    p.enqueue(env("m2", "quick question", "t2"))
    assert until(lambda: g.ended("quick question"))
    assert not g.ended("slow question")
    g.release.set()
    assert until(lambda: g.ended("slow question"))


def test_confirm_jumps_queue_when_workers_busy(mk):
    # Red if: with ordinary workers full, "做" has to wait for the slow question to free a slot
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=1, quiet_s=0.1, rate_per_min=1000))
    p.enqueue(env("m1", "slow", "t1"))
    assert until(lambda: len(g.starts()) == 1)
    p.enqueue(env("m2", "normal", "t2"))
    p.enqueue(env("m3", "做", "t3", solo=True, urgent=True))
    assert until(lambda: g.ended("做"))
    assert not g.ended("normal")                        # the ordinary one is still queued
    g.release.set()
    assert until(lambda: g.ended("normal"))


def test_quiet_window_merges_followups_into_one_batch(mk):
    # Red if: messages sent in a burst are each answered separately
    g = Gate()
    p = mk(g)
    p.enqueue(env("m1", "a"))
    p.enqueue(env("m2", "b"))
    assert until(lambda: g.ended("b"))
    assert g.starts() == [("a", "b")]


def test_new_message_supersedes_running_batch_and_reruns_merged(mk, connect):
    # Red if: an addition arrives while generating and the old draft still goes out (cancel not set), or the addition is answered on its own
    g = Gate()
    p = mk(g)
    p.enqueue(env("m1", "slow draft"))
    assert until(lambda: len(g.starts()) == 1)
    p.enqueue(env("m2", "change it"))
    g.release.set()
    assert until(lambda: g.ended("change it"))
    assert g.starts() == [("slow draft",), ("slow draft", "change it")]
    assert until(lambda: [r["state"] for r in rows(connect)] == ["done", "done"])
    assert [r["attempts"] for r in rows(connect, "attempts")] == [1, 1]       # the superseded attempt does not count as a retry


def test_confirm_is_a_barrier_and_cannot_be_superseded(mk):
    # Red if: talk after "做" is merged into the draft revision (confirm word not recognised), or goes ahead of earlier pending talk
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=5, rate_per_min=1000))
    p.enqueue(env("m1", "edit first"))
    p.enqueue(env("m2", "做", solo=True, urgent=True))
    p.enqueue(env("m3", "after"))
    assert until(lambda: g.ended("做"))
    assert g.starts() == [("edit first",), ("做",)]      # the pending one is finalised and delivered at once; the later ones still in the quiet window


def test_crash_after_reply_does_not_reprocess(mk, connect):
    # Red if: the process dies after replying and before recording done, and replies again after reclaim
    st = ST.PgStore(connect)
    st.enqueue(env("m1", "answered"), 0)
    st.enqueue(env("m2", "not yet", "t2"), 0)
    dead = f"{socket.gethostname()}:{_dead_pid()}:x"
    assert [r["source_msg_id"] for r in st.claim(CH, dead, 300)] == ["m1"]
    assert st.mark_send([1], dead, 1)
    assert [r["source_msg_id"] for r in st.claim(CH, dead, 300)] == ["m2"]
    g = Gate()
    mk(g)
    assert until(lambda: g.interrupted and g.ended("not yet"))
    assert g.starts() == [("not yet",)]                  # already replied: only say it was interrupted; not replied: redo
    assert [b.envelopes[0].source_msg_id for b in g.interrupted] == ["m1"]
    assert until(lambda: [r["result"] for r in rows(connect)] == ["interrupted", "ok"])


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_dead_owner_only_same_host():
    # Red if: a batch claimed by another machine / a live process is grabbed at once
    me = socket.gethostname()
    assert dead_owner(f"{me}:{_dead_pid()}:a")
    import os
    assert not dead_owner(f"{me}:{os.getpid()}:a")
    assert not dead_owner(f"other-host:{_dead_pid()}:a") and not dead_owner("garbage")


def test_expired_lease_is_reclaimed_and_old_claimer_cannot_close(mk, connect):
    # Red if: nobody reclaims after lease expiry; or the old claimant's close overwrites the new claim
    st = ST.PgStore(connect)
    st.enqueue(env("m1", "x"), 0)
    st.claim(CH, "otherhost:1:a", 0.01)
    time.sleep(0.05)
    back, gone = st.reap(CH, 3, lambda o: False)
    assert (back, gone) == (1, [])
    assert st.complete(CH, "t1", [1], "otherhost:1:a", 1, "late") == "lost"
    assert [r["state"] for r in rows(connect)] == ["queued"]


def test_failing_batch_retries_then_gives_up(mk, connect):
    # Red if: a handler error drops the message, or retries forever
    g = Gate()
    g.boom = {"bad"}
    st = ST.PgStore(connect)
    p = mk(g, Cfg(bots=("elsa",), workers=1, quiet_s=0.05, max_attempts=2, rate_per_min=1000), start=False)
    p.enqueue(env("m1", "bad"))
    real_fail = st.fail
    p.store.fail = lambda *a: real_fail(*a, backoff_s=0.05)
    p.start()
    assert until(lambda: g.gave_up)
    assert len(g.starts()) == 2 and [r["state"] for r in rows(connect)] == ["dead"]
    assert g.alerts and "失败" in g.alerts[0][0]


def test_pg_down_spools_then_redelivers_once(mk, connect, tmp_path):
    # Red if: with the DB down messages are lost, delivered twice after recovery, or reordered
    import psycopg
    up = threading.Event()

    def flaky():
        if not up.is_set():
            raise psycopg.OperationalError("down")
        return connect()
    g = Gate()
    p = mk(g, conn=flaky)
    assert p.enqueue(env("m1", "first", solo=True)) == "queued"
    assert p.enqueue(env("m2", "second", solo=True)) == "queued"
    assert p.enqueue(env("m1", "first", solo=True)) == "dup"
    assert p.busy("t1") and p.busy("t9")                 # old DB state not yet read: treat everything as busy
    assert (tmp_path / "spool").stat().st_mode & 0o777 == 0o700
    time.sleep(0.3)
    assert g.starts() == []
    up.set()
    assert until(lambda: g.ended("second"))
    time.sleep(0.3)
    assert g.starts() == [("first",), ("second",)] and not p.spool.pending()


def test_enqueue_never_touches_the_database(tmp_path):
    # Red if: the message callback thread connects to the DB (a stuck DB misses Feishu's 3s reply deadline and blocks every later message)
    def hang():
        raise AssertionError("callback thread touched the DB")
    g = Gate()
    p = Pool(ST.PgStore(hang), CH, FAST, g.handlers(), Spool(tmp_path / "s"))
    assert p.enqueue(env("m1", "a")) == "queued"
    assert p.busy("t1") and p.when_idle("t1", lambda: 1) == (False, None)


def test_busy_is_answered_from_memory_once_loaded(mk, connect):
    # Red if: a card claim queries the DB; or a message only on local disk, not yet in the DB, does not count as busy
    g = Gate()
    p = mk(g, start=False)
    assert p.load()
    p.store.conn = lambda: (_ for _ in ()).throw(AssertionError("queried the DB"))
    p.enqueue(env("m1", "a"))
    assert p.busy("t1") and not p.busy("t9") and p.busy()
    assert p.when_idle("t9", lambda: 1) == (True, 1)


def test_pg_down_long_tells_sender_once_per_lane(tmp_path):
    # Red if: a long DB outage goes unreported, or gets reported every round
    def down():
        import psycopg
        raise psycopg.OperationalError("down")
    g, now = Gate(), [0.0]
    p = Pool(ST.PgStore(down), CH, FAST, g.handlers(), Spool(tmp_path / "s"), clock=lambda: now[0])
    p.enqueue(env("m1", "a"))
    p.enqueue(env("m2", "b"))
    assert not p.flush_spool() and g.notices == []
    now[0] = 60
    p.flush_spool()
    p.flush_spool()
    assert [e.source_msg_id for e in g.notices] == ["m1"]


def test_completion_during_outage_is_journaled_and_applied(mk, connect):
    # Red if: the DB is down when processing finishes and after recovery the item is redone as unprocessed
    g = Gate()
    p = mk(g, start=False)
    p.enqueue(env("m1", "a", solo=True))
    assert p.load() and p.flush_spool()
    batch = Batch(p.store.claim(CH, p.owner, 30))
    real = p.store.complete
    p.store.complete = lambda *a, **k: (_ for _ in ()).throw(ST.Unreachable("down"))
    assert p.finish(batch, "ok") == "spooled"
    assert not p.busy("t1")                              # done: cards no longer blocked by it
    p.store.complete = real
    assert p.flush_spool()
    assert [(r["state"], r["result"]) for r in rows(connect)] == [("done", "ok")]


def test_hard_timeout_releases_lane_and_mutes_stuck_batch(mk, connect, tmp_path):
    # Red if: a stuck item holds the session forever; or it can still reply when it wakes
    g = Gate()
    now = [0.0]
    st = ST.PgStore(connect)
    p = Pool(st, CH, Cfg(bots=("elsa",), workers=2, quiet_s=0.05, hard_timeout_s=100, max_attempts=1),
             g.handlers(), Spool(tmp_path / "s"), clock=lambda: now[0])
    st.enqueue(env("m1", "slow"), 0)
    assert p.dispatch() == 1
    work = next(iter(p._running.values()))
    batch = work.batch
    with p.gate:                                          # no workers started: record the start time ourselves
        work.started = 0.0
        p._active.add(work)
    now[0] = 200
    p.beat()
    assert batch.cancel.is_set() and not p._lanes and g.gave_up
    with pytest.raises(Abandoned):
        p.sent(batch)
    assert not p.seal(batch) and p.finish(batch, "late") == "lost"
    assert [r["state"] for r in rows(connect)] == ["dead"]


def test_stuck_holder_of_turnlock_does_not_freeze_everyone(mk):
    # Red if: a stuck thread holds the processing lock and other threads stay stopped after the timeout abandons it
    g = Gate()
    now = [0.0]
    stuck, unstick = threading.Event(), threading.Event()
    real = g.handle

    def handle(batch):
        if batch.envelopes[0].text == "hang":
            stuck.set()
            unstick.wait(10)                             # ⛔ yield the processing lock
            return "ok"
        return real(batch)
    g.handle = handle
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.01, hard_timeout_s=100, max_attempts=1, rate_per_min=1000),
           start=False)
    p.clock = lambda: now[0]
    p.start()
    p.enqueue(env("m1", "hang", "t1", solo=True))
    assert stuck.wait(5)
    p.enqueue(env("m2", "next", "t2", solo=True))
    time.sleep(0.3)
    assert not g.ended("next")
    now[0] = 200
    p._wake.set()
    try:
        assert until(lambda: g.ended("next"))
    finally:
        unstick.set()


def test_card_job_holds_its_lane_and_exclusive_job_goes_first(mk):
    # Red if: execution after a card claim runs in parallel with new messages of the thread; messages are processed before startup recovery finishes
    g = Gate()
    p = mk(g, start=False)
    assert p.load()
    done = threading.Event()
    order: list = []

    def recover():
        order.append("recover")

    def job():
        with turnlock.released():
            done.wait(5)
        order.append("job")
    p.submit_job(recover, exclusive=True)
    p.submit_job(job, ("t1",))
    assert p.when_idle("t1", lambda: 1) == (False, None) and p.when_idle("t2", lambda: 1) == (True, 1)
    p.enqueue(env("m1", "after-card", "t1", solo=True))
    p.start()
    assert until(lambda: order == ["recover"])
    time.sleep(0.3)
    assert g.starts() == []
    done.set()
    assert until(lambda: g.ended("after-card"))
    assert order == ["recover", "job"]


def claimed(p, *envs):
    """Enqueue, claim one batch and register it as the dispatcher thread does (no workers started)."""
    for e in envs:
        p.enqueue(e)
    assert p.load() and p.flush_spool()
    time.sleep(0.02)
    with p.gate:
        batch = p._admit(p.store.claim(CH, p.owner, 30))
        p._running[batch.id] = _Work(lambda: None, (batch.lane,), batch=batch)
    return batch


def test_seal_follows_burst_order(mk):
    # Red if: no atomic check against "new talk arrived" before committing the action; after sealing, later talk can still void and redo the committed batch
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.001, rate_per_min=1000), start=False)
    b = claimed(p, env("m1", "publish", "t1"))
    assert p.seal(b) and p.seal(b, "")
    p.enqueue(env("m2", "wait", "t1"))
    assert not b.superseded and not b.cancel.is_set()     # already sealed
    b2 = claimed(p, env("m3", "x", "t3"))
    p.enqueue(env("m4", "more", "t3"))
    assert b2.superseded and b2.cancel.is_set() and not p.seal(b2) and not p.seal(b2, "")


def test_seal_preview_sees_later_private_words_and_busy_preview_topic(mk):
    # Red if: he spoke again in the DM / the preview thread has unprocessed talk, and publishing still goes ahead
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.001, rate_per_min=1000), start=False)
    b = claimed(p, env("m1", "发吧", "t1", person="ou_a"))
    p.enqueue(env("m2", "in preview", "tp", person="ou_b", private=False))
    assert not p.seal(b, "tp") and p.seal(b, "")          # preview thread busy; other people's talk is not his new talk
    p.enqueue(env("m3", "先别", "t9", person="ou_a"))
    assert not p.seal(b, "") and p.seal(b)                # later talk in the DM blocks the preview commit, not sealing this thread


def test_confirm_arriving_during_a_batch_freezes_it(mk):
    # Red if: another line after "做" voids the batch already running from before "做" and requeues it after the confirm word
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.001, rate_per_min=1000), start=False)
    b = claimed(p, env("m1", "edit", "t1"))
    p.enqueue(env("m2", "做", "t1", solo=True, urgent=True))
    p.enqueue(env("m3", "after", "t1"))
    assert b.sealed and not b.superseded


def test_message_arriving_between_flush_and_claim_is_not_missed(mk):
    # Red if: at claim time the new message is still only on local disk, the old draft goes out and the addition is answered again
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.001, rate_per_min=1000), start=False)
    p.enqueue(env("m1", "draft"))
    assert p.load() and p.flush_spool()
    time.sleep(0.02)
    p.enqueue(env("m2", "change"))                        # not yet in the DB
    with p.gate:
        b = p._admit(p.store.claim(CH, p.owner, 30))
    assert b.sources == ["m1"] and b.superseded and b.cancel.is_set()


def test_superseded_batch_that_errors_is_rerun_not_counted(mk, connect):
    # Red if: an error from a voided batch counts as a failure and a few bursts mark it dead
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.001, max_attempts=1, rate_per_min=1000), start=False)
    b = claimed(p, env("m1", "a", "t1"))
    p.enqueue(env("m2", "b", "t1"))
    assert p.fail(b, "boom") == "requeued"
    assert [(r["state"], r["attempts"]) for r in rows(connect, "state, attempts")] == [("queued", 0)]


def test_send_is_refused_once_claim_is_gone(mk, connect):
    # Red if: sending continues after the claim is lost (someone else redoes it, two replies); background replies after close are wrongly blocked
    g = Gate()
    p = mk(g, start=False)
    b = claimed(p, env("m1", "a", solo=True))
    p.sent(b)
    with connect() as c:
        c.execute("UPDATE gideon.msg_queue SET owner = 'other:1:x'")
    with pytest.raises(Abandoned):
        p.sent(b)
    done = claimed(p, env("m2", "b", "t2", solo=True))
    assert p.finish(done, "ok") == "done"
    p.sent(done)


def test_send_during_outage_is_journaled_so_it_is_not_redone(mk, connect):
    # Red if: a reply sent with the DB down is not recorded, and after a process exit the reclaim redoes and replies again
    g = Gate()
    p = mk(g, start=False)
    b = claimed(p, env("m1", "a", solo=True))
    p.store.mark_send = lambda *a: (_ for _ in ()).throw(ST.Unreachable("down"))
    p.sent(b)
    assert p.flush_spool()
    assert rows(connect, "sends")[0]["sends"] == 1


def test_answered_batch_is_not_rerun_by_a_late_message(mk, connect):
    # Red if: a reply went out, another line arrives before close -> the whole batch is redone and he gets two answers
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.001, rate_per_min=1000), start=False)
    b = claimed(p, env("m1", "q", "t1"))
    p.sent(b)
    p.enqueue(env("m2", "and also", "t1"))
    assert b.superseded and p.finish(b, "replied") == "done"
    assert p.finish(claimed(p), "ok") == "done"           # the later line is handled separately
    b2 = claimed(p, env("m3", "q", "t3"))
    p.sent(b2)                                            # only one "收到" was sent, the handler accepted being superseded
    p.enqueue(env("m4", "change", "t3"))
    assert p.finish(b2, "superseded") == "requeued"


def test_damaged_original_is_not_processed(mk, connect, tmp_path):
    # Red if: the original is lost and the mask placeholder is executed as what he said
    g = Gate()
    told: list = []
    p = mk(g, start=False)
    p.h.damaged = told.append
    p.enqueue(env("m1", "password: hunter2-Xy9"))
    assert p.load() and p.flush_spool()
    for f in (tmp_path / "spool" / "keep").glob("*.json"):
        f.unlink()
    p.start()
    assert until(lambda: told)
    assert until(lambda: [r["result"] for r in rows(connect)] == ["damaged"]) and g.starts() == []


def test_bare_tokens_are_masked_before_the_database():
    # Red if: an unlabelled GitHub token / Bearer pasted into the body reaches the NAS
    from gideon.msgq.pool import mask_credentials
    for raw in ("ghp_" + "a1B2" * 9, "Bearer " + "abcDEF123456" * 2, "github_pat_" + "x" * 30):
        assert raw.split()[-1] not in mask_credentials({"text": f"看看 {raw}"})["text"]


def test_reap_leaves_a_lease_renewed_meanwhile(connect):
    # Red if: reclaim from an old snapshot requeues a live batch that just renewed its lease (two threads on one item)
    st = ST.PgStore(connect)
    st.enqueue(env("m1", "x"), 0)
    st.claim(CH, "otherhost:1:a", 0.01)
    time.sleep(0.05)
    real = st._lock

    def renew_then_lock(c, channel, lane, wait=True):
        with connect() as other:
            other.execute("UPDATE gideon.msg_queue SET lease_until = now() + interval '1 minute'")
        return real(c, channel, lane, wait)
    st._lock = renew_then_lock
    assert st.reap(CH, 3, lambda o: False) == (0, [])


def test_requeued_batch_before_a_confirm_is_not_held_by_later_words(connect):
    # Red if: talk after "做" holds the batch before "做" with its own quiet window and the urgent one waits too
    st = ST.PgStore(connect)
    st.enqueue(env("m1", "edit"), 0)
    st.claim(CH, "o", 30)
    st.enqueue(env("m2", "做", solo=True), 0)
    st.enqueue(env("m3", "after"), 60)
    assert st.complete(CH, "t1", [1], "o", 1, "x", superseded=True) == "requeued"
    assert [r["source_msg_id"] for r in st.claim(CH, "o", 30)] == ["m1"]


def test_stuck_card_job_is_released_and_marked_dead(mk):
    # Red if: a stuck button job keeps the processing lock and all threads stop
    g = Gate()
    now = [0.0]
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.01, hard_timeout_s=100, rate_per_min=1000), start=False)
    p.clock = lambda: now[0]
    stuck, unstick, woke = threading.Event(), threading.Event(), []

    def job():
        stuck.set()
        unstick.wait(10)
        woke.append(turnlock.dead())
    p.submit_job(job, ("t1",), exclusive=True)
    p.start()
    assert stuck.wait(5)
    p.enqueue(env("m1", "next", "t2", solo=True))
    now[0] = 200
    p._wake.set()
    try:
        assert until(lambda: g.ended("next"))
        assert any("卡住" in a[0] for a in g.alerts)
    finally:
        unstick.set()
    assert until(lambda: woke == [True])


def test_old_and_reclaimed_batches_are_marked_replayed(mk, connect):
    # Red if: a "发吧" from before the restart / a half-done reclaim is executed as if just said
    st = ST.PgStore(connect)
    st.enqueue(env("m0", "before restart", "t0", solo=True), 0)
    g = Gate()
    p = mk(g, start=False)
    assert p.load()
    with p.gate:
        assert p._admit(st.claim(CH, p.owner, 30)).replayed
    fresh = claimed(p, env("m1", "new", "t1", solo=True))
    assert not fresh.replayed


def test_credentials_never_reach_the_database(mk, connect, tmp_path):
    # Red if: a password he sent reaches the NAS queue table in clear text; or the handler receives the masked one
    secret = "hunter2-Xy9"
    g = Gate()
    p = mk(g, start=False)
    p.enqueue(env("m1", f"password: {secret}"))
    assert p.load() and p.flush_spool()
    assert secret not in str(rows(connect, "envelope"))
    kept = list((tmp_path / "spool" / "keep").glob("*.json"))
    assert len(kept) == 1 and kept[0].stat().st_mode & 0o777 == 0o600
    p.start()
    assert until(lambda: g.ended(f"password: {secret}"))
    assert until(lambda: not kept[0].exists())


def test_stale_message_is_dropped_and_sender_told(mk, connect):
    # Red if: talk hours old after a DB outage ("发吧") is executed on recovery, or silently dropped
    g = Gate()
    told: list = []
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.01, stale_s=3600, rate_per_min=1000), start=False)
    p.h.expired = told.append
    p.enqueue(dataclasses.replace(env("m1", "发吧", solo=True), received=time.time() - 7200))
    p.dispatch()
    assert [(r["state"], r["result"]) for r in rows(connect)] == [("dead", "stale")]
    assert [b.sources for b in told] == [["m1"]] and g.starts() == [] and not p.busy("t1")


def test_late_completion_record_requeues_the_rest_of_the_batch(connect):
    # Red if: the backfill closes only the batch head and the other rows stay running with nobody looking
    st = ST.PgStore(connect)
    st.enqueue(env("m1", "a"), 0)
    st.enqueue(env("m2", "b"), 0)
    assert len(st.claim(CH, "h:1:a", 30)) == 2
    st.mark_done_sources(CH, ["m1"], "ok")
    assert [r["state"] for r in rows(connect)] == ["done", "queued"]


def test_spool_names_stay_ordered_when_clock_steps_back(tmp_path, monkeypatch):
    # Red if: the system clock steps back and a new record is delivered before an old one
    from gideon.msgq import spool as SP
    s = Spool(tmp_path)
    first = s.put({"op": "done", "sources": []})
    monkeypatch.setattr(SP.time, "time_ns", lambda: 1)
    assert Spool(tmp_path).put({"op": "done", "sources": []}).name > first.name


def test_rate_limit_defers_but_keeps_message(mk, connect):
    # Red if: over-rate messages are dropped, or the rate limit does not work
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=2, quiet_s=0.05, rate_per_min=2, rate_defer_s=60), start=False)
    for i in range(3):
        p.enqueue(env(f"m{i}", str(i), f"t{i}"))
    assert p.load() and p.flush_spool()
    time.sleep(0.2)
    assert p.dispatch() == 2
    assert [r["state"] for r in rows(connect)] == ["running", "running", "queued"]
    assert g.alerts and "太快" in g.alerts[0][0]


def test_one_person_cannot_take_every_worker(connect):
    # Red if: one person's several threads take all workers and another person cannot get in
    st = ST.PgStore(connect)
    for i in range(3):
        st.enqueue(env(f"a{i}", "x", f"t{i}", person="ou_a"), 0)
    st.enqueue(env("b0", "y", "tb", person="ou_b"), 0)
    got = [st.claim(CH, "o", 30, person_cap=2) for _ in range(4)]
    assert [r[0]["source_msg_id"] for r in got if r] == ["a0", "a1", "b0"]


def test_channels_are_isolated(connect):
    # Red if: the elsa process claims the system bot's messages
    st = ST.PgStore(connect)
    st.enqueue(env("m1", "x", channel="feishu:system"), 0)
    assert st.claim(CH, "o", 30) == []


def test_backlog_and_stale_alert(mk, connect):
    # Red if: nobody learns of the backlog; talk queued for half a day is treated as new
    g = Gate()
    p = mk(g, Cfg(bots=("elsa",), workers=1, quiet_s=0.01, backlog_n=1, stale_s=3600, rate_per_min=1000), start=False)
    for i in range(3):
        p.enqueue(env(f"m{i}", str(i), f"t{i}"))
    assert p.load() and p.flush_spool()
    with connect() as c:
        c.execute("UPDATE gideon.msg_queue SET created_at = now() - interval '2 hours' WHERE source_msg_id = 'm0'")
    p.sweep()
    assert [a[0] for a in g.alerts] == ["有消息排太久没处理", "消息队列积压"]
    assert rows(connect)[0]["state"] == "dead"


def test_bad_record_is_set_aside_not_blocking(mk, connect, tmp_path):
    # Red if: one message that cannot go into the DB blocks all later redelivery
    g = Gate()
    p = mk(g, start=False)
    p.enqueue(env("m1", "a\x00b"))                       # jsonb rejects NUL
    p.enqueue(env("m2", "fine", "t2"))
    assert p.load() and p.flush_spool()
    assert [r["source_msg_id"] for r in rows(connect)] == ["m2"]
    assert list((tmp_path / "spool").glob("*.bad")) and g.alerts and not p.busy("t1")


def test_flow_every_edge(tmp_path):
    # Red if: the processing graph lacks a path (interrupted / retry / give up)
    calls: list = []

    class IO:
        fail_to = "retry"

        def handle(self, b):
            if b.name == "bad":
                raise ValueError("x")
            return "ok"

        def interrupted(self, b):
            calls.append("interrupted")

        def finish(self, b, tag):
            calls.append(f"finish:{tag}")
            return "done"

        def fail(self, b, error):
            return self.fail_to

        def give_up(self, b):
            calls.append("give_up")

    class B:
        def __init__(self, name="ok", attempts=1, sends=0):
            self.name, self.attempts, self.sends, self.id = name, attempts, sends, 1
    io = IO()
    flow = BatchFlow(io)
    assert flow.run(B()) == "done"
    assert flow.run(B(attempts=2, sends=1)) == "done"
    assert flow.run(B("bad")) == "retry"
    io.fail_to = "dead"
    assert flow.run(B("bad")) == "dead"
    assert calls == ["finish:ok", "interrupted", "finish:interrupted", "give_up"]
    problem = FG.doc_problem(flow.app, ROOT / "docs/design/msg-queue.md", "msg-batch")
    assert problem is None, problem


def test_config_rejects_unknown_or_nonpositive_keys(tmp_path):
    # Red if: a misspelled config key silently uses the default
    assert load_cfg(tmp_path).bots == ()
    assert set(load_cfg(ROOT).bots) <= {"elsa", "system"}
    (tmp_path / "config").mkdir()
    for body in ('[queue]\nworker = 3\n', '[queue]\nworkers = 0\n', '[queue]\nworkers = 2.5\n',
                 '[queue]\nquiet_s = "6"\n', '[queue]\nquiet_s = inf\n', '[queue]\nbots = "elsa"\n'):
        (tmp_path / "config/msgq.toml").write_text(body)
        with pytest.raises(ValueError):
            load_cfg(tmp_path)


def test_store_alone_refuses_second_batch_in_running_lane(connect):
    # Red if: another process (without this machine's session table) can claim the next item of a thread being processed
    st = ST.PgStore(connect)
    st.enqueue(env("m1", "a", solo=True), 0)
    st.enqueue(env("m2", "b", solo=True), 0)
    assert [r["source_msg_id"] for r in st.claim(CH, "h:1:a", 30)] == ["m1"]
    assert st.claim(CH, "h:2:b", 30) == []
