# -*- coding: utf-8 -*-
"""Codex dev sessions: one-shot dev credentials, Codex hooks (PostToolUse receipts / Stop wrap-up), engine choice,
codex session state / account switching, dispatch end-to-end on the codex engine, and the same main-session coordination gate for all four agents. Design doc: docs/design/codex-dev.md.

Hook input samples follow the shapes observed with codex 0.172 in an out-of-repo probe on server (`session_id` / `tool_name`=Bash|apply_patch /
`tool_input.command` / raw `tool_response` string; Stop carries `stop_hook_active`).
"""
from __future__ import annotations

import json
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gideon.agents.cooldown import Cooldowns
from gideon.dev import codexdev as CXD
from gideon.dev import codexgate as CG
from gideon.dev import devcred as DC
from gideon.dev import devengine as DE
from gideon.dev import dispatch as D
from gideon.dev import hooks
from gideon.dev import quota as Q
from gideon.dev import relay as R
from gideon.dev import rules as RL
from tests.test_dispatch import FakeGit, SID, env, item_file  # fixture reuse (temp repo root + fake claude)
from tests.test_rules import _feed, _read_all, repo  # fixture reuse (temp repo root + rules)

DEV = "gideon-dev"
SRC = "src/gideon/x.py"
PATCH = f"*** Begin Patch\n*** Add File: {SRC}\n+x\n*** End Patch"


@pytest.fixture(autouse=True)
def _no_real_usage(tmp_path, monkeypatch):
    """⛔ Never read this machine's real ai-usage state file (tests supply the auto engine-choice input)."""
    monkeypatch.setattr(DE, "USAGE_FILE", tmp_path / "no-usage.json")


def _linked(root: Path) -> Path:
    """Make the temp repo root look like a linked worktree (`.git` is a file)."""
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").write_text("gitdir: /nowhere/.git/worktrees/x\n")
    return root


def _cred(root: Path, expert: str = DEV, ttl: float = 3600, now: float | None = None) -> str:
    return DC.issue(item="bl-test", expert=expert, worktree=root, engine="codex", session="relay-sid", ttl_s=ttl, now=now)


def _specialist() -> str:
    from gideon import config as C
    return next(e.id for e in C.load_experts() if e.mode == "specialist")


# ---------------- devcred: env var + file, both required ----------------

def test_cred_identity_needs_token_file_worktree_and_time(tmp_path):
    # Red if: token / file / expiry / worktree / main clone is not checked and the session is accepted as a dev session (interactive Codex could edit code)
    wt = _linked(tmp_path / "wt")
    tok = _cred(wt, now=1000.0)
    ok = DC.identity({DC.CRED_ENV: tok}, root=wt, now=1500.0)
    assert ok is not None and ok.expert == DEV and ok.item == "bl-test"
    assert DC.identity({}, root=wt, now=1500.0) is None                                   # no env var (interactive Codex)
    assert DC.identity({DC.CRED_ENV: tok[:-1] + ("A" if tok[-1] != "A" else "B")}, root=wt, now=1500.0) is None
    assert DC.identity({DC.CRED_ENV: tok}, root=wt, now=1000.0 + 3601) is None              # expired
    other = _linked(tmp_path / "other")
    assert DC.identity({DC.CRED_ENV: tok}, root=other, now=1500.0) is None                  # another worktree
    (wt / ".git").unlink()
    (wt / ".git").mkdir()
    assert DC.identity({DC.CRED_ENV: tok}, root=wt, now=1500.0) is None                    # main clone (.git is a dir)


def test_cred_file_must_be_private_and_revocable(tmp_path):
    # Red if: credential file with loosened permissions / replaced by a symlink is still accepted; accepted after revoke; refresh does not extend
    wt = _linked(tmp_path / "wt")
    tok = _cred(wt, ttl=100, now=1000.0)
    f = DC.cred_dir() / f"{DC.digest(tok)}.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600 and tok not in f.read_text()           # the file never stores the token itself
    assert DC.refresh(tok, 1000, now=1050.0) and DC.identity({DC.CRED_ENV: tok}, root=wt, now=1900.0) is not None
    f.chmod(0o644)
    assert DC.identity({DC.CRED_ENV: tok}, root=wt, now=1100.0) is None
    f.chmod(0o600)
    DC.revoke(tok)
    assert not f.exists() and DC.identity({DC.CRED_ENV: tok}, root=wt, now=1100.0) is None
    assert DC.refresh(tok, 100) is False


def test_cred_sweep_drops_long_expired(tmp_path):
    # Red if: credential files left by a -9'd session (revoke never ran) are never cleaned
    wt = _linked(tmp_path / "wt")
    old = _cred(wt, ttl=10, now=1000.0)
    _cred(wt, ttl=10, now=1000.0 + DC.STALE_S + 100)          # issue sweeps along the way
    assert not (DC.cred_dir() / f"{DC.digest(old)}.json").exists()


# ---------------- hook identity: same main-session coordination gate for all four ----------------

def test_codex_dispatch_cred_passes_coord_gate_interactive_codex_blocked(repo, monkeypatch, capsys):
    # Red if: a dispatched Codex dev session is still blocked as main session (Codex cannot develop Gideon) / interactive Codex (no credential) is allowed
    _linked(repo)
    payload = {"session_id": "cx-dev", "cwd": str(repo), "tool_name": "apply_patch", "tool_input": {"command": PATCH}}
    _read_all(repo, "cx-dev", [SRC])
    assert _feed(monkeypatch, "codex-pre", payload) == 2
    assert "main session only coordinates" in capsys.readouterr().err
    monkeypatch.setenv(DC.CRED_ENV, _cred(repo))
    assert _feed(monkeypatch, "codex-pre", payload) == 0, capsys.readouterr().err
    shell = {"session_id": "cx-dev", "cwd": str(repo), "tool_name": "Bash",
             "tool_input": {"command": "echo x >> tests/test_a.py"}}
    _read_all(repo, "cx-dev", ["tests/test_a.py"])
    assert _feed(monkeypatch, "codex-pre", shell) == 0, capsys.readouterr().err
    monkeypatch.setenv(DC.CRED_ENV, _cred(repo, ttl=-1))                     # expired credential = none
    assert _feed(monkeypatch, "codex-pre", payload) == 2


def test_four_families_same_coord_gate(repo, monkeypatch):
    # Red if: any of the four main sessions can write code dirs directly, or a dev session (Claude --agent / agy --agent / Codex credential) is blocked
    _linked(repo)
    target = [str(repo / SRC)]
    main_sessions = [{"session_id": "claude-main"},                              # Claude main session
                     {"session_id": "codex-int", "tool_name": "apply_patch"},     # interactive Codex
                     {"session_id": "qwen", "tool_name": "write_file"},           # Qwen
                     {"session_id": "agy-bare", "agent_type": None}]              # bare agy (after agyhooks normalization)
    for d in main_sessions:
        assert hooks.coord_gate(d, target)[0] == 2, d
    for d in ({"session_id": "claude-dev", "agent_type": DEV}, {"session_id": "agy-dev", "agent_type": DEV}):
        assert hooks.coord_gate(d, target)[0] == 0, d
    monkeypatch.setenv(DC.CRED_ENV, _cred(repo))
    assert hooks.coord_gate({"session_id": "codex-dev", "tool_name": "apply_patch"}, target)[0] == 0
    # credentials only apply to top-level sessions without identity: subagents / other agent_types are judged by their own identity
    assert hooks.coord_gate({"session_id": "s", "agent_id": "a1", "agent_type": DEV}, target)[0] == 2
    assert hooks.coord_gate({"session_id": "s", "agent_type": "general-purpose"}, target)[0] == 2


