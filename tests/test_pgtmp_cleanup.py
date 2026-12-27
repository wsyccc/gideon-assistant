# -*- coding: utf-8 -*-
"""pgtmp leaves nothing behind: stale-cluster sweep, watchdog shuts the cluster down after SIGKILL, directory gone after stop."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import pgtmp


def test_sweep_stale_removes_old_only(tmp_path):
    old = tmp_path / "gpgold"
    new = tmp_path / "gpgnew"
    other = tmp_path / "keepme"
    for d in (old, new, other):
        d.mkdir()
    t = time.time() - 4 * 3600
    os.utime(old, (t, t))
    os.utime(other, (t, t))
    gone = pgtmp.sweep_stale(tmp=str(tmp_path))
    assert gone == [str(old)] and not old.exists() and new.exists() and other.exists()


def test_sweep_kills_recorded_postmaster(tmp_path):
    d = tmp_path / "gpgx"
    (d / "data").mkdir(parents=True)
    p = subprocess.Popen(["sleep", "60"])
    (d / "data" / "postmaster.pid").write_text(f"{p.pid}\n")
    os.utime(d, (1, 1))
    try:
        pgtmp.sweep_stale(tmp=str(tmp_path))
        # Poll on a condition (a fixed 5s is not enough on a loaded server); assert "terminated by a signal", not exact timing
        deadline = time.time() + 60
        while p.poll() is None and time.time() < deadline:
            time.sleep(0.2)
        assert p.returncode is not None, "process recorded in postmaster did not exit within 60s"
        assert p.returncode < 0, f"expected termination by signal, got {p.returncode}"
    finally:
        p.kill()


@pytest.mark.skipif(pgtmp.find_bin() is None, reason="no local PG runtime")
def test_sigkilled_session_leaves_no_cluster(tmp_path):
    """Parent SIGKILLed (neither atexit nor signal handlers run) -> watchdog stops the cluster and removes the directory."""
    code = ("import sys,os,time\n"
            "from tests import pgtmp\n"
            "c=pgtmp.Cluster().start()\n"
            "print(c.dir,flush=True)\n"
            "time.sleep(300)\n")
    repo = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=f"{repo}/src:{repo}")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, cwd=repo, env=env)
    d = p.stdout.readline().strip()
    assert d and os.path.isdir(d)
    p.kill()
    p.wait()
    for _ in range(40):
        if not os.path.exists(d):
            break
        time.sleep(0.5)
    assert not os.path.exists(d), "cluster directory still exists after SIGKILL (watchdog did not act)"


@pytest.mark.skipif(pgtmp.find_bin() is None, reason="no local PG runtime")
def test_sigterm_session_leaves_no_cluster():
    code = ("import time\nfrom tests import pgtmp\n"
            "c=pgtmp.Cluster().start()\nprint(c.dir,flush=True)\ntime.sleep(300)\n")
    repo = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=f"{repo}/src:{repo}")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, cwd=repo, env=env)
    d = p.stdout.readline().strip()
    p.terminate()
    p.wait(timeout=30)
    assert not os.path.exists(d)


def test_kill_pid_refuses_group_pids(monkeypatch):
    """An empty / corrupt postmaster.pid parsing to 0 must never reach os.kill(0, …) (that kills the whole process group)."""
    calls = []
    monkeypatch.setattr(pgtmp.os, "kill", lambda *a: calls.append(a))
    pgtmp._kill_pid(0)
    pgtmp._kill_pid(1)
    assert calls == []


def test_pg_env_sets_locale_when_missing(monkeypatch):
    # Red if: PG starts without LC_ALL filled in — in a macOS headless session (no LANG / LC_ALL) the postmaster
    # hits "became multithreaded during startup", FATAL, and every PG test errors; or an already set value is overwritten
    assert pgtmp.pg_env({"PATH": "/bin"}) == {"PATH": "/bin", "LC_ALL": "C"}
    assert pgtmp.pg_env({"LC_ALL": "en_US.UTF-8"})["LC_ALL"] == "en_US.UTF-8"
    monkeypatch.delenv("LC_ALL", raising=False)
    seen = []
    monkeypatch.setattr(pgtmp.subprocess, "run", lambda argv, **kw: seen.append((Path(argv[0]).name, kw.get("env"))))
    monkeypatch.setattr(pgtmp, "sweep_stale", lambda: [])
    c = pgtmp.Cluster.__new__(pgtmp.Cluster)
    c.bin, c.ctr, c.dir = Path("/x/bin"), "", ""
    monkeypatch.setattr(c, "_guard", lambda: None)
    monkeypatch.setattr(c, "sql", lambda *a: "")
    c.start()
    assert [n for n, _ in seen] == ["initdb", "pg_ctl"] and all(e and e["LC_ALL"] == "C" for _, e in seen)
    os.rmdir(c.dir)
