# -*- coding: utf-8 -*-
"""Local disk cleanup (src/gideon/dev/diskclean.py, design doc docs/design/diskclean.md).

Worktrees use real git (bare repo + clone in a temp dir, no network); backlog / Synology / open-file table are always faked.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.dev import diskclean as D

NOW = time.time()
DAY = 86400


def month(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m") + ".log"


def iso(days_ago: float) -> str:
    return datetime.fromtimestamp(NOW - days_ago * DAY, timezone.utc).isoformat()


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(cwd), *args],
                          check=True, capture_output=True, text=True).stdout


def age(p: Path, days: float) -> None:
    """Set the mtime of the whole tree at p to days ago."""
    t = NOW - days * DAY
    for dp, dns, fns in os.walk(p):
        for n in dns + fns:
            os.utime(Path(dp) / n, (t, t), follow_symlinks=False)
    os.utime(p, (t, t), follow_symlinks=False)


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    state = home / ".local/state/gideon"
    base = state / "worktrees"
    base.mkdir(parents=True)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    sh(repo, "checkout", "-q", "-b", "main")
    (repo / "a.txt").write_text("a")
    (repo / ".gitignore").write_text(".rules-gate/\n")
    sh(repo, "add", ".")
    sh(repo, "commit", "-q", "-m", "init")
    sh(repo, "push", "-q", "origin", "main")
    items: dict[str, SimpleNamespace] = {}

    def add_wt(item_id: str, status: str, days: float) -> Path:
        wt = base / item_id
        sh(repo, "worktree", "add", "-q", "-B", f"dispatch/{item_id}", str(wt), "origin/main")
        items[item_id] = SimpleNamespace(status=status, updated=iso(days))
        return wt

    def get_item(i: str):
        if i not in items:
            raise KeyError(f"no {i}")
        return items[i]

    conf = D.Conf(armed=True, grace_days=3, log_days=30, sweeps=(
        D.Sweep("review-scratch", ("~/.local/state/gideon",), ("review-*",), 14),
        D.Sweep("state-bak", ("~/.local/state/gideon/ops", "~/services/hnm"), ("*.bak-*", "*.bak"), 14),
        D.Sweep("claude-sessions", ("~/.local/state/gideon/agents/claude-home/*/projects",
                                    "~/.local/state/gideon/agents/claude-home/*/projects/*"), ("*",), 30),
    ))

    def run(execute=True, **kw):
        args = dict(conf=conf, home=home, repo=repo, worktree_base=base, get_item=get_item, logs={},
                    opened=lambda: D.OpenFiles(frozenset()), now=NOW, execute=execute)
        args.update(kw)
        return D.run_once(**args)
    return SimpleNamespace(home=home, state=state, base=base, repo=repo, items=items, add_wt=add_wt, run=run,
                           conf=conf, get_item=get_item)


def wt_list(repo: Path) -> str:
    return sh(repo, "worktree", "list", "--porcelain")


def prunable(repo: Path) -> bool:
    return any(ln.startswith("prunable") for ln in wt_list(repo).splitlines())


# ---------------------------------------------------------------- worktree

def test_done_worktree_removed_active_ones_kept_second_run_zero(env):
    """done/dropped for 3 days → deleted (with branch); blocked / doing / open / just-done untouched; second run deletes 0, nothing prunable.
    Red: loosened status criteria / grace_days ignored / no prune after delete / branch not deleted."""
    gone = [env.add_wt("bl-aaaaaaa1", "done", 5), env.add_wt("bl-aaaaaaa2", "dropped", 10)]
    kept = [env.add_wt("bl-bbbbbbb1", "blocked", 30), env.add_wt("bl-bbbbbbb2", "doing", 30),
            env.add_wt("bl-bbbbbbb3", "open", 30), env.add_wt("bl-bbbbbbb4", "done", 1)]
    rep = env.run()
    assert rep.errors == []
    assert sorted(rep.deleted) == sorted(str(p) for p in gone)
    for p in gone:
        assert not p.exists()
    for p in kept:
        assert p.is_dir()
    out = wt_list(env.repo)
    assert not prunable(env.repo) and "bl-aaaaaaa1" not in out and "bl-bbbbbbb1" in out
    assert "dispatch/bl-aaaaaaa1" not in sh(env.repo, "branch", "--list")
    rep2 = env.run()
    assert rep2.deleted == [] and rep2.candidates == [] and rep2.errors == []


def test_dirty_or_unpushed_worktree_kept(env):
    """Uncommitted changes / commits not on any remote branch → untouched. Red: drop the status or rev-list check."""
    dirty = env.add_wt("bl-ccccccc1", "done", 9)
    (dirty / "new.txt").write_text("x")
    unpushed = env.add_wt("bl-ccccccc2", "done", 9)
    (unpushed / "b.txt").write_text("b")
    sh(unpushed, "add", "b.txt")
    sh(unpushed, "commit", "-q", "-m", "local")
    rep = env.run()
    assert rep.deleted == []
    why = {Path(k["path"]).name: k["why"] for k in rep.kept}
    assert "uncommitted" in why["bl-ccccccc1"] and "unpushed" in why["bl-ccccccc2"]
    assert dirty.is_dir() and unpushed.is_dir()


def test_unknown_item_or_unparsable_time_kept(env):
    """Backlog unreadable / updated unparsable = unjudgeable, untouched. Red: unreadable treated as done."""
    a = env.add_wt("bl-ddddddd1", "done", 9)
    env.items.pop("bl-ddddddd1")
    b = env.add_wt("bl-ddddddd2", "done", 9)
    env.items["bl-ddddddd2"].updated = "?"
    rep = env.run()
    assert rep.deleted == [] and a.is_dir() and b.is_dir()


def test_dry_run_and_unarmed_delete_nothing(env):
    """Dry run by default; with armed=false --execute is still a dry run. Red: dry run deletes / armed ignored."""
    wt = env.add_wt("bl-eeeeeee1", "done", 9)
    rep = env.run(execute=False)
    assert rep.mode == "dry-run" and len(rep.candidates) == 1 and wt.is_dir()
    unarmed = D.Conf(False, 3, 30, env.conf.sweeps)
    rep = env.run(conf=unarmed)
    assert rep.mode == "dry-run" and "armed" in rep.note and wt.is_dir()


def test_leftover_only_rules_gate_removed_other_unregistered_kept(env):
    """Leftover .rules-gate dir written back by hooks after worktree removal is deleted; unregistered dirs with other content are untouched. Red: loosened leftover criteria."""
    left = env.base / "bl-fffffff1"
    (left / ".rules-gate").mkdir(parents=True)
    (left / ".rules-gate" / "s.json").write_text("{}")
    env.items["bl-fffffff1"] = SimpleNamespace(status="done", updated=iso(9))
    other = env.base / "bl-fffffff2"
    (other / ".rules-gate").mkdir(parents=True)
    (other / "work.py").write_text("x")
    env.items["bl-fffffff2"] = SimpleNamespace(status="done", updated=iso(9))
    rep = env.run()
    assert rep.deleted == [str(left)] and not left.exists() and other.is_dir()


def test_prepush_clean_copy_removed_when_old(env):
    """Leaked one-off detached worktree from pre-push diagnostics: deleted after 3 days, new ones (possibly in use) untouched. Red: age ignored."""
    old = env.base / ".gideon-prepush-clean-old1"
    young = env.base / ".gideon-prepush-clean-new1"
    for p in (old, young):
        sh(env.repo, "worktree", "add", "-q", "--detach", str(p), "main")
    age(old, 6)
    rep = env.run()
    assert rep.deleted == [str(old)] and young.is_dir()
    assert not prunable(env.repo)


def test_never_removes_its_own_tree(env):
    """The worktree the cleanup runs in (the repo itself is some item's worktree) is not deleted. Red: drop the here check."""
    wt = env.add_wt("bl-99999991", "done", 9)
    rep = env.run(repo=wt)
    assert rep.deleted == [] and wt.is_dir()


# ---------------------------------------------------------------- Allow-listed sweeps

def test_review_dir_with_nested_worktrees_removed_without_prunable(env):
    """review-* containing an at-<sha> worktree: detach it via git, then delete the whole dir; readback shows nothing prunable. Red: plain rmtree."""
    rv = env.state / "review-gb12345678"
    rv.mkdir()
    sh(env.repo, "worktree", "add", "-q", "--detach", str(rv / "at-1"), "main")
    (rv / "out.log").write_text("x")
    age(rv, 20)
    rep = env.run()
    assert rep.errors == [] and rep.deleted == [str(rv)] and not rv.exists()
    assert not prunable(env.repo) and "review-gb" not in wt_list(env.repo)


def test_review_dir_with_dirty_nested_worktree_kept(env):
    """Nested worktree with uncommitted changes → whole dir untouched. Red: nested worktrees not checked."""
    rv = env.state / "review-gb2"
    rv.mkdir()
    sh(env.repo, "worktree", "add", "-q", "--detach", str(rv / "at-1"), "main")
    (rv / "at-1" / "dirty.txt").write_text("x")
    age(rv, 20)
    rep = env.run()
    assert rep.deleted == [] and rv.is_dir() and rep.errors == []      # kept at listing time, not refused by git halfway through deletion
    assert any(k["path"] == str(rv) and "uncommitted" in k["why"] for k in rep.kept)


def test_stray_git_repo_inside_sweep_kept(env):
    """A sweep entry containing a .git not in the registry (someone else's repo / registry unreadable) → untouched. Red: drop the _git_dirs check."""
    rv = env.state / "review-gb3"
    (rv / "sub" / ".git").mkdir(parents=True)
    age(rv, 20)
    rep = env.run()
    assert rep.deleted == [] and rv.is_dir()


def test_bak_files_by_age_and_pattern(env):
    """*.bak-* / *.bak deleted after 14 days; new, non-matching and protected names untouched. Red: age ignored / match loosened."""
    ops = env.state / "ops"
    hnm = env.home / "services/hnm"
    ops.mkdir()
    hnm.mkdir(parents=True)
    old1, old2 = ops / "q.txt.bak-1", hnm / "config.json.bak"
    young, live = ops / "q.txt.bak-2", ops / "queue.txt"
    for p in (old1, old2, young, live):
        p.write_text("x")
    for p in (old1, old2, live):
        age(p, 20)
    age(young, 5)
    rep = env.run()
    assert sorted(rep.deleted) == sorted([str(old1), str(old2)])
    assert young.exists() and live.exists()


def test_symlink_and_protected_never_removed(env):
    """Symlink entries are neither deleted nor followed; dirs with credential names in the subtree aren't deleted. Red: following symlinks / dropping PROTECTED_NAMES."""
    ops = env.state / "ops"
    ops.mkdir()
    target = env.home / "precious"
    target.mkdir()
    (target / "keep").write_text("x")
    (ops / "link.bak").symlink_to(target)
    cred = ops / "creds.bak"
    cred.mkdir()
    (cred / "credentials.json").write_text("{}")
    age(ops, 40)
    age(target, 40)
    rep = env.run()
    assert rep.deleted == [] and (target / "keep").exists() and (cred / "credentials.json").exists()


def test_claude_sessions_old_removed_new_and_config_kept(env):
    """Claude sessions: session files / sidecar dirs / whole project dirs older than 30 days deleted; new sessions, .claude.json and settings.json untouched.
    Red: days criterion inverted / sweep reaches the top level of the config dir."""
    home = env.state / "agents/claude-home/dispatch"
    proj = home / "projects"
    oldp, livep = proj / "-old-proj", proj / "-live-proj"
    for p in (oldp, livep):
        p.mkdir(parents=True)
    (oldp / "s1.jsonl").write_text("x")
    (livep / "s2.jsonl").write_text("x")
    (livep / "s2").mkdir()
    (livep / "s2" / "t.txt").write_text("x")
    (livep / "s3.jsonl").write_text("x")
    (home / ".claude.json").write_text("{}")
    (home / "settings.json").write_text("{}")
    age(home, 40)
    for p in (livep / "s3.jsonl", livep):
        os.utime(p, (NOW, NOW))
    rep = env.run()
    assert sorted(rep.deleted) == sorted([str(oldp), str(livep / "s2"), str(livep / "s2.jsonl")])
    assert (livep / "s3.jsonl").exists() and (home / ".claude.json").exists() and (home / "settings.json").exists()


@pytest.mark.parametrize("dirs,match,days", [
    (("~/elsewhere",), ("*.bak",), 14),                     # not under an allowed root
    (("/etc",), ("*.bak",), 14),                            # doesn't start with ~/
    (("~/.local/state/gideon/../x",), ("*",), 14),          # ..
    (("~/.local/state/gideon/*",), ("*.bak",), 14),         # wildcard at the first level under the root
    (("~/services/*",), ("*.bak",), 14),
    (("~/.local/state/gideon/face",), ("*",), 14),          # forbidden area
    (("~/.local/state/gideon/worktrees",), ("*",), 14),
    (("~/.local/state/gideon/ops",), ("a/b",), 14),         # match contains a path
    (("~/.local/state/gideon/ops",), ("*.bak",), 1),        # below the floor
])
def test_check_conf_rejects_bad_sweeps(dirs, match, days):
    """Config self-check blocks reckless sweeps. Red: loosen any rule in check_conf."""
    with pytest.raises(ValueError):
        D.check_conf(D.Conf(True, 3, 30, (D.Sweep("x", dirs, match, days),)))


def test_repo_config_is_valid():
    """The repo's config/diskclean.toml passes the self-check and every sweep has a why. Red: broken config."""
    conf = D.load_conf()
    assert conf.grace_days >= D.MIN_DAYS and conf.sweeps
    assert all(s.why for s in conf.sweeps)


# ---------------------------------------------------------------- Local service logs

@pytest.fixture
def logenv(env, tmp_path):
    log = env.state / "svc/run.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"x" * 100)
    age(log, 40)
    st = log.stat()
    stage = tmp_path / "stage"
    (stage / "svc").mkdir(parents=True)
    ns = SimpleNamespace(log=log, stage=stage, offsets={"svc": {"ino": st.st_ino, "offset": 100}},
                         remote=lambda sid: {month(log.stat().st_mtime): 100})

    def run(**kw):
        args = dict(logs={"svc": log}, offsets=ns.offsets, stage=stage, remote=ns.remote)
        args.update(kw)
        return env.run(**args)
    ns.run = run
    return ns


def test_old_shipped_log_removed(logenv):
    """≥ 30 days, watermark covers it, Synology has enough bytes, no process has it open → deleted. Red: criteria inverted."""
    rep = logenv.run()
    assert rep.deleted == [str(logenv.log)] and not logenv.log.exists()


@pytest.mark.parametrize("case", ["watermark", "open", "unknown_open", "blind_uid", "remote_fail", "remote_short",
                                  "stage_pending", "sizes_pending", "young", "last_month_missing"])
def test_log_kept_when_not_proven_shipped(logenv, case):
    """If any item can't prove "the Synology has a complete copy and nobody is writing", don't delete. Red: drop the corresponding check."""
    kw = {}
    if case == "watermark":
        logenv.offsets["svc"]["offset"] = 50
    elif case == "open":
        kw["opened"] = lambda: D.OpenFiles(frozenset({str(logenv.log)}))
    elif case == "unknown_open":
        kw["opened"] = lambda: None
    elif case == "blind_uid":                 # another user's process fds are unreadable and the file is world-writable → unjudgeable
        os.chmod(logenv.log, 0o666)
        kw["opened"] = lambda: D.OpenFiles(frozenset(), frozenset({os.getuid() + 12345}))
    elif case == "remote_fail":
        def boom(sid):
            raise RuntimeError("nas down")
        kw["remote"] = boom
    elif case == "remote_short":
        kw["remote"] = lambda sid: {month(logenv.log.stat().st_mtime): 99}
    elif case == "last_month_missing":        # cumulative bytes suffice, but the file for the month of the last write is missing (lost / broken)
        kw["remote"] = lambda sid: {"2001-01.log": 1000}
    elif case == "stage_pending":             # unverified stage month files remain: same name and size on the Synology doesn't count (content may differ)
        (logenv.stage / "svc" / "2026-11.log").write_bytes(b"y" * 10)
        kw["remote"] = lambda sid: {"2026-10.log": 100, "2026-11.log": 10}
    elif case == "sizes_pending":
        logenv.offsets["svc"]["sizes"] = {"2026-11.log": 10}
    elif case == "young":
        os.utime(logenv.log, (NOW - 5 * DAY, NOW - 5 * DAY))
    rep = logenv.run(**kw)
    assert rep.deleted == [] and logenv.log.exists()


# ---------------------------------------------------------------- Logging / readback

def test_plan_logged_before_delete_and_result_after(env):
    """Write the plan line (with the whole list) first, delete, then write the result line. Red: no plan line / wrong order."""
    ops = env.state / "ops"
    ops.mkdir()
    (ops / "a.bak").write_text("x")
    age(ops / "a.bak", 20)
    seen = []
    real = D.remove_path

    def spy(p):
        rows = [json.loads(x) for x in (D.state_dir() / "history.jsonl").read_text().splitlines()]
        seen.append([r["kind"] for r in rows])
        assert rows[-1]["kind"] == "plan" and rows[-1]["candidates"][0]["path"] == str(p)
        real(p)
    D.remove_path, orig = spy, D.remove_path
    try:
        env.run()
    finally:
        D.remove_path = orig
    rows = [json.loads(x) for x in (D.state_dir() / "history.jsonl").read_text().splitlines()]
    assert seen == [["plan"]] and [r["kind"] for r in rows] == ["plan", "result"]
    assert rows[-1]["deleted"] == [str(ops / "a.bak")]
    assert json.loads((D.state_dir() / "last-plan.json").read_text())["candidates"]


def test_readback_mismatch_reported(env, monkeypatch):
    """Deletion "succeeded" but readback still finds it → error (rc=1), not counted as deleted. Red: no readback, trusting the delete call."""
    ops = env.state / "ops"
    ops.mkdir()
    (ops / "a.bak").write_text("x")
    age(ops / "a.bak", 20)
    monkeypatch.setattr(D, "remove_path", lambda p: None)
    rep = env.run()
    assert rep.deleted == [] and any("still present" in e for e in rep.errors)


def test_worktree_list_failure_touches_no_worktree(env):
    """git worktree list fails → worktrees untouched, and sweep entries containing git are untouched too. Red: deleting dirs anyway when the list fails."""
    wt = env.add_wt("bl-77777771", "done", 9)
    rv = env.state / "review-gb7"
    rv.mkdir()
    sh(env.repo, "worktree", "add", "-q", "--detach", str(rv / "at-1"), "main")
    age(rv, 20)
    real = D.git_runner()

    def git(cwd, *args):
        if args[:2] == ("worktree", "list"):
            return 1, "boom"
        return real(cwd, *args)
    rep = env.run(git=git)
    assert rep.deleted == [] and wt.is_dir() and rv.is_dir() and rep.errors


def test_preexisting_prunable_entry_pruned(env):
    """Prunable entries already in the registry (dir deleted by someone long ago) → pruned this round; readback shows nothing prunable.
    Red: prune only when this round removed a worktree / no prune."""
    gone = env.base / "bl-66666661"
    sh(env.repo, "worktree", "add", "-q", "--detach", str(gone), "main")
    import shutil
    shutil.rmtree(gone)
    assert prunable(env.repo)
    rep = env.run()
    assert rep.errors == [] and not prunable(env.repo)


def test_locked_nested_worktree_blocks_whole_dir(env):
    """Nested worktree is locked (someone wants it kept): git can't detach it → the whole dir stays and an error is recorded.
    Red: rmtree directly without git worktree remove."""
    rv = env.state / "review-gb8"
    rv.mkdir()
    sh(env.repo, "worktree", "add", "-q", "--detach", str(rv / "at-1"), "main")
    sh(env.repo, "worktree", "lock", str(rv / "at-1"))
    age(rv, 20)
    rep = env.run()
    assert rv.is_dir() and (rv / "at-1" / "a.txt").exists() and rep.errors and rep.deleted == []


def test_diskclean_server_service_registered():
    """Scheduled job diskclean-server: on server, runs `disk clean --execute`; the command line parses and logs land in diskclean/.
    Red: registered on the wrong machine / wrong command / CLI not wired."""
    import shlex
    from gideon.dev import cli
    from gideon.dev import deploy as DP
    sv = next(s for s in DP.load_services() if s.id == "diskclean-server")
    assert sv.host == "server" and sv.kind == "cron"
    argv = shlex.split(sv.command)
    assert argv[0] == "bin/gideon-dev"
    a = cli.build_parser().parse_args(argv[1:])
    assert (a.cmd, a.verb, a.execute) == ("disk", "clean", True)
    assert "diskclean/" in sv.log


def test_blind_uid_that_cannot_write_does_not_block(logenv):
    """Another user whose fds are unreadable can't write this file (0644, owned by me) → doesn't block. Red: any blind spot blocks everything / write-permission check inverted."""
    os.chmod(logenv.log, 0o644)
    rep = logenv.run(opened=lambda: D.OpenFiles(frozenset(), frozenset({os.getuid() + 12345})))
    assert rep.deleted == [str(logenv.log)]


def test_log_opened_between_plan_and_delete_kept(logenv):
    """Nobody had it open at listing time, but the pre-delete recheck finds it open → not deleted, not an error. Red: no recheck before delete."""
    calls = []

    def opened():
        calls.append(1)
        return D.OpenFiles(frozenset({str(logenv.log)}) if len(calls) > 1 else frozenset())
    rep = logenv.run(opened=opened)
    assert rep.deleted == [] and logenv.log.exists() and rep.errors == []
    assert any("pre-delete recheck" in k["why"] for k in rep.kept)


def test_sweep_entry_touched_after_plan_kept(env):
    """Entry written again after listing → kept by the pre-delete recheck. Red: recheck ignores mtime."""
    ops = env.state / "ops"
    ops.mkdir()
    f = ops / "a.bak"
    f.write_text("x")
    age(f, 20)
    rep = env.run(execute=False, record=False)
    assert len(rep.candidates) == 1
    os.utime(f, (NOW, NOW))
    D._execute(rep, env.repo, D.git_runner(), lambda: D.OpenFiles(frozenset()))
    assert f.exists() and rep.deleted == [] and rep.errors == []


@pytest.mark.parametrize("name,removed", [
    ("src/__pycache__/m.cpython-315.pyc", True),
    (".pytest_cache/v", True),
    ("knowledge/x/y.md", True),
    (".venv/lib", False),
    ("secrets.toml", False),
    (".local/token.json", False),
])
def test_worktree_ignored_files_only_caches_allowed(env, name, removed):
    """git worktree remove deletes ignored files too: only rebuildable caches pass; other ignored files (credentials / venv) stay.
    Red: status without --ignored / loosened allow-list."""
    (env.repo / ".gitignore").write_text("__pycache__/\n*.pyc\n.pytest_cache/\n.venv/\nsecrets*.toml\nknowledge/\n"
                                         ".rules-gate/\n.local/\n")
    sh(env.repo, "commit", "-q", "-am", "ignore")
    sh(env.repo, "push", "-q", "origin", "main")
    wt = env.add_wt("bl-55555551", "done", 9)
    f = wt / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x")
    env.run()
    assert (not wt.exists()) is removed


def test_worktree_reopened_after_plan_kept(env):
    """Backlog item reopened after listing → kept by the pre-delete recheck. Red: recheck doesn't re-query backlog status."""
    wt = env.add_wt("bl-44444441", "done", 9)
    rep = env.run(execute=False, record=False)
    assert [c["path"] for c in rep.candidates] == [str(wt)]
    env.items["bl-44444441"].status = "open"
    D._execute(rep, env.repo, D.git_runner(), lambda: D.OpenFiles(frozenset()), get_item=env.get_item)
    assert wt.is_dir() and rep.deleted == [] and rep.errors == []


def test_git_repo_appearing_after_plan_kept(env):
    """A git repo appeared in the entry after listing (mtime still old) → kept by the pre-delete recheck. Red: recheck doesn't rescan .git."""
    rv = env.state / "review-gb9"
    rv.mkdir()
    (rv / "x.log").write_text("x")
    age(rv, 20)
    rep = env.run(execute=False, record=False)
    assert len(rep.candidates) == 1
    (rv / "sub" / ".git").mkdir(parents=True)
    age(rv, 30)
    D._execute(rep, env.repo, D.git_runner(), lambda: D.OpenFiles(frozenset()))
    assert (rv / "sub" / ".git").is_dir() and rep.deleted == []
