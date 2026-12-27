# -*- coding: utf-8 -*-
"""Push trio: landed check, per-machine pre-push serial lock, push-hold. Everything runs real git in temp repos; no network."""
from __future__ import annotations

import fcntl
import io
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from gideon.dev import cli as DCLI
from gideon.dev import enforcedrun as EF
from gideon.dev import pushgate as P

ZERO = "0" * 40


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """origin (bare) + work (clone, one init pushed) + other (another clone, simulating another session)."""
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)
    origin, work, other = tmp_path / "origin.git", tmp_path / "work", tmp_path / "other"
    sh("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    sh("clone", "-q", str(origin), str(work), cwd=tmp_path)
    commit(work, "a.txt", "1\n", "init")
    sh("push", "-q", "origin", "HEAD:main", cwd=work)
    sh("clone", "-q", str(origin), str(other), cwd=tmp_path)
    return origin, work, other


def sh(*a, cwd) -> str:
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(where: Path, name: str, text: str, msg: str) -> str:
    (where / name).write_text(text)
    sh("add", name, cwd=where)
    sh("commit", "-q", "-m", msg, cwd=where)
    return sh("rev-parse", "HEAD", cwd=where)


def refline(where: Path, local: str = "HEAD", remote_sha: str | None = None) -> str:
    lsha = sh("rev-parse", local, cwd=where)
    rsha = remote_sha if remote_sha is not None else sh("rev-parse", "origin/main", cwd=where)
    return f"refs/heads/main {lsha} refs/heads/main {rsha}\n"


def run_cli(where: Path, monkeypatch, *argv, stdin: str = "") -> tuple[int, str]:
    monkeypatch.chdir(where)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    rc = DCLI.main(list(argv))
    return rc, out.getvalue()


# ================================================================ landed

def test_landed_three_states_and_cli_rc(repo, monkeypatch):
    # Red when: landed collapses into two states (undecidable treated as not pushed -> people re-push) / a local commit is judged on origin / rc not 0/1/2
    origin, work, _ = repo
    head = sh("rev-parse", "HEAD", cwd=work)
    [r] = P.check_landed(work, ["HEAD"])
    assert r.state == P.LANDED and r.sha == head
    local = commit(work, "b.txt", "x\n", "local")
    [r] = P.check_landed(work, [local])
    assert r.state == P.NOT_LANDED
    [r] = P.check_landed(work, ["deadbeef"])                     # unknown locally -> unknown, not not-landed
    assert r.state == P.UNKNOWN and "not known locally" in r.why
    assert P.overall([]) == P.UNKNOWN                            # checked nothing != all delivered
    rc, out = run_cli(work, monkeypatch, "landed", "HEAD")
    assert rc == 1 and "not-landed" in out.splitlines()[-1]
    sh("push", "-q", "origin", "HEAD:main", cwd=work)
    rc, out = run_cli(work, monkeypatch, "landed")               # defaults to HEAD
    assert rc == 0 and out.splitlines()[-1].startswith("✅ landed")
    rc, out = run_cli(work, monkeypatch, "landed", "HEAD", "deadbeef", "--json")
    j = json.loads(out)
    assert rc == 2 and j["overall"] == P.UNKNOWN and [c["state"] for c in j["commits"]] == [P.LANDED, P.UNKNOWN]


def test_landed_unknown_when_fetch_fails_and_landed_when_carried_by_other_push(repo):
    # Red when: a failed fetch still judges "not pushed" from a stale origin/main / only trusting local origin/main without fetching (missing pushes by others)
    origin, work, other = repo
    c = commit(work, "b.txt", "x\n", "mine")
    sh("fetch", "-q", str(work), "HEAD", cwd=other)                # another session got my commit and pushed it for me
    sh("push", "-q", "origin", "FETCH_HEAD:main", cwd=other)
    assert P.check_landed(work, [c], fetch=False)[0].state == P.NOT_LANDED   # no fetch: local origin/main is stale
    assert P.check_landed(work, [c])[0].state == P.LANDED                    # after fetch: delivered, do NOT push again
    sh("remote", "set-url", "origin", str(origin) + "-gone", cwd=work)
    [r] = P.check_landed(work, [c])
    assert r.state == P.UNKNOWN and "could not fetch the remote" in r.why


def test_landed_summary_last_line_stands_alone():
    # Red when: the summary line doesn't state the action (tail -1 can't tell whether to push) / unknown written as "not pushed"
    res = [P.Landing("a", "a" * 40, P.LANDED, ""), P.Landing("b", "b" * 40, P.NOT_LANDED, "")]
    assert "go push" in P.summary(res, "origin/main")
    res.append(P.Landing("c", "", P.UNKNOWN, ""))
    s = P.summary(res, "origin/main")
    assert s.startswith("⚠ unknown") and "must NOT be treated as undelivered" in s and P.RC[P.overall(res)] == 2


# ================================================================ pre-push serial lock

def test_wait_budget_derived_from_suite_wall_and_clamped():
    # Red when: the wait cap is a constant shorter than one full run (the queue can't form) / an invalid env becomes unbounded or negative
    assert P.wait_budget({}) == P.QUEUE_DEPTH * P.SUITE_WALL_S >= 3 * P.SUITE_WALL_S
    assert P.wait_budget({P.WAIT_ENV: "abc"}) == P.wait_budget({})
    assert P.wait_budget({P.WAIT_ENV: "nan"}) == P.wait_budget({})
    assert P.wait_budget({P.WAIT_ENV: "-5"}) == 0.0
    assert P.wait_budget({P.WAIT_ENV: "99999"}) == P.MAX_WAIT_S
    assert P.wait_budget({P.WAIT_ENV: "0"}) == 0.0


def test_second_prepush_queues_then_runs_after_first_releases(tmp_path):
    # Red when: a second pre-push runs the full suite in parallel without waiting / gets the lock but doesn't run
    order = []

    def holder():
        with P.prepush_lock(wait_s=5, cwd="first", log=io.StringIO()) as (got, _, _):
            order.append(("first", got))
            time.sleep(0.6)
            order.append(("first-done", True))

    t = threading.Thread(target=holder)
    t.start()
    time.sleep(0.2)
    log = io.StringIO()
    with P.prepush_lock(wait_s=10, cwd="second", log=log, poll_s=0.05) as (got, waited, _):
        order.append(("second", got))
    t.join()
    assert [o[0] for o in order] == ["first", "first-done", "second"] and all(g for _, g in order)
    assert waited >= 0.3 and "queueing" in log.getvalue() and "first" in log.getvalue()   # you can see whom you wait for


def test_lock_busy_fails_closed_without_running_tests(repo, monkeypatch):
    # Red when: failing to get the lock at the cap degrades to running anyway (parallel full suites) / exit code isn't 75 / the message lacks the right path or suggests bypasses
    _, work, _ = repo
    d = P.lock_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / "prepush.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)                                # another session holds it
    (d / "prepush.holder.json").write_text(json.dumps({"pid": 4242, "since": time.time() - 9, "cwd": "/x/wt",
                                                      "branch": "dispatch/bl-1"}))
    ran, log = [], io.StringIO()
    try:
        rc = P.prepush(work, refline(work), env={P.WAIT_ENV: "0"}, log=log, run=lambda *a, **k: ran.append(a) or 0)
    finally:
        os.close(fd)
    assert rc == P.RC_LOCK_BUSY == 75 and ran == []
    msg = log.getvalue()
    assert "pid 4242" in msg and "dispatch/bl-1" in msg and "wait for it to finish, then push again" in msg and "--no-verify" in msg


def test_prepush_runs_suite_while_holding_lock(repo):
    # Red when: tests don't run inside the lock (the lock is meaningless) / src not on PYTHONPATH / pytest args lost
    _, work, _ = repo
    seen = {}

    def fake_run(args, cwd, env):
        fd = os.open(P.lock_dir() / "prepush.lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen["locked"] = False
        except BlockingIOError:
            seen["locked"] = True
        finally:
            os.close(fd)
        seen.update(args=args, cwd=cwd, pp=env["PYTHONPATH"],
                    holder=json.loads((P.lock_dir() / "prepush.holder.json").read_text()))
        return 0

    assert P.prepush(work, refline(work), log=io.StringIO(), run=fake_run) == 0
    assert seen["locked"] and seen["args"][1:3] == ["-m", "pytest"] and seen["pp"] == str(work / "src")
    assert seen["holder"]["pid"] == os.getpid() and seen["holder"]["cwd"] == str(work)
    assert not (P.lock_dir() / "prepush.holder.json").exists()       # holder card removed after the run


# ================================================================ when red, report which tree it ran on

def test_working_tree_dirty_detects_uncommitted_changes(repo):
    # Red when: the dirty check misses uncommitted changes (the diagnosis leg never triggers) / a clean repo is judged dirty
    _, work, _ = repo
    assert P.working_tree_dirty(work) is False
    (work / "a.txt").write_text("changed, not committed\n")
    assert P.working_tree_dirty(work) is True


def test_red_on_dirty_tree_reruns_clean_copy_reports_not_this_commits_fault(repo):
    # Red when: a red run on a dirty tree doesn't trigger the clean-copy rerun / doesn't report the tree / a green diagnosis still changes the verdict rc
    _, work, _ = repo
    (work / "wip.txt").write_text("other half-done work, not committed\n")     # worktree becomes dirty
    calls = []

    def fake_run(args, cwd, env):
        calls.append(cwd)
        return 0 if cwd != str(work) else 1          # red in place, green in the clean copy (another cwd)

    log = io.StringIO()
    rc = P.prepush(work, refline(work), log=log, run=fake_run)
    assert rc == 1                                    # the diagnosis never changes the verdict: still red
    assert len(calls) == 2 and calls[0] == str(work) and calls[1] != str(work)
    msg = log.getvalue()
    assert f"ran on: {work}" in msg and "worktree has uncommitted changes" in msg
    assert "full suite green" in msg and "not in the commits being pushed" in msg
    assert subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=work,
                          capture_output=True, text=True).stdout.count("worktree ") == 1   # cleaned up after the diagnosis


def test_red_on_clean_tree_skips_the_rerun(repo):
    # Red when: an extra full suite runs although the worktree is clean (expensive; only "dirty + red" warrants it)
    _, work, _ = repo
    calls = []

    def fake_run(args, cwd, env):
        calls.append(cwd)
        return 1

    log = io.StringIO()
    rc = P.prepush(work, refline(work), log=log, run=fake_run)
    assert rc == 1 and calls == [str(work)]          # ran once, no diagnosis leg
    assert "worktree clean" in log.getvalue()


def test_clean_worktree_rerun_still_red_blames_the_commit_not_the_tree(repo):
    # Red when: the clean-copy rerun is red too but the message blames the dirty tree (sending people to clean the tree when the commits need fixing)
    _, work, _ = repo
    (work / "wip.txt").write_text("other half-done work\n")
    log = io.StringIO()
    rc = P.prepush(work, refline(work), log=log, run=lambda args, cwd, env: 1)   # red both times
    assert rc == 1
    assert "not the dirty tree's fault" in log.getvalue()


# ================================================================ push-hold

def test_hold_blocks_push_carrying_it_until_cleared(repo, monkeypatch):
    # Red when: a held commit is carried away by a push (git says nothing) / still blocked after clear / set or clear without a reason
    _, work, _ = repo
    held = commit(work, "b.txt", "wip\n", "hold off on this")
    rc, out = run_cli(work, monkeypatch, "push-hold", "set", "--reason", "x")
    assert rc == 2 and "reason" in out
    rc, out = run_cli(work, monkeypatch, "push-hold", "set", "--reason", "owner said hold off, wants to review first")
    assert rc == 0 and "hold set" in out
    rc, out = run_cli(work, monkeypatch, "push-hold", "set", "--reason", "try setting it again")
    assert rc == 0 and "not marking again" in out
    res = P.gate(work, refline(work))
    assert res.rc == P.RC_HELD and res.blocked[0][2] == held and "owner said hold off" in P.render_gate(res)
    rc, _ = run_cli(work, monkeypatch, "prepush", stdin=refline(work))
    assert rc == P.RC_HELD                                                     # the hook entry blocks too, without running tests
    rc, out = run_cli(work, monkeypatch, "push-hold", "list")
    assert held[:12] in out and "owner said" in out
    rc, out = run_cli(work, monkeypatch, "push-hold", "clear", held[:10], "--reason", "n/a")
    assert rc == 2
    rc, out = run_cli(work, monkeypatch, "push-hold", "clear", held[:10], "--reason", "owner reviewed it, ok to push")
    assert rc == 0
    assert P.gate(work, refline(work)).rc == 0
    rc, out = run_cli(work, monkeypatch, "push-hold", "list", "--all")
    assert "hold" in out and "release" in out and "reviewed it" in out                # who released it is recorded


def test_hold_follows_rebased_copy_by_patch_id(repo):
    # Red when: matching sha only — after `pull --rebase` the same change has a new sha and the hold silently lapses
    _, work, other = repo
    commit(work, "b.txt", "wip\n", "hold off on this")
    P.hold_set(work, "HEAD", "owner said hold off")
    commit(other, "c.txt", "o\n", "someone else's")
    sh("push", "-q", "origin", "HEAD:main", cwd=other)
    sh("pull", "-q", "--rebase", "origin", "main", cwd=work)
    res = P.gate(work, refline(work))
    assert res.rc == P.RC_HELD and "the same change after a rebase" in P.render_gate(res)


def test_hold_not_blocking_unrelated_or_already_published(repo):
    # Red when: judging by "is an ancestor" instead of "newly sent this time" -> pushes without it get blocked; a hold already on the remote still blocks (unresolvable)
    _, work, other = repo
    held = commit(work, "b.txt", "wip\n", "hold off on this")
    P.hold_set(work, "HEAD", "owner said hold off")
    head = sh("rev-parse", "HEAD", cwd=work)
    assert P.gate(work, f"refs/heads/main {head} refs/heads/main {head}\n").rc == 0     # local == remote: not a byte sent
    assert P.gate(work, f"(delete) {ZERO} refs/heads/old {head}\n").rc == 0             # deleting a ref sends nothing
    sh("checkout", "-q", "-b", "side", "origin/main", cwd=work)                         # branches without it push normally
    commit(work, "s.txt", "s\n", "side")
    assert P.gate(work, refline(work)).rc == 0
    sh("push", "-q", "origin", f"{held}:refs/heads/main", cwd=work)                     # already pushed up
    sh("fetch", "-q", "origin", cwd=work)
    res = P.gate(work, refline(work, "main"))
    assert res.rc == 0 and res.stale and "time to clear it" in P.render_gate(res)


def test_hold_on_backup_branch_still_blocks_push_to_main(repo):
    # Red when: a held commit on "some" remote branch (a dispatch backup branch) is exempt -> pushing main newly sends it to main
    _, work, _ = repo
    held = commit(work, "b.txt", "wip\n", "hold off on this")
    P.hold_set(work, "HEAD", "owner said hold off")
    sh("push", "-q", "origin", "HEAD:refs/heads/dispatch/backup", cwd=work)
    sh("fetch", "-q", "origin", cwd=work)
    res = P.gate(work, refline(work))
    assert res.rc == P.RC_HELD and res.blocked[0][2] == held


def test_hold_suggests_safe_prefix_that_is_not_itself_held(repo):
    # Red when: blocks without a way forward (no pushable prefix) / the suggested prefix still contains the hold (following it gets blocked again)
    _, work, _ = repo
    mine = commit(work, "m.txt", "m\n", "mine")
    commit(work, "b.txt", "wip\n", "hold off on this")
    P.hold_set(work, "HEAD", "owner said hold off")
    commit(work, "c.txt", "c\n", "later")
    res = P.gate(work, refline(work))
    assert res.rc == P.RC_HELD and res.suggestions == [f"git push origin {mine[:12]}:refs/heads/main"]
    remote = sh("rev-parse", "origin/main", cwd=work)
    assert P.gate(work, f"refs/heads/main {mine} refs/heads/main {remote}\n").rc == 0   # pushing as suggested: allowed


def test_hold_ledger_shared_by_worktrees_and_fail_closed_on_bad_lines(repo, tmp_path):
    # Red when: the ledger is per worktree (holds set in the main worktree invisible to dispatch worktree pushes) / unreadable lines silently skipped
    _, work, _ = repo
    commit(work, "b.txt", "wip\n", "hold off on this")
    P.hold_set(work, "HEAD", "owner said hold off")
    wt = tmp_path / "wt"
    sh("worktree", "add", "-q", "-b", "dispatch/x", str(wt), "HEAD", cwd=work)
    assert P.gate(wt, refline(wt)).rc == P.RC_HELD
    led = P.ledger_path(work)
    assert led == P.ledger_path(wt) and led.parent.parent == (work / ".git").resolve()    # not inside the worktree
    with open(led, "a") as f:
        f.write("{bad line\n")
    res = P.gate(work, refline(work, remote_sha=sh("rev-parse", "HEAD", cwd=work)))   # even if this push sends nothing
    assert res.rc == P.RC_UNDECIDABLE and "unreadable" in P.render_gate(res)
    with pytest.raises(P.HoldError):
        P.hold_set(work, "HEAD~1", "another hold reason")


def test_no_ledger_means_no_git_probing(repo):
    # Red when: with holds never used, every push still runs git per ref (thousands of refs would choke the hook)
    _, work, _ = repo
    calls = []

    def git(root, *args, **kw):
        calls.append(args)
        return P.default_git(root, *args, **kw)

    lines = "".join(f"refs/heads/b{i} {'a' * 40} refs/heads/b{i} {ZERO}\n" for i in range(50))
    assert P.gate(work, lines, git).rc == 0
    assert calls == [("rev-parse", "--git-common-dir")]


# ================================================================ env registry gate wiring

def test_prepush_blocks_on_unregistered_new_env_key(repo):
    # Red when: with an unregistered new env key, prepush still proceeds to the lock / tests (gate not wired or bypassed)
    _, work, _ = repo
    (work / "config").mkdir()
    (work / "src").mkdir()
    commit(work, "config/env_registry.toml", "# empty\n", "manifest")
    commit(work, "src/x.py", 'k = os.environ.get("BRAND_NEW_KEY")\n', "new key")
    ran = []
    log = io.StringIO()
    rc = P.prepush(work, refline(work), log=log, run=lambda *a, **k: ran.append(a) or 0)
    assert rc == P.RC_ENV_GATE and ran == []
    msg = log.getvalue()
    assert "BRAND_NEW_KEY" in msg and "[[entry]]" in msg


def test_prepush_passes_once_key_registered(repo):
    _, work, _ = repo
    (work / "config").mkdir()
    commit(work, "config/env_registry.toml",
          '[[entry]]\nkey = "BRAND_NEW_KEY"\npurpose = "t"\nexample = "1"\nif_unset = "x"\nmanual_steps = "x"\n',
          "manifest")
    (work / "src").mkdir()
    commit(work, "src/x.py", 'k = os.environ.get("BRAND_NEW_KEY")\n', "new key")
    rc = P.prepush(work, refline(work), log=io.StringIO(), run=lambda *a, **k: 0)
    assert rc == 0


def test_prepush_env_gate_allow_escape_valve_is_logged_only_when_it_mattered(repo):
    _, work, _ = repo
    (work / "config").mkdir()
    commit(work, "config/env_registry.toml", "# empty\n", "manifest")
    (work / "src").mkdir()
    commit(work, "src/x.py", 'k = os.environ.get("ALLOWED_KEY")\n', "new key")
    rc = P.prepush(work, refline(work), env={"GIDEON_ENV_REGISTRY_ALLOW": "ALLOWED_KEY"},
                   log=io.StringIO(), run=lambda *a, **k: 0)
    assert rc == 0
    assert (work / ".rules-gate" / "env-registry-allow.log").exists()


# ================================================================ gate self-hardening trio

def test_prepush_blocks_on_gatecheck_exemption_before_lock(repo):
    # Red when: a ratchet is red but prepush still proceeds to the lock / full suite (gatecheck.py not wired, or wired in the wrong place)
    _, work, _ = repo
    commit(work, "a.py", "x = 1  # noqa: E501\n", "sneak in a noqa")
    ran = []
    log = io.StringIO()
    rc = P.prepush(work, refline(work), log=log, run=lambda *a, **k: ran.append(a) or 0)
    assert rc == 5 and ran == []
    assert "noqa" in log.getvalue()


@pytest.mark.rule_fixture("gate.enforced-must-run")
def test_prepush_blocks_when_enforced_test_skipped_even_if_suite_green(repo):
    # Red when: the full suite is green (fake_run returns 0) but a machine rule's enforced_by test was actually skipped,
    # and prepush still lets the push through (enforcedrun.py not wired, or not reading the real junit result)
    _, work, _ = repo
    (work / "rules" / "demo").mkdir(parents=True)
    (work / "rules" / "demo" / "demo.sample.md").write_text(
        '+++\nid = "demo.sample"\ntitle = "t"\ntrigger = "global"\nenforcement = "machine"\n'
        'enforced_by = ["tests/test_sample.py"]\nsummary = "s"\n+++\nbody\n')
    (work / "tests").mkdir()
    (work / "tests" / "test_sample.py").write_text(
        'import pytest\n\n@pytest.mark.rule_fixture("demo.sample")\ndef test_a():\n    pass\n')
    sh("add", "-A", cwd=work)
    sh("commit", "-q", "-m", "add rule + fixture", cwd=work)

    def fake_run(args, cwd, env):
        junit_arg = next(a for a in args if a.startswith("--junitxml="))
        Path(junit_arg.split("=", 1)[1]).write_text(
            '<?xml version="1.0"?><testsuites><testsuite>'
            '<testcase classname="tests.test_sample" name="test_a"><skipped/></testcase>'
            '</testsuite></testsuites>')
        return 0

    rc = P.prepush(work, refline(work), log=io.StringIO(), run=fake_run)
    assert rc == EF.RC_ENFORCED_NOT_RUN


def test_prepush_enforced_run_check_passes_when_actually_ran(repo):
    _, work, _ = repo
    (work / "rules" / "demo").mkdir(parents=True)
    (work / "rules" / "demo" / "demo.sample.md").write_text(
        '+++\nid = "demo.sample"\ntitle = "t"\ntrigger = "global"\nenforcement = "machine"\n'
        'enforced_by = ["tests/test_sample.py"]\nsummary = "s"\n+++\nbody\n')
    (work / "tests").mkdir()
    (work / "tests" / "test_sample.py").write_text(
        'import pytest\n\n@pytest.mark.rule_fixture("demo.sample")\ndef test_a():\n    pass\n')
    sh("add", "-A", cwd=work)
    sh("commit", "-q", "-m", "add rule + fixture", cwd=work)

    def fake_run(args, cwd, env):
        junit_arg = next(a for a in args if a.startswith("--junitxml="))
        Path(junit_arg.split("=", 1)[1]).write_text(
            '<?xml version="1.0"?><testsuites><testsuite>'
            '<testcase classname="tests.test_sample" name="test_a"/>'
            '</testsuite></testsuites>')
        return 0

    assert P.prepush(work, refline(work), log=io.StringIO(), run=fake_run) == 0


# ---------------- parallelism per machine (bl-0ba23bee) ----------------

def test_parallel_args_by_host_cores_and_xdist():
    # Red if: friday runs serially (the full suite ~8× slower) / no cores left for omlx and dev-harness / server (4 cores) parallel too / -n passed without xdist (pytest errors out)
    assert P.parallel_args("friday", cpus=18, have_xdist=True) == ["-n", "12"]
    assert P.parallel_args("friday", cpus=10, have_xdist=True) == ["-n", "4"]
    assert P.parallel_args("friday", cpus=7, have_xdist=True) == []          # only 1 worker left after reserving cores = serial
    assert P.parallel_args("friday", cpus=18, have_xdist=False) == []
    assert P.parallel_args("server", cpus=4, have_xdist=True) == []
    assert P.parallel_args("mac", cpus=10, have_xdist=True) == ["-n", "8"]   # mac: 10 cores, keep 2
    assert P.parallel_args("rusty", cpus=10, have_xdist=True) == []


def test_prepush_uses_parallel_args_only_when_caller_gave_none(repo, monkeypatch):
    # Red if: pre-push doesn't use parallel_args (friday stays serial) / the caller's explicit pytest args are overridden by the machine's parallel args
    _, work, _ = repo
    seen = []
    monkeypatch.setattr(P, "parallel_args", lambda *a, **k: ["-n", "12"])
    assert P.prepush(work, refline(work), log=io.StringIO(), run=lambda args, cwd, env: seen.append(args) or 0) == 0
    assert seen[-1][-2:] == ["-n", "12"]
    assert P.prepush(work, refline(work), pytest_args=["-k", "x"], log=io.StringIO(),
                     run=lambda args, cwd, env: seen.append(args) or 0) == 0
    assert seen[-1][-2:] == ["-k", "x"] and "-n" not in seen[-1]
