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
from gideon.agents.claude import SessionAuth
from gideon.agents.cooldown import Cooldowns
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


class FakeCreds:
    """Stand-in for the NAS source of truth: get() returns each account's token / fingerprint; a forced re-fetch can swap tokens (simulating a fresh rotation)."""

    def __init__(self, toks: dict, after_force: dict | None = None):
        self.toks, self.after_force, self.forced = toks, after_force, 0

    def get(self, force: bool = False) -> dict:
        if force:
            self.forced += 1
            if self.after_force is not None:
                self.toks = self.after_force
        return {"claude": {a: {"token": t, "fp": "fp-" + t[-4:]} for a, t in self.toks.items()}}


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


def auth(tmp_path, clock, toks=None, **kw) -> SessionAuth:
    return SessionAuth(FakeCreds(toks if toks is not None else {"claude_all": TOK_A, "claude": TOK_B}, **kw),
                       now=clock.now)


def cool_account(a: SessionAuth, name: str, until: float, reason: str, fp: str = "") -> None:
    import hashlib
    from model_accounts import claudepool as CP
    tok = str(((a.creds.get().get("claude") or {}).get(name) or {}).get("token") or "")
    tfp = hashlib.sha256(tok.encode("utf-8")).hexdigest()[:16] if tok else ""
    CP.report(f"claude:{name}", "limited", text=reason, until=until, token_fp=tfp,
              now=a.now(), alert=False)


# ---------------- cross-host lock (real PG) ----------------

def lock_for(c, name, host) -> DL.DbLock:
    return DL.DbLock(BD.Pg(c.psql_argv("gideon_admin", name), env={**os.environ, "PGAPPNAME": DL.APP_PREFIX + host}))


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


# ---------------- managed accounts ----------------

def test_session_auth_picks_first_uncooled_and_cools_on_limit(tmp_path):
    # red if: wrong account order / a cooling account is picked / limited cools the wrong account / next_free_at isn't the earliest reset when all cool
    ck = Clock()
    a = auth(tmp_path, ck)
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_A} and a.account == "claude_all"
    a.limited(T0 + 3600)
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_B} and a.account == "claude"
    a.limited(T0 + 600)
    assert a.pick() is None and a.account == ""
    assert a.next_free_at() == T0 + 600
    ck.t = T0 + 601
    assert a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_B}


def test_session_auth_auth_failure_refetches_and_only_cools_unchanged_token(tmp_path):
    # red if: auth failure doesn't re-fetch the source (a freshly rotated token wrongly cooled for 6 h) / unchanged token not cooled (repeated hits)
    ck = Clock()
    a = auth(tmp_path, ck, toks={"claude_all": TOK_A}, after_force={"claude_all": TOK_B})
    a.pick()
    a.auth_failed()
    assert a.creds.forced == 1 and a.pick() == {"CLAUDE_CODE_OAUTH_TOKEN": TOK_B}
    a.auth_failed()                                    # the new token fails too and the source didn't rotate again -> cool down
    assert a.pick() is None


def test_session_auth_no_tokens_means_none(tmp_path):
    a = auth(tmp_path, Clock(), toks={})
    assert a.pick() is None and a.next_free_at() is None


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


def test_relay_switches_account_immediately_on_limit_and_token_only_in_env(tmp_path):
    # red if: sleeps 5 h on a rate limit although another account is free / continuation keeps the old token / token in argv or event log
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 5 * 3600))])
    again = [rec_limit(uuid="L2", resets=int(T0 + 4 * 3600))]   # the switched-to account also hits the limit after resuming
    exe, log = env_claude(tmp_path, cfg, [again])
    a = auth(tmp_path, ck)
    a.pick()                                           # the first round used claude_all
    r = relay_with(tmp_path, cfg, exe, ck, a)
    assert r.step() is None
    [call] = [json.loads(x) for x in log.read_text().splitlines()]
    assert call["token"] == TOK_B and TOK_B not in json.dumps(call["argv"])
    assert sum(ck.slept) < 60 and r.limit_misses == 0  # switching accounts is not a repeat hit
    ev = (R.session_dir(RSID) / "events.jsonl").read_text()
    assert TOK_A not in ev and TOK_B not in ev and '"account": "claude"' in ev


