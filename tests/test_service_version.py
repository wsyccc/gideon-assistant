# -*- coding: utf-8 -*-
"""Resident services swap code by "running version vs latest version of their dependencies in the repo", independent of the pull diff. Real git repos as fixtures.
Chinese strings asserted below come from deploy / dispatch messages owned by other modules (left as is)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gideon.dev import deploy as D
from gideon.dev import dispatch as DP

ROOT = Path(__file__).resolve().parents[1]
JL = [{"name": "feishu-bot", "pid": 7, "pm2_env": {"status": "online"}}]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_RUN_STAMP_DIR", str(tmp_path / "stamps"))
    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path / "inflight"))


def _repo(tmp_path):
    r = tmp_path / "repo"
    for d in ("config", "services/feishu_bot", "src/gideon/gateway"):
        (r / d).mkdir(parents=True)
    for f in ("services/feishu_bot/listener.py", "src/gideon/gateway/agent.py", "config/x.toml"):
        (r / f).write_text("a")
    g = lambda *a: subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True)
    g("init", "-q", "-b", "main"), g("config", "user.email", "t@t"), g("config", "user.name", "t")
    g("add", "-A"), g("commit", "-qm", "c1")
    return r, g


def _sv():
    return D.Service(id="feishu-bot", title="t", owner="gideon-dev", host="server", kind="pm2",
                     script="services/feishu_bot/listener.py", deps=("services/feishu_bot", "src/gideon", "config"))


def test_stale_when_only_gateway_changed_and_pull_diff_is_empty(tmp_path):
    # Red when: changing only src/gideon/gateway (outside the script's dir) isn't judged stale / only this pull's diff counts (missed if pulled elsewhere first)
    r, g = _repo(tmp_path)
    sv = _sv()
    D.write_stamp("feishu-bot", {"rev": D.repo_rev(r), "deps_hash": D.deps_hash(r, sv), "pid": 7})
    assert D.version_stale(sv, r, JL) == ""
    (r / "src/gideon/gateway/agent.py").write_text("b")
    g("commit", "-qam", "gw")
    assert "repo dependencies are at" in D.version_stale(sv, r, JL)


def test_stale_without_stamp_or_after_foreign_restart(tmp_path):
    r, _ = _repo(tmp_path)
    sv = _sv()
    assert "no version stamp" in D.version_stale(sv, r, JL)
    D.write_stamp("feishu-bot", {"rev": "x", "deps_hash": D.deps_hash(r, sv), "pid": 6})
    assert "restarted elsewhere" in D.version_stale(sv, r, JL)


def test_reload_waits_for_inflight_then_restarts(tmp_path, monkeypatch):
    r, _ = _repo(tmp_path)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["pm2 feishu-bot 读回 online"])
    f = D.mark_inflight("feishu-bot", "m1")
    out = D.reload_outdated("server", r, jlist=JL)
    assert seen == [] and "next round" in out[0]
    f.unlink()
    D.reload_outdated("server", r, jlist=JL)
    assert seen == [1]


def test_reload_pushes_when_restart_not_confirmed(tmp_path, monkeypatch):
    r, _ = _repo(tmp_path)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: ["pm2 feishu-bot:⚠ 读回未确认"])
    pushed = []
    D.reload_outdated("server", r, push=lambda *a: pushed.append(a), jlist=JL)
    assert len(pushed) == 1 and pushed[0][2].startswith("svc-reload-feishu-bot-")


def test_restart_writes_stamp_only_when_readback_confirms(tmp_path, monkeypatch):
    r, _ = _repo(tmp_path)
    sv = _sv()
    lists = iter([JL, [{"name": "feishu-bot", "pid": 9, "pm2_env": {"status": "online"}}]])
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: next(lists))
    real_run = subprocess.run
    monkeypatch.setattr(D.subprocess, "run",
                        lambda argv, **kw: real_run(argv, **kw) if argv[0] == "git"
                        else subprocess.CompletedProcess(argv, 0, "", ""))
    D._restart_pm2([(sv, "x")], r)
    assert D.read_stamp("feishu-bot")["pid"] == 9 and D.version_stale(sv, r, [
        {"name": "feishu-bot", "pid": 9, "pm2_env": {"status": "online"}}]) == ""


def test_feishu_bot_registered_with_full_deps():
    sv = next(s for s in D.load_services(ROOT) if s.id == "feishu-bot")
    assert {"services/feishu_bot", "src/gideon", "config"} <= set(D.service_deps(sv))


def test_dispatch_done_blocked_while_service_stale(monkeypatch, tmp_path):
    seen = []
    d = DP.Dispatcher(root=tmp_path, notify=False,
                      service_gate=lambda root, sleep=None: seen.append(1) or "feishu-bot:旧")
    assert d.service_gate(tmp_path) == "feishu-bot:旧"
    # service_version_problem: repos / dirs with no registered pm2 service -> pass
    assert DP.service_version_problem(tmp_path) == ""


def test_service_version_problem_retries_then_reports(monkeypatch):
    sv = _sv()
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    monkeypatch.setattr(D, "version_stale", lambda *a: "跑旧版")
    monkeypatch.setattr(DP, "deps_behind_main", lambda root, sv, **k: False)
    calls = []
    monkeypatch.setattr(DP.subprocess, "run", lambda argv, **k: (argv[0] != "git" and calls.append(1))
                        or subprocess.CompletedProcess(argv, 0, "", ""))            # only autosync calls counted; git returns empty
    waits = []
    msg = DP.service_version_problem(ROOT, sleep=waits.append, tries=3, wait=1)
    assert "feishu-bot:跑旧版" in msg and len(calls) == 3 and len(waits) == 2
    monkeypatch.setattr(D, "version_stale", lambda *a: "")
    assert DP.service_version_problem(ROOT, sleep=waits.append, tries=3, wait=1) == ""


def test_stale_message_names_dirty_tree_as_root_cause(tmp_path, monkeypatch):
    # A dirty main tree keeps autosync from pulling; the service_stale card must point at that root cause rather than "service not restarted".
    # Red when: the message lacks the dirty-main-tree hint.
    import subprocess as sp
    sp.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.txt").write_text("1")
    sp.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    sp.run(["git", "-C", str(tmp_path), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c"], check=True)
    (tmp_path / "a.txt").write_text("2")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "services.toml").write_text("")
    from gideon.dev import deploy as D2
    sv = type("S", (), {"host": "mac", "kind": "pm2", "id": "x", "deps": ("x",), "script": ""})()
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "mac")
    monkeypatch.setattr(D2, "load_services", lambda root: [sv])
    monkeypatch.setattr(D2, "_pm2_jlist", lambda: [])
    monkeypatch.setattr(D2, "version_stale", lambda *a: "旧")
    monkeypatch.setattr(DP, "deps_behind_main", lambda root, sv, **k: False)
    real_run = sp.run                       # git status really runs (to see dirty files); autosync and other commands pretend to succeed
    monkeypatch.setattr(DP.subprocess, "run", lambda argv, **kw: real_run(argv, **kw) if argv[0] == "git"
                        else sp.CompletedProcess(argv, 0, "", ""))
    msg = DP.service_version_problem(tmp_path, sleep=lambda s: None, tries=1)
    assert "主工作树脏" in msg and "a.txt" in msg


def _lock_held(sid: str) -> bool:
    import fcntl
    import os
    with open(Path(os.environ["GIDEON_RUN_STAMP_DIR"]) / f"{sid}.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


def test_restart_when_idle_rechecks_version_after_waiting_and_skips_if_already_fresh(tmp_path, monkeypatch):
    # Red: no re-check after waiting for busy (using the pre-wait verdict) -> autosync already swapped code, yet delete/start runs again
    r, _ = _repo(tmp_path)
    sv = _sv()
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["pm2 feishu-bot 读回 online"])
    f = D.mark_inflight("feishu-bot", "m1")

    def autosync_restarts_meanwhile(_s):          # while waiting, autosync swapped the code, wrote a new stamp, and the message finished
        D.write_stamp("feishu-bot", {"rev": D.repo_rev(r), "deps_hash": D.deps_hash(r, sv), "pid": 7})
        f.unlink(missing_ok=True)
    out = D.restart_when_idle("feishu-bot", 60, root=r, sleep=autosync_restarts_meanwhile, only_if_stale=True)
    assert seen == [] and "no longer stale" in out[0]
    # still stale -> restart as usual; manual restart-idle (without only_if_stale) restarts regardless
    D.write_stamp("feishu-bot", {"rev": "x", "deps_hash": "old", "pid": 7})
    D.restart_when_idle("feishu-bot", 60, root=r, sleep=lambda s: None, only_if_stale=True)
    D.write_stamp("feishu-bot", {"rev": D.repo_rev(r), "deps_hash": D.deps_hash(r, sv), "pid": 7})
    D.restart_when_idle("feishu-bot", 60, root=r, sleep=lambda s: None)
    assert seen == [1, 1]


def test_restart_paths_hold_the_per_service_lock_while_restarting(tmp_path, monkeypatch):
    # Red: reload_outdated / restart_when_idle restart without holding restart_lock -> both sides may delete/start at once
    r, _ = _repo(tmp_path)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    held = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: held.append(_lock_held("feishu-bot")) or ["ok"])
    D.reload_outdated("server", r)
    D.restart_when_idle("feishu-bot", 0, root=r, sleep=lambda s: None, only_if_stale=True)
    assert held == [True, True]
    assert not _lock_held("feishu-bot")            # lock released after use


GW = "src/gideon/" + "gateway/agent.py"
BOT = "services/feishu_bot/" + "listener.py"


def test_service_matching_old_local_head_still_reported_when_main_moved(tmp_path, monkeypatch):
    # Review medium red: the service matches local HEAD but autosync didn't pull the main tree to the new commits it depends on -> gate says "deployed"
    r, g = _repo(tmp_path)
    sv = _sv()
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    assert not DP.deps_behind_main(r, sv)
    (r / GW).write_text("b")
    g("commit", "-qam", "new on main")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("reset", "-q", "--hard", "HEAD~1")                     # local main tree stuck at an old commit
    assert DP.deps_behind_main(r, sv)
    D.write_stamp("feishu-bot", {"rev": D.repo_rev(r), "deps_hash": D.deps_hash(r, sv), "pid": 7})
    (r / "config" / "services.toml").write_text("")
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    real_run = DP.subprocess.run
    monkeypatch.setattr(DP.subprocess, "run", lambda argv, **kw: real_run(argv, **kw) if argv[0] == "git"
                        and "fetch" not in argv else subprocess.CompletedProcess(argv, 0, "", ""))   # no remote: fetch pretends to succeed
    assert D.version_stale(sv, r, JL) == ""                     # comparing only local HEAD can't see it
    assert "没跟上 main" in DP.service_version_problem(r, sleep=lambda s: None, tries=1)


def test_restart_when_idle_restarts_when_process_went_offline_while_waiting(tmp_path, monkeypatch):
    # Review high red: only_if_stale treats offline / vanished processes (version_stale returns empty) as "already new" and skips the restart
    r, _ = _repo(tmp_path)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [{"name": "feishu-bot", "pid": 0, "pm2_env": {"status": "errored"}}])
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["ok"])
    D.restart_when_idle("feishu-bot", 0, root=r, sleep=lambda s: None, only_if_stale=True)
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])
    D.restart_when_idle("feishu-bot", 0, root=r, sleep=lambda s: None, only_if_stale=True)
    assert seen == [1, 1]


def test_restart_when_idle_guard_checked_inside_lock_after_waiting(tmp_path, monkeypatch):
    # Review medium red: whether the main tree caught up is judged only once before waiting for busy; it gets dirty while waiting and old code is restarted and stamped
    r, _ = _repo(tmp_path)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["ok"])
    f = D.mark_inflight("feishu-bot", "m1")
    state = {"dirty": ""}

    def tree_gets_dirty_meanwhile(_s):
        state["dirty"] = "主树脏,拉不到新代码"
        f.unlink(missing_ok=True)
    out = D.restart_when_idle("feishu-bot", 60, root=r, sleep=tree_gets_dirty_meanwhile, only_if_stale=True,
                              guard=lambda: (_lock_held("feishu-bot") and state["dirty"]))
    assert seen == [] and "拉不到新代码" in out[0] and "⚠" in out[0]


def test_reload_stale_after_pull_holds_the_restart_lock(tmp_path, monkeypatch):
    # Review high red: reload_stale run by autosync after pulling new commits doesn't take restart_lock -> concurrent delete/start with self-heal deploys
    r, _ = _repo(tmp_path)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])   # without the stand-in it really runs pm2 jlist and starts an unreapable God Daemon in the temp PM2_HOME
    held = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: held.append(_lock_held("feishu-bot")) or ["ok"])
    D.reload_stale("server", [BOT], r)
    assert held == [True]


def test_deps_behind_main_fetches_first_ignores_local_ahead_and_sees_deleted_dep(tmp_path):
    # Review red: (1) no fetch first (a dirty main tree means autosync doesn't fetch; origin/main is stale) -> can't see it's behind; (2) local ahead with dependency changes judged behind;
    # (3) dependency paths deleted on main (deps_hash empty) -> the whole service ignored
    r, g = _repo(tmp_path)
    sv = _sv()
    up = tmp_path / "up.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(r), str(up)], check=True, capture_output=True)
    g("remote", "add", "origin", str(up))
    g("fetch", "-q", "origin")
    assert not DP.deps_behind_main(r, sv)
    w = tmp_path / "w"                                       # someone pushed new dependencies to main elsewhere; local origin/main is still old
    subprocess.run(["git", "clone", "-q", str(up), str(w)], check=True, capture_output=True)
    gw = lambda *a: subprocess.run(["git", "-C", str(w), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                                   check=True, capture_output=True)
    (w / GW).write_text("new")
    gw("commit", "-qam", "dep on main"), gw("push", "-q", "origin", "HEAD:main")
    assert DP.deps_behind_main(r, sv)                        # (1) only visible after fetching itself
    g("pull", "-q", "--ff-only", "origin", "main")
    (r / GW).write_text("local ahead")
    g("commit", "-qam", "local ahead")
    assert not DP.deps_behind_main(r, sv)                    # (2) local already contains origin/main
    g("reset", "-q", "--hard", "origin/main")
    gw("rm", "-rq", "src/gideon/gateway"), gw("commit", "-qm", "move dep"), gw("push", "-q", "origin", "HEAD:main")
    assert DP.deps_behind_main(r, sv)                        # (3) dependency path gone on main counts as behind too


def test_reload_stale_rechecks_inside_lock_skips_fresh_or_busy(tmp_path, monkeypatch):
    # Review high red: reload_stale doesn't re-check after taking the lock -> a self-heal deploy just swapped code, or a new message is being handled, yet a second restart interrupts it
    r, _ = _repo(tmp_path)
    sv = _sv()
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["ok"])
    D.write_stamp("feishu-bot", {"rev": D.repo_rev(r), "deps_hash": D.deps_hash(r, sv), "pid": 7})
    assert "already on the new version" in D.reload_stale("server", [BOT], r)[0] and seen == []
    D.write_stamp("feishu-bot", {"rev": "x", "deps_hash": "old", "pid": 7})
    f = D.mark_inflight("feishu-bot", "m1")
    assert "processing messages" in D.reload_stale("server", [BOT], r)[0] and seen == []
    f.unlink()
    D.reload_stale("server", [BOT], r)
    assert seen == [1]


def test_deps_behind_main_diverged_only_counts_main_side_dep_changes(tmp_path):
    # Review medium red: when local and main diverge, comparing both ends directly -> only local changed dependencies, main has only unrelated commits, still judged behind
    r, g = _repo(tmp_path)
    sv = _sv()
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    (r / "README").write_text("x")
    g("add", "README"), g("commit", "-qm", "unrelated on main")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("reset", "-q", "--hard", "HEAD~1")
    (r / GW).write_text("local only")
    g("commit", "-qam", "local dep change")                  # diverged: local changes dependencies, main only unrelated commits
    assert not DP.deps_behind_main(r, sv)


def test_running_fresh_not_fooled_by_unreadable_deps_hash(tmp_path, monkeypatch):
    # Review medium red: dependency path deleted / git unreadable (deps_hash empty, version_stale empty too) -> reload_stale treats it as "already new" and skips
    r, g = _repo(tmp_path)
    sv = _sv()
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["ok"])
    g("rm", "-rq", "src/gideon/gateway"), g("commit", "-qm", "dep moved")
    assert D.deps_hash(r, sv) == "" and D.version_stale(sv, r, JL) == ""
    assert not D.running_fresh(sv, r, JL)
    D.reload_stale("server", [BOT], r)
    assert seen == [1]


def test_deps_behind_main_cherry_picked_main_change_is_not_behind(tmp_path):
    # Review medium red: main's dependency change already cherry-picked locally (same content) still judged behind
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / GW).write_text("fix")
    g("commit", "-qam", "fix on main")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("reset", "-q", "--hard", "HEAD~1")
    (r / "README").write_text("local"), g("add", "README"), g("commit", "-qm", "local unrelated")
    (r / GW).write_text("fix")
    g("commit", "-qam", "cherry-picked fix")
    assert not DP.deps_behind_main(r, sv)


def test_restart_when_idle_does_not_restart_when_deps_unreadable(tmp_path, monkeypatch):
    # Review high red: self-heal deploys (only_if_stale) restart even with unreadable dependencies -> possibly replacing a working process with incomplete code
    r, g = _repo(tmp_path)
    sv = _sv()
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["ok"])
    g("rm", "-rq", "src/gideon/gateway"), g("commit", "-qm", "dep moved")
    out = D.restart_when_idle("feishu-bot", 0, root=r, sleep=lambda s: None, only_if_stale=True)
    assert seen == [] and "⚠" in out[0] and "unjudgeable" in out[0]


def test_restart_when_idle_runs_slow_guard_before_busy_check(tmp_path, monkeypatch):
    # Review high red: checking busy first and then running the guard (needs fetch, seconds) -> new messages arriving meanwhile get interrupted by the following restart
    r, _ = _repo(tmp_path)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["ok"])
    marks = []

    def guard_while_message_arrives():
        if not marks:
            marks.append(D.mark_inflight("feishu-bot", "m-new"))   # a new message arrives while the guard runs
        return ""
    D.write_stamp("feishu-bot", {"rev": "x", "deps_hash": "old", "pid": 7})
    D.restart_when_idle("feishu-bot", 60, root=r, sleep=lambda s: marks[0].unlink(missing_ok=True), only_if_stale=True,
                        guard=guard_while_message_arrives)
    assert seen == [1] and not marks[0].exists()          # the restart happens after that message finishes


def test_deps_behind_main_cherry_pick_plus_other_local_change_in_same_dir(tmp_path):
    # Review medium red: comparing whole dependency dirs -> main's change already cherry-picked plus other local changes in the same dir still judged behind
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / GW).write_text("fix")
    g("commit", "-qam", "fix on main")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("reset", "-q", "--hard", "HEAD~1")
    (r / GW).write_text("fix")
    (r / "src/gideon/gateway/other.py").write_text("local")
    g("add", "-A"), g("commit", "-qm", "cherry-pick + local other")
    assert not DP.deps_behind_main(r, sv)


def test_deps_behind_main_strict_when_undecidable(tmp_path):
    # Review high red: when merge-base / diff fail, the pre-restart check also passes -> old code restarted and stamped
    sv = _sv()
    fail_mb = lambda root, *a: (128, "") if a[0] == "merge-base" else (0, "")
    assert DP.deps_behind_main(tmp_path, sv, fail_mb, strict=True)
    assert not DP.deps_behind_main(tmp_path, sv, fail_mb)                 # undecidable version re-check doesn't block done
    fail_diff = lambda root, *a: {"merge-base": (0, "abc"), "diff": (128, "fatal")}.get(a[0], (0, ""))
    assert DP.deps_behind_main(tmp_path, sv, fail_diff, strict=True)
    assert not DP.deps_behind_main(tmp_path, sv, fail_diff)


def test_deps_behind_main_sees_main_side_rename_old_path(tmp_path):
    # Review medium red: --name-only without --no-renames lists only target paths -> local already has a same-content new file but the old one remains, judged not behind
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / GW).write_text("some longer content so rename detection kicks in\n" * 5)
    g("commit", "-qam", "content")
    new = GW.replace("agent.py", "agent2.py")
    g("mv", GW, new), g("commit", "-qm", "rename on main")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("reset", "-q", "--hard", "HEAD~1")
    (r / new).write_text((r / GW).read_text())
    g("add", "-A"), g("commit", "-qm", "local copy, old kept")
    assert DP.deps_behind_main(r, sv)


def test_version_gate_fetch_failure_is_not_deployed(tmp_path, monkeypatch):
    # Review medium red: a failed fetch still judges "not behind" against an old origin/main -> network failures falsely report deployed
    r, _ = _repo(tmp_path)
    sv = _sv()
    D.write_stamp("feishu-bot", {"rev": D.repo_rev(r), "deps_hash": D.deps_hash(r, sv), "pid": 7})
    (r / "config" / "services.toml").write_text("")
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    real_run = DP.subprocess.run
    monkeypatch.setattr(DP.subprocess, "run", lambda argv, **kw: real_run(argv, **kw) if argv[0] == "git"
                        else subprocess.CompletedProcess(argv, 0, "", ""))     # no origin: a real fetch failure
    msg = DP.service_version_problem(r, sleep=lambda s: None, tries=1)
    assert "连不上远端" in msg
    from gideon.dev import selfheal as SH
    assert SH._TRANSIENT.search(msg)                             # self-heal backs off as a transient failure, not reported to people as a deploy failure


def test_reload_stale_busy_leaves_pending_so_reload_outdated_restarts_even_without_deps_hash(tmp_path, monkeypatch):
    # Review medium red: reload_stale hands off to reload_outdated when busy, but with the dependency path deleted version_stale returns empty -> never swapped even after busy
    r, g = _repo(tmp_path)
    sv = _sv()
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["ok"])
    g("rm", "-rq", "src/gideon/gateway"), g("commit", "-qm", "dep moved")
    f = D.mark_inflight("feishu-bot", "m1")
    D.reload_stale("server", [BOT], r)
    assert seen == []
    f.unlink()
    assert D.version_stale(sv, r, JL) == ""
    D.reload_outdated("server", r)
    assert seen == [1]
    D.reload_outdated("server", r)                               # the mark is cleared after a successful swap; no more restarts
    assert seen == [1]


def test_version_gate_counts_pending_restart_as_not_deployed(tmp_path, monkeypatch):
    # Review medium red: the version re-check ignores the pending-swap mark -> with dependency paths deleted (version_stale empty) an old process still running is judged deployed
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / "config" / "services.toml").write_text("")
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    monkeypatch.setattr(DP, "deps_behind_main", lambda root, sv, **k: False)
    monkeypatch.setattr(DP, "_git_timed", lambda root, *a: (0, ""))
    monkeypatch.setattr(DP.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(D, "version_stale", lambda *a: "")
    assert DP.service_version_problem(r, sleep=lambda s: None, tries=1) == ""
    D._pending("feishu-bot").parent.mkdir(parents=True, exist_ok=True)
    D._pending("feishu-bot").touch()
    assert "当时在忙还没换" in DP.service_version_problem(r, sleep=lambda s: None, tries=1)


def test_reload_outdated_clears_pending_inside_lock(tmp_path, monkeypatch):
    # Review medium red: deleting the mark after releasing the lock -> a fresh mark just left by another round gets deleted by mistake
    r, _ = _repo(tmp_path)
    sv = _sv()
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    D._pending("feishu-bot").parent.mkdir(parents=True, exist_ok=True)
    D._pending("feishu-bot").touch()
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: ["ok"])
    real_unlink = Path.unlink
    held = []

    def spy(self, *a, **k):
        if self.name.endswith(".pending"):
            held.append(_lock_held("feishu-bot"))
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", spy)
    D.reload_outdated("server", r)
    assert held == [True] and not D._pending("feishu-bot").exists()


def test_reload_outdated_keeps_pending_if_service_disappears_on_failure(tmp_path, monkeypatch):
    # Red: on failure there's no pending-swap mark; next round sees no process and skips, so the service stays offline.
    r, _ = _repo(tmp_path)
    sv = _sv()
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    replies = iter([["⚠ delete 读回失败"], ["读回 online 且换了新 pid"]])
    monkeypatch.setattr(D, "_restart_pm2", lambda *a, **kw: next(replies))
    assert D.reload_outdated("server", r, push=lambda *a: None, jlist=JL) == ["⚠ delete 读回失败"]
    assert D._pending(sv.id).exists()
    assert D.reload_outdated("server", r, jlist=[]) == ["读回 online 且换了新 pid"]
    assert not D._pending(sv.id).exists()


def test_restart_when_idle_restarts_pending_even_if_deps_unreadable_and_clears_mark(tmp_path, monkeypatch):
    # Review medium red: a pending swap (the pull diff already decided to swap) refused when dependencies are unreadable -> services with deleted dependencies can never swap; mark not cleared after swapping
    r, g = _repo(tmp_path)
    monkeypatch.setattr(D, "load_services", lambda root=None: [_sv()])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["ok"])
    g("rm", "-rq", "src/gideon/gateway"), g("commit", "-qm", "dep moved")
    D._pending("feishu-bot").parent.mkdir(parents=True, exist_ok=True)
    D._pending("feishu-bot").touch()
    D.restart_when_idle("feishu-bot", 0, root=r, sleep=lambda s: None, only_if_stale=True)
    assert seen == [1] and not D._pending("feishu-bot").exists()


def test_version_gate_strict_after_successful_fetch(tmp_path, monkeypatch):
    # Review high red: after a successful fetch, undecidable merge-base / diff still pass done as "not behind"
    r, _ = _repo(tmp_path)
    sv = _sv()
    (r / "config" / "services.toml").write_text("")
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    monkeypatch.setattr(D, "version_stale", lambda *a: "")
    monkeypatch.setattr(DP.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(DP, "_git_timed", lambda root, *a: (0, "") if a[0] == "fetch" else (128, "fatal"))
    assert "没跟上 main" in DP.service_version_problem(r, sleep=lambda s: None, tries=1)


def test_version_gate_unreadable_deps_is_not_deployed(tmp_path, monkeypatch):
    # Review medium red: with dependency paths unreadable (deps_hash empty, version_stale empty) the version re-check says deployed
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / "config" / "services.toml").write_text("")
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    monkeypatch.setattr(DP, "deps_behind_main", lambda root, sv, **k: False)
    monkeypatch.setattr(DP, "_git_timed", lambda root, *a: (0, ""))
    real_run = DP.subprocess.run
    monkeypatch.setattr(DP.subprocess, "run", lambda argv, **kw: real_run(argv, **kw) if argv[0] == "git"
                        else subprocess.CompletedProcess(argv, 0, "", ""))
    D.write_stamp("feishu-bot", {"rev": D.repo_rev(r), "deps_hash": D.deps_hash(r, sv), "pid": 7})
    assert DP.service_version_problem(r, sleep=lambda s: None, tries=1) == ""
    g("rm", "-rq", "src/gideon/gateway"), g("commit", "-qm", "dep moved")
    assert "判不了" in DP.service_version_problem(r, sleep=lambda s: None, tries=1)


def test_version_gate_untracked_file_in_deps_is_not_deployed(tmp_path, monkeypatch):
    # Review medium red: the version re-check ignores untracked / uncommitted files under dependency dirs -> the process may run extra code yet be judged deployed
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / "config" / "services.toml").write_text("")
    g("add", "-A"), g("commit", "-qm", "services.toml")
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    monkeypatch.setattr(DP, "deps_behind_main", lambda root, sv, **k: False)
    real_run = DP.subprocess.run
    monkeypatch.setattr(DP.subprocess, "run", lambda argv, **kw: real_run(argv, **kw) if argv[0] == "git"
                        and "fetch" not in argv else subprocess.CompletedProcess(argv, 0, "", ""))
    D.write_stamp("feishu-bot", {"rev": D.repo_rev(r), "deps_hash": D.deps_hash(r, sv), "pid": 7})
    assert DP.service_version_problem(r, sleep=lambda s: None, tries=1) == ""
    (r / "services/feishu_bot/extra.py").write_text("x")
    assert "没收进仓" in DP.service_version_problem(r, sleep=lambda s: None, tries=1)


def test_version_gate_dirty_deps_skips_autosync(tmp_path, monkeypatch):
    # Review high red: running autosync before checking dependency dirs for dirt -> autosync (status -uno can't see untracked files) first restarts
    # with code not in the repo and writes the stamp, and only then reports dirt
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / "config" / "services.toml").write_text("")
    g("add", "-A"), g("commit", "-qm", "services.toml")
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    monkeypatch.setattr(D, "version_stale", lambda *a: "")
    monkeypatch.setattr(DP, "deps_behind_main", lambda root, sv, **k: False)
    autosync_calls = []
    real_run = DP.subprocess.run
    monkeypatch.setattr(DP.subprocess, "run", lambda argv, **kw: real_run(argv, **kw) if argv[0] == "git"
                        and "fetch" not in argv else (argv[0] != "git" and autosync_calls.append(argv))
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    (r / "services/feishu_bot/extra.py").write_text("x")
    assert "没收进仓" in DP.service_version_problem(r, sleep=lambda s: None, tries=1)
    assert autosync_calls == []
    (r / "services/feishu_bot/extra.py").unlink()
    assert DP.service_version_problem(r, sleep=lambda s: None, tries=1) == ""
    assert len(autosync_calls) == 1


def test_reload_outdated_and_reload_stale_skip_when_untracked_file_in_deps(tmp_path, monkeypatch):
    # Review high red: autosync swaps code without looking at untracked files under dependency dirs -> the process reads code not in the repo while the stamp follows HEAD
    r, _ = _repo(tmp_path)
    sv = _sv()
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    seen = []
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: seen.append(1) or ["ok"])
    D.write_stamp("feishu-bot", {"rev": "x", "deps_hash": "old", "pid": 7})
    (r / "src/gideon/gateway/extra.py").write_text("x")
    out = D.reload_outdated("server", r)
    assert seen == [] and "没收进仓" in out[0] and "not restarted" in out[0]
    out = D.reload_stale("server", [BOT], r)
    assert seen == [] and "没收进仓" in out[0] and D._pending("feishu-bot").exists()   # leave a mark; picked up once committed
    (r / "src/gideon/gateway/extra.py").unlink()
    D.reload_outdated("server", r)
    assert seen == [1] and not D._pending("feishu-bot").exists()


def test_deps_behind_main_cherry_pick_then_more_local_edits_same_file_not_behind(tmp_path):
    # Review medium red: comparing whole file contents -> main's change already cherry-picked plus a later local change to the same file still judged behind;
    # comparing by patch-id, main really having changes local lacks must still be judged behind
    r, g = _repo(tmp_path)
    sv = _sv()
    body = [f"line{i}\n" for i in range(12)]
    (r / GW).write_text("".join(body))
    g("commit", "-qam", "body")
    (r / GW).write_text("".join(body[:2] + ["fix\n"] + body[3:]))
    g("commit", "-qam", "fix on main")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("reset", "-q", "--hard", "HEAD~1")
    g("cherry-pick", "-x", "origin/main")                     # -x: without it a cherry-pick in the same second yields the same commit
    (r / GW).write_text("".join(body[:2] + ["fix\n"] + body[3:10] + ["local more\n"] + body[11:]))
    g("commit", "-qam", "local more on same file")
    assert not DP.deps_behind_main(r, sv, fetch=False, strict=True)
    g("checkout", "-q", "origin/main")
    (r / GW).write_text("".join(body[:2] + ["fix\n"] + body[3:6] + ["main second\n"] + body[7:]))
    g("commit", "-qam", "second fix on main")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("checkout", "-q", "main")
    assert DP.deps_behind_main(r, sv, fetch=False, strict=True)


def test_deps_behind_main_cherry_pick_then_revert_is_behind(tmp_path):
    # Review high red: only checking whether the patch-id appears in local history -> cherry-picked then reverted, main's fix not in the file, still judged caught up
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / GW).write_text("fix")
    g("commit", "-qam", "fix on main")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("reset", "-q", "--hard", "HEAD~1")
    g("cherry-pick", "-x", "origin/main")
    g("revert", "--no-edit", "HEAD")
    assert DP.deps_behind_main(r, sv, fetch=False, strict=True)


def test_deps_behind_main_sees_change_only_introduced_by_merge_commit_on_main(tmp_path):
    # Review high red: git log --no-merges misses dependencies hand-edited in main's merge commits -> behind judged caught up
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / BOT).write_text("local\n")
    g("commit", "-qam", "local bot change")                  # another local dependency change; HEAD and main contents must differ
    g("checkout", "-q", "-b", "side", "HEAD~1")
    (r / "README").write_text("side"), g("add", "README"), g("commit", "-qm", "side")
    g("checkout", "-q", "-b", "m", "HEAD~1")
    g("merge", "-q", "--no-ff", "--no-commit", "side")
    (r / GW).write_text("evil merge fix")
    g("add", GW), g("commit", "-qm", "merge side with fix")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("checkout", "-q", "main")
    assert DP.deps_behind_main(r, sv, fetch=False, strict=True)


def test_version_gate_rechecks_dirty_deps_after_autosync(tmp_path, monkeypatch):
    # Review medium red: dependency dirs checked for dirt only once before autosync -> files written into them during autosync / re-check still judged deployed
    r, g = _repo(tmp_path)
    sv = _sv()
    (r / "config" / "services.toml").write_text("")
    g("add", "-A"), g("commit", "-qm", "services.toml")
    monkeypatch.setattr(D, "load_services", lambda root=None: [sv])
    monkeypatch.setattr("gideon.hostid.host_id", lambda: "server")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: JL)
    monkeypatch.setattr(D, "version_stale", lambda *a: "")
    monkeypatch.setattr(DP, "deps_behind_main", lambda root, sv, **k: False)
    real_run = DP.subprocess.run

    def run(argv, **kw):
        if argv[0] == "git" and "fetch" not in argv:
            return real_run(argv, **kw)
        if argv[0] != "git":                                  # someone writes a file into the dependency dir while autosync runs
            (r / "services/feishu_bot/extra.py").write_text("x")
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(DP.subprocess, "run", run)
    assert "没收进仓" in DP.service_version_problem(r, sleep=lambda s: None, tries=1)


def test_deps_behind_main_conflicts_count_as_behind(tmp_path):
    # Review high red: on merge-tree conflicts (main deletes a file that local changed / cherry-pick then revert and change adjacent lines) only clean merge
    # changes or patch-ids are considered -> wrongly judged caught up with main
    r, g = _repo(tmp_path)
    sv = _sv()
    g("rm", "-q", GW), g("commit", "-qm", "main deletes dep file")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("reset", "-q", "--hard", "HEAD~1")
    (r / GW).write_text("local edit")
    g("commit", "-qam", "local edits the file main deleted")
    assert DP.deps_behind_main(r, sv, fetch=False, strict=True)
    g("reset", "-q", "--hard", "origin/main~1")
    (r / GW).write_text("fix")
    g("commit", "-qam", "fix on main")
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("reset", "-q", "--hard", "HEAD~1")
    g("cherry-pick", "-x", "origin/main")
    g("revert", "--no-edit", "HEAD")
    (r / GW).write_text("local rewrite")
    g("commit", "-qam", "local rewrites same line")
    assert DP.deps_behind_main(r, sv, fetch=False, strict=True)
