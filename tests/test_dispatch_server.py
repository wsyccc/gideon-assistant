# -*- coding: utf-8 -*-
"""dispatch resident on the server: cross-host single-flight lock (gideon DB advisory lock), managed Claude accounts (NAS source of truth + cooldown/switching),
waiting without spinning when all accounts cool down, memory guard, drain, scheduled start (tick).

The cross-host lock runs against a throwaway PG from tests/pgtmp.py (never the NAS); sessions always use a fake claude; clock and sleep are injected.
"""
from __future__ import annotations

import json
import os
import time
import signal
import stat
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as C
from gideon.agents import poolclient as PC
from gideon.agents.claude import SessionAuth
from gideon.dev import backlog as B
from gideon.dev import backlogdb as BD
from gideon.dev import dblock as DL
from gideon.dev import dispatch as D
from gideon.dev import relay as R
from tests.test_dispatch import FakeGit, SID, item_file
from tests.test_dispatch import env  # noqa: F401  — fixture reuse (temp repo root + fake claude)
from tests.test_relay import SID as RSID, rec_limit, rec_user, write_session
from gideon.dev.dispatch import available_mb as REAL_AVAILABLE_MB   # grab the real function at import (conftest later pins it to None)

TOK_A, TOK_B = "sk-" "ant-oat01-AAAAAAAAAAAA", "sk-" "ant-oat01-BBBBBBBBBBBB"
T0 = 1_800_000_000.0


class Clock:
    def __init__(self, t: float = T0):
        self.t, self.slept = t, []

    def now(self) -> float:
        return self.t

    def dt(self) -> datetime:
        return datetime.fromtimestamp(self.t, timezone.utc)

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


def auth(pool, clock, toks=None) -> SessionAuth:
    """Managed accounts = tickets via a pool flow; the pool is a stateful fake (`tests/poolflowfake.py`), cooldowns follow the test clock."""
    pool.now = clock.now
    if toks is not None:
        pool.tokens = dict(toks)
    return SessionAuth(now=clock.now, allow_paid=False)


# ---------------- cross-host lock (real PG) ----------------

def lock_for(c, name, host) -> DL.DbLock:
    return DL.DbLock(BD.Pg(c.psql_argv("gideon_admin", name), env={**os.environ, "PGAPPNAME": DL.APP_PREFIX + host}))


def test_db_lock_holder_ignores_same_key_in_other_database(pgdb):
    # Red if: the holder report doesn't filter by database — another DB in the same cluster holding the same key gets named too (advisory locks are per database)
    c, name = pgdb
    other = c.new_db()
    elsewhere, mine, late = lock_for(c, other, "rusty"), lock_for(c, name, "mac"), lock_for(c, name, "server")
    try:
        assert elsewhere.acquire() is True and mine.acquire() is True
        assert late.acquire() is False and late.holder == DL.APP_PREFIX + "mac"
    finally:
        mine.release()
        elsewhere.release()
        c.drop_db(other)


def test_db_lock_is_exclusive_across_connections_and_names_holder(pgdb):
    # red if: not an advisory lock / connection not kept after acquiring (a second host also gets it) / holder not reported on failure / others still can't acquire after release
    c, name = pgdb
    mac, server = lock_for(c, name, "mac"), lock_for(c, name, "server")
    assert mac.acquire() is True and mac.alive()
    assert server.acquire() is False
    assert server.holder == DL.APP_PREFIX + "mac"
    t = time.monotonic()
    mac.release()
    assert not mac.alive() and time.monotonic() - t < 5     # exits on stdin close, not after a timeout kill
    assert server.acquire() is True
    server.release()


def test_db_lock_released_when_holder_process_dies(pgdb):
    # red if the lock is bound to something other than the connection (a table row / file) — it would never be released after the holder is killed (lid closed, crash)
    c, name = pgdb
    mac, server = lock_for(c, name, "mac"), lock_for(c, name, "server")
    assert mac.acquire()
    os.kill(mac._proc.pid, signal.SIGKILL)
    mac._proc.wait()
    assert not mac.alive()                     # dispatch checks alive() before each item: dropped -> stop the queue
    for _ in range(50):                        # PG takes a moment to notice the disconnect
        if server.acquire():
            break
    else:
        pytest.fail("holder process died but the lock is still held")
    server.release()


def test_db_lock_unreachable_raises_not_false():
    # red if an unreachable DB is treated as "held by someone" (False) or "acquired" — must be DbLockError so dispatch refuses and says it can't connect
    with pytest.raises(DL.DbLockError):
        DL.DbLock(BD.Pg(["/nonexistent/no-such-psql"])).acquire()
    with pytest.raises(DL.DbLockError, match="exited"):
        DL.DbLock(BD.Pg(["/usr/bin/false"]), timeout=5).acquire()


def test_db_lock_psql_gone_before_write_is_same_error_as_eof():
    # red if, when psql exits immediately (unreachable / rejected), the EPIPE-on-write path and the EOF-on-read path report differently —
    # that made the /usr/bin/false case flaky; a fake process that raises BrokenPipe on write reproduces it deterministically
    class Pipe:
        closed = False

        def write(self, b):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            pass

        def close(self):
            self.closed = True

    class Proc:
        stdin, stdout, stderr = Pipe(), None, None

        def wait(self, timeout=None):
            return 1

        def poll(self):
            return 1

    with pytest.raises(DL.DbLockError, match="exited"):
        DL.DbLock(BD.Pg(["psql"]), popen=lambda *a, **k: Proc()).acquire()


def test_for_root_file_mode_has_no_lock_and_db_mode_uses_backlog_transport(tmp_path, monkeypatch):
    # red if: file mode (tests / temp dirs) connects to a DB / DB mode lacks appname (holder unreported) / mac doesn't go via ssh
    assert DL.for_root(tmp_path) is None
    (tmp_path / "config").mkdir()
    (tmp_path / BD.CONFIG).write_text((C.REPO_ROOT / BD.CONFIG).read_text())
    monkeypatch.setenv(BD.STORE_ENV, "")
    mac = DL.for_root(tmp_path, host="mac")
    assert mac.pg.argv[0] == "ssh" and "PGAPPNAME=gideon-dispatch@mac" in mac.pg.argv[-1]
    srv = DL.for_root(tmp_path, host="server")
    assert srv.pg.env["PGAPPNAME"] == "gideon-dispatch@server"


# ---------------- Dispatcher uses the cross-host lock ----------------

class FakeLock:
    def __init__(self, got=True, err=None, holder="gideon-dispatch@server"):
        self.got, self.err, self.holder = got, err, holder
        self.released, self.dead = 0, False

    def acquire(self):
        if self.err:
            raise DL.DbLockError(self.err)
        return self.got

    def alive(self):
        return not self.dead

    def release(self):
        self.released += 1


def test_run_refused_when_other_host_holds_lock_or_db_unreachable(env):  # noqa: F811
    # red if it still dispatches when the cross-host lock is held / DB unreachable (two hosts at once) — never fall back to a local-only lock
    it = env.bl.add("an item", auto=True)
    for lk, words in ((FakeLock(got=False), "gideon-dispatch@server"), (FakeLock(err="connection refused"), "unreachable")):
        d = env.dispatcher(FakeGit(), xlock_factory=lambda lk=lk: lk)
        [out] = d.run(it.id)
        assert out.result == D.REFUSED and words in out.detail
    assert env.calls() == []


def test_lock_held_for_whole_queue_and_released_and_lost_lock_stops(env):  # noqa: F811
    # red if: lock not released after the run (server could never take over) / keeps dispatching after the lock connection drops
    a = env.bl.add("first", priority="P1", auto=True)
    env.bl.add("second", priority="P2", auto=True)
    lk = FakeLock()
    env.set_plan(session=True, backlog="done", item_file=item_file(env, a), marker="done")
    d = env.dispatcher(FakeGit(), xlock_factory=lambda: lk, sids=[SID, SID.replace("d", "e")])
    orig = d.dispatch_one

    def one(item_id):
        out = orig(item_id)
        lk.dead = True                         # connection drops when the first item finishes
        return out
    d.dispatch_one = one
    outs = d.run(max_items=5)
    assert [o.result for o in outs] == [D.VERIFIED, D.DEFERRED] and "connection lost" in outs[1].detail
    assert lk.released == 1