def test_cred_identity_for_domain_expert_and_broken_registry(repo, monkeypatch):
    # Red if: a domain expert's Codex dev session is treated as gideon-dev (could edit others' code) / an unknown expert is let through as gideon-dev
    _linked(repo)
    sp = _specialist()
    monkeypatch.setenv(DC.CRED_ENV, _cred(repo, expert=sp))
    d = {"session_id": "codex-dom", "tool_name": "apply_patch"}
    assert hooks.dev_expert_of(d) == sp and hooks.expert_of(d) == sp
    monkeypatch.setenv(DC.CRED_ENV, _cred(repo, expert="gideon-nobody"))
    assert hooks.dev_expert_of(d) == D.DM.UNKNOWN_EXPERT and hooks.expert_of(d) is None


# ---------------- codex-post: full-read receipts / editing a card = read ----------------

def test_codex_post_marks_full_reads_only(repo, monkeypatch):
    # Red if: partial sed reads / truncated output count as read (rules write gate satisfied by half-reading), or a full cat is not recorded (Codex never passes the write gate)
    body = (repo / "AGENTS.md").read_text()
    cases = [("cat AGENTS.md", body, True),
             ("sed -n 1,3p AGENTS.md", "\n".join(body.splitlines()[:3]), False),
             ("cat AGENTS.md", body[: len(body) // 2] + "\n…[output truncated]…", False)]
    for i, (cmd, out, want) in enumerate(cases):
        sid = f"cx-read-{i}"
        payload = {"session_id": sid, "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": cmd},
                   "tool_response": out}
        assert _feed(monkeypatch, "codex-post", payload) == 0
        assert RL.Receipts(repo, sid).has("AGENTS.md") is want, cmd


def test_codex_post_large_file_and_patch_marks_card(repo, monkeypatch):
    # Red if: oversized files get receipts from output (the model may only have seen a truncated version) / after apply_patch edits a feature card, editing code is still blocked by that card
    big = repo / "big.md"
    big.write_text("x" * (CG.MAX_RECEIPT_BYTES + 10))
    p = {"session_id": "cx-big", "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "cat big.md"},
         "tool_response": big.read_text()}
    assert _feed(monkeypatch, "codex-post", p) == 0 and not RL.Receipts(repo, "cx-big").has("big.md")
    card = repo / "docs/features/x.md"
    card.parent.mkdir(parents=True)
    card.write_text("+++\n+++\n")
    patch = "*** Begin Patch\n*** Update File: docs/features/x.md\n@@\n-+++\n+++++\n*** End Patch"
    p = {"session_id": "cx-card", "cwd": str(repo), "tool_name": "apply_patch", "tool_input": {"command": patch},
         "tool_response": "apply_patch verification failed: Failed to find expected lines"}
    assert _feed(monkeypatch, "codex-post", p) == 0 and not RL.Receipts(repo, "cx-card").has("docs/features/x.md")
    shown = {**p, "tool_name": "Bash", "tool_input": {"command": f"cat <<'EOF'\n{patch}\nEOF"},
             "tool_response": "Success. Updated the following files:"}          # patch text merely printed
    assert _feed(monkeypatch, "codex-post", shown) == 0 and not RL.Receipts(repo, "cx-card").has("docs/features/x.md")
    p["tool_response"] = "Exit code: 0\nWall time: 0 seconds\nOutput:\nSuccess. Updated the following files:\nM docs/features/x.md\n"
    assert _feed(monkeypatch, "codex-post", p) == 0 and RL.Receipts(repo, "cx-card").has("docs/features/x.md")


def test_codex_post_receipt_pins_compared_bytes(repo, monkeypatch):
    # Red if: the receipt hashes the file re-read from disk — a file swapped after comparison would count an unseen version as read
    body = (repo / "AGENTS.md").read_text()
    hits = CG.read_receipts("cat AGENTS.md", body, str(repo), root=repo)
    assert [r for r, _ in hits] == ["AGENTS.md"]
    (repo / "AGENTS.md").write_text(body + "\na sneakily added line\n")
    rec = RL.Receipts(repo, "cx-toctou")
    for rel, digest in hits:
        rec.mark(rel, digest)
    assert not RL.Receipts(repo, "cx-toctou").has("AGENTS.md")


def test_patch_files_counts_move_target(repo, monkeypatch, capsys):
    # Red if: apply_patch renames only check the source path — moving a docs/ file onto src/ code slips past the main-session coordination gate
    patch = "*** Begin Patch\n*** Update File: docs/a.md\n*** Move to: src/gideon/y.py\n@@\n-x\n+y\n*** End Patch"
    assert RL.patch_files(patch) == ["docs/a.md", "src/gideon/y.py"]
    payload = {"session_id": "cx-mv", "cwd": str(repo), "tool_name": "apply_patch", "tool_input": {"command": patch}}
    _read_all(repo, "cx-mv", ["docs/a.md", "src/gideon/y.py"])
    assert _feed(monkeypatch, "codex-pre", payload) == 2 and "main session only coordinates" in capsys.readouterr().err


# ---------------- codex-stop: dispatch wrap-up gate ----------------

def test_codex_stop_blocks_once_until_relay_marker(monkeypatch, capsys):
    # Red if: a dispatched session stops without done / block and is not blocked (relay waits in vain); blocked again after one push (stop_hook_active) (infinite loop);
    #           interactive sessions / sessions with a wrap-up marker still blocked
    monkeypatch.setenv(R.DISPATCH_ENV, "relay-sid-1")
    assert _feed(monkeypatch, "codex-stop", {"session_id": "t", "stop_hook_active": False}) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block" and "relay done --session relay-sid-1" in out["reason"]
    assert CG.stop({"stop_hook_active": True}) is None
    R.write_marker("relay-sid-1", R.DONE, "ok")
    assert CG.stop({"stop_hook_active": False}) is None
    monkeypatch.delenv(R.DISPATCH_ENV)
    assert CG.stop({"stop_hook_active": False}) is None


def test_codex_hook_events_wired_and_trusted_entries_untouched():
    # Red if: .codex/hooks.json lacks PostToolUse / Stop; or the trusted SessionStart / PreToolUse entries changed (hash invalidated →
    #           interactive Codex on the Mac silently skips the gates)
    cfg = json.loads((Path(__file__).resolve().parents[1] / ".codex/hooks.json").read_text())["hooks"]

    def cmd(ev):
        return cfg[ev][0]["hooks"][0]["command"]
    assert cmd("PostToolUse").endswith("hook codex-post") and cmd("Stop").endswith("hook codex-stop")
    assert cfg["PreToolUse"] == [{"matcher": "apply_patch|Edit|Write|Bash|exec_command|shell|local_shell", "hooks": [
        {"type": "command", "command": "\"$(git rev-parse --show-toplevel)/bin/gideon-dev\" hook codex-pre", "timeout": 15}]}]
    assert cfg["SessionStart"] == [{"matcher": "*", "hooks": [
        {"type": "command", "command": "\"$(git rev-parse --show-toplevel)/bin/gideon-dev\" hook session-context",
         "timeout": 15}]}]
    assert {"codex-post", "codex-stop"} <= set(hooks.EVENTS)


# ---------------- codexdev: config / command line / state ----------------

def test_codex_session_config_and_argv(tmp_path):
    # Red if: hooks off / worktree not trusted (the whole .codex/ layer is disabled, hooks not loaded) / credentials leak into the shell / no hook-trust bypass
    #           (hooks silently skipped on machines where nobody approved trust) / no explicit -m / prompt in argv
    wt = tmp_path / "wt"
    wt.mkdir()
    cs = CXD.CodexSession(home=tmp_path / "home", worktree=wt, model="gpt-6.2-sol", effort="xhigh", codex_bin="codex")
    toml = cs.config_toml()
    import tomllib
    cfg = tomllib.loads(toml)
    assert cfg["features"]["hooks"] is True and cfg["projects"][str(wt.resolve())]["trust_level"] == "trusted"
    assert "GIDEON_DEV_CRED" in cfg["shell_environment_policy"]["exclude"] and cfg["approval_policy"] == "never"
    first = cs.first_argv()
    assert first[:4] == ["codex", "exec", "-C", str(wt)] and first[-1] == "-"
    assert {"--dangerously-bypass-hook-trust", "--json"} <= set(first) and first[first.index("-m") + 1] == "gpt-6.2-sol"
    assert 'model_reasoning_effort="high"' in first
    cs.thread_id = "01a226e2-34f4-7c91-a827-a9a4d5830a32"
    res = cs.resume_argv()
    assert res[:4] == ["codex", "exec", "resume", cs.thread_id] and "--dangerously-bypass-hook-trust" in res
    env = cs.env({"CODEX_THREAD_ID": "outer", "CODEX_HOME": "/outer", "OPENAI_API_KEY": "k", "PATH": "/bin"})
    assert env["CODEX_HOME"] == str(tmp_path / "home") and "CODEX_THREAD_ID" not in env and "OPENAI_API_KEY" not in env
    cs.prepare()
    assert stat.S_IMODE((tmp_path / "home").stat().st_mode) == 0o700


def test_prune_homes_keeps_recent_watched_and_non_directories(tmp_path, monkeypatch):
    # Red if: deleting at >=14 days, skipping the watcher-lock check, following links or deleting plain files; a broken session dir counted twice on rescan.
    monkeypatch.setattr(CXD.time, "time", lambda: T)
    root = tmp_path / "homes"
    expired = T - 15 * 86400
    for sid, mtime in (("expired", expired), ("watched", expired), ("fresh", T),
                       ("boundary", T - 14 * 86400), ("recent-rollout", expired)):
        home = root / sid
        rollout = home / "sessions" / "rollout.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text("{}\n")
        rollout_mtime = T if sid == "recent-rollout" else expired
        os.utime(rollout, (rollout_mtime, rollout_mtime))
        os.utime(rollout.parent, (expired, expired))
        os.utime(home, (mtime, mtime))
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep").write_text("{}\n")
    os.utime(external, (expired, expired))
    target = root / "linked"
    target.symlink_to(external, target_is_directory=True)
    os.utime(target, (expired, expired), follow_symlinks=False)
    nested = root / "expired" / "linked"
    nested.symlink_to(external, target_is_directory=True)
    os.utime(nested.parent, (expired, expired))
    plain = root / "plain"
    plain.touch()
    os.utime(plain, (expired, expired))

    assert CXD.prune_homes(root, alive=lambda sid: sid == "watched") == ["expired"]
    assert {p.name for p in root.iterdir()} == {"watched", "fresh", "boundary", "recent-rollout", "linked", "plain"}
    assert target.is_symlink() and (external / "keep").is_file()
    assert CXD.prune_homes(root, alive=lambda sid: sid == "watched") == []

    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(root, target_is_directory=True)
    assert CXD.prune_homes(linked_root, keep_days=1, alive=lambda sid: False) == []
    assert (root / "watched" / "sessions" / "rollout.jsonl").is_file()


def test_codex_prepare_prunes_siblings_using_relay_lock(tmp_path, monkeypatch):
    # Red if: sibling dirs not scanned, liveness judged by pid, real locks ignored, or pruning masquerades as a live watcher.
    monkeypatch.setattr(CXD.time, "time", lambda: T)
    root = D.state_dir() / "codex-home"
    expired = T - 15 * 86400
    for sid in ("unwatched", "watched"):
        home = root / sid
        home.mkdir(parents=True)
        os.utime(home, (expired, expired))
    unwatched = R.session_dir("unwatched")
    unwatched.mkdir(parents=True)
    (unwatched / "relay.pid").write_text(str(os.getpid()))
    (unwatched / "relay.lock").touch()
    real_rmdir = os.rmdir

    def check_lock(name, *, dir_fd=None):
        if name == "unwatched":
            assert not R.lock_held(unwatched)  # relay stop may be reading this lock; pruning must not make it trust a stale pid
        real_rmdir(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", check_lock)
    r = R.Relay(session_id="watched", cwd=tmp_path, config_dir=tmp_path)
    cs = CXD.CodexSession(home=root / "new", worktree=tmp_path, model="m", sdir=R.session_dir("new"))

    with r.guard() as got:
        assert got
        cs.prepare()
        assert {p.name for p in root.iterdir()} == {"watched", "new"}
        assert (cs.home / "config.toml").is_file()


def test_codex_prepare_keeps_unrelated_siblings(tmp_path, monkeypatch):
    # Red if: pruning starts from an arbitrary caller's home.parent and could delete unrelated dirs.
    monkeypatch.setattr(CXD.time, "time", lambda: T)
    other = tmp_path / "other"
    other.mkdir()
    expired = T - 15 * 86400
    os.utime(other, (expired, expired))
    CXD.CodexSession(home=tmp_path / "new", worktree=other, model="m").prepare()
    assert other.is_dir()


def test_prune_homes_keeps_current_dispatch_during_relay_handoff(monkeypatch):
    # Red if: an old session still watched by dispatch is deleted while relay holds no lock between the first round and a resume.
    import fcntl

    monkeypatch.setattr(CXD.time, "time", lambda: T)
    state = D.state_dir()
    home = state / "codex-home" / "handoff"
    home.mkdir(parents=True)
    expired = T - 15 * 86400
    os.utime(home, (expired, expired))
    (state / "current.json").write_text('{"session_id":"handoff"}')
    with (state / D.LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert CXD.prune_homes(home.parent) == []
    assert CXD.prune_homes(home.parent) == ["handoff"]


def test_prune_homes_does_not_delete_a_replacement_directory(tmp_path, monkeypatch):
    # Red if: an already-checked dir is reopened by name for recursive deletion, so a same-named dir swapped back in concurrently gets deleted.
    monkeypatch.setattr(CXD.time, "time", lambda: T)
    root = tmp_path / "homes"
    home = root / "expired"
    home.mkdir(parents=True)
    payload = home / "rollout.jsonl"
    payload.write_text("old\n")
    expired = T - 15 * 86400
    for path in (payload, home):
        os.utime(path, (expired, expired))
    probed = []

    def replace_after_check(sid):
        if sid == "expired":
            probed.append(sid)
            if len(probed) == 2:
                home.rename(tmp_path / "moved")
                home.mkdir()
                payload.write_text("recent\n")
        return False

    assert CXD.prune_homes(root, alive=replace_after_check) == []
    assert payload.read_text() == "recent\n"


def test_prune_homes_continues_when_a_candidate_cannot_be_checked(tmp_path, monkeypatch, caplog):
    # Red if: a permission problem in one dir aborts the whole pruning pass and other expired sessions stay on disk.
    monkeypatch.setattr(CXD.time, "time", lambda: T)
    for name in ("unreadable", "expired"):
        (tmp_path / name).mkdir()
        expired = T - 15 * 86400
        os.utime(tmp_path / name, (expired, expired))

    def alive(sid):
        if sid == "unreadable":
            raise PermissionError(sid)
        return False

    assert CXD.prune_homes(tmp_path, alive=alive) == ["expired"]
    assert (tmp_path / "unreadable").is_dir() and "unreadable" in caplog.text


def _rollout(home: Path, tid: str, *payloads: dict, t: float = 1_795_900_000.0) -> Path:
    """Append records to the rollout; `_at` in the payload = the record's time (epoch, default t + index)."""
    f = home / "sessions/2026/11/29" / f"rollout-2026-11-29T10-00-00-{tid}.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a") as fh:
        for i, p in enumerate(payloads):
            at = p.pop("_at", t + i)
            ts = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            fh.write(json.dumps({"timestamp": ts, "type": p.pop("_t", "event_msg"), "payload": p}) + "\n")
    return f


def _run(path: Path, t0: float, t1: float, *events: dict) -> Path:
    """This round's output: first line is the start time written by run_round, mtime = round end time."""
    path.write_text("\n".join(json.dumps(e) for e in ({"type": CXD.RUN_STARTED, "at": t0}, *events)) + "\n")
    os.utime(path, (t1, t1))
    return path


TID = "01a226e2-34f4-7c91-a827-a9a4d5830a32"
WARN = {"type": "item.completed", "item": {"id": "item_0", "type": "error",
                                           "message": "`--dangerously-bypass-hook-trust` is enabled."}}
T = 1_795_900_000.0
RL_FULL_WEEK = {"primary": {"used_percent": 40.0, "window_minutes": 300, "resets_at": 1795953269},
                "secondary": {"used_percent": 100.0, "window_minutes": 10080, "resets_at": 1796213604}}


def test_codex_session_state_from_rollout_and_run_output(tmp_path):
    # Red if: rate limit / auth / context overflow / transient misclassified (relay waits, resumes in vain, or does not switch accounts); the hook-trust bypass warning item counted as failure;
    #           unblock time not taken from the exhausted window's resets_at
    home = tmp_path / "home"
    run = tmp_path / "run-000.json"
    f = _rollout(home, TID, {"_t": "session_meta", "id": TID}, {"type": "task_started"}, {"type": "task_complete"}, t=T)
    _run(run, T - 1, T + 5, {"type": "thread.started", "thread_id": TID}, WARN, {"type": "turn.completed"})
    assert CXD.find_rollout(home, TID) == f and CXD.thread_of(run) == TID
    ended = CXD.session_state(f, run)
    assert ended.state == Q.ENDED and ended.uuid
    assert CXD.session_state(f).state == Q.ENDED                                # rollout alone is ENDED too
    # this round (started at T+10) running / killed: wait, never resume by mistake
    _rollout(home, TID, {"type": "task_started", "_at": T + 11}, {"type": "token_count", "rate_limits": RL_FULL_WEEK,
                                                                     "_at": T + 12})
    _run(run, T + 10, T + 20, WARN)
    assert CXD.session_state(f, run).state == Q.ACTIVE
    _run(run, T + 10, T + 20, WARN, {"type": "error", "message": "You've hit your usage limit."},
         {"type": "turn.failed", "error": {"message": "usage limit"}})
    lim = CXD.session_state(f, run)
    assert lim.state == Q.LIMITED and lim.limit_type == "seven_day" and lim.resets_at.timestamp() == 1796213604
    for msg, want in (("401 Unauthorized", Q.AUTH), ("context_length_exceeded for model", Q.FATAL),
                      ("stream disconnected before completion", Q.TRANSIENT)):
        _run(run, T + 10, T + 20, {"type": "turn.failed", "error": {"message": msg}})
        assert CXD.session_state(f, run).state == want, msg
    # 5-hour window exhausted, weekly not: unblock time is the 5-hour one (⛔ never take the later weekly window and wait days)
    five = {"primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": 1795953269},
            "secondary": {"used_percent": 67.0, "window_minutes": 10080, "resets_at": 1796213604}}
    assert CXD.limit_reset(five) == (datetime.fromtimestamp(1795953269, timezone.utc), "five_hour")
    assert CXD.limit_reset({"primary": {"used_percent": 50, "window_minutes": 300, "resets_at": 1}}) == (None, "")
    empty = home / "sessions/e.jsonl"
    empty.write_text("")
    assert CXD.session_state(empty).state == Q.EMPTY


def test_codex_state_run_output_beats_stale_rollout_and_external_resume(tmp_path):
    # Red if: a resume that fails auth / hits a limit before writing task_started is masked as ENDED by the previous round's task_complete (relay keeps pushing);
    #           the previous account's window used as unblock time after a switch; our round's old failure still triggers a resume after someone resumed outside (two processes writing one session)
    home, run = tmp_path / "home", tmp_path / "run-001.json"
    f = _rollout(home, TID, {"type": "task_started"}, {"type": "token_count", "rate_limits": RL_FULL_WEEK},
                 {"type": "task_complete"}, t=T)
    _run(run, T + 100, T + 102, {"type": "turn.failed", "error": {"message": "401 Unauthorized: token expired"}})
    assert CXD.session_state(f, run).state == Q.AUTH
    _run(run, T + 100, T + 102, {"type": "turn.failed", "error": {"message": "You've hit your usage limit"}})
    lim = CXD.session_state(f, run)
    assert lim.state == Q.LIMITED and lim.resets_at is None                     # previous round's (previous account's) window does not count
    _rollout(home, TID, {"type": "task_started", "_at": T + 500})                # resumed again outside, still running
    assert CXD.session_state(f, run).state == Q.ACTIVE
class FakeCodexCreds:
    def __init__(self, accts=("codex", "codex_a")):
        self.rows = {a: {"access_token": f"tok-{a}", "id_token": "", "account_id": f"acc-{a}", "fp": f"fp-{a}",
                         "access_exp": time.time() + 30 * 86400} for a in accts}

    def get(self, force: bool = False) -> dict:
        return {"codex": self.rows}


def test_codex_session_auth_drops_retired_main_account_everywhere(tmp_path, monkeypatch):
    # Red if: after year end, dispatch Codex sessions (account choice / next_free_at precheck) still treat the retired primary codex account as available
    from gideon.agents import retire as RT
    monkeypatch.setattr(RT, "RETIRED", RT.SCHEDULE)
    a = CXD.CodexSessionAuth(tmp_path / "home", creds=FakeCodexCreds(("codex", "codex_a")),
                             cooldowns=Cooldowns(tmp_path / "cool.json"), now=lambda: RT.MONTH_END + 60)
    assert set(a._rows()) == {"codex_a"}
    b = CXD.CodexSessionAuth(tmp_path / "home2", creds=FakeCodexCreds(("codex",)),
                             cooldowns=Cooldowns(tmp_path / "cool2.json"), now=lambda: RT.MONTH_END + 60)
    assert b._rows() == {} and b.next_free_at() is None
    seen = {}
    from model_accounts import codexpool as CXP

    def fake_pick(**kw):
        seen.update(kw)
        return CXP.Wait(until=None, reasons={})
    monkeypatch.setattr(CXP, "pick", fake_pick)
    b._custom_creds = False                         # production path: only retired accounts left → empty list, ⛔ None would let the pool discover accounts
    assert b.pick() is None and seen["accounts"] == []


def test_codex_session_auth_writes_managed_auth_and_switches(tmp_path):
    # Red if: token in env / argv instead of a 0600 managed auth.json; refresh token included (would invalidate dev-harness's copy); no switch on rate limit; not deleted after the run
    home = tmp_path / "home"
    a = CXD.CodexSessionAuth(home, creds=FakeCodexCreds(), cooldowns=Cooldowns(tmp_path / "cool.json"))
    add = a.pick()
    assert add == {"CODEX_HOME": str(home), "CODEX_REFRESH_TOKEN_URL_OVERRIDE": CXD.CX.DEAD_REFRESH_URL}
    assert not (home / "auth.json").exists()                  # pick only (also called while relay waits for an account): nothing on disk
    a.materialize()
    auth = json.loads((home / "auth.json").read_text())
    assert a.account == "codex" and auth["tokens"]["refresh_token"] == "" and auth["tokens"]["access_token"] == "tok-codex"
    assert stat.S_IMODE((home / "auth.json").stat().st_mode) == 0o600
    a.limited(time.time() + 3600, "usage limit")
    assert a.pick() is not None and a.account == "codex_a"
    a.after_run()
    assert not (home / "auth.json").exists()
    a.limited(time.time() + 3600)
    assert a.pick() is None and a.next_free_at() > time.time() + 3000


# ---------------- devengine: Claude weekly quota → engine ----------------

def _usage(**pcts) -> dict:
    now = time.time()
    return {a: {"rate_limits": {"seven_day": {"used_percentage": p, "resets_at": now + 86400,
                                              "captured_at_epoch": now - 60}}} for a, p in pcts.items()}


def test_engine_choice_auto_by_claude_weekly_quota():
    # Red if: not switching to codex when both Claude accounts are >=90% (still dispatching Claude at 97% / 99%); switching when one has headroom / quota unreadable
    #           (wasting Codex); switching when codex is not ready; ops tasks switched to codex

    def ready():
        return True, ""
    accts = ["claude_all", "claude"]
    c = DE.choose("auto", ops=False, usage=_usage(claude_all=97, claude=99), accounts=accts, claude_has_account=True,
                  codex_ready=ready)
    assert c.engine == DE.CODEX and "90" in c.why and c.facts["claude_week_pct"] == {"claude_all": 97.0, "claude": 99.0}
    assert DE.choose("auto", ops=False, usage=_usage(claude_all=97, claude=2), accounts=accts, claude_has_account=True,
                     codex_ready=ready).engine == DE.CLAUDE
    assert DE.choose("auto", ops=False, usage=_usage(claude_all=97), accounts=accts, claude_has_account=True,
                     codex_ready=ready).engine == DE.CLAUDE                        # account without data = assume headroom
    assert DE.choose("auto", ops=False, usage={}, accounts=accts, claude_has_account=False,
                     codex_ready=ready).engine == DE.CODEX                         # all Claude accounts cooling down
    no = DE.choose("auto", ops=False, usage=_usage(claude_all=97, claude=99), accounts=accts, claude_has_account=True,
                   codex_ready=lambda: (False, "codex not found"))
    assert no.engine == DE.CLAUDE and "codex not found" in no.why
    assert DE.choose("codex", ops=True, usage={}, accounts=accts, claude_has_account=True,
                     codex_ready=ready).engine == DE.CLAUDE
    assert DE.choose("codex", ops=False, usage={}, accounts=accts, claude_has_account=True,
                     codex_ready=lambda: (False, "x")).engine == DE.CODEX              # explicit choice is honored


def test_weekly_pct_reset_stale_and_env_default(monkeypatch):
    # Red if: switching on stale percentages after a window reset / trusting half-month-old data / env GIDEON_DEV_ENGINE ignored
    now = time.time()
    u = {"a": {"rate_limits": {"seven_day": {"used_percentage": 99, "resets_at": now - 10, "captured_at_epoch": now - 99}}},
         "b": {"rate_limits": {"seven_day": {"used_percentage": 99, "resets_at": now + 99,
                                             "captured_at_epoch": now - DE.STALE_S - 1}}},
         "c": {"rate_limits": {"seven_day": {"used_percentage": "nan?"}}}}
    assert DE.weekly_pct(u, ["a", "b", "c"], now) == {"a": 0.0, "b": None, "c": None}
    monkeypatch.setenv(DE.ENGINE_ENV, "codex")
    assert DE.requested() == "codex" and DE.requested("claude") == "claude"
    monkeypatch.setenv(DE.ENGINE_ENV, "bogus")
    assert DE.requested() == DE.AUTO


# ---------------- relay watching Codex sessions ----------------

class FakeAuth:
    def __init__(self, home: Path):
        self.home, self.account, self.calls = Path(home), "", []

    def now(self) -> float:
        return time.time()

    def pick(self):
        self.calls.append("pick")
        self.account = "codex"
        return {"CODEX_HOME": str(self.home)}

    def materialize(self):
        self.calls.append("materialize")
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "auth.json").write_text("{}")

    def after_run(self):
        self.calls.append("after")
        (self.home / "auth.json").unlink(missing_ok=True)

    def limited(self, until, reason=""):
        self.calls.append("limited")

    def auth_failed(self):
        self.calls.append("auth_failed")

    def next_free_at(self):
        return time.time()


def test_relay_resumes_codex_with_thread_and_stdin_prompt(tmp_path, monkeypatch):
    # Red if: relay resumes a Codex session with claude --resume / prompt in argv / no thread id / credential not renewed / auth.json not deleted after the run
    home, wt = tmp_path / "home", tmp_path / "wt"
    wt.mkdir()
    seen = {}

    def fake_round(argv, prompt, env, cwd, out_path, timeout, run=None):
        seen.update(argv=argv, prompt=prompt, env=env, cwd=cwd)
        out_path.write_text(json.dumps({"type": "turn.completed"}) + "\n")
        return 0
    monkeypatch.setattr(CXD, "run_round", fake_round)
    auth = FakeAuth(home)
    cs = CXD.CodexSession(home=home, worktree=wt, model="m", effort="xhigh", sdir=R.session_dir("rs-1"), thread_id=TID)
    refreshed = []
    rl = R.Relay(session_id="rs-1", cwd=wt, config_dir=tmp_path / "cfg", codex=cs, auth=auth,
                 extra_env={DC.CRED_ENV: "tok"}, before_run=lambda: refreshed.append(1), sleep=lambda s: None)
    assert rl.resume("test") == 0
    assert seen["argv"][:4] == ["codex", "exec", "resume", TID] and "relay done --session rs-1" in seen["prompt"]
    assert seen["prompt"] not in seen["argv"] and seen["env"]["CODEX_HOME"] == str(home)
    assert seen["env"][DC.CRED_ENV] == "tok" and refreshed == [1] and auth.calls == ["pick", "materialize", "after"]
    _rollout(home, TID, {"type": "task_started"}, {"type": "task_complete"})
    assert rl.session_file() is not None and rl.state_of(rl.session_file()).state == Q.ENDED and rl.engine == "codex"


# ---------------- dispatch end-to-end on the codex engine ----------------

def fake_codex(tmp_path: Path) -> str:
    """Fake codex: records argv / stdin / whether the credential file exists; first round emits thread.started and writes a rollout, marks the item done, writes the relay wrap-up marker."""
    exe = tmp_path / "fake-codex"
    exe.write_text(r"""#!/usr/bin/env python3
import hashlib, json, os, pathlib, sys
argv = sys.argv[1:]
prompt = sys.stdin.read()
tid = "01a226e2-0000-7000-8000-00000000c0de"
home = pathlib.Path(os.environ["CODEX_HOME"])
tok = os.environ.get("GIDEON_DEV_CRED", "")
cred = pathlib.Path(os.environ["GIDEON_STATE_DIR"]) / "devcreds" / (hashlib.sha256(tok.encode()).hexdigest() + ".json")
rec = json.loads(cred.read_text()) if tok and cred.exists() else {}
import fcntl
held = False
lk = pathlib.Path(os.environ["GIDEON_STATE_DIR"]) / "relay" / os.environ["GIDEON_DISPATCH_SESSION"] / "relay.lock"
if lk.exists():
    with lk.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh, fcntl.LOCK_UN)
        except BlockingIOError:
            held = True
with open(os.environ["FAKE_CODEX_CALLS"], "a") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "prompt": prompt, "cred": rec, "lock_held": held,
                        "auth_json": (home / "auth.json").exists(), "dispatch_env": os.environ.get("GIDEON_DISPATCH_SESSION"),
                        "outer_thread": os.environ.get("CODEX_THREAD_ID")}) + "\n")
print(json.dumps({"type": "thread.started", "thread_id": tid}))
r = home / "sessions/2026/11/29" / ("rollout-2026-11-29T10-00-00-" + tid + ".jsonl")
r.parent.mkdir(parents=True, exist_ok=True)
with r.open("a") as f:
    for t in ("task_started", "task_complete"):
        f.write(json.dumps({"timestamp": "2026-11-29T10:00:00Z", "type": "event_msg", "payload": {"type": t}}) + "\n")
p = pathlib.Path(os.getcwd()) / os.environ["FAKE_ITEM_FILE"]
s = p.read_text()
for old in ("open", "doing"):
    s = s.replace('status = "%s"' % old, 'status = "done"')
s = s.replace('evidence = ""', 'evidence = "tests/test_x.py 绿;实测:假 codex 会话在 worktree 跑过;知识: 无新知识 — 测试夹具里的假会话没有可沉淀内容"')
p.write_text(s)
sd = pathlib.Path(os.environ["GIDEON_STATE_DIR"]) / "relay" / os.environ["GIDEON_DISPATCH_SESSION"]
sd.mkdir(parents=True, exist_ok=True)
(sd / "done").write_text("fake\n")
print(json.dumps({"type": "turn.completed"}))
""")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


def test_dispatch_codex_engine_end_to_end(env, tmp_path, monkeypatch):
    # Red if: explicit codex still starts claude / the codex session gets no dev credential (hooks block it as main session) / credential not deleted at session end / prompt does not explain
    #           how Codex records receipts / thread id not stored (resume breaks) / history and logs do not show which engine ran
    calls = tmp_path / "codex-calls.jsonl"
    monkeypatch.setenv("FAKE_CODEX_CALLS", str(calls))
    monkeypatch.setenv("CODEX_THREAD_ID", "outer-thread")              # dispatch started inside another codex: must not leak into the child session
    it = env.bl.add("small feature via codex", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    monkeypatch.setattr(D.Dispatcher, "_codex_worktree_problem", lambda self, cwd: "")   # fake worktree has no real code
    d = env.dispatcher(FakeGit(), engine=DE.CODEX, codex_bin=fake_codex(tmp_path), codex_tier=lambda: ("gpt-6.2-sol", "xhigh"),
                       codex_auth_factory=FakeAuth)
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED, out
    assert out.engine == DE.CODEX and "[codex]" in out.line()
    assert env.calls() == []                                              # claude not started
    [call] = [json.loads(x) for x in calls.read_text().splitlines()]
    wt = D.worktree_dir(it.id)
    assert call["argv"][:3] == ["exec", "-C", str(wt)] and call["cwd"] == str(wt) and call["outer_thread"] is None
    assert call["cred"]["expert"] == DEV and call["cred"]["worktree"] == str(wt.resolve()) and call["cred"]["item"] == it.id
    assert call["auth_json"] and "CODEX_THREAD_ID" in call["prompt"] and it.id in call["prompt"]
    assert call["dispatch_env"] == SID and call["lock_held"]              # first round also registered the watcher lock (relay stop can stop it)
    assert not any(DC.cred_dir().glob("*.json"))                          # credential deleted at session end
    assert json.loads((R.session_dir(SID) / CXD.SESSION_FILE).read_text())["thread_id"].endswith("c0de")
    assert not (D.state_dir() / "codex-home" / SID / "auth.json").exists()
    hist = json.loads((D.state_dir() / "history.jsonl").read_text().splitlines()[-1])
    assert hist["engine"] == DE.CODEX
    ev = [json.loads(x) for x in (D.state_dir() / "events.jsonl").read_text().splitlines()]
    choice = [e for e in ev if e.get("event") == "engine_choice"]
    assert choice and choice[-1]["engine"] == DE.CODEX and choice[-1]["why"] == "codex requested explicitly"


def test_dispatch_auto_switches_to_codex_when_claude_week_full_and_logs(env, tmp_path, monkeypatch):
    # Red if: under auto with both Claude accounts >=90% weekly it still dispatches Claude / switches without logging why; switches when there is headroom
    monkeypatch.setenv("FAKE_CODEX_CALLS", str(tmp_path / "codex-calls.jsonl"))
    it = env.bl.add("quota full, switch to codex", auto=True)
    monkeypatch.setenv("FAKE_ITEM_FILE", item_file(env, it))
    full = _usage(claude_all=97, claude=99)
    monkeypatch.setattr(D.Dispatcher, "_codex_worktree_problem", lambda self, cwd: "")
    d = env.dispatcher(FakeGit(), engine=DE.AUTO, codex_bin=fake_codex(tmp_path), codex_tier=lambda: ("m", ""),
                       codex_auth_factory=FakeAuth, claude_usage=lambda: full)
    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (True, ""))
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED and out.engine == DE.CODEX, out
    ev = [json.loads(x) for x in (D.state_dir() / "events.jsonl").read_text().splitlines()]
    choice = [e for e in ev if e.get("event") == "engine_choice"][-1]
    assert "90" in choice["why"] and choice["claude_week_pct"] == {"claude_all": 97.0, "claude": 99.0}
    low = env.dispatcher(FakeGit(), engine=DE.AUTO, claude_usage=lambda: _usage(claude_all=97, claude=2))
    assert low.pick_engine(False).engine == DE.CLAUDE


def test_tick_and_preflight_do_not_wait_for_claude_when_auto_can_use_codex(env, monkeypatch):
    # Red if: under auto with all Claude accounts cooling, tick does not start the queue / sleeps waiting for Claude before dispatching (while Codex has headroom)
    class Cooling:
        def pick(self):
            return None

        def next_free_at(self):
            return time.time() + 86400

        def now(self):
            return time.time()
    env.bl.add("one item", auto=True)
    spawned = []

    def spawn(argv):
        spawned.append(argv)
        return 4242
    monkeypatch.setattr(D.Dispatcher, "_cross_host_lock", lambda self: (None, ""))
    d = env.dispatcher(FakeGit(), auth=Cooling(), engine=DE.CLAUDE)
    assert "cooling" in D.tick(3, spawn, d)[1] and spawned == []
    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (True, ""))
    d = env.dispatcher(FakeGit(), auth=Cooling(), engine=DE.AUTO, sleep=lambda s: pytest.fail("should not sleep waiting for Claude"))
    assert D.tick(3, spawn, d)[0] == 0 and spawned
    assert d._preflight(None) == ""
    assert d.pick_engine(False).engine == DE.CODEX


