# -*- coding: utf-8 -*-
"""`bin/gideon-dev ask <expert> --task-file F`: runs `claude -p --agent <expert>` synchronously at the repo root,
switches accounts on rate limit / auth failure (same source of truth / cooldowns as runner tier 3), and writes
the result to `<state dir>/ask/<id>.md`. Fake subprocesses / fake credential store only; no real model."""
from __future__ import annotations

import json
import stat
import subprocess

import pytest

from gideon.agents import creds as CR
from gideon.agents.cooldown import Cooldowns
from gideon.dev import ask as A

NOW = 1_800_000_000.0
TOK_A, TOK_B = "sk-" "ant-oat01-AAAAAAAAAAAA", "sk-" "ant-oat01-BBBBBBBBBBBB"


def _store_json(claude=None):
    claude = claude if claude is not None else {"claude_all": TOK_A, "claude": TOK_B}
    return json.dumps({"claude": [{"account": a, "token": t, "fingerprint": CR.fingerprint(t), "check_state": "ok",
                                   "rev": 1} for a, t in claude.items()], "codex": []})


class FakeStore:
    def __init__(self, payload=None):
        self.payload, self.calls, self.down = payload or _store_json(), [], False

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw.get("input", "")))
        if self.down:
            return subprocess.CompletedProcess(argv, 2, "", "psql: error: connection to server failed")
        return subprocess.CompletedProcess(argv, 0, self.payload + "\n", "")


def _creds(tmp_path, payload=None):
    run = FakeStore(payload)
    return CR.Creds(run=run, path=tmp_path / "creds.json", now=lambda: NOW, host="mac"), run


def _cool(tmp_path):
    return Cooldowns(tmp_path / "cd.json", now=lambda: NOW)


def _claude_exe(tmp_path, monkeypatch):
    (tmp_path / "claude").write_text("")
    monkeypatch.setenv("CLAUDE_BIN", str(tmp_path / "claude"))


def test_unknown_expert_rejected_without_spawning(tmp_path, monkeypatch):
    # red if: an unregistered expert id still spawns a subprocess (wasting a process / account)
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    r = A.ask("no-such-expert", "ask anything", run=lambda *a, **k: pytest.fail("claude must not be started"),
             creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW)
    assert not r.ok and "no-such-expert" in r.detail and r.path is None


def test_missing_claude_bin_reported(tmp_path, monkeypatch):
    # red if: a missing claude executable gives no clear reason (and enters the account loop)
    monkeypatch.delenv("CLAUDE_BIN", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))                 # make sure PATH does not have it either
    creds, _ = _creds(tmp_path)
    r = A.ask("gideon-ha", "x", run=lambda *a, **k: pytest.fail("claude must not be started"),
             creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW, claude_bin="gideon-test-no-such-claude-bin")
    assert not r.ok and "not found" in r.detail


def test_without_store_tokens_never_falls_back_to_login(tmp_path, monkeypatch):
    # red if: without a setup-token it falls back to interactive login (hangs unattended)
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path, _store_json(claude={}))
    r = A.ask("gideon-ha", "x", run=lambda *a, **k: pytest.fail("claude must not be started"),
             creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW)
    assert not r.ok and "setup-token" in r.detail


def test_success_writes_result_file_and_returns_text(tmp_path, monkeypatch):
    # red if: a successful answer is not saved / the saved file loses the verbatim answer
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    seen = {}

    def run(argv, **kw):
        seen["argv"], seen["cwd"] = argv, kw["cwd"]
        return subprocess.CompletedProcess(argv, 0, "HA entity person.alex is currently home.", "")
    r = A.ask("gideon-ha", "is person.alex home?", cwd=tmp_path, run=run, creds=creds, cooldowns=_cool(tmp_path),
             now=lambda: NOW, new_id=lambda: "fixed-id")
    assert r.ok and r.expert == "gideon-ha" and "person.alex" in r.text
    assert r.path == tmp_path / "state" / "ask" / "fixed-id.md"
    assert r.path.read_text(encoding="utf-8").count("person.alex") >= 1
    a = seen["argv"]
    assert a[a.index("--agent") + 1] == "gideon-ha" and seen["cwd"] == str(tmp_path)
    assert TOK_A not in " ".join(a)                           # token goes via env only, never argv


def test_argv_for_default_leaves_tools_to_the_agent_frontmatter():
    a = A.argv_for("claude", "gideon-ha", "x")
    assert "--tools" not in a and a[a.index("--permission-mode") + 1] == "auto"