def test_propagate_blocked_deps_not_written_after_lock_dies_before_preflight_passes(env):  # noqa: F811
    # red if `_propagate_blocked_deps` (writes the DB) runs before confirming the cross-host lock is alive
    # (`_lock_problem` checks `xl.alive()`) — with the lock connection gone (maybe just taken by another host) this host would write
    # cascaded blocks from a stale view and fight the new holder. The lock drops after the first item; the dependency chain must not be
    # cascade-blocked (the second loop iteration must stop at `_lock_problem` before reaching `_propagate_blocked_deps`).
    first = env.bl.add("first", priority="P0", auto=True)
    env.bl.add("third (would be next, but the lock dropped)", priority="P1", auto=True)
    a = env.bl.add("dep chain: step 1", priority="P2", auto=True)
    b = env.bl.add("dep chain: step 2", priority="P2", auto=True, depends_on=[a.id])
    lk = FakeLock()
    env.set_plan(session=True, backlog="done", item_file=item_file(env, first), marker="done")
    d = env.dispatcher(FakeGit(), xlock_factory=lambda: lk, sids=[SID, SID.replace("d", "e")])
    orig = d.dispatch_one

    def one(item_id):
        out = orig(item_id)
        # when the first item finishes with the connection alive, a is still open (nothing to cascade in round one);
        # only afterwards (simulating events coinciding with the lock dropping) does a become blocked and the lock drop —
        # round two must stop at `_lock_problem` before writing b as blocked
        env.bl.transition(a.id, "block", "needs owner decision")
        lk.dead = True
        return out
    d.dispatch_one = one
    outs = d.run(max_items=5)
    assert [o.result for o in outs] == [D.VERIFIED, D.DEFERRED] and "connection lost" in outs[1].detail
    assert env.bl.get(b.id).status == "open"   # lock is gone: this host must not write any cascaded block


def test_propagate_blocked_deps_still_runs_when_nothing_is_selectable(env):  # noqa: F811
    # red if, when every remaining item depends on a dead item, `next_item()` returns None and the loop breaks
    # before `_propagate_blocked_deps` runs — those items would sit in open unnoticed (not blocked, so nobody watches them);
    # "nothing selectable" does not mean "nothing to cascade".
    a = env.bl.add("dep chain: step 1", priority="P0", auto=True)
    b = env.bl.add("dep chain: step 2", priority="P0", auto=True, depends_on=[a.id])
    env.bl.transition(a.id, "block", "needs owner decision")
    d = env.dispatcher(FakeGit(), xlock_factory=lambda: FakeLock())
    outs = d.run(max_items=5)
    assert outs == []                          # nothing dispatchable: not a failure, no Bark
    assert env.bl.get(b.id).status == "blocked" and a.id in env.bl.get(b.id).log[-1]["text"]

def test_low_memory_defers_without_session_park_or_bark(env):  # noqa: F811
    # red if: a session starts despite low memory / postponement treated as failure (park, consecutive-fail count, Bark) / not logged
    it = env.bl.add("an item", auto=True)
    d = env.dispatcher(FakeGit(), notify=True, mem_probe=lambda: D.MIN_FREE_MB - 1)
    [out] = d.run(max_items=3)
    assert out.result == D.DEFERRED and "free memory" in out.detail
    assert env.calls() == [] and it.id not in D.parked_ids() and env.pushed == []
    ev = (D.state_dir() / "events.jsonl").read_text()
    assert "deferred_low_memory" in ev
    d.mem_probe = lambda: D.MIN_FREE_MB          # exactly enough -> dispatch
    env.set_plan(session=True, backlog="done", item_file=item_file(env, it), marker="done")
    assert [o.result for o in d.run(max_items=1)] == [D.VERIFIED]


def test_scratch_unavailable_defers_without_session_park_or_fallback(env):
    # Red if: with the external disk unusable (not mounted / not writable / refused by the OS) a session starts anyway (falls back to the main disk) / it counts as a failure (park, consecutive failures) / no event is logged;
    # or dispatch doesn't resume after recovery
    it = env.bl.add("an item", auto=True)
    why = "外接盘 /Volumes/Models/gideon 不可用(hung:x),该轮不派;⛔ 不退回主硬盘"
    state = {"why": why}
    d = env.dispatcher(FakeGit(), notify=True, scratch_gate=lambda: state["why"])
    [out] = d.run(max_items=3)
    assert out.result == D.DEFERRED and "外接盘" in out.detail
    assert env.calls() == [] and it.id not in D.parked_ids() and env.pushed == []
    assert "deferred_scratch" in (D.state_dir() / "events.jsonl").read_text()
    state["why"] = ""
    env.set_plan(session=True, backlog="done", item_file=item_file(env, it), marker="done")
    assert [o.result for o in d.run(max_items=1)] == [D.VERIFIED]


def test_tick_does_not_spawn_queue_when_scratch_unavailable(env):
    # Red if: with the external disk unusable, tick still starts the queue process (blocking only in the queue's _preflight is too late: one process per tick)
    spawned: list = []
    env.bl.add("an item", auto=True)
    rc, msg = D.tick(3, lambda argv: spawned.append(argv) or 1,
                     env.dispatcher(FakeGit(), scratch_gate=lambda: "外接盘不可用"))
    assert rc == 0 and "外接盘" in msg and spawned == []
    assert "deferred_scratch" in (D.state_dir() / "events.jsonl").read_text()


def test_default_scratch_gate_is_noop_on_machines_without_scratch(env):
    # Red if: on a machine with no registered external disk (mac in tests) the default gate blocks dispatch / goes probing
    assert env.dispatcher(FakeGit())._scratch_problem() == ""


def test_audited_reports_new_main_disk_temp_files_with_item_id(env, monkeypatch, tmp_path):
    # Violation sample. Red if: during dispatch a gpg* temp dir / unknown state dir appears on the main disk and its path and source item aren't reported; a clean item is reported; the verification result is altered
    from gideon.dev import scratch as SC
    t, s = tmp_path / "T", tmp_path / "state"
    (s / "worktrees").mkdir(parents=True)
    t.mkdir()
    roots = {"tmp": t, "state": s, "state/worktrees": s / "worktrees"}
    monkeypatch.setattr(SC, "watch_roots", lambda env=None: roots)
    monkeypatch.setenv(SC.ROOT_ENV, str(tmp_path / "g"))
    d = env.dispatcher(FakeGit(), notify=True)
    out = D.Outcome("bl-leak", D.VERIFIED, "ok")

    def leaky():
        (t / "gpgleak1").mkdir()
        (s / "worktrees" / "bl-leak").mkdir()
        return out
    assert d._audited("bl-leak", leaky) is out                 # verification result returned unchanged
    ev = (D.state_dir() / "events.jsonl").read_text()
    assert "scratch_leak" in ev and "bl-leak" in ev and "gpgleak1" in ev
    assert any("bl-leak" in body and "gpgleak1" in body for _, body in env.pushed)
    n = len(env.pushed)
    assert d._audited("bl-clean", lambda: out) is out
    assert len(env.pushed) == n                                 # a clean item isn't pushed


def test_suite_does_not_depend_on_host_free_memory():
    # red if conftest stops pinning dispatch.available_mb -> dispatch tests without mem_probe would turn deferred depending on host memory
    assert D.Dispatcher.__dataclass_fields__["mem_probe"].default() is None


def test_available_mb_reads_meminfo_or_none(monkeypatch, tmp_path):
    # red if: reads MemFree (buff/cache dominates on the server, MemFree is a few hundred MB -> always postponed) / crashes on non-Linux
    monkeypatch.setattr(D, "available_mb", REAL_AVAILABLE_MB)      # conftest pinned it to None; test the real function here
    f = tmp_path / "meminfo"
    f.write_text("MemTotal:  3895296 kB\nMemFree:  300000 kB\nMemAvailable:  2981888 kB\n")
    real = Path
    monkeypatch.setattr(D, "Path", lambda p, *a: f if p == "/proc/meminfo" else real(p, *a))
    assert D.available_mb() == 2912
    f.unlink()
    monkeypatch.setattr(D.sys, "platform", "linux")      # macOS reads vm_stat instead; pin Linux to get "unreadable -> None"
    assert D.available_mb() is None