def test_cli_dispatch_accepts_engine_flag(monkeypatch):
    # Red if: CLI lacks --engine (owner cannot ask for codex explicitly) / start drops --engine when launching the queue in the background
    from gideon.dev import cli as DCLI
    spawned = []
    monkeypatch.setattr(R, "spawn_detached", lambda argv, log: spawned.append(argv) or 1)
    monkeypatch.setattr(D, "running", lambda: False)
    monkeypatch.setenv("GIDEON_HOST_ID", "server")              # dispatch only runs on the dispatch host
    assert DCLI.main(["dispatch", "start", "bl-x", "--engine", "codex"]) == 0
    assert spawned and spawned[0][-2:] == ["--engine", "codex"]


# ---------------- locks added in review round 1 ----------------

def test_dispatch_falls_back_to_claude_when_worktree_lacks_codex_support(env, tmp_path, monkeypatch):
    # Red if: a reused old-branch worktree (no codex hooks / no dev-credential support) still starts codex — either everything blocked or ungated
    it = env.bl.add("old branch", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    d = env.dispatcher(FakeGit(), engine=DE.CODEX, codex_bin=fake_codex(tmp_path), codex_auth_factory=FakeAuth)
    [out] = d.run(it.id)
    assert out.engine == DE.CLAUDE and env.calls(), out
    choice = [json.loads(x) for x in (D.state_dir() / "events.jsonl").read_text().splitlines()
              if '"engine_choice"' in x][-1]
    assert "hooks.json" in choice["why"] and "using claude instead" in choice["why"]
    wt = tmp_path / "wt"
    (wt / ".codex").mkdir(parents=True)
    real = json.loads((Path(__file__).resolve().parents[1] / ".codex/hooks.json").read_text())
    narrow = json.loads(json.dumps(real))
    narrow["hooks"]["PreToolUse"][0]["matcher"] = "apply_patch"          # substrings present, but Bash does not reach codex-pre
    (wt / ".codex/hooks.json").write_text(json.dumps(narrow))
    assert "apply_patch / Bash" in CXD.worktree_ready(wt)
    (wt / ".codex/hooks.json").write_text(json.dumps(real))
    assert "dev credentials" in CXD.worktree_ready(wt)
    (wt / "src/gideon/dev").mkdir(parents=True)
    (wt / "src/gideon/dev/devcred.py").write_text("")
    assert CXD.worktree_ready(wt) == ""


class TwoAccounts(FakeAuth):
    """Two accounts: limited() cools the current one, pick() skips cooling ones."""

    def __init__(self, home):
        super().__init__(home)
        self.cool: set = set()

    def pick(self):
        self.calls.append("pick")
        for a in ("codex", "codex_a"):
            if a not in self.cool:
                self.account = a
                return {"CODEX_HOME": str(self.home)}
        self.account = ""
        return None

    def limited(self, until, reason=""):
        self.calls.append(f"limited:{self.account}")
        self.cool.add(self.account)


def test_first_codex_run_switches_account_when_limited_before_rollout(tmp_path, monkeypatch):
    # Red if: a rate limit before the first round writes a rollout is recorded as "session did not start" without cooling / switching the account
    wt = tmp_path / "wt"
    wt.mkdir()
    home = tmp_path / "home"
    calls = []

    def fake_round(argv, prompt, env, cwd, out_path, timeout, popen=None):
        calls.append(env.get("CODEX_HOME"))
        if len(calls) == 1:
            out_path.write_text(json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit"}}) + "\n")
            return 1
        out_path.write_text(json.dumps({"type": "thread.started", "thread_id": TID}) + "\n")
        _rollout(home, TID, {"type": "task_started"}, {"type": "task_complete"})
        return 0
    monkeypatch.setattr(CXD, "run_round", fake_round)
    auth = TwoAccounts(home)
    cs = CXD.CodexSession(home=home, worktree=wt, model="m", sdir=R.session_dir("rs-2"), auth=auth)
    rl = R.Relay(session_id="rs-2", cwd=wt, config_dir=tmp_path, codex=cs, auth=auth, sleep=lambda s: None)
    rc = D.Dispatcher(root=tmp_path)._first_run_codex(rl, "do work", wt)
    assert rc == 0 and len(calls) == 2 and "limited:codex" in auth.calls and auth.account == "codex_a"
    assert cs.thread_id == TID and not (home / "auth.json").exists()


def test_needs_claude_is_ops_aware(env, monkeypatch):
    # Red if: under auto, usable Codex skips the Claude account check and a following Claude-only ops task is still started (holding the lock while waiting / recorded as failure)
    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (True, ""))
    d = env.dispatcher(FakeGit(), engine=DE.AUTO)
    feat, ops = env.bl.add("write code", auto=True), env.bl.add("investigate", auto=True, kind="ops", expert="gideon-ha")
    assert d.needs_claude(feat) is False and d.needs_claude(ops) is True
    d.engine = DE.CODEX
    assert d.needs_claude(feat) is False and d.needs_claude(ops) is True
    d.engine = DE.CLAUDE
    assert d.needs_claude(feat) is True


def test_relay_codex_skips_round_when_cred_refresh_fails_and_retries_refreshed_token(tmp_path, monkeypatch):
    # Red if: codex started although the dev credential cannot be renewed (everything blocked by the coordination gate, a wasted round); an account whose token just changed in the source of truth judged dead because its name is unchanged
    wt = tmp_path / "wt"
    wt.mkdir()
    ran = []
    monkeypatch.setattr(CXD, "run_round", lambda *a, **k: ran.append(1) or 0)
    cs = CXD.CodexSession(home=tmp_path / "h", worktree=wt, model="m", thread_id=TID)
    rl = R.Relay(session_id="rs-3", cwd=wt, config_dir=tmp_path, codex=cs, auth=FakeAuth(tmp_path / "h"),
                 before_run=lambda: False, sleep=lambda s: None)
    assert rl.resume("t") == -4 and ran == []

    class Refreshed(FakeAuth):
        _fp = "old"

        def auth_failed(self):
            self._fp = "new"                    # source of truth changed the token, same account name
    st = Q.SessionState(Q.AUTH, detail="401")
    cs2 = SimpleCodex(tmp_path / "h2", st)
    rl2 = R.Relay(session_id="rs-4", cwd=wt, config_dir=tmp_path, codex=cs2, auth=Refreshed(tmp_path / "h2"),
                  sleep=lambda s: None)
    rl2.auth.account = "codex"
    assert rl2.step() is None and ran == [1]                     # same account with a new token: resume once, ⛔ not judged dead


class SimpleCodex:
    """Minimal stand-in for the Codex session object relay uses: state supplied by the test."""

    def __init__(self, home: Path, st):
        self.home, self.st = Path(home), st
        self.rollout_file = self.home / "r.jsonl"
        self.home.mkdir(parents=True, exist_ok=True)
        self.rollout_file.write_text("{}\n")

    def rollout(self):
        return self.rollout_file

    def state(self, sf, run_out=None):
        return self.st

    def resume_argv(self):
        return ["codex", "exec", "resume", TID, "-"]

    def env(self, base):
        return dict(base)


def test_latest_run_numeric_and_stop_cleans_codex_auth(tmp_path):
    # Red if: run-999 sorted after run-1000 by filename (reading an old round's output for state); auth.json left on disk after relay stop
    sd = tmp_path / "sd"
    sd.mkdir()
    for n in (2, 999, 1000):
        (sd / f"run-{n:03d}.json").write_text("")
    assert R.latest_run(sd).name == "run-1000.json"
    home = tmp_path / "home"
    home.mkdir()
    (home / "auth.json").write_text("{}")
    R._codex_cleanup({"engine": "codex", "codex_home": str(home)})
    assert not (home / "auth.json").exists()
    for sid, alive in (("a", True), ("b", False)):
        (tmp_path / "homes" / sid).mkdir(parents=True)
        (tmp_path / "homes" / sid / "auth.json").write_text("{}")
        os.utime(tmp_path / "homes" / sid, (T, T))
    assert CXD.sweep_auth(tmp_path / "homes", lambda s: s == "a") == ["b"]
    assert (tmp_path / "homes/a/auth.json").exists() and not (tmp_path / "homes/b/auth.json").exists()
    assert (tmp_path / "homes/b").stat().st_mtime == T     # after clearing credentials, expiry is still judged by the original activity time


def test_run_round_timeout_kills_grandchildren(tmp_path):
    # Red if: a timeout kills only codex while its shells / deploy commands keep editing the worktree, and relay treats the round as stopped and resumes
    pidf = tmp_path / "gc.pid"
    script = tmp_path / "fake.py"
    script.write_text("import subprocess, sys, time\n"
                      f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                      f"open({str(pidf)!r}, 'w').write(str(p.pid))\n"
                      "time.sleep(60)\n")
    import sys
    rc = CXD.run_round([sys.executable, str(script)], "x", dict(os.environ), tmp_path, tmp_path / "out.json", 2)
    assert rc == -9
    gc = int(pidf.read_text())
    import psutil
    assert not psutil.pid_exists(gc) or psutil.Process(gc).status() == psutil.STATUS_ZOMBIE
    assert json.loads((tmp_path / "out.json").read_text().splitlines()[0])["type"] == CXD.RUN_STARTED


def test_session_from_env_knows_codex_thread():
    # Red if: commits / knowledge add inside a Codex session cannot find the session id (claim check skipped); the outer one taken when nested
    from gideon.dev import agyproc as AP
    assert AP.session_from_env({"CODEX_THREAD_ID": "cx-1"}) == "cx-1"
    both = {"CLAUDE_CODE_SESSION_ID": "cl-1", "CODEX_THREAD_ID": "cx-1"}
    assert AP.session_from_env(both, nearest_fn=lambda: "codex") == "cx-1"
    assert AP.session_from_env(both, nearest_fn=lambda: "claude") == "cl-1"
    assert AP.session_from_env(both, nearest_fn=lambda: "") == "cl-1"
    assert AP.session_from_env({"GIDEON_SESSION": "g", **both}) == "g"
    cs = CXD.CodexSession(home=Path("/h"), worktree=Path("/w"), model="m")
    assert "GIDEON_SESSION" not in cs.env({"GIDEON_SESSION": "outer"})       # outer explicit session id does not enter the child session


# ---------------- locks added in review round 2 ----------------

def test_codex_pre_patch_text_in_bash_still_gets_shell_gates(repo, monkeypatch, capsys):
    # Red if: a patch header inside a Bash body routes only to the patch branch, skipping the dead-command gate / shell write gate entirely
    _linked(repo)
    monkeypatch.setenv(DC.CRED_ENV, _cred(repo))
    _read_all(repo, "cx-sh", ["docs/a.md"])
    cmd = "git commit --no-verify -m x; cat > /tmp/p.diff <<'EOF'\n*** Add File: docs/a.md\n+x\nEOF"
    payload = {"session_id": "cx-sh", "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": cmd}}
    assert _feed(monkeypatch, "codex-pre", payload) == 2 and "no-verify" in capsys.readouterr().err