def test_argv_for_tools_overrides_the_agent_frontmatter_to_read_only():
    # red if: the tools parameter does not actually restrict the child's tools (say has no request_id /
    # idempotency protection, so read-only must be enforced at the tool layer, not by the prompt)
    a = A.argv_for("claude", "gideon-ha", "x", tools="Read,Grep,Glob")
    assert a[a.index("--tools") + 1] == "Read,Grep,Glob"
    assert "--permission-mode" in a and a[a.index("--permission-mode") + 1] == "dontAsk"
    assert "--permission-prompts" in a and a[a.index("--permission-prompts") + 1] == "none"
    assert "--allowedTools" not in a


def test_argv_for_tools_override_also_clears_mcp_servers():
    # red if: --tools only limits built-in tools and MCP tools from account / project config stay available
    # (knowledge card claude-tools-empty-keeps-mcp); say relies on this as its read-only boundary
    a = A.argv_for("claude", "gideon-hosts", "x", tools="Read,Grep,Glob")
    assert "--strict-mcp-config" in a
    assert a[a.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    # never add --setting-sources (verified live: --agent itself stops resolving)
    assert "--setting-sources" not in a


def test_argv_for_default_does_not_touch_mcp_config():
    # without a tools override (the expert's frontmatter decides) MCP must not be cleared -- that is accepted
    # ask usage (e.g. the domain gate wants the expert to use MCP tools); keep the isolation off the default path
    a = A.argv_for("claude", "gideon-hosts", "x")
    assert "--strict-mcp-config" not in a and "--mcp-config" not in a


def test_argv_for_allowed_tools_scopes_bash_to_a_command_pattern():
    # red if: allowed_tools does not reach --allowedTools (verified live: with Bash but without it,
    # --permission-mode dontAsk denies every Bash call; knowledge card claude-tools-plus-allowedtools-scopes-bash)
    a = A.argv_for("claude", "gideon-hosts", "x", tools="Read,Grep,Glob,Bash",
                   allowed_tools="Bash(bin/gideon run:*)")
    assert a[a.index("--allowedTools") + 1] == "Bash(bin/gideon run:*)"


def test_argv_for_prompt_is_not_swallowed_by_allowed_tools(monkeypatch=None):
    # red if: --allowedTools directly precedes the prompt with no other flag as a boundary -- verified live, the
    # Claude CLI treats --allowedTools as variadic and swallows the prompt as another tool name ("no prompt
    # received"). The prompt must be the last argv element and be preceded by another --flag.
    a = A.argv_for("claude", "gideon-hosts", "this is the real prompt text", tools="Read,Grep,Glob,Bash",
                   allowed_tools="Bash(bin/gideon run:*)")
    assert a[-1] == "this is the real prompt text"
    i = a.index("--allowedTools")
    assert a[i + 2].startswith("--")                 # the allowedTools value is followed by another flag, not the prompt


def test_argv_for_allowed_tools_without_tools_is_a_no_op():
    # allowed_tools only matters with a tools override; with empty tools (expert frontmatter) no --allowedTools
    # may appear (those permissions are not managed here)
    a = A.argv_for("claude", "gideon-hosts", "x", allowed_tools="Bash(bin/gideon run:*)")
    assert "--allowedTools" not in a


def test_ask_tools_param_reaches_the_subprocess_argv(tmp_path, monkeypatch):
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    seen = {}

    def run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "OK.", "")
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW,
             tools="Read,Grep,Glob")
    assert r.ok and "--tools" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--tools") + 1] == "Read,Grep,Glob"


def test_switches_account_on_rate_limit_and_cools_down(tmp_path, monkeypatch):
    # red if: a rate limit does not switch account / record a cooldown
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    cool = _cool(tmp_path)
    calls = []

    def run(argv, **kw):
        calls.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 1, "You've hit your weekly limit · resets Feb 1, 1am (UTC)", "")
        return subprocess.CompletedProcess(argv, 0, "OK, I checked.", "")
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=cool, now=lambda: NOW)
    assert r.ok and calls == [TOK_A, TOK_B]
    e = cool.active("claude", "claude_all", CR.fingerprint(TOK_A))
    assert e and e["until"] > NOW


def test_auth_failure_cools_down_by_fingerprint(tmp_path, monkeypatch):
    _claude_exe(tmp_path, monkeypatch)
    creds, store = _creds(tmp_path)
    creds.get()
    cool = _cool(tmp_path)

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "Failed to authenticate")
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=cool, now=lambda: NOW, max_attempts=2)
    assert not r.ok
    e = cool.active("claude", "claude_all", CR.fingerprint(TOK_A))
    assert e and "auth failed" in e["reason"]


def test_all_accounts_exhausted_reports_detail(tmp_path, monkeypatch):
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "boom")
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW, max_attempts=5)
    assert not r.ok and r.path is None and "boom" in r.detail