def test_drain_stops_queue_before_next_item_but_not_explicit_run(env):  # noqa: F811
    # red if: a drained queue still takes the next item (mac and server dispatch at once during handover) / an explicit run is blocked by the drain
    a = env.bl.add("first", priority="P1", auto=True)
    b = env.bl.add("second", priority="P2", auto=True)
    env.set_plan(session=True, backlog="done", item_file=item_file(env, a), marker="done")
    d = env.dispatcher(FakeGit(), sids=[SID, SID.replace("d", "e")])
    orig = d.dispatch_one

    def one(item_id):
        out = orig(item_id)
        D.set_drain(True, "hand over to server")       # someone drains while the current item is running
        return out
    d.dispatch_one = one
    assert [o.item for o in d.run(max_items=5)] == [a.id]
    assert D.status()["drain"].endswith("hand over to server")
    env.set_plan(session=True, backlog="done", item_file=item_file(env, b), marker="done")
    d.dispatch_one = orig
    assert [o.result for o in d.run(b.id)] == [D.VERIFIED]
    D.set_drain(False)
    assert "drain" not in D.status()


# ---------------- reload after pulling new code (drain the dispatch queue to swap code) ----------------

def test_request_reload_drains_with_sentinel_only_while_busy(monkeypatch):
    # red if request_reload doesn't drain while busy (old code would run the whole queue before reloading)
    monkeypatch.setattr(D, "running", lambda: True)
    msg = D.request_reload()
    assert "drained" in msg and D.drained()
    assert D.RELOAD_NOTE in (D.state_dir() / D.DRAIN).read_text(encoding="utf-8")


def test_request_reload_is_noop_when_queue_idle(monkeypatch):
    # red if request_reload drains a queue that isn't running (the next tick is new code anyway)
    monkeypatch.setattr(D, "running", lambda: False)
    msg = D.request_reload()
    assert "not running" in msg and not D.drained()


def test_request_reload_does_not_clobber_an_existing_manual_drain(monkeypatch):
    # red if autosync's request_reload overwrites the reason of a manual drain (handover / maintenance) with its own marker
    monkeypatch.setattr(D, "running", lambda: True)
    D.set_drain(True, "handover to server")
    D.request_reload()
    note = (D.state_dir() / D.DRAIN).read_text(encoding="utf-8")
    assert "handover to server" in note and D.RELOAD_NOTE not in note


def test_release_reload_if_idle_clears_only_our_own_sentinel_once_queue_exits(monkeypatch):
    # red if the drain stays after the queue finished its item and exited (the original incident: tick never restarts)
    monkeypatch.setattr(D, "running", lambda: True)
    D.request_reload()
    assert D.drained()
    monkeypatch.setattr(D, "running", lambda: False)      # the queue has exited by now
    D._release_reload_if_idle()
    assert not D.drained()


def test_release_reload_if_idle_leaves_manual_drain_and_still_running_drain_alone(monkeypatch):
    # a manual drain (no marker of ours) must never be auto-lifted
    monkeypatch.setattr(D, "running", lambda: False)
    D.set_drain(True, "manual drain by owner, for handover")
    D._release_reload_if_idle()
    assert D.drained()
    # never lift while still running (even with our own marker) — the current item isn't done
    D.set_drain(False)
    monkeypatch.setattr(D, "running", lambda: True)
    D.request_reload()
    D._release_reload_if_idle()
    assert D.drained()


def test_tick_auto_clears_reload_drain_once_queue_idle_and_spawns_with_fresh_process(env):  # noqa: F811
    # red if an autosync-triggered drain can't be lifted and tick keeps reporting "draining" (incident regression)
    spawned: list = []
    spawn = lambda argv: spawned.append(argv) or 4242  # noqa: E731
    D.set_drain(True, D.RELOAD_NOTE)       # the queue finished its item and exited (no real lock, running() is False)
    env.bl.add("an item", auto=True)
    rc, msg = D.tick(3, spawn, env.dispatcher(FakeGit()))
    assert rc == 0 and spawned == [["dispatch", "queue", "--max", "3"]]
    assert not D.drained()


# ---------------- managed accounts (via pool flow) ----------------

def test_session_auth_swaps_account_through_pool_on_limit(fakepool):
    # red if: on a rate limit it records a local cooldown / rotates accounts itself (bypassing the pool) / sleeps although the pool switched / when all full next_free_at isn't the pool's recovery time
    ck = Clock()
    a = auth(fakepool, ck)
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_A} and a.account == "claude_all"
    a.limited(T0 + 3600)
    assert fakepool.limits == [{"account": "claude_all", "outcome": "limited", "until": T0 + 3600, "cost_usd": None}]
    assert a.account == "claude" and a.next_free_at() == ck.now()          # pool returned a new ticket: continue at once
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_B}
    a.limited(T0 + 600)
    assert a.pick() is None and a.account == ""                           # all full: the pool gives the recovery time
    assert a.next_free_at() == T0 + 600
    ck.t = T0 + 601
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_B}


def test_session_auth_limit_without_known_reset_sends_no_time_to_pool(fakepool):
    # red if: the session has no reset time and relay reports a guessed 30 min to the pool as fact (pool cools until the wrong time)
    ck = Clock()
    a = auth(fakepool, ck)
    a.pick()
    a.limited(None)
    assert fakepool.limits[0]["until"] is None and a.account == "claude"


def test_session_auth_auth_failure_reports_to_pool_and_swaps(fakepool):
    # red if: auth failure isn't reported to the pool (bad account keeps being picked) / reported as limited / no account switch
    ck = Clock()
    a = auth(fakepool, ck, toks={"claude_all": TOK_A, "claude": TOK_B})
    a.pick()
    a.auth_failed()
    assert [x["outcome"] for x in fakepool.limits] == ["auth_failed"] and a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_B}
    a.auth_failed()                                    # both broken: pool has no account, no local guessing
    assert a.pick() is None


def test_session_auth_no_accounts_means_none(fakepool):
    # red if: with no account at all in the pool it acts as if there is one / next_free_at makes up a time
    a = auth(fakepool, Clock(), toks={})
    assert a.pick() is None and a.next_free_at() is None


def test_session_auth_pool_down_waits_and_never_falls_back_to_local(fakepool):
    # red if: pool unreachable falls back to old local code / guesses an account and starts a session, or raises and interrupts the watcher; should be = no account for now, ask again after POOL_RETRY_S
    ck = Clock()
    a = auth(fakepool, ck)
    fakepool.down = True
    assert a.pick() is None and a.next_free_at() == T0 + SessionAuth.POOL_RETRY_S
    assert "pool" in " ".join(a.wait_reasons)
    fakepool.down = False
    ck.t = T0 + SessionAuth.POOL_RETRY_S
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_A}


def test_session_auth_limit_report_survives_pool_outage(fakepool):
    # red if: the pool is unreachable exactly when the limit hits → the limit report is lost (pool picks this account again) or raises; should go to the pending queue and be resent once connected;
    #         resent as "close old ticket failed + report_outcome without ticket", ⛔ not flow_report limited (opens a new ticket nobody takes)
    ck = Clock()
    a = auth(fakepool, ck)
    a.pick()
    old = a.ticket.ticket
    fakepool.down = True
    a.limited(T0 + 3600)
    assert a.pick() is None and fakepool.limits == []
    fakepool.down = False
    ck.t = T0 + SessionAuth.POOL_RETRY_S
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_B}                # the resent report makes the pool avoid claude_all
    assert fakepool.limits == [{"account": "claude_all", "outcome": "limited", "until": T0 + 3600, "cost_usd": None}]
    assert [c["ticket"] for c in fakepool.closed] == [old] and set(fakepool.tickets) == {a.ticket.ticket}   # old ticket closed, no orphan new ticket


def test_session_auth_pool_tool_error_on_limit_report_settles_old_ticket(fakepool, monkeypatch):
    # red if: the pool rejects the limit report with an error and the old ticket is neither closed (cost / usage lost) nor left pending settlement (only the pool TTL remains)
    a = auth(fakepool, Clock())
    a.pick()
    old = a.ticket.ticket
    real = PC.call

    def tool_error(tool, args=None, **kw):
        if tool == "flow_report" and (args or {}).get("outcome") == "limited":
            raise PC.PoolToolError(tool, "pool error")
        return real(tool, args, **kw)
    monkeypatch.setattr(PC, "call", tool_error)
    a.limited(T0 + 3600)
    assert a.ticket is None and a._pending and a._pending[0][1] == old and a._pending[0][2] == "failed"
    assert fakepool.limits and fakepool.limits[0]["account"] == "claude_all"      # cooldown goes via ticketless report_outcome
    monkeypatch.setattr(PC, "call", real)
    assert a.release() is True and any(c["ticket"] == old for c in fakepool.closed)


