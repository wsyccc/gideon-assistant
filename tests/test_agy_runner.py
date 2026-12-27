# -*- coding: utf-8 -*-
"""agy in the runner main chain / review chain: tool-tier permissions, local-only runs, images, whole-turn refusal classification,
"all codex accounts rate limited + claude retired → agy answers", dev-review reviewed by agy with the model recorded.

The fake pool / agy subprocess reuse FakePool / FakeRun / _agy from tests/test_agents_consult.py; codex / claude use the real backends + fake subprocesses.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gideon.agents import agy as AG
from gideon.agents import claude as CL
from gideon.agents import runner as AR
from gideon.agents.base import AgentTask, Attempt
from tests.test_agents import CodexRun, _codex, _codex_exe, _claude, _claude_exe, _pool, codex_fail
from tests.test_agents_consult import FakePool, FakeRun, _agy

VERDICT_OUT = json.dumps({"conversation_id": "c", "status": "SUCCESS", "response": '{"verdict": "benign"}'})


pytestmark = pytest.mark.usefixtures("agy_io")


def _exe(tmp_path, monkeypatch):
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    return exe


def _settings(argv: list[str]) -> dict:
    return json.loads(argv[argv.index("--settings") + 1])


# ---------------------------------------------------------------- tool tier → permissions (pure function)

def test_each_tool_tier_only_allows_what_it_needs(tmp_path):
    # Red if: the none tier allows any file / read allows write, commands or outside cwd / inspect's deny_paths not denied / write not sandboxed /
    # non-device tiers carry --dangerously-skip-permissions / the machine's always-proceed global setting not overridden / MCP not denied (device tier too)
    ws = tmp_path / "ws"
    ws.mkdir()
    extra, secret = tmp_path / "logs", tmp_path / "logs" / "token.txt"
    extra.mkdir()
    secret.write_text("x")
    for tools in ("none", "read", "inspect", "write"):
        t = AgentTask(name="x", prompt="p", tools=tools, add_dirs=(str(extra),), deny_paths=(str(secret),))
        flags = AG.base_flags(t, None if tools == "none" else ws)
        s = _settings(flags)
        assert s["toolPermission"] == "request-review" and s["trustedWorkspaces"] == []
        assert "--dangerously-skip-permissions" not in flags and "--sandbox" in flags and "mcp(*)" in s["permissions"]["deny"]
        allow, deny = s["permissions"].get("allow", []), s["permissions"]["deny"]
        if tools in ("none", "read", "inspect"):     # explicit deny (only an error back, the turn is not refused; the repo's AGENTS.md makes it want to run commands)
            assert "command(*)" in deny and "write_file(*)" in deny
        if tools == "none":
            assert allow == [] and "read_file(*)" in deny and flags[flags.index("--mode") + 1] == "plan"
        if tools == "read":
            assert allow == [f"read_file({ws.absolute()}/**)"] and "--mode" in flags
        if tools == "inspect":
            assert f"read_file({extra.absolute()}/**)" in allow and f"read_file({secret.absolute()})" in s["permissions"]["deny"]
            assert not any(a.startswith(("write_file", "command")) for a in allow)
        if tools == "write":
            assert f"write_file({ws.absolute()}/**)" in allow and "command(*)" in allow and "--mode" not in flags
            assert "command(*)" not in deny and "write_file(*)" not in deny
    dev = AG.base_flags(AgentTask(name="x", prompt="p", tools="device", add_dirs=(str(extra),)), ws)
    assert "--dangerously-skip-permissions" in dev and dev[dev.index("--add-dir") + 1] == str(extra.absolute())
    assert _settings(dev) == {"permissions": {"deny": ["mcp(*)"]}}     # deny still applies when permissions are skipped


def test_images_allow_the_stage_dir_and_name_the_files_in_the_prompt(tmp_path):
    # Red if: with images their directory is not allowed (agy cannot read them) / the prompt does not name the image files
    t = AgentTask(name="x", prompt="look at the image", images=(str(tmp_path / "img1.png"),))
    perms = _settings(AG.base_flags(t, tmp_path))["permissions"]
    assert perms["allow"] == [f"read_file({tmp_path.absolute()}/**)"] and "read_file(*)" not in perms["deny"]
    assert "img1.png" in AG.prompt_for(t) and "read_file" in AG.prompt_for(t) and AG.needs_local(t)
    assert AG.prompt_for(AgentTask(name="x", prompt="p", web=True)) == "p" and not AG.needs_local(AgentTask(name="x", prompt="p"))


def test_denied_actions_with_no_answer_is_a_failure_with_reason():
    # Red if: a whole turn refused for a tool not allowed (status=SUCCESS, empty response) treated as ok / the reason does not show permissions are the problem
    out = json.dumps({"status": "SUCCESS", "response": "", "denied_actions": [{"action": "read_file"}]})
    st, text, why = AG.parse(out, "jetski: no output produced — a tool required the \"read_file\" permission", 0)
    assert st == "failed" and text == "" and "read_file" in why and "permissions" in why
    ok = json.dumps({"status": "SUCCESS", "response": "answer", "denied_actions": [{"action": "read_file"}]})
    assert AG.parse(ok, "", 0)[0] == "ok"          # a deny rule only returns an error to the model and it still answers → answered


# ---------------------------------------------------------------- tool tiers / images run only on this host

def test_tool_tier_runs_locally_in_the_task_dir_never_over_ssh(tmp_path, monkeypatch):
    # Red if: work that reads local directories runs on another host over ssh (no such directory there) / not run in the task directory / ssh although not installed locally /
    # a slot picked from the pool although not installed locally (books a pick, wastes time reading /usage)
    exe = _exe(tmp_path, monkeypatch)
    ws = tmp_path / "repo"
    ws.mkdir()
    run = FakeRun((0, VERDICT_OUT, ""))
    b, _ = _agy(run, hosts=("rusty", "friday"), here="friday", tmp_path=tmp_path)
    att, text = b.run(AgentTask(name="review", prompt="review", tools="read", tier="review"), cwd=ws)
    argv, kw = run.calls[0]
    assert att.status == "ok" and "host=friday" in att.detail and json.loads(text)["verdict"] == "benign"
    assert argv[0] == str(exe) and kw["cwd"] == str(ws) and len(run.calls) == 1
    assert _settings(argv)["permissions"]["allow"] == [f"read_file({ws.absolute()}/**)"]
    monkeypatch.setattr(AG, "which", lambda *a, **k: "")        # agy not installed on this host
    run2 = FakeRun()
    b2, _ = _agy(run2, hosts=("rusty", "friday"), here="friday", tmp_path=tmp_path)
    att2 = b2.run(AgentTask(name="x", prompt="p", tools="read"), cwd=ws)
    assert att2.status == "unavailable" and run2.calls == [] and b2.fake_pool.starts == []


def test_symlinked_dirs_are_allowed_in_both_forms(tmp_path):
    # Red if: workdir / add_dirs given through a symlink allow only that spelling while agy compares real paths → turn refused, the tier wasted
    real, extra = tmp_path / "real", tmp_path / "real-logs"
    real.mkdir()
    extra.mkdir()
    (tmp_path / "ws").symlink_to(real)
    (tmp_path / "logs").symlink_to(extra)
    for tools in ("read", "inspect", "write"):
        t = AgentTask(name="x", prompt="p", tools=tools, add_dirs=(str(tmp_path / "logs"),))
        allow = json.loads(AG.settings_for(t, tmp_path / "ws"))["permissions"]["allow"]
        for d in (tmp_path / "ws", real.resolve()):
            assert f"read_file({Path(d).absolute()}/**)" in allow
            assert (f"write_file({Path(d).absolute()}/**)" in allow) == (tools == "write")
        if tools == "inspect":
            assert {f"read_file({(tmp_path / 'logs').absolute()}/**)", f"read_file({extra.resolve()}/**)"} <= set(allow)


def test_tool_tier_without_a_local_dir_or_unsupported_tools_is_unavailable(tmp_path):
    # Red if: runs without a local directory anyway / the search tier (Qwen only) handed to agy
    run = FakeRun()
    b, _ = _agy(run, tmp_path=tmp_path)
    assert b.run(AgentTask(name="x", prompt="p", tools="read")).status == "unavailable"
    assert b.run(AgentTask(name="x", prompt="p", tools="read"), cwd=tmp_path / "nope").status == "unavailable"
    assert b.run(AgentTask(name="x", prompt="p", tools="search"), cwd=tmp_path).status == "unavailable"
    assert run.calls == [] and b.fake_pool.starts == []


def test_runner_images_reach_agy_through_a_throwaway_stage_dir(tmp_path, monkeypatch):
    # Red if: the runner degrades to agy with images but they are not copied into the one-off directory / agy does not run there / the directory survives
    _exe(tmp_path, monkeypatch)
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG fake")
    run = FakeRun((0, VERDICT_OUT, ""))
    b, _ = _agy(run, hosts=("friday",), here="friday", tmp_path=tmp_path)
    q = type("Q", (), {"run": lambda self, task, **k: Attempt("qwen", "unavailable", "not deployed")})()
    r = AR.run_agent(AgentTask(name="img", prompt="what is in the image", expect="json", required_keys=("verdict",), images=(str(img),)),
                     {"qwen": q, "agy": b}, chain=("qwen", "agy"))
    argv, kw = run.calls[0]
    assert r.ok and r.backend == "agy" and "img1.png" in argv[2]
    assert _settings(argv)["permissions"]["allow"] == [f"read_file({Path(kw['cwd']).absolute()}/**)"]
    assert not Path(kw["cwd"]).exists()


# ---------------------------------------------------------------- main chain: codex all rate limited + claude retired → agy

def test_codex_all_limited_and_claude_retired_falls_to_agy(tmp_path, monkeypatch, fakepool):
    # Red if: after month end with both codex accounts rate limited and claude retired, the main chain does not reach agy / agy does not answer
    from gideon.agents import poolclient as PC
    _codex_exe(tmp_path, monkeypatch)
    _claude_exe(tmp_path, monkeypatch)
    monkeypatch.setattr(PC, "usable_names", lambda family, **kw: frozenset() if family == "claude" else None)   # pool says the whole claude family is retired
    codex = _codex(CodexRun({"acc-1": codex_fail("rate limit reached"), "acc-2": codex_fail("usage_not_included")}),
                   _pool(tmp_path))
    claude = _claude(lambda *a, **k: pytest.fail("claude must not start once retired"), fakepool)
    agy, _ = _agy(FakeRun((0, VERDICT_OUT, "")), tmp_path=tmp_path)
    q = type("Q", (), {"run": lambda self, task, **k: Attempt("qwen", "rate_limited", "local busy")})()
    r = AR.run_agent(AgentTask(name="t", prompt="judge this", expect="json", required_keys=("verdict",)),
                     {"qwen": q, "codex": codex, "agy": agy, "claude": claude})
    assert r.ok and r.backend == "agy" and r.data == {"verdict": "benign"}
    assert [a.backend for a in r.attempts] == ["qwen", "codex", "agy"] and r.attempts[1].status == "rate_limited"


def test_month_end_order_puts_claude_before_agy_only_until_month_end(monkeypatch):
    # Red if: run_agent does not follow the order at this moment (before month end claude ahead of agy to save agy quota, afterwards agy first)
    from gideon.agents import enginepref as EP
    seen = []

    class B:
        def __init__(self, n):
            self.n = n

        def run(self, task, **k):
            seen.append(self.n)
            return Attempt(self.n, "failed", "x")
    bs = {n: B(n) for n in AR.CHAIN}
    monkeypatch.setattr(AR, "_wall", lambda: EP.claude_first_until() - 60)
    AR.run_agent(AgentTask(name="t", prompt="p", expect="text"), bs)
    assert seen == ["qwen", "codex", "claude", "agy"]
    seen.clear()
    monkeypatch.setattr(AR, "_wall", lambda: EP.claude_first_until() + 60)
    AR.run_agent(AgentTask(name="t", prompt="p", expect="text"), bs)
    assert seen == ["qwen", "codex", "agy", "claude"]


def test_retired_family_leaves_the_active_chain_but_is_still_reported(monkeypatch):
    # Red if: a claude the pool retired is still in the chain (call sites splitting time per tier waste a share) / removed although the pool cannot tell /
    # on total failure the result does not show why it did not run
    from gideon.agents import enginepref as EP
    from gideon.agents import poolclient as PC
    monkeypatch.setattr(PC, "usable_names", lambda family, **kw: frozenset() if family == "claude" else None)   # pool says the whole claude family is retired
    assert AR.active_chain(AR.CHAIN, now=EP.claude_first_until() + 60) == ("qwen", "codex", "agy")
    assert AR.active_chain(AR.CHAIN, now=EP.claude_first_until() - 60) == ("qwen", "codex", "agy")      # retirement is the pool's call, independent of the window
    monkeypatch.setattr(PC, "usable_names", lambda family, **kw: None)                                  # pool cannot tell = skip no tier
    assert AR.active_chain(AR.CHAIN, now=EP.claude_first_until() - 60) == ("qwen", "codex", "claude", "agy")
    monkeypatch.setattr(PC, "usable_names", lambda family, **kw: frozenset() if family == "claude" else None)
    fail = type("B", (), {"run": lambda self, task, **k: Attempt("x", "failed", "x")})()
    r = AR.run_agent(AgentTask(name="t", prompt="p", expect="text"), {n: fail for n in AR.CHAIN})
    assert not r.ok and r.attempts[-1].backend == "claude" and r.attempts[-1].status == "unavailable" and len(r.attempts) == 4


def test_web_off_tasks_still_use_agy_but_private_ones_skip_it(tmp_path):
    # Red if: default (offline) main-chain tasks are all skipped by agy (leaving only codex once claude is retired) / text that must not go online (gmail) still handed to agy /
    # offline tasks not told to avoid search_web, or online ones told to (search_web cannot be turned off)
    run = FakeRun((0, VERDICT_OUT, ""), (0, VERDICT_OUT, ""))
    b, _ = _agy(run, tmp_path=tmp_path)
    assert b.run(AgentTask(name="x", prompt="p"))[0].status == "ok"
    assert b.run(AgentTask(name="x", prompt="p", web=True))[0].status == "ok"
    sent = [(kw.get("input") or "") + " ".join(argv) for argv, kw in run.calls]
    assert AG.NO_SEARCH_HINT.strip() in sent[0] and AG.NO_SEARCH_HINT.strip() not in sent[1]
    assert b.run(AgentTask(name="x", prompt="p", consult_web=False)).status == "skipped"


# ---------------------------------------------------------------- dev-review / tiers

def test_dev_review_on_agy_records_agy_review_model(tmp_path):
    # Red if: when codex cannot review and agy does, the review model is not recorded (reviewer_model does not know agy) / agy.review is not gemini-4-neon-high
    from gideon.agents import modeltiers as MT
    from gideon.dev import review as RV
    assert MT.seed()["agy.review"].model == "gemini-4-neon-high" and MT.seed()["agy.review"].backend == "agy"
    assert RV.reviewer_model("agy") == "gemini-4-neon-high"
    r = tmp_path / "r"
    r.mkdir()
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(tmp_path)}
    def g(*a):
        return subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True, text=True, env=env)
    g("init", "-q", "-b", "main")
    (r / "src").mkdir()
    (r / "src" / "x.py").write_text("x = 1\n")
    g("add", "-A")
    g("commit", "-q", "-m", "init")
    (r / "src" / "x.py").write_text("x = 2\n")
    g("add", "-A")
    seen = {}

    def fake(task, chain=None):
        seen.update(chain=chain, tools=task.tools, tier=task.tier)
        return AR.AgentResult(ok=True, backend="agy", data={"verdict": "pass", "findings": []},
                              attempts=[Attempt("codex", "rate_limited", "x"), Attempt("agy", "ok")])
    v, p = RV.run(r, run_agent_fn=fake)
    assert v.ok and v.backend == "agy" and v.model == "gemini-4-neon-high"
    assert seen == {"chain": ("codex", "claude", "agy"), "tools": "read", "tier": "review"}     # review order comes from engine_prefs [dev_review]
    assert json.loads(p.read_text())["model"] == "gemini-4-neon-high"


def test_prompt_over_one_argv_limit_is_not_started(tmp_path):
    # Red if: a prompt over the single command-line argument limit still picks a slot and starts agy (E2BIG, and a pool slot wasted)
    run = FakeRun()
    b, _ = _agy(run, tmp_path=tmp_path)
    att = b.run(AgentTask(name="x", prompt="字" * (AG.PROMPT_MAX_BYTES // 3 + 10)))
    assert att.status == "unavailable" and "single command-line argument" in att.detail and run.calls == [] and b.fake_pool.starts == []