def test_codex_pre_resolves_patch_paths_from_cwd(repo, monkeypatch, capsys):
    # Red if: relative patch paths resolve against the repo root — `Add File: gideon/z.py` from src/ is treated as root gideon/z.py and main-session code edits are not blocked
    (repo / "src").mkdir(exist_ok=True)
    patch = "*** Begin Patch\n*** Add File: gideon/z.py\n+x\n*** End Patch"
    payload = {"session_id": "cx-cwd", "cwd": str(repo / "src"), "tool_name": "apply_patch",
               "tool_input": {"command": patch}}
    _read_all(repo, "cx-cwd", ["src/gideon/z.py", "gideon/z.py"])
    assert _feed(monkeypatch, "codex-pre", payload) == 2 and "main session only coordinates" in capsys.readouterr().err


def test_receipts_concurrent_marks_do_not_drop_each_other(tmp_path):
    # Red if: two hooks each overwrite the receipt file from an old snapshot — the later write erases the earlier, and rules already read are judged unread by the write gate
    (tmp_path / "a.md").write_text("a")
    (tmp_path / "b.md").write_text("b")
    r1, r2 = RL.Receipts(tmp_path, "s"), RL.Receipts(tmp_path, "s")      # two old snapshots loaded at the same time
    r1.mark("a.md")
    r2.mark("b.md")
    fresh = RL.Receipts(tmp_path, "s")
    assert fresh.has("a.md") and fresh.has("b.md")