def test_session_auth_limit_report_carries_usage_so_pool_calibration_keeps_it(fakepool, tmp_path):
    # red if: token usage accumulated on the limited ticket is cleared by _reset_round_state without being reported (the pool's per-account calibration loses it)
    a = auth(fakepool, Clock())
    a.pick()
    output = tmp_path / "result.json"
    _result(output, usage={"input_tokens": 42, "output_tokens": 7})
    a.finish_round(output, 1, model="claude-sonnet-5-6", effort="high")
    a.limited(T0 + 3600)
    report = [args for t, args in fakepool.calls if t == "flow_report" and args.get("outcome") == "limited"][0]
    assert report["usage"] == {"input": 42, "output": 7}


def test_session_auth_swapped_ticket_must_be_usable_too(fakepool, monkeypatch):
    # red if: the new ticket on a limit switch is a paid key (allow_paid=False) or a cell unusable here, and only the first ticket is checked, not the switched one → money burned / session without env
    from dataclasses import replace
    from gideon.agents import poolflow as PF
    a = auth(fakepool, Clock())
    a.pick()
    real = PF.parse
    seen = []

    def parse(out, **kw):
        step = real(out, **kw)
        if step.is_ticket and not seen:
            seen.append(1)
            return replace(step, tier="paid")                    # the first ticket from the switch pretends to be paid
        return step
    monkeypatch.setattr(PF, "parse", parse)
    a.limited(T0 + 3600)
    assert a.ticket is None or a.ticket.tier != "paid"
    assert a.account in ("", "claude") and fakepool.closed[-1]["outcome"] == "failed" and fakepool.closed[-1]["cost_usd"] == 0


def test_session_auth_does_not_ask_pool_again_before_the_time_pool_gave(fakepool):
    # red if: the pool said an account is free at T at the earliest, yet dispatch's pick every minute opens and abandons a flow each time (hours of request flood)
    ck = Clock()
    a = auth(fakepool, ck)
    a.pick()
    a.limited(T0 + 3600)
    a.pick()
    a.limited(T0 + 7200)
    assert a.pick() is None and a.next_free_at() == T0 + 3600
    n = len(fakepool.calls)
    for _ in range(5):
        ck.t += 60
        assert a.pick() is None
    assert len(fakepool.calls) == n                                       # not yet due: the pool isn't asked at all
    ck.t = T0 + 3600
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_A} and len(fakepool.calls) > n


def test_session_auth_repicks_when_pool_gives_unusable_ticket(fakepool, monkeypatch):
    # red if: a paid ticket given with allow_paid=False is used (burns money) / re-picked without releasing (holds in-flight quota)
    ck = Clock()
    a = auth(fakepool, ck)
    from gideon.agents import poolflow as PF
    real = PF.parse
    n = []

    def parse(out, **kw):
        step = real(out, **kw)
        if step.is_ticket and not n:
            n.append(1)
            from dataclasses import replace
            return replace(step, tier="paid")
        return step
    monkeypatch.setattr(PF, "parse", parse)
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_B}               # first one (claude_all, pretend paid) released and avoided, pick again
    assert [c["outcome"] for c in fakepool.closed] == ["failed"] and fakepool.closed[0]["cost_usd"] == 0
    assert fakepool.calls[-1][1].get("avoid") == ["claude:claude_all"]


def test_dispatch_records_pool_wait_in_queue_and_session(env, tmp_path, monkeypatch, fakepool):  # noqa: F811
    # red if: the pool's per-account reasons are ignored (weekly quota only), or a Wait with no reset time counts as having an account.
    ck = Clock()
    a = auth(fakepool, ck)
    reasons = {"claude:claude": "5h window reading unreadable", "claude:claude_all": "5h in-flight 58%"}
    fakepool.script = [{"until": None, "reasons": reasons}] * 20
    d = env.dispatcher(FakeGit(), auth=a, engine="auto")
    monkeypatch.setattr(D.Dispatcher, "agy_ready", lambda self: (False, "test: no agy"))
    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (True, ""))
    assert d.pick_engine(False).facts["claude_wait_reasons"] == reasons

    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (False, ""))
    assert d._preflight(None)
    queue_events = [json.loads(line) for line in (D.state_dir() / "events.jsonl").read_text().splitlines()]
    assert queue_events[-1]["event"] == "accounts_cooling"
    assert queue_events[-1]["wait_reasons"] == reasons and queue_events[-1]["until"] is None

    r = R.Relay(session_id=RSID, cwd=tmp_path, config_dir=tmp_path, auth=a, sleep=ck.sleep, clock=ck.dt)
    assert r.wait_for_account() == "no account"
    session_events = [json.loads(line) for line in (r.sdir / "events.jsonl").read_text().splitlines()]
    assert session_events[-1]["event"] == "accounts_cooling"
    assert session_events[-1]["wait_reasons"] == reasons and session_events[-1]["until_local"] is None
    assert not ck.slept

    item = env.bl.add("pool wait")
    monkeypatch.setattr(D.Dispatcher, "_drive", lambda *args, **kw: D.Outcome(item.id, D.UNVERIFIED, "waiting"))
    d._session(item, D.AGENT, wt=None, ops=False)
    for path in (D.state_dir() / "events.jsonl", R.session_dir(SID) / "events.jsonl"):
        choices = [event for line in path.read_text().splitlines()
                   if (event := json.loads(line))["event"] == "engine_choice"]
        assert choices[-1]["claude_wait_reasons"] == reasons


def _result(output: Path, *, is_error: bool = False, prefix: str = "", **extra) -> None:
    output.write_text(prefix + json.dumps({"type": "result", "is_error": is_error, **extra}))


def test_session_auth_one_ticket_per_session_ok_only_when_complete(fakepool, tmp_path):
    # red if: preflight release / keep opens extra tickets (pool marks same-account in-flight tickets concurrent), each continuation round opens another,
    # or an unfinished round is settled as ok (pool treats half a session as the whole task, underestimating), usage not accumulated across rounds.
    ck = Clock()
    a = auth(fakepool, ck)
    assert a.check()
    assert fakepool.tickets == {}                                         # preflight keeps no ticket: released on the spot
    assert [c["outcome"] for c in fakepool.closed] == ["failed"] and fakepool.closed[0]["cost_usd"] == 0
    assert a.check(keep=True)
    tid = a.ticket.ticket
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_A} and a.ticket.ticket == tid
    assert set(fakepool.tickets) == {tid}
    n_starts = sum(1 for t, _ in fakepool.calls if t == "flow_start")

    output = tmp_path / "result.json"
    _result(output, prefix="CLI diagnostic\n", usage={"input_tokens": 42})
    a.finish_round(output, 0, model="claude-sonnet-5-6", effort="high")     # first round unfinished: ticket kept for the continuation
    assert set(fakepool.tickets) == {tid} and len(fakepool.closed) == 1   # only the preflight one was released
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_A} and a.ticket.ticket == tid
    assert sum(1 for t, _ in fakepool.calls if t == "flow_start") == n_starts   # continuation opens no new ticket
    _result(output, usage={"input_tokens": 8, "output_tokens": 5})
    a.finish_round(output, 0, model="claude-sonnet-5-6", effort="high", complete=True)
    assert fakepool.tickets == {} and a.ticket is None
    assert fakepool.closed[-1] == {"ticket": tid, "outcome": "ok", "usage": {"input": 50, "output": 5}, "cost_usd": None}

    a.pick()
    failed = a.ticket.ticket
    _result(output, is_error=True)
    a.finish_round(output, 0, model="claude-sonnet-5-6", effort="high", complete=True)
    assert failed in fakepool.tickets                                     # kept for failure handling first
    assert a.release() and failed not in fakepool.tickets
    assert fakepool.closed[-1]["outcome"] == "failed" and len([c for c in fakepool.closed if c["outcome"] == "ok"]) == 1


