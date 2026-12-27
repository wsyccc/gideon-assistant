# -*- coding: utf-8 -*-
"""Interactive main-session privileges: identity check, ssh changes allowed and recorded, proxy-commit of leftover paths whose owner ended, sub-session impersonation rejected."""
from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from gideon.dev import claims as CL
from gideon.dev import commitgate as G
from gideon.dev import hooks
from gideon.dev import mainsession as MS

NOW = 1_800_000_000.0
MAIN = {"session_id": "main-1"}
SSH = "ssh server-remote 'sudo systemctl restart nginx'"


@pytest.fixture
def root(tmp_path, monkeypatch):
    shutil.copytree(Path(__file__).resolve().parents[1] / "config", tmp_path / "config")
    monkeypatch.setattr(hooks.C, "REPO_ROOT", tmp_path)
    return tmp_path


def _pre_bash(monkeypatch, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return hooks._main("pre-bash")


def test_identity_requires_cli_entrypoint_and_no_agent_markers():
    # Red when: headless (sdk-cli) / dispatch marker / agent_type / agent_id — any of them is treated as the main session
    cli = {"CLAUDE_CODE_ENTRYPOINT": "cli"}
    assert MS.is_interactive_main(MAIN, cli)
    assert not MS.is_interactive_main(MAIN, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})
    assert not MS.is_interactive_main(MAIN, {})                                       # unrecognized -> sub-session
    assert not MS.is_interactive_main(MAIN, {**cli, "GIDEON_DISPATCH_SESSION": "1"})   # dispatch impersonation
    assert not MS.is_interactive_main({**MAIN, "agent_type": "gideon-dev"}, cli)
    assert not MS.is_interactive_main({**MAIN, "agent_id": "a1"}, cli)
    assert not MS.is_interactive_main({"session_id": "bad id!"}, cli)


def test_main_ssh_write_allowed_and_ledgered_redacted(root, monkeypatch):
    # Red when: main-session ssh changes are still blocked; allowed without a ledger entry; plaintext token left in the ledger
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    cmd = "ssh server-remote 'sudo systemctl restart nginx --token=abc123secret'"
    assert _pre_bash(monkeypatch, {**MAIN, "cwd": str(root), "tool_input": {"command": cmd}}) == 0
    rec = [json.loads(x) for x in (root / ".rules-gate/main-ledger.jsonl").read_text().splitlines()]
    assert rec[0]["kind"] == "ssh" and "systemctl restart nginx" in rec[0]["detail"]
    assert "abc123secret" not in rec[0]["detail"]


def test_dispatch_session_cannot_impersonate_main(root, monkeypatch):
    # Red when: a headless / dispatch session (even with a main-session-looking payload) is not blocked for ssh changes, or gets written to the ledger
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")
    assert _pre_bash(monkeypatch, {**MAIN, "cwd": str(root), "tool_input": {"command": SSH}}) == 2
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "bl-x")
    assert _pre_bash(monkeypatch, {**MAIN, "cwd": str(root), "tool_input": {"command": SSH}}) == 2
    assert not (root / ".rules-gate/main-ledger.jsonl").exists()


def test_main_still_blocked_on_capability_write_and_no_verify(root, monkeypatch):
    # Red when: main-session privileges also open up gideon run write capabilities / --no-verify
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    run = "bin/gideon run calendar.create_event title=x date=2026-11-01 start=08:00"
    assert _pre_bash(monkeypatch, {**MAIN, "cwd": str(root), "tool_input": {"command": run}}) == 2
    bad = {"command": "git commit --no-verify -m x"}
    assert _pre_bash(monkeypatch, {**MAIN, "cwd": str(root), "tool_input": bad}) == 2


def test_subsession_cannot_touch_token_files(root, monkeypatch):
    # Red when: a non-main session can write into the token dir (forging proxy-commit eligibility)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")
    cmd = "touch .rules-gate/maincommit/dev-1"
    assert _pre_bash(monkeypatch, {"session_id": "dev-1", "cwd": str(root), "tool_input": {"command": cmd}}) == 2


def test_split_proxyable_needs_grant_and_dead_owner(root):
    # Red when: passes without a token; passes while the owner is alive; still blocks after the owner ended; passes with an expired token
    fg = [("a.md", "old-1", NOW), ("b.md", "live-1", NOW)]
    MS.heartbeat(root, "live-1", now=NOW)
    assert MS.split_proxyable(root, "main-1", fg, now=NOW + 10) == ([], fg)           # no token
    MS.grant_commit(root, "main-1", now=NOW)
    ok, no = MS.split_proxyable(root, "main-1", fg, now=NOW + 10)
    assert [p for p, _, _ in ok] == ["a.md"] and [p for p, _, _ in no] == ["b.md"]
    ok, _ = MS.split_proxyable(root, "main-1", fg, now=NOW + MS.TOKEN_TTL_S + 1)       # token expired
    assert ok == []
    MS.grant_commit(root, "main-1", now=NOW + MS.ALIVE_S + 100)
    ok, _ = MS.split_proxyable(root, "main-1", fg, now=NOW + MS.ALIVE_S + 101)         # heartbeat timed out -> owner counts as ended
    assert len(ok) == 2


def _git(r, *a):
    return subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/usr/local/bin",
                               "HOME": str(r.parent)}).stdout


def test_commit_gate_proxy_commit_of_ended_session_path(tmp_path, monkeypatch):
    # Red when: commit-msg still blocks although the main session has a token and the owner ended; the message lacks
    #           "Proxy-commit: <original session>"; nothing recorded; or it passes while the owner is still alive
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "notes.md").write_text("n\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "init")
    (r / "notes.md").write_text("changed\n")
    _git(r, "add", "-A")
    CL.claim(r, "old-1", ["notes.md"])
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "main-1")
    mf = r / "msg"
    mf.write_text("fix notes\n")
    assert G.check(r, mf) == 1                                      # no token: blocked as before
    MS.grant_commit(r, "main-1")
    MS.heartbeat(r, "old-1")                                        # owner still alive: blocked
    assert G.check(r, mf) == 1
    (r / ".rules-gate/alive/old-1").unlink()                        # owner ended
    assert G.check(r, mf) == 0
    assert "Proxy-commit: old-1" in mf.read_text()
    led = [json.loads(x) for x in (r / ".rules-gate/main-ledger.jsonl").read_text().splitlines()]
    assert led[-1]["kind"] == "commit-proxy" and "old-1" in led[-1]["detail"]


def test_main_git_commit_grants_token_in_target_repo(root, monkeypatch):
    # Red when: the hook does not drop a token before the main session's git commit (so commit-msg can never pass)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    _pre_bash(monkeypatch, {**MAIN, "cwd": str(root), "tool_input": {"command": "git commit -m x"}})
    assert MS.has_commit_grant(root.resolve(), "main-1")


def test_main_session_is_told_to_record_model_mistakes():
    # red if: the main session preamble loses the "record wrong model answers in the mistake book" line, or dev sessions get it too
    from gideon.dev import hooks
    hint = "- Alex points out a wrong model answer →"            # match the hint line: dev sessions carry progress.md, which may mention the command name
    assert hint in hooks.session_context(dev=False)
    assert hint not in hooks.session_context()