def test_cli_ask_prints_text_and_writes_path(tmp_path, monkeypatch, capsys):
    # red if: `gideon-dev ask` does not pass the --task-file content to ask.ask(), or does not print the result / path
    from gideon.dev import cli
    seen = {}

    def fake_ask(expert, task, **kw):
        seen["expert"], seen["task"], seen["kw"] = expert, task, kw
        return A.AskResult(True, expert, "x1", text="here is the answer", path=tmp_path / "ask" / "x1.md")
    monkeypatch.setattr(A, "ask", fake_ask)
    (tmp_path / "task.md").write_text("check the HA status for me")
    rc = cli.main(["ask", "gideon-ha", "--task-file", str(tmp_path / "task.md")])
    out, err = capsys.readouterr()
    assert rc == 0 and seen["expert"] == "gideon-ha" and seen["task"] == "check the HA status for me"
    assert "here is the answer" in out and str(tmp_path / "ask" / "x1.md") in err


def test_cli_ask_reports_failure(monkeypatch, tmp_path, capsys):
    from gideon.dev import cli
    monkeypatch.setattr(A, "ask", lambda *a, **k: A.AskResult(False, "gideon-ha", "x2", detail="all accounts cooling down"))
    (tmp_path / "task.md").write_text("x")
    rc = cli.main(["ask", "gideon-ha", "--task-file", str(tmp_path / "task.md")])
    assert rc == 1 and "all accounts cooling down" in capsys.readouterr().err


def test_spawn_exception_does_not_crash_and_degrades(tmp_path, monkeypatch):
    # red if: a failed spawn (timeout / executable vanished) raises out of ask() and crashes the caller (CLI)
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)

    def run(argv, **kw):
        raise OSError(2, "No such file or directory")
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW)
    assert not r.ok and "FileNotFoundError" in r.detail


def test_timeout_does_not_retry_other_account(tmp_path, monkeypatch):
    # red if: a child timeout (it may already be acting; outcome unknown) is swallowed by the generic branch and
    # retried on another account -- violating "no automatic retry when side effects are unknown".
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    calls = []

    def run(argv, **kw):
        calls.append(1)
        raise subprocess.TimeoutExpired(argv, kw.get("timeout", 1))
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW)
    assert not r.ok and len(calls) == 1 and "no automatic retry" in r.detail


def test_short_rc0_answer_is_a_real_success_not_a_banner(tmp_path, monkeypatch):
    # red if: a short real answer (ask does not require JSON; short answers are normal) is rejected as too short
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, "OK, I checked.", "")
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW)
    assert r.ok and r.text == "OK, I checked."


def test_short_rc0_rate_limit_banner_is_not_treated_as_success(tmp_path, monkeypatch):
    # red if: rc=0 with non-empty stdout counts as success first, so a short rc=0 rate-limit banner is saved as the
    # answer (headless claude -p really returns rc=0 with a banner; same rule as agents.claude).
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    calls = []

    def run(argv, **kw):
        calls.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 0, "You've hit your session limit · resets 4pm", "")
        return subprocess.CompletedProcess(argv, 0, "OK, I checked.", "")
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW)
    assert r.ok and calls == [TOK_A, TOK_B] and r.text == "OK, I checked."


def test_longer_answer_mentioning_auth_phrase_is_still_a_success(tmp_path, monkeypatch):
    # red if: an answer that mentions "Failed to authenticate" (normal for gideon-hosts / gideon-ha, who analyse
    # SSH / auth logs) is misread as an account auth failure, although it clearly has more context than a banner.
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    answer = "Analysis: the sshd log shows 1.2.3.4 repeatedly Failed to authenticate; that IP is now blocked at the firewall, still watching."
    calls = []

    def run(argv, **kw):
        calls.append(1)
        return subprocess.CompletedProcess(argv, 0, answer, "")
    r = A.ask("gideon-hosts", "x", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW)
    assert r.ok and r.text == answer and len(calls) == 1


def test_long_banner_with_timezone_name_still_recognized(tmp_path, monkeypatch):
    # red if: "is it a banner" is decided by absolute length -- a real banner with a full timezone name reaches 70+
    # chars, longer than many short answers, so a length threshold cannot separate them
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    banner = "You've hit your weekly limit · resets Wednesday, 3pm (America/Vancouver)"
    calls = []

    def run(argv, **kw):
        calls.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 0, banner, "")
        return subprocess.CompletedProcess(argv, 0, "OK, I checked.", "")
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW)
    assert r.ok and calls == [TOK_A, TOK_B]


def test_result_file_and_dir_are_private(tmp_path, monkeypatch):
    # red if: files are saved with default permissions (0644/0755); tasks / answers may contain household / host
    # private details readable by other local users.
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, "person.alex is home", "")
    r = A.ask("gideon-ha", "x", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW)
    assert r.ok
    assert stat.S_IMODE(r.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(r.path.parent.stat().st_mode) == 0o700