def test_claude_unsettled_ticket_is_spooled_not_lost_and_never_blocks_next_pick(fakepool, tmp_path):
    # red if: with the pool down, a successful session's settlement / usage is lost (gone when the process exits), an old ticket that can't close blocks the next selection
    # or is reused by the next item, or another model's usage is counted into the ticket's estimate class.
    a = auth(fakepool, Clock())
    a.pick()
    first = a.ticket.ticket
    output = tmp_path / "result.json"
    _result(output, usage={"input_tokens": 42})
    fakepool.down = True
    a.finish_round(output, 0, model="claude-sonnet-5-6", effort="high", complete=True)
    assert a.ticket is None and a._pending == []                          # in the on-disk pending queue, not process memory
    assert PC.spool_path().exists() and first in fakepool.tickets
    fakepool.down = False
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_A}                 # not blocked by the unsettled ticket
    assert a.ticket.ticket != first
    assert fakepool.closed[-1] == {"ticket": first, "outcome": "ok", "usage": {"input": 42}, "cost_usd": None}   # pending settled before selecting
    a.finish_round(output, 0, model="claude-sonnet-5", effort="high", complete=True)     # class differs from ticket: ⛔ calibrate as ok
    assert a.ticket is not None and a.release()
    assert fakepool.closed[-1]["outcome"] == "failed" and fakepool.tickets == {}


def test_claude_pool_error_on_close_is_retried_a_few_times_then_dropped(fakepool, tmp_path, monkeypatch):
    # red if: a settlement the pool explicitly rejects is retried forever (every pick stalls) / dropped after one error (a busy ledger loses usage)
    a = auth(fakepool, Clock())
    a.pick()
    calls = []

    def boom(tool, args=None, **kw):
        calls.append(tool)
        raise PC.PoolToolError(tool, "ledger busy")
    monkeypatch.setattr(PC, "call", boom)
    assert a.release() is False and len(a._pending) == 1                  # 1st try not settled: kept
    assert a.release() is False
    assert a.release() is True and a._pending == []                       # still failing on the 3rd: give up (pool TTL covers it)
    assert calls == ["flow_report"] * 3


def test_claude_round_costs_add_up_and_bad_usage_numbers_ignored(fakepool, tmp_path):
    # red if: a paid ticket records only the last round's actual cost / a failure with actual cost still uses the estimate, interrupted and never-started are both settled as zero,
    # or a token count like 1e309 in the result makes int() raise OverflowError and interrupt the watcher.
    from dataclasses import replace

    a = auth(fakepool, Clock())
    a.pick()
    output = tmp_path / "result.json"
    a.ticket = replace(a.ticket, tier="paid")
    _result(output, total_cost_usd=0.1)
    a.finish_round(output, 0, model="claude-sonnet-5-6", effort="high")
    _result(output, is_error=True, total_cost_usd=0.32)
    a.finish_round(output, 1, model="claude-sonnet-5-6", effort="high")
    a.release()
    output.unlink()
    a.pick()
    a.ticket = replace(a.ticket, tier="paid")
    a.finish_round(output, None, model="claude-sonnet-5-6", effort="high")
    a.release()
    a.pick()
    a.ticket = replace(a.ticket, tier="paid")
    a.finish_round(output, -2, model="claude-sonnet-5-6", effort="high", started=False)
    a.release()
    assert [c["cost_usd"] for c in fakepool.closed] == [pytest.approx(0.42), None, 0]
    output.write_text('{"type": "result", "is_error": false, "usage": {"input_tokens": 1e309}, '
                      '"total_cost_usd": 1e309}')
    a.pick()
    a.finish_round(output, 0, model="claude-sonnet-5-6", effort="high", complete=True)
    assert fakepool.closed[-1]["cost_usd"] is None


def test_dispatch_session_releases_ticket_held_by_precheck(env, tmp_path, monkeypatch, fakepool):  # noqa: F811
    # red if: the preflight keep ticket is released only on the claude path (switching to codex / no session holds quota until expiry).
    a = auth(fakepool, Clock())
    d = env.dispatcher(FakeGit(), auth=a, engine="auto")
    monkeypatch.setattr(D.Dispatcher, "agy_ready", lambda self: (False, "test: no agy"))
    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (False, ""))
    assert d._preflight(None) == "" and a.ticket is not None
    held = a.ticket.ticket
    item = env.bl.add("preflight ticket kept")
    monkeypatch.setattr(D.Dispatcher, "_drive", lambda *args, **kw: D.Outcome(item.id, D.UNVERIFIED, "x"))
    d._session(item, D.AGENT, wt=None, ops=False)
    assert a.ticket is None and held not in fakepool.tickets


def test_dispatch_run_reaps_orphan_tickets_and_binds_session_id(env, tmp_path, monkeypatch, fakepool):  # noqa: F811
    # red if: dispatch preflight is blocked by a dead process's ticket, or the Claude session doesn't add session_id to the ticket kept by preflight.
    from gideon import hostid as PH
    from gideon.agents import poolflow as PF

    ck = Clock()
    a = auth(fakepool, ck)
    orphan = "orphan2222222222"
    fakepool.flows["fl-orphan"] = {"id": "fl-orphan", "avoid": set(), "status": "running", "args": {}}
    fakepool.tickets[orphan] = {"flow": "fl-orphan", "account": "claude_all"}
    PF._update(lambda d: d.__setitem__(orphan, {"flow": "fl-orphan", "ticket": orphan, "account": "claude:claude_all",
                                                "owner": {"pid": 99999999, "host": PH.machine_name()}, "at": T0 - 50}))

    seen_session: list[str] = []
    item = env.bl.add("orphan ticket reclaim and session binding")

    def fake_drive(self, it, rl, wt, ops=False, extra=""):
        seen_session.append(PF._load(PF.open_path())[a.ticket.ticket]["owner"]["session_id"])
        return D.Outcome(it.id, D.UNVERIFIED, "stop")

    d = env.dispatcher(FakeGit(), auth=a, engine="claude")
    monkeypatch.setattr(D.Dispatcher, "_drive", fake_drive)
    d.run(item_id=item.id)

    assert orphan not in fakepool.tickets and any(c["ticket"] == orphan and c["outcome"] == "failed" for c in fakepool.closed)
    assert seen_session == [SID]
    assert a._session_id == ""


def test_relay_retries_one_pool_claim_conflict(fakepool, tmp_path):
    # red if: momentary ticket contention turns straight into a no-account breaker, or ongoing contention waits forever.
    ck = Clock()
    a = auth(fakepool, ck)
    claim = {"claude:claude": "刚被别的任务挑走(在途占用变了)"}            # Chinese by design: pool reason matched by the source
    fakepool.script = [{"until": T0 + 3600, "reasons": claim}, None, {"until": None, "reasons": claim}, {"until": None, "reasons": claim}]
    r = R.Relay(session_id=RSID, cwd=tmp_path, config_dir=tmp_path, auth=a, sleep=ck.sleep, clock=ck.dt)
    assert r.wait_for_account() == "ok"
    a.release()
    assert r.wait_for_account() == "no account"
    assert ck.slept == [R.POLL_SEC, R.POLL_SEC]


def env_claude(tmp_path: Path, cfg: Path, plan: list) -> tuple[str, Path]:
    """Fake claude: records argv and token (env) per call, and appends plan[call index] records to the session."""
    exe, log = tmp_path / "fake-claude", tmp_path / "claude-calls.jsonl"
    exe.write_text(f"""#!/usr/bin/env python3
import json, os, sys, pathlib
log = pathlib.Path({str(log)!r})
n = len(log.read_text().splitlines()) if log.exists() else 0
with log.open('a') as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "token": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")}}) + '\\n')
plan = {json.dumps(plan)}
sess = next(pathlib.Path({str(cfg)!r}).glob('projects/*/{RSID}.jsonl'))
with sess.open('a') as f:
    for r in plan[min(n, len(plan) - 1)]:
        f.write(json.dumps(r) + '\\n')
""")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe), log


def relay_with(tmp_path, cfg, exe, ck, a) -> R.Relay:
    r = R.Relay(session_id=RSID, cwd=tmp_path, config_dir=cfg, claude_bin=exe, auth=a)
    r.sleep, r.clock, r.wallclock = ck.sleep, ck.dt, ck.now
    return r


