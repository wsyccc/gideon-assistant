# -*- coding: utf-8 -*-
"""Runtime hosts auto-follow main: pull only when clean, never when dirty, only update the ref off main, deploy only on new code. Uses real git repos as fixtures."""
from __future__ import annotations

import subprocess
from pathlib import Path

from gideon.dev import autosync as AS
from gideon.dev import deploy as D

ROOT = Path(__file__).resolve().parents[1]


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, check=True).stdout.strip()


def make_pair(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    dev = tmp_path / "dev"
    subprocess.run(["git", "clone", "-q", str(origin), str(dev)], check=True)
    for d in (dev,):
        git(d, "config", "user.email", "t@t"), git(d, "config", "user.name", "t")
    (dev / "a.txt").write_text("1\n")
    git(dev, "add", "-A"), git(dev, "commit", "-qm", "c1"), git(dev, "push", "-q", "origin", "main")
    run = tmp_path / "run"
    subprocess.run(["git", "clone", "-q", str(origin), str(run)], check=True)
    return dev, run


def push(dev, name, text="x"):
    (dev / name).write_text(text)
    git(dev, "add", "-A"), git(dev, "commit", "-qm", name), git(dev, "push", "-q", "origin", "main")


def test_pulls_and_deploys_only_when_new(tmp_path):
    # Fails if: runtime hosts keep running old code after a push (manual pull needed) / redeploys with no new commit
    dev, run = make_pair(tmp_path)
    calls = []
    assert AS.autosync(run, apply=lambda: calls.append(1))["action"] == "none" and calls == []
    push(dev, "b.txt")
    r = AS.autosync(run, apply=lambda: calls.append(1) or ["ok"])
    assert r["action"] == "pulled" and (run / "b.txt").exists() and calls == [1]


def test_apply_runs_in_fresh_process_with_pulled_code(tmp_path):
    # Fails if: after pull, D.apply runs in-process -- the process holds pre-pull code and would install new
    # registrations with old logic; or a failed apply still reports pulled; or --since <pre-pull sha> is not passed
    # to the new process (reload_stale could not compute this pull's diff)
    dev, run = make_pair(tmp_path)
    before_sha = git(run, "rev-parse", "HEAD")
    push(dev, "b.txt")
    seen = []

    def fake_run(argv, **kw):
        if argv[0] == "git":
            return subprocess.run(argv, **kw)
        seen.append((argv, kw.get("cwd")))
        return subprocess.CompletedProcess(argv, 0, "host: server\n  [host] x\ncrontab updated\n", "")
    r = AS.autosync(run, run=fake_run)
    assert seen == [([str(run / "bin" / "gideon-dev"), "deploy", "apply", "--since", before_sha], str(run)),
                    ([str(run / "bin" / "gideon-dev"), "deploy", "reload"], str(run))]
    assert r["action"] == "pulled" and r["deploy"] == ["host: server", "crontab updated"]
    push(dev, "c.txt")
    r = AS.autosync(run, run=lambda argv, **kw: subprocess.run(argv, **kw) if argv[0] == "git"
                    else subprocess.CompletedProcess(argv, 1, "", "boom"))
    assert r["action"] == "error" and "rc=1" in r["detail"]


def test_dirty_tree_is_not_pulled(tmp_path):
    # Fails if: uncommitted edits on a runtime host (e.g. the watchdog fixing coordinates) are overwritten / conflict on pull
    dev, run = make_pair(tmp_path)
    (run / "a.txt").write_text("local edit\n")
    push(dev, "b.txt")
    r = AS.autosync(run, apply=lambda: None)
    assert r["action"] == "dirty" and not (run / "b.txt").exists()


def test_other_branch_only_updates_main_ref(tmp_path):
    dev, run = make_pair(tmp_path)
    git(run, "checkout", "-qb", "feature/x")
    push(dev, "b.txt")
    r = AS.autosync(run, apply=lambda: None)
    assert r["action"] == "fetch-main-ref" and git(run, "rev-parse", "main") == git(dev, "rev-parse", "HEAD")
    assert not (run / "b.txt").exists()


def test_registered_on_runtime_hosts_only():
    sv = {s.id: s for s in D.load_services(ROOT)}
    assert sv["repo-autosync-server"].host == "server"
    assert sv["repo-autosync-rusty"].host == "rusty"   # rusty has session archiving back, its code must keep up
    assert sv["repo-autosync-friday"].host == "friday" and sv["repo-autosync-friday"].kind == "launchd"   # dispatch moved to friday, code must follow automatically
    assert not [s for s in sv.values() if s.command == "bin/gideon-dev deploy autosync" and s.host == "mac"]


def test_concurrent_run_is_skipped(tmp_path, monkeypatch):
    # Fails if: two concurrent autosyncs and the one that loses the git lock reports error
    import fcntl
    monkeypatch.setattr(AS, "STATE", tmp_path / "autosync.json")
    held = (tmp_path / "autosync.lock").open("w")
    fcntl.flock(held, fcntl.LOCK_EX)
    monkeypatch.setattr(AS, "autosync", lambda: (_ for _ in ()).throw(AssertionError("must not run")))
    assert AS.main() == 0


def test_reload_check_runs_every_round_even_without_new_commit(tmp_path):
    # Fails if: service versions are not checked when nothing new was pulled (someone else pulled; a service once ran stale code for 8 hours)
    _, run = make_pair(tmp_path)
    seen = []

    def fake_run(argv, **kw):
        if argv[0] == "git":
            return subprocess.run(argv, **kw)
        seen.append(argv[1:])
        return subprocess.CompletedProcess(argv, 0, "pm2 feishu-bot read back online with a new pid\n", "")
    r = AS.autosync(run, run=fake_run)
    assert r["action"] == "none" and seen == [["deploy", "reload"]] and r["reload"]
    r = AS.autosync(run, run=lambda argv, **kw: subprocess.run(argv, **kw) if argv[0] == "git"
                    else subprocess.CompletedProcess(argv, 1, "", "boom"))
    assert r["action"] == "error" and "deploy reload" in r["detail"]


def test_dirty_over_30min_pushes_once(tmp_path):
    # Main tree dirty for 30 min -> exactly one push; no re-push while still dirty; reset when clean so it can push again.
    # Fails if: no push (dirty for hours unnoticed) / pushes every round / no files or culprit named / pushes before 30 min.
    pushes = []
    def push(t, b, c, rid):
        pushes.append((t, b, c, rid))
        return "succeeded"
    dirty = {"action": "dirty", "detail": [" M services/android_checkin/auto_checkin/AGENT.md"]}
    t0 = 1_000_000.0
    st = AS.dirty_watch(dirty, {}, push, now=t0)
    assert pushes == [] and st["dirty_since"] == t0
    st = AS.dirty_watch(dirty, st, push, now=t0 + 29 * 60)
    assert pushes == []
    st = AS.dirty_watch(dirty, st, push, now=t0 + 31 * 60)
    assert len(pushes) == 1 and pushes[0][2] == "service.silent"
    assert "AGENT.md" in pushes[0][1] and "check-in watchdog" in pushes[0][1]
    st = AS.dirty_watch(dirty, st, push, now=t0 + 90 * 60)
    assert len(pushes) == 1
    assert AS.dirty_watch({"action": "none"}, st, push, now=t0 + 100 * 60) == {}      # clean -> reset
    st = AS.dirty_watch(dirty, {}, push, now=t0 + 200 * 60)
    st = AS.dirty_watch(dirty, st, push, now=t0 + 240 * 60)
    assert len(pushes) == 2


def test_dirty_push_failure_retries_next_round():
    # Fails if: a push exception is treated as pushed (never pushes again).
    def boom(*a):
        raise RuntimeError("x")
    dirty = {"action": "dirty", "detail": [" M a.py"]}
    st = AS.dirty_watch(dirty, {"dirty_since": 1.0}, boom, now=1.0 + 3600)
    assert st["dirty_alerted"] is False and "dirty_alert_error" in st