def test_codex_state_empty_rollout_uses_run_output_and_token_expiry(tmp_path):
    # Red if: with an empty / unrecognized rollout, even this round's explicit auth failure is dropped as EMPTY (relay just polls, holding the queue);
    #           an account whose token has expired by thaw time still reports "an account will be available"
    home, run = tmp_path / "home", tmp_path / "run-000.json"
    f = home / "sessions/x.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("not json\n")
    _run(run, T, T + 1, {"type": "turn.failed", "error": {"message": "401 Unauthorized"}})
    assert CXD.session_state(f, run).state == Q.AUTH
    creds = FakeCodexCreds(("codex",))
    creds.rows["codex"]["access_exp"] = time.time() + 2 * 3600
    a = CXD.CodexSessionAuth(home, creds=creds, cooldowns=Cooldowns(tmp_path / "cool.json"))
    assert a.next_free_at() is not None
    a.pick()
    a.limited(time.time() + 5 * 3600)                                   # cool down past token expiry
    assert a.next_free_at() is None


def test_relay_lost_cred_blocks_instead_of_cooling_accounts(tmp_path, monkeypatch):
    # Red if: a missing credential only returns -4, and the next tick uses the previous round's rate-limit error to cool the freshly picked healthy account, spinning
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(CXD, "run_round", lambda *a, **k: pytest.fail("codex must not start without credentials"))
    auth = FakeAuth(tmp_path / "h")
    cs = SimpleCodex(tmp_path / "h", Q.SessionState(Q.LIMITED, detail="usage limit"))
    rl = R.Relay(session_id="rs-5", cwd=wt, config_dir=tmp_path, codex=cs, auth=auth, before_run=lambda: False,
                 sleep=lambda s: None, clock=lambda: datetime.now(timezone.utc))
    assert rl._resume_and_check("t", "u0") == "blocked: dev cred"
    assert R.marker(rl.sdir)[0] == R.BLOCKED and "limited" not in auth.calls