END = [{"type": "assistant", "uuid": "a-after", "timestamp": "2026-10-17T11:00:00Z",
        "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}}]


def test_relay_switches_account_immediately_on_limit_and_token_only_in_env(tmp_path, fakepool):
    # red if: sleeps locally until the session's resetsAt on a limit (although the pool has another account) / limit not reported to the pool (it can't cool) / continuation keeps the old token /
    #         token in argv or event log / the reset time read from the session is swallowed instead of passed to the pool
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 5 * 3600))])
    again = [rec_limit(uuid="L2", resets=int(T0 + 4 * 3600))]   # the switched-to account also hits the limit after resuming
    exe, log = env_claude(tmp_path, cfg, [again])
    a = auth(fakepool, ck)
    a.pick()                                           # the first round used claude_all
    r = relay_with(tmp_path, cfg, exe, ck, a)
    assert r.step() is None
    [call] = [json.loads(x) for x in log.read_text().splitlines()]
    assert call["token"] == TOK_B and TOK_B not in json.dumps(call["argv"])
    assert fakepool.limits == [{"account": "claude_all", "outcome": "limited", "until": T0 + 5 * 3600, "cost_usd": None}]
    assert sum(ck.slept) < 60 and r.limit_misses == 0  # pool switched: no sleep (one POLL after resuming); switching accounts is not a repeat hit
    ev = (R.session_dir(RSID) / "events.jsonl").read_text()
    assert TOK_A not in ev and TOK_B not in ev and '"account": "claude"' in ev and '"event": "pool_swap"' in ev


def test_relay_all_accounts_cooling_sleeps_until_pool_given_time(tmp_path, fakepool):
    # red if: the pool says all full and it resumes immediately (wasted hit) / sleeps by the session's resetsAt (5 h) instead of the pool's earliest recovery time / oversleeps /
    #         starts claude while waiting (spinning)
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 5 * 3600))])
    exe, log = env_claude(tmp_path, cfg, [END])
    a = auth(fakepool, ck)
    fakepool.cool["claude"] = T0 + 2 * 3600            # hit earlier
    a.pick()
    r = relay_with(tmp_path, cfg, exe, ck, a)
    assert r.step() is None
    [call] = [json.loads(x) for x in log.read_text().splitlines()]
    assert call["token"] == TOK_B                       # claude resets first
    assert T0 + 2 * 3600 <= ck.t < T0 + 2 * 3600 + 120
    assert all(s <= R.MAX_SLEEP_CHUNK for s in ck.slept)
    assert '"from_pool": true' in (R.session_dir(RSID) / "events.jsonl").read_text()


def test_relay_pool_swap_is_immediate_even_if_auth_clock_is_ahead(tmp_path, fakepool):
    # red if: after a successful switch next_free_at = auth's own now (ms later than relay's step-start now), taken as "pool says all full", sleeps 90 s + logs rate_limit_reset
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 5 * 3600))])
    exe, log = env_claude(tmp_path, cfg, [[END[0]]])
    a = auth(fakepool, ck)
    a.now = lambda: ck.t + 3                              # real clock after the pool round trip is always later than step start
    a.pick()
    r = relay_with(tmp_path, cfg, exe, ck, a)
    assert r.step() is None
    ev = (R.session_dir(RSID) / "events.jsonl").read_text()
    assert '"event": "pool_swap"' in ev and "limited_wait" not in ev and not ck.slept


def test_relay_after_restart_without_a_ticket_asks_pool_instead_of_blocking(tmp_path, fakepool):
    # red if: after a watcher restart there's no ticket (limited is a no-op) yet it blocks as "no account"; should ask the pool for one first (continue if it has one)
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 5 * 3600))])
    exe, log = env_claude(tmp_path, cfg, [END])
    a = auth(fakepool, ck)                              # no pick: no ticket
    r = relay_with(tmp_path, cfg, exe, ck, a)
    assert r.step() is None
    [call] = [json.loads(x) for x in log.read_text().splitlines()]
    assert call["token"] == TOK_A and not ck.slept


def test_relay_limited_with_pool_down_waits_and_retries_not_blocks(tmp_path, fakepool):
    # red if: pool unreachable on a limit → computes the reset locally and sleeps 5 h / blocks the item; should ask again after POOL_RETRY_S and continue once the pool is back
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 5 * 3600))])
    exe, log = env_claude(tmp_path, cfg, [END])
    a = auth(fakepool, ck)
    a.pick()
    fakepool.down = True
    r = relay_with(tmp_path, cfg, exe, ck, a)
    orig = ck.sleep

    def sleep(sec):
        orig(sec)
        fakepool.down = ck.t < T0 + SessionAuth.POOL_RETRY_S                  # past the retry interval the pool is back
    r.sleep = sleep
    assert r.step() is None
    [call] = [json.loads(x) for x in log.read_text().splitlines()]
    assert call["token"] == TOK_B
    assert T0 + SessionAuth.POOL_RETRY_S <= ck.t < T0 + SessionAuth.POOL_RETRY_S + 300      # waited the pool retry interval, not 5 hours


def test_relay_without_any_account_blocks(tmp_path, fakepool):
    # red if: waits idly when the source has no accounts / tries a login that doesn't exist in config_dir
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 3600))])
    r = relay_with(tmp_path, cfg, "/nonexistent/claude", ck, auth(fakepool, ck, toks={}))
    assert r.step() == "blocked: no account"


def test_relay_idle_nudge_without_any_account_blocks(tmp_path, fakepool):
    # red if, waiting for an account before resuming, an empty source is treated as "sleep and retry" (waits forever)
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), END[0]])
    r = relay_with(tmp_path, cfg, "/nonexistent/claude", ck, auth(fakepool, ck, toks={}))
    r.nudge_idle_min = 1
    ck.t += 10 * 24 * 3600
    assert r.step() == "blocked: no account"


def test_dispatch_first_run_uses_managed_token_and_queue_waits_for_cooldown(env, tmp_path, fakepool):  # noqa: F811
    # red if: managed mode's first round lacks a token (uses whatever login is on the host) / token in argv /
    #         with all accounts cooling, the queue starts a session anyway (wasted hit) or busy-waits (sleep not chunked, no progress)
    it = env.bl.add("an item", auto=True)
    ck = Clock()
    a = auth(fakepool, ck, toks={"claude_all": TOK_A})
    fakepool.cool["claude_all"] = T0 + 1800             # hit
    env.set_plan(session=True, backlog="done", item_file=item_file(env, it), marker="done")
    d = env.dispatcher(FakeGit(), auth=a, sleep=ck.sleep)
    [out] = d.run(max_items=1)
    assert out.result == D.VERIFIED
    assert ck.t >= T0 + 1800 and all(s <= 60 for s in ck.slept)
    [call] = env.calls()
    assert call["token"] == TOK_A and TOK_A not in json.dumps(call["argv"])
    ev = (R.session_dir(SID) / "events.jsonl").read_text()
    assert '"account": "claude_all"' in ev and TOK_A not in ev
    assert "accounts_cooling" in (D.state_dir() / "events.jsonl").read_text()
    assert fakepool.tickets == {}  # released at wrap-up even with no output to settle


def test_make_dispatcher_managed_on_server_login_elsewhere(monkeypatch, tmp_path):
    # red if: server doesn't use managed accounts (uses the host login, no switching) / mac switched to managed (would touch the owner's own session)
    monkeypatch.setenv("CLAUDE_BIN", str(tmp_path / "claude"))
    (tmp_path / "claude").write_text("")
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    d = D.make_dispatcher()
    assert isinstance(d.auth, SessionAuth) and d.config_dir.name == SessionAuth.HOME
    assert d.claude_bin == str(tmp_path / "claude")    # cron's PATH lacks ~/.local/bin
    monkeypatch.setenv("GIDEON_HOST_ID", "friday")                  # friday dispatch uses managed accounts too
    assert isinstance(D.make_dispatcher().auth, SessionAuth)
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    assert D.make_dispatcher().auth is None
    assert D.make_dispatcher("managed").auth is not None


# ---------------- tick ----------------

