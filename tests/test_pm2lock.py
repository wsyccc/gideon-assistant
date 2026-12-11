# -*- coding: utf-8 -*-
"""The pm2 mutation lock shared with dev-harness ($PM2_HOME/dev-harness-mutate.lock, flock) and its wiring (deploy / dispatch).
The other lock holder is simulated by a second fd in this process (flock excludes per open file description, equivalent to another process); no subprocess."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
from pathlib import Path

import pytest

from gideon.dev import deploy as D
from gideon.dev import dispatch as DP
from gideon.dev import pm2lock as PL

ROOT = Path(__file__).resolve().parents[1]
BOT_SCRIPT = "services/feishu_bot/" + "listener.py"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_RUN_STAMP_DIR", str(tmp_path / "stamps"))
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path / "inflight"))


@pytest.fixture
def dev_harness_holds():
    """dev-harness holds the lock (per protocol: O_RDWR|O_CREAT + LOCK_EX)."""
    p = PL.lock_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    yield
    os.close(fd)


def _fast(monkeypatch):
    monkeypatch.setattr(PL, "WAIT_S", 0.0)


def test_lock_path_follows_pm2_home(tmp_path, monkeypatch):
    # Red: lock file name / location differs from the dev-harness convention (one lock per PM2_HOME) → each side locks its own file, i.e. no lock
    monkeypatch.setenv("PM2_HOME", str(tmp_path / "h"))
    assert PL.lock_path() == tmp_path / "h" / "dev-harness-mutate.lock"
    monkeypatch.delenv("PM2_HOME")
    assert PL.lock_path() == Path(os.path.expanduser("~/.pm2/dev-harness-mutate.lock"))


def test_busy_waits_until_timeout_then_yields_false(dev_harness_holds):
    # Red: proceeding without the lock (not polling LOCK_NB until timeout) / giving up without waiting
    t = [0.0]
    slept = []
    with PL.mutate_lock(5, 1, sleep=lambda s: slept.append(s) or t.__setitem__(0, t[0] + s), clock=lambda: t[0]) as got:
        assert got is False
    assert len(slept) == 5


def test_free_lock_writes_who_json_and_releases():
    # Red: never releasing after acquiring (dev-harness waits forever) / wrong info JSON shape / same-process nesting blocks itself
    with PL.mutate_lock(0, why="t") as got:
        assert got
        info = json.loads(PL.lock_path().read_text())
        assert info["who"] == "gideon:t" and info["pid"] == os.getpid() and {"since", "host"} <= set(info)
        with PL.mutate_lock(0) as inner:
            assert inner
    fd = os.open(PL.lock_path(), os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # only acquirable once released
    os.close(fd)
    assert PL.lock_path().read_text() == ""          # holder info cleared before release
    assert isinstance(info["since"], float)          # same shape as dev-harness (epoch s; it computes how long it was held)


def test_restart_pm2_does_nothing_while_dev_harness_holds_lock(monkeypatch, dev_harness_holds):
    # Red: _restart_pm2 not under the lock → Gideon still runs delete / start / save while dev-harness swaps the daemon
    _fast(monkeypatch)
    ran = []
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    out = D._restart_pm2([(sv, "code changed")])
    assert ran == [] and PL.BUSY_TEXT in out[0] and D.pm2_locked_out(out)


def test_restart_pm2_mutates_inside_lock(monkeypatch):
    # Red: pm2 delete / start / save executed outside the lock
    held = {}

    def run(argv, **kw):
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 0, "", "")
        fd = os.open(PL.lock_path(), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held[argv[1]] = False
        except OSError:
            held[argv[1]] = True
        finally:
            os.close(fd)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(D.subprocess, "run", run)
    views = iter([[{"name": "bark-server", "pid": 1}],
                  [{"name": "bark-server", "pid": 2, "pm2_env": {"status": "online"}}]])
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: next(views))
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    D._restart_pm2([(sv, "x")])
    assert held == {"delete": True, "start": True, "save": True}


def _sv():
    return D.Service(id="feishu-bot", title="t", owner="gideon-dev", host="server", kind="pm2",
                     script=BOT_SCRIPT, deps=("services/feishu_bot", "src/gideon", "config"))


def test_reload_outdated_lock_busy_is_not_failure_no_push(tmp_path, monkeypatch, dev_harness_holds):
    # Red: dev-harness holding the lock is pushed to the owner as a "code swap failure" (svc-reload), or the pending-swap marker is deleted so the next round won't swap
    _fast(monkeypatch)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_deps_dirty", lambda root, sv: "")
    monkeypatch.setattr(D, "version_stale", lambda sv, root, jl: "")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    D._pending("feishu-bot").parent.mkdir(parents=True, exist_ok=True)
    D._pending("feishu-bot").touch()
    pushed = []
    out = D.reload_outdated("server", tmp_path, push=lambda *a: pushed.append(a), jlist=[])
    assert pushed == [] and PL.BUSY_TEXT in out[0] and D._pending("feishu-bot").exists()


def test_reload_stale_lock_busy_leaves_pending(tmp_path, monkeypatch, dev_harness_holds):
    # Red: after pull, a swap blocked by the dev-harness lock leaves no marker → reload_outdated may not detect the needed swap next round
    _fast(monkeypatch)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(D, "running_fresh", lambda *a: False)
    monkeypatch.setattr(D, "_deps_dirty", lambda root, sv: "")
    out = D.reload_stale("server", [BOT_SCRIPT], tmp_path)
    assert PL.BUSY_TEXT in out[0] and D._pending("feishu-bot").exists()


def test_selfheal_restart_counts_dev_harness_lock_as_busy_not_failed(tmp_path, monkeypatch):
    # Red: the dispatch self-heal deploy reports "pm2 held by dev-harness" as a restart failure (should be like "still busy" → retry later)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "services.toml").write_text("")
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(D, "version_stale", lambda *a: "stale")
    monkeypatch.setattr(DP, "code_not_current", lambda root, svs: "")
    monkeypatch.setattr(D, "restart_when_idle",
                        lambda sid, *a, **k: [f"⚠ pm2 {sid}: {PL.BUSY_TEXT}, not restarted this tick (retry next tick)"])
    still, failed = DP.restart_stale_when_idle(tmp_path, sleep=lambda s: None, wait_s=0, rounds=2)
    assert still == ["feishu-bot"] and failed == []


def test_other_thread_does_not_borrow_held_lock():
    # Red (review, high): nesting depth is process-global → another thread is treated as "nested" and enters the critical section, mutating pm2 alongside the holder / dev-harness
    import threading
    seen = []
    with PL.mutate_lock(0) as got:
        assert got
        t = threading.Thread(target=lambda: seen.append(PL.mutate_lock(0).__enter__()))
        t.start()
        t.join()
    assert seen == [False]
    with PL.mutate_lock(0) as again:          # after the main thread releases, acquiring works normally (not corrupted by the other thread)
        assert again


def test_restart_rechecks_busy_after_waiting_for_lock(monkeypatch, tmp_path):
    # Red (review, high): a new bot message arrives during the 30 s wait for dev-harness; after acquiring we still delete / start and interrupt it
    import threading
    monkeypatch.setattr(PL, "WAIT_S", 5.0)
    ran = []
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    p = PL.lock_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def dev_harness_finishes():
        D.mark_inflight(sv.id, "m-new")       # a new message arrives while waiting for the lock
        os.close(fd)                          # dev-harness releases
    timer = threading.Timer(0.3, dev_harness_finishes)
    timer.start()
    out = D._restart_pm2([(sv, "x")])
    timer.join()
    assert ran == [] and D.pm2_locked_out(out) and "still processing messages" in out[0]


def test_unopenable_lock_file_is_failure_not_busy(tmp_path, monkeypatch):
    # Red (review, medium): lock file unopenable (permissions / read-only disk) treated as "busy" and retried silently → service never swaps and nobody knows
    (tmp_path / "notadir").write_text("x")
    monkeypatch.setenv("PM2_HOME", str(tmp_path / "notadir"))
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "")
                        if argv[0] == "git" else pytest.fail(f"should not run {argv}"))
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    out = D._restart_pm2([(sv, "x")])
    assert "cannot be opened" in out[0] and "⚠" in out[0] and not D.pm2_locked_out(out)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_deps_dirty", lambda root, sv: "")
    monkeypatch.setattr(D, "version_stale", lambda sv, root, jl: "stale")
    pushed = []
    D.reload_outdated("server", tmp_path, push=lambda *a: pushed.append(a), jlist=[])
    assert len(pushed) == 1                   # reported as a swap failure


def test_reload_stale_failed_restart_leaves_pending(tmp_path, monkeypatch):
    # Red (review, medium): lock file unopenable / readback unconfirmed and reload_stale leaves no marker → when dependency paths are deleted version_stale returns "" and it never swaps again
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(D, "running_fresh", lambda *a: False)
    monkeypatch.setattr(D, "_deps_dirty", lambda root, sv: "")
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: ["⚠ pm2 feishu-bot: pm2 lock file x cannot be opened: boom, not restarted"])
    D.reload_stale("server", [BOT_SCRIPT], tmp_path)
    assert D._pending("feishu-bot").exists()


def test_flock_non_busy_errno_is_failure_not_busy(monkeypatch):
    # Red: flock ENOLCK (lock table full / NFS unsupported) also treated as "busy" → silently retried every tick, service never swaps and nobody knows
    import errno
    real = fcntl.flock

    def flock(fd, op):
        if op & fcntl.LOCK_EX:
            raise OSError(errno.ENOLCK, "No locks available")
        return real(fd, op)
    monkeypatch.setattr(PL.fcntl, "flock", flock)
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: pytest.fail(f"should not run {argv}"))
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    out = D._restart_pm2([(sv, "x")])
    assert "⚠" in out[0] and "cannot be locked" in out[0] and not D.pm2_locked_out(out)
    with pytest.raises(PL.LockError):
        with PL.mutate_lock(0):
            pass


def _dev_harness_releases_after(delay, then=lambda: None):
    """dev-harness holds the lock first; after delay seconds run then() and release (simulates conditions changing while waiting)."""
    import threading
    p = PL.lock_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def finish():
        then()
        os.close(fd)
    t = threading.Timer(delay, finish)
    t.start()
    return t


def test_restart_reruns_guard_after_waiting_for_lock(monkeypatch, tmp_path):
    # Red: while waiting for dev-harness the main tree turns dirty / falls behind main; after acquiring only busy is rechecked → old code is deleted / started and a false version stamp written
    monkeypatch.setattr(PL, "WAIT_S", 5.0)
    ran = []
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "deps_hash", lambda root, sv, rev="HEAD": "h")
    monkeypatch.setattr(D, "running_fresh", lambda *a: False)
    state = {"why": ""}
    guard_text = f"main worktree on the runner is behind main, {DP.CODE_NOT_CURRENT}"
    t = _dev_harness_releases_after(0.3, lambda: state.__setitem__("why", guard_text))
    out = D.restart_when_idle("feishu-bot", 0, root=tmp_path, sleep=lambda s: None, only_if_stale=True,
                              guard=lambda: state["why"])
    t.join()
    assert ran == [] and guard_text in out[0] and D.pm2_rechecked_out(out) and not D.pm2_locked_out(out)
    assert D.read_stamp("feishu-bot") == {}                           # no version stamp written


def test_reload_outdated_deps_dirty_while_waiting_lock_no_restart_no_push(monkeypatch, tmp_path):
    # Red: deps dir turns dirty while autosync waits for the lock; after acquiring it still restarts and stamps / or pushes "untouched" as a swap failure / deletes the pending marker
    monkeypatch.setattr(PL, "WAIT_S", 5.0)
    ran = []
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "version_stale", lambda sv, root, jl: "stale")
    state = {"dirty": ""}
    monkeypatch.setattr(D, "_deps_dirty", lambda root, sv: state["dirty"])
    D._pending("feishu-bot").parent.mkdir(parents=True, exist_ok=True)
    D._pending("feishu-bot").touch()
    t = _dev_harness_releases_after(0.3, lambda: state.__setitem__("dirty", "untracked file x.py in deps dir"))
    pushed = []
    out = D.reload_outdated("server", tmp_path, push=lambda *a: pushed.append(a), jlist=[])
    t.join()
    assert ran == [] and pushed == [] and "untracked file x.py" in out[0] and D._pending("feishu-bot").exists()


def test_recheck_not_run_when_lock_free(monkeypatch):
    # Red: paths that didn't wait for the lock also rerun recheck (guard may fetch for seconds; wasted work and changed behavior)
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: [])
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    calls = []
    out = D._restart_pm2([(sv, "x")], recheck=lambda s: calls.append(s) or "dirty")
    assert calls == [] and not D.pm2_rechecked_out(out)