def test_relay_guard_registers_lock_and_first_run_retry_does_not_wait(tmp_path, monkeypatch):
    # Red if: guard does not register lock / pid (relay stop reports not running during the first round); retrying after a switch sleeps waiting for an account again (holding the lock after the last account fails)
    wt = tmp_path / "wt"
    wt.mkdir()
    rl = R.Relay(session_id="rs-6", cwd=wt, config_dir=tmp_path, sleep=lambda s: None)
    with rl.guard() as got:
        assert got and R.lock_held(rl.sdir) and (rl.sdir / "relay.pid").exists()
        with rl.guard() as again:
            assert again is False                                           # the same lock is granted only once
    assert not R.lock_held(rl.sdir) and not (rl.sdir / "relay.pid").exists()
    waits = []
    home = tmp_path / "home"

    def always_limited(argv, prompt, env, cwd, out_path, timeout, popen=None):
        out_path.write_text(json.dumps({"type": "turn.failed", "error": {"message": "usage limit"}}) + "\n")
        return 1
    monkeypatch.setattr(CXD, "run_round", always_limited)
    auth = TwoAccounts(home)
    cs = CXD.CodexSession(home=home, worktree=wt, model="m", sdir=R.session_dir("rs-7"), auth=auth)
    rl2 = R.Relay(session_id="rs-7", cwd=wt, config_dir=tmp_path, codex=cs, auth=auth, sleep=lambda s: None)
    monkeypatch.setattr(rl2, "wait_for_account", lambda *a: waits.append(1) or "ok")
    assert D.Dispatcher(root=tmp_path)._first_run_codex(rl2, "x", wt) == -3
    assert waits == [1] and auth.cool == {"codex", "codex_a"}


def test_needs_claude_when_reused_worktree_cannot_run_codex(env, monkeypatch):
    # Red if: a reused old worktree falls back to claude, yet the precheck skips the Claude account check because codex is available
    monkeypatch.setattr(D.Dispatcher, "codex_ready", lambda self: (True, ""))
    d = env.dispatcher(FakeGit(), engine=DE.CODEX)
    it = env.bl.add("old item", auto=True)
    assert d.needs_claude(it) is False
    D.worktree_dir(it.id).mkdir(parents=True)                               # leftover old worktree without codex hooks
    assert d.needs_claude(it) is True


def test_conftest_clears_outer_cli_session_vars():
    # Red if: the test env does not clear outer Codex / agy session ids — running pre-push inside a Codex dev session, session_from_env takes the nearest
    #           (codex) id, so "nearest session id" tests depend on where they run
    for k in ("CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID", "GIDEON_SESSION"):
        assert k not in os.environ, k