def test_tick_spawns_queue_only_when_everything_clear(env, tmp_path, fakepool):  # noqa: F811
    # red if the queue starts while drained / running locally / no items / low memory / all accounts cooling / another host holds the lock; or DB unreachable isn't an error (rc 0 hides it from health checks)
    spawned: list = []
    spawn = lambda argv: spawned.append(argv) or 4242   # noqa: E731
    ck = Clock()

    def mk(**kw):
        return env.dispatcher(FakeGit(), **kw)
    assert D.tick(3, spawn, mk()) == (0, "no auto-dispatchable items in the queue")
    env.bl.add("an item", auto=True)
    D.set_drain(True)
    assert "drained" in D.tick(3, spawn, mk())[1]
    D.set_drain(False)
    assert "free memory" in D.tick(3, spawn, mk(mem_probe=lambda: 100))[1]
    a = auth(fakepool, ck, toks={"claude_all": TOK_A})
    fakepool.cool["claude_all"] = T0 + 600              # hit
    assert "cooling" in D.tick(3, spawn, mk(auth=a))[1]
    assert D.tick(3, spawn, mk(xlock_factory=lambda: FakeLock(got=False)))[0] == 0
    assert D.tick(3, spawn, mk(xlock_factory=lambda: FakeLock(err="could not connect")))[0] == 1
    assert spawned == []
    lk = FakeLock()
    rc, msg = D.tick(3, spawn, mk(xlock_factory=lambda: lk))
    assert rc == 0 and spawned == [["dispatch", "queue", "--max", "3"]] and lk.released == 1   # try and release immediately


def test_tick_still_spawns_queue_when_only_dep_cascade_is_pending(env):  # noqa: F811
    # red if the queue isn't started when nothing is directly dispatchable (the only auto item depends on a
    # blocked one) — `_propagate_blocked_deps` would never run and the item would stay open.
    # A cascade-only run must also skip the account cooldown check (no session, no account needed): calling `.pick()`
    # fails the test, proving this path skips it.
    a = env.bl.add("dep chain: step 1", auto=True)
    env.bl.add("dep chain: step 2", auto=True, depends_on=[a.id])
    env.bl.transition(a.id, "block", "needs owner decision")
    spawned: list = []
    spawn = lambda argv: spawned.append(argv) or 4242   # noqa: E731

    class ExplodingAuth:
        def pick(self):
            pytest.fail("no session to start; accounts must not be checked")
    d = env.dispatcher(FakeGit(), xlock_factory=lambda: FakeLock(), auth=ExplodingAuth())
    rc, msg = D.tick(3, spawn, d)
    assert rc == 0 and spawned == [["dispatch", "queue", "--max", "3"]] and "cascade" in msg


def test_tick_still_spawns_queue_for_pending_cascade_even_when_memory_is_low(env):  # noqa: F811
    # red if a cascade-only run checks memory — same reasoning as accounts: no session is started, and low memory
    # would postpone the cascade too, leaving items open. Calling mem_probe fails the test,
    # proving this path skips the memory check.
    a = env.bl.add("dep chain: step 1", auto=True)
    env.bl.add("dep chain: step 2", auto=True, depends_on=[a.id])
    env.bl.transition(a.id, "block", "needs owner decision")
    spawned: list = []
    spawn = lambda argv: spawned.append(argv) or 4242   # noqa: E731

    def exploding_mem_probe():
        pytest.fail("no session to start; memory must not be checked")
    d = env.dispatcher(FakeGit(), xlock_factory=lambda: FakeLock(), mem_probe=exploding_mem_probe)
    rc, msg = D.tick(3, spawn, d)
    assert rc == 0 and spawned == [["dispatch", "queue", "--max", "3"]]


def test_tick_detects_pending_cascade_on_non_auto_items_too(env):  # noqa: F811
    # red if has_pending_dep_cascade only considers auto items — a manual item (auto=False, the default)
    # with a dead dependency would never get tick() to start the queue, so _propagate_blocked_deps (which ignores
    # auto/manual) never reaches it and it stays open unnoticed
    a = env.bl.add("dep chain: step 1")                      # manual item, default auto=False
    env.bl.add("dep chain: step 2", depends_on=[a.id])       # also manual
    env.bl.transition(a.id, "block", "needs owner decision")
    spawned: list = []
    spawn = lambda argv: spawned.append(argv) or 4242   # noqa: E731
    d = env.dispatcher(FakeGit(), xlock_factory=lambda: FakeLock())
    rc, msg = D.tick(3, spawn, d)
    assert rc == 0 and spawned == [["dispatch", "queue", "--max", "3"]] and "cascade" in msg


def test_tick_skips_when_local_dispatch_running(env, monkeypatch):  # noqa: F811
    env.bl.add("an item", auto=True)
    monkeypatch.setattr(D, "running", lambda: True)
    assert D.tick(3, lambda a: pytest.fail("must not start"), env.dispatcher(FakeGit())) == (0, "a dispatch is already running on this host")


# ---------------- registration ----------------

def test_dispatch_queue_service_registered_on_server():
    # red if dispatch-queue isn't registered / not on server / not running dispatch tick (the stops-when-lid-closes problem returns);
    # friday also installs it (launchd) — switching the dispatch host only edits machines.toml; both ticks run, the non-dispatch host skips with rc 0
    svcs = {s["id"]: s for s in tomllib.loads((C.REPO_ROOT / "config" / "services.toml").read_text())["service"]}
    s = svcs["dispatch-queue"]
    assert s["host"] == "server" and s["kind"] == "cron" and s["command"].startswith("bin/gideon-dev dispatch tick")
    f = svcs["dispatch-queue-friday"]
    assert f["host"] == "friday" and f["kind"] == "launchd" and f["command"] == s["command"]


def test_server_gate_refuses_non_server_hosts(monkeypatch, capsys):
    """run / start / queue are refused on non-dispatch hosts (incl. unknown identity) with the right path; allowed on the dispatch host.
    tick skips with rc 0 on a non-dispatch host (both install it; rc 2 would make service health alert daily)."""
    from gideon.dev import cli
    monkeypatch.setattr(D, "dispatch_host", lambda: "server")
    assert D.server_gate("server") == ""
    for h in ("mac", "rusty", "friday"):
        msg = D.server_gate(h)
        assert "dispatch runs only on server" in msg and "backlog prioritize" in msg
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    for verb in ("run", "start", "queue"):
        a = type("A", (), {"verb": verb})()
        assert cli._dispatch(a) == 2
    assert "dispatch runs only on server" in capsys.readouterr().out
    monkeypatch.setattr(D, "tick", lambda *a, **k: pytest.fail("tick must not actually run on a non-dispatch host"))
    assert cli._dispatch(type("A", (), {"verb": "tick", "max": 5})()) == 0
    assert "not the dispatch host (server), skipping" in capsys.readouterr().out
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    assert D.server_gate() == ""


def test_backlog_prioritize_reorders_queue(env):
    from gideon.dev import backlog as B
    a = env.bl.add("alpha", priority="P2", auto=True)
    b = env.bl.add("beta", priority="P2", auto=True)
    env.bl.prioritize(b.id, "P0")
    assert [i.id for i in env.bl.active()][0] == b.id
    with pytest.raises(B.BacklogError):
        env.bl.prioritize(b.id, "P0")       # unchanged
    with pytest.raises(B.BacklogError):
        env.bl.prioritize(a.id, "P9")


def test_dispatch_host_follows_machines_toml_and_gate_moves(monkeypatch):
    """Dispatch host = the `dispatcher` in machines.toml; moving to friday moves only this flag and the gate follows; flag count != 1 -> fall back to server (gate stays closed)."""
    from gideon import config as CFG
    real = CFG.load(check_handlers=False)
    assert [m.id for m in real.machines if m.dispatcher] == [D.dispatch_host()]
    import dataclasses
    def fake(ids):
        ms = tuple(dataclasses.replace(m, dispatcher=m.id in ids) for m in real.machines)
        return type("R", (), {"machines": ms})()
    monkeypatch.setattr(D.C, "load", lambda *a, **k: fake({"friday"}))
    assert D.dispatch_host() == "friday"
    assert D.server_gate("friday") == "" and "dispatch runs only on friday" in D.server_gate("server")
    monkeypatch.setattr(D.C, "load", lambda *a, **k: fake({"friday", "server"}))
    assert D.dispatch_host() == "server"


def test_darwin_available_mb_parses_vm_stat():
    out = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                   1000.