def test_relay_all_accounts_cooling_sleeps_until_earliest_reset(tmp_path):
    # red if, with all accounts cooling: resumes immediately (wasted hit) / oversleeps to the latest reset / starts claude while waiting (spinning)
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 5 * 3600))])
    exe, log = env_claude(tmp_path, cfg, [END])
    a = auth(tmp_path, ck)
    cool_account(a, "claude", T0 + 2 * 3600, "hit earlier", "fp-BBBB")
    a.pick()
    r = relay_with(tmp_path, cfg, exe, ck, a)
    assert r.step() is None
    [call] = [json.loads(x) for x in log.read_text().splitlines()]
    assert call["token"] == TOK_B                       # claude resets first
    assert T0 + 2 * 3600 <= ck.t < T0 + 2 * 3600 + 120
    assert all(s <= R.MAX_SLEEP_CHUNK for s in ck.slept)


def test_relay_without_any_account_blocks(tmp_path):
    # red if: waits idly when the source has no accounts / tries a login that doesn't exist in config_dir
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), rec_limit(uuid="L1", resets=int(T0 + 3600))])
    r = relay_with(tmp_path, cfg, "/nonexistent/claude", ck, auth(tmp_path, ck, toks={}))
    assert r.step() == "blocked: no account"


def test_relay_idle_nudge_without_any_account_blocks(tmp_path):
    # red if, waiting for an account before resuming, an empty source is treated as "sleep and retry" (waits forever)
    ck = Clock()
    cfg = tmp_path / "cfg"
    write_session(cfg, [rec_user(), END[0]])
    r = relay_with(tmp_path, cfg, "/nonexistent/claude", ck, auth(tmp_path, ck, toks={}))
    r.nudge_idle_min = 1
    ck.t += 10 * 24 * 3600
    assert r.step() == "blocked: no account"


def test_dispatch_first_run_uses_managed_token_and_queue_waits_for_cooldown(env, tmp_path):  # noqa: F811
    # red if: managed mode's first round lacks a token (uses whatever login is on the host) / token in argv /
    #         with all accounts cooling, the queue starts a session anyway (wasted hit) or busy-waits (sleep not chunked, no progress)
    it = env.bl.add("an item", auto=True)
    ck = Clock()
    a = auth(tmp_path, ck, toks={"claude_all": TOK_A})
    cool_account(a, "claude_all", T0 + 1800, "hit", "fp-AAAA")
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


def test_make_dispatcher_managed_on_server_login_elsewhere(monkeypatch, tmp_path):
    # red if: server doesn't use managed accounts (uses the host login, no switching) / mac switched to managed (would touch the owner's own session)
    monkeypatch.setenv("CLAUDE_BIN", str(tmp_path / "claude"))
    (tmp_path / "claude").write_text("")
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    d = D.make_dispatcher()
    assert isinstance(d.auth, SessionAuth) and d.config_dir.name == SessionAuth.HOME
    assert d.claude_bin == str(tmp_path / "claude")    # cron's PATH lacks ~/.local/bin
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    assert D.make_dispatcher().auth is None
    assert D.make_dispatcher("managed").auth is not None


# ---------------- tick ----------------

def test_tick_spawns_queue_only_when_everything_clear(env, tmp_path):  # noqa: F811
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
    a = auth(tmp_path, ck, toks={"claude_all": TOK_A})
    cool_account(a, "claude_all", T0 + 600, "hit", "fp-AAAA")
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
    # red if dispatch-queue isn't registered / not on server / not running dispatch tick (the stops-when-lid-closes problem returns)
    svcs = {s["id"]: s for s in tomllib.loads((C.REPO_ROOT / "config" / "services.toml").read_text())["service"]}
    s = svcs["dispatch-queue"]
    assert s["host"] == "server" and s["kind"] == "cron" and s["command"].startswith("bin/gideon-dev dispatch tick")


def test_server_gate_refuses_non_server_hosts(monkeypatch, capsys):
    """run / start / queue / tick are refused on non-server hosts (incl. unknown identity) with the right path; allowed on server."""
    from gideon.dev import cli
    monkeypatch.setattr(D, "dispatch_host", lambda: "server")
    assert D.server_gate("server") == ""
    for h in ("mac", "rusty", "friday"):
        msg = D.server_gate(h)
        assert "dispatch runs only on server" in msg and "backlog prioritize" in msg
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    for verb in ("run", "start", "queue", "tick"):
        a = type("A", (), {"verb": verb})()
        assert cli._dispatch(a) == 2
    assert "dispatch runs only on server" in capsys.readouterr().out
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
