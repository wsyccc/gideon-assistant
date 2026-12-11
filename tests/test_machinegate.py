# -*- coding: utf-8 -*-
"""Non-dev-host write gate (mirrors dev-harness `block-mirror-harness-write` / `mirrorcommit.py`):
criteria live only in `src/gideon/dev/machinegate.py`. Design doc: `docs/design/machine-gate.md`."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gideon import hostid as H
from gideon.dev import hooks
from gideon.dev import machinegate as MG


# ---------------------------------------------------------------- is_linked_worktree

def test_linked_worktree_detected_by_git_file(tmp_path):
    # Red when: the main worktree (.git is a directory) is mistaken for a linked worktree, or vice versa
    main = tmp_path / "main"
    main.mkdir()
    (main / ".git").mkdir()
    assert MG.is_linked_worktree(main) is False

    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /somewhere/.git/worktrees/bl-1\n")
    assert MG.is_linked_worktree(wt) is True

    bare = tmp_path / "not-a-repo"
    bare.mkdir()
    assert MG.is_linked_worktree(bare) is False


# ---------------------------------------------------------------- escape_active

@pytest.mark.parametrize("v,want", [("1", True), ("true", True), ("yes", True), ("", False), ("0", False),
                                    ("false", False), ("False", False)])
def test_escape_active_values(v, want):
    assert MG.escape_active({MG.ESCAPE_ENV: v}) is want


def test_escape_active_defaults_to_env_when_not_given(monkeypatch):
    monkeypatch.delenv(MG.ESCAPE_ENV, raising=False)
    assert MG.escape_active() is False
    monkeypatch.setenv(MG.ESCAPE_ENV, "1")
    assert MG.escape_active() is True


# ---------------------------------------------------------------- blocked()

@pytest.fixture
def main_root(tmp_path):
    r = tmp_path / "main"
    r.mkdir()
    (r / ".git").mkdir()          # main worktree: .git is a directory
    return r


@pytest.fixture
def wt_root(tmp_path):
    r = tmp_path / "wt"
    r.mkdir()
    (r / ".git").write_text("gitdir: /x/.git/worktrees/bl-1\n")
    return r


def test_blocked_on_nondev_host_main_worktree(main_root, monkeypatch):
    # Red when: the main worktree on a non-dev host is not blocked
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    assert MG.blocked(main_root) is True
    monkeypatch.setenv("GIDEON_HOST_ID", "rusty")
    assert MG.blocked(main_root) is True


def test_not_blocked_on_dev_host(main_root, monkeypatch):
    # Red when: the main worktree on a dev host (mac / friday) is blocked too — that's how the owner normally works on the mac
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    assert MG.blocked(main_root) is False
    monkeypatch.setenv("GIDEON_HOST_ID", "friday")
    assert MG.blocked(main_root) is False


def test_not_blocked_in_linked_worktree_regardless_of_host(wt_root, monkeypatch):
    # Red when: dispatch's linked worktree on a non-dev host (server / rusty) is blocked — dispatch does this every day
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    assert MG.blocked(wt_root) is False
    monkeypatch.setenv("GIDEON_HOST_ID", "rusty")
    assert MG.blocked(wt_root) is False


def test_blocked_fail_closed_on_unknown_host(main_root, monkeypatch, tmp_path):
    # Red when: an unrecognized machine identity is treated as a dev host (should fail closed)
    monkeypatch.delenv("GIDEON_HOST_ID")
    monkeypatch.setattr(H.socket, "gethostname", lambda: "brand-new-box")   # real hostname unrecognized too → HostUnknown
    bogus = tmp_path / "none.toml"
    assert MG.blocked(main_root, host_file=bogus) is True


def test_escape_valve_unblocks(main_root, monkeypatch):
    # Red when: the escape hatch is set but still blocks
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setenv(MG.ESCAPE_ENV, "1")
    assert MG.blocked(main_root) is False


def test_refusal_text_mentions_dispatch_and_escape(main_root):
    text = MG.refusal_text(main_root)
    assert "dispatch" in text and MG.ESCAPE_ENV in text and "⛔" in text


# ---------------------------------------------------------------- record_escape / precommit_check

def test_record_escape_appends_jsonl(main_root):
    MG.record_escape(main_root, note="t1")
    MG.record_escape(main_root, note="t2")
    lines = (main_root / MG.ALLOW_LOG).read_text(encoding="utf-8").splitlines()
    assert [json.loads(ln)["note"] for ln in lines] == ["t1", "t2"]
    assert all(json.loads(ln)["ts"] for ln in lines)


def test_precommit_check_blocks_and_prints(main_root, monkeypatch, capsys):
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    assert MG.precommit_check(main_root) == 1
    assert "Non-dev-host write gate" in capsys.readouterr().out
    assert not (main_root / MG.ALLOW_LOG).exists()


def test_precommit_check_allows_and_logs_escape_only_when_it_mattered(main_root, wt_root, monkeypatch):
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setenv(MG.ESCAPE_ENV, "1")
    assert MG.precommit_check(main_root) == 0
    assert (main_root / MG.ALLOW_LOG).exists()         # logged only when it actually blocked

    monkeypatch.delenv(MG.ESCAPE_ENV)
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    monkeypatch.setenv(MG.ESCAPE_ENV, "1")
    assert MG.precommit_check(wt_root) == 0
    assert not (wt_root / MG.ALLOW_LOG).exists()       # already allowed, escape hatch unused → no noise logged


def test_precommit_check_allows_dev_host_without_logging(main_root, monkeypatch):
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    monkeypatch.delenv(MG.ESCAPE_ENV, raising=False)
    assert MG.precommit_check(main_root) == 0
    assert not (main_root / MG.ALLOW_LOG).exists()


# ---------------------------------------------------------------- hooks.py wiring (Write/Edit + Bash commit leg)

@pytest.fixture
def repo(tmp_path, monkeypatch):
    import shutil
    from gideon.dev import rules as RL

    r = tmp_path / "repo"
    (r / ".git").mkdir(parents=True)          # main-worktree shape
    for d in ("rules", "config"):
        shutil.copytree(hooks.C.REPO_ROOT / d, r / d)
    for f in ("AGENTS.md", "REVIEW_GUIDE.md"):
        shutil.copy(hooks.C.REPO_ROOT / f, r / f)
    for f in {e.split("::")[0] for x in RL.load_rules(hooks.C.REPO_ROOT) for e in x.enforced_by}:
        (r / f).parent.mkdir(parents=True, exist_ok=True)
        if not (r / f).exists():
            (r / f).write_text("")
    monkeypatch.setattr(hooks.C, "REPO_ROOT", r)
    return r


def test_pre_write_blocked_on_nondev_host_main_worktree(repo, monkeypatch):
    # Red when: Write/Edit in a non-dev host's main worktree isn't blocked by the machine gate (even with all rules read)
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    from gideon.dev import rules as RL
    rec = RL.Receipts(repo, "s1")
    for f, _ in RL.required_for(repo, RL.load_rules(repo), ["README.md"]):
        rec.mark(f)
    rc, msg = hooks.pre_write("s1", [str(repo / "README.md")])
    assert rc == 2 and "Non-dev-host write gate" in msg


def test_pre_write_allowed_on_dev_host(repo, monkeypatch):
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    from gideon.dev import rules as RL
    rec = RL.Receipts(repo, "s1")
    for f, _ in RL.required_for(repo, RL.load_rules(repo), ["README.md"]):
        rec.mark(f)
    assert hooks.pre_write("s1", [str(repo / "README.md")]) == (0, "")


def test_bash_commit_leg_blocked_on_nondev_host_main_worktree(repo, monkeypatch):
    # Red when: `git commit` in a non-dev host's main worktree isn't blocked at the dead-command gate layer (waiting for the pre-commit backstop is too late)
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    why = hooks.bash_violation("git commit -m x", str(repo))
    assert "Non-dev-host write gate" in why


@pytest.mark.parametrize("cmd", [
    "git commit -m x",
    "git commit --amend -m x",
    "GIT_INDEX_FILE=/tmp/idx git -C {repo} commit -m x",
])
def test_bash_commit_leg_variants_blocked(repo, monkeypatch, cmd):
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    assert "Non-dev-host write gate" in hooks.bash_violation(cmd.format(repo=repo), str(repo))


def test_bash_commit_leg_allowed_in_linked_worktree(tmp_path, monkeypatch):
    # Red when: `git commit` in dispatch's linked worktree is wrongly blocked by the machine gate
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /x/.git/worktrees/bl-1\n")
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    assert hooks.bash_violation("git commit -m x", str(wt)) == ""


def test_bash_commit_leg_allowed_on_dev_host(repo, monkeypatch):
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    assert hooks.bash_violation("git commit -m x", str(repo)) == ""