Pages active:                                 5000.
Pages inactive:                               2000.
Pages speculative:                            100.
Pages purgeable:                              50.
"""
    r = lambda *a, **k: type("P", (), {"stdout": out})()
    assert D._darwin_available_mb(r) == (1000 + 2000 + 100 + 50) * 16384 // 1048576
    assert D._darwin_available_mb(lambda *a, **k: type("P", (), {"stdout": "garbage"})()) is None


def test_relay_does_not_report_the_same_limit_record_twice(tmp_path, fakepool):
    # red if: the continuation after a switch doesn't start (same limit record still in the session) and the next tick reports it again → the untried new account gets cooled, accounts burn one by one
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 5 * 3600))])
    exe, log = env_claude(tmp_path, cfg, [[]])          # continuation writes nothing: session stays on the same limit
    a = auth(fakepool, ck)
    a.pick()
    r = relay_with(tmp_path, cfg, exe, ck, a)
    r.step()
    r.step()
    assert [x["account"] for x in fakepool.limits] == ["claude_all"]
    assert a.account == "claude"                         # new account not cooled, still held


def test_session_auth_swap_repick_avoids_the_limited_account(fakepool, monkeypatch):
    # red if: the switched ticket is unusable here and the re-pick avoids only it, forgetting the just-limited old account → the pool may hand the old one back (its cooldown rests only on the previous flow)
    from dataclasses import replace
    from gideon.agents import poolflow as PF
    a = auth(fakepool, Clock())
    a.pick()
    real, seen = PF.parse, []

    def parse(out, **kw):
        step = real(out, **kw)
        if step.is_ticket and not seen:
            seen.append(1)
            return replace(step, tier="paid")
        return step
    monkeypatch.setattr(PF, "parse", parse)
    a.limited(T0 + 3600)
    starts = [args for tool, args in fakepool.calls if tool == "flow_start" and args.get("avoid")]
    assert starts and {"claude:claude_all", "claude:claude"} <= set(starts[-1]["avoid"])


def test_session_auth_swap_repick_with_pool_down_does_not_resettle_old_ticket(fakepool, monkeypatch):
    # red if: the limit was reported (pool closed the old ticket) but the pool drops while re-picking and it is treated as "report failed", closing the old ticket again as failed + report_outcome → double settlement / double cooldown
    from dataclasses import replace
    from gideon.agents import poolflow as PF
    a = auth(fakepool, Clock())
    a.pick()
    real, seen = PF.parse, []

    def parse(out, **kw):
        step = real(out, **kw)
        if step.is_ticket and not seen:
            seen.append(1)
            fakepool.down = True                                  # pool drops once the new ticket arrives: release / re-pick both fail
            return replace(step, tier="paid")
        return step
    monkeypatch.setattr(PF, "parse", parse)
    a.limited(T0 + 3600)
    assert a.ticket is None and a._pending == [] and len(fakepool.limits) == 1


def test_session_auth_release_resets_the_flow_handle(fakepool):
    # red if: after wrap-up the flow handle is still the old flow / ticket, so any report before the next pick uses the old id
    a = auth(fakepool, Clock())
    a.pick()
    assert a.flow.flow and a.release() is True
    assert a.flow.flow == "" and a.flow.ticket == ""


def test_session_auth_past_pool_time_still_waits_a_minimum_before_asking_again(fakepool):
    # red if: the pool's recovery time is already past (clock skew / just due), next_free_at returns a past time → relay reads "free now" and keeps asking, one flow per ask
    ck = Clock()
    a = auth(fakepool, ck)
    fakepool.script = [{"until": T0 - 100, "reasons": {"x": "cooling"}}]
    assert a.pick() is None
    assert a.next_free_at() >= T0 + a.MIN_WAIT_S


def test_session_auth_limit_report_timeout_with_unreadable_show_defers_outcome_to_reaper(fakepool, monkeypatch):
    # red if: the limit report times out and flow_show is unreadable, and besides closing the old ticket it report_outcomes at once although the pool may have cooled → reported twice; should register for reclaim and let reap verify
    from gideon.agents import poolflow as PF
    a = auth(fakepool, Clock())
    a.pick()
    old = a.ticket.ticket
    real = PC.call

    def faulty(tool, args=None, **kw):
        if tool == "flow_report" and (args or {}).get("outcome") == "limited":
            real(tool, args, **kw)                                   # the pool handled it (cooldown + new ticket)
            raise PC.PoolUnreachable("test: response timed out")
        if tool == "flow_show":
            return {"rc": 0, "result": "???"}
        return real(tool, args, **kw)
    monkeypatch.setattr(PC, "call", faulty)
    a.limited(T0 + 3600)
    assert a._pending and a._pending[0][1] == old
    assert len(fakepool.limits) == 1                                 # only the pool's own cooldown, no resend from our side
    [row] = [r for r in PF._load(PF.open_path()).values() if r.get("lost")]
    assert row["evidence"]["account"] == "claude:claude_all" and row["old_ticket"] == old


# ---------------- resent account failures always pass the full account id ----------------

def _swap_with_pool_down(fakepool, step_patch: dict):
    """Holding a ticket (account name / id patched per step_patch), pool down on a limit → report goes to the pending queue; returns auth."""
    import dataclasses
    ck = Clock()
    a = auth(fakepool, ck)
    a.pick()
    a.ticket = dataclasses.replace(a.ticket, **step_patch)
    fakepool.down = True
    a.limited(T0 + 3600)
    fakepool.down = False
    return a


@pytest.mark.parametrize("patch,full", [
    ({}, "claude:claude_all"),                                                           # subscription
    ({"account": "claude", "account_id": "claude-api:claude", "tier": "paid"}, "claude-api:claude"),   # paid cell shares the name claude with the main subscription
    ({"account": "google", "account_id": "agy:google", "tier": "agy"}, "agy:google"),    # agy tier: the pool would complete a bare google to a nonexistent claude:google
])
def test_settle_failed_swap_reports_full_account_id(fakepool, patch, full):
    # red if: the resend passes old.account (short name): paid-cell claude gets the pool to cool the subscription claude:claude, agy becomes claude:google with no effect;
    #         the fake follows the real pool, a bare name is an argument error → resend dropped, outcome_reports below is empty
    _swap_with_pool_down(fakepool, patch)
    out = PC.flush_spool()
    assert out["sent"] >= 1 and out["dropped"] == 0
    [rep] = [r for r in fakepool.outcome_reports if r["family"] == "claude"]
    assert rep["account"] == full and rep["outcome"] == "limited"
    # the reply's account_resolved = the full id passed (the account actually recorded, returned every time)
    assert PC.call("report_outcome", rep)["result"]["account_resolved"] == full


def test_paid_cell_report_does_not_cool_the_subscription_main_account(fakepool):
    # red if: a paid cell (claude-api:claude) hits a limit and the resend lands on the subscription claude:claude
    _swap_with_pool_down(fakepool, {"account": "claude", "account_id": "claude-api:claude", "tier": "paid"})
    PC.flush_spool()
    assert fakepool.limits == [] and not fakepool.cool and [r["account"] for r in fakepool.foreign] == ["claude-api:claude"]


def test_fake_pool_rejects_bare_account_names_like_real_pool(fakepool):
    # red if: the fake accepts bare names (looser than the real pool, short-name regressions go unnoticed)
    with pytest.raises(PC.PoolToolError):
        PC.call("report_outcome", {"family": "claude", "account": "claude", "outcome": "limited"})
    res = PC.call("report_outcome", {"family": "claude", "account": "claude:claude", "outcome": "limited"})
    assert res["result"]["account_resolved"] == "claude:claude"


def test_spooled_bare_name_entry_does_not_block_later_entries(fakepool):
    # red if: a short-name report stored by an old version is rejected as an argument error, sticks at the head of the queue and later ones never go out
    fakepool.down = True
    PC.send_or_spool("report_outcome", {"family": "claude", "account": "claude", "outcome": "limited"})
    PC.send_or_spool("report_outcome", {"family": "claude", "account": "claude:claude", "outcome": "limited"})
    fakepool.down = False
    out = PC.flush_spool()
    assert out == {"sent": 1, "left": 0, "dropped": 1}
    assert [r["account"] for r in fakepool.outcome_reports] == ["claude:claude"] and not PC.spool_path().exists()


def test_claude_py_never_passes_short_account_to_pool():
    # red if: agents/claude.py again passes old.account / step.account (short name) as the pool's account argument
    import re
    src = (Path(__file__).resolve().parents[1] / "src" / "gideon" / "agents" / "claude.py").read_text(encoding="utf-8")
    bad = re.findall(r'"account":\s*[\w.]+\.account\b(?!_id)', src)
    assert bad == [], bad
