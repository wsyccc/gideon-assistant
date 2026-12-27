# -*- coding: utf-8 -*-
"""Unified agent calls + Gideon's own account layer. All fake subprocesses and a fake source of truth.

Order Qwen -> Codex -> Claude with per-tier fallback; credentials read-only from the NAS source (never the refresh token), 0600 copies; managed Codex auth never refreshes;
per-account cooldowns and switching; the read tier is confined to cwd.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest

from gideon.agents import codex as CX
from gideon.agents import claude as CL
from gideon.agents import creds as CR
from gideon.agents import poolclient as PC
from gideon.agents import runner as AR
from tests.poolcodexfake import FakeCodexPool

TASK = dict(name="t", prompt="assess this", expect="json", required_keys=("verdict",))
NOW = 1_800_000_000.0
TOK_A, TOK_B = "sk-" "ant-oat01-AAAAAAAAAAAA", "sk-" "ant-oat01-BBBBBBBBBBBB"


class FakeBackend:
    def __init__(self, name, result):
        self.name, self.result, self.calls = name, result, 0

    def run(self, task, **kw):
        self.calls += 1
        return self.result


def ok(name, text):
    return (AR.Attempt(name, "ok"), text)


# ---------------------------------------------------------------- order and fallback

def test_chain_order_is_qwen_codex_agy_claude():
    # Red if: someone changes the order (local Qwen, then Codex, then agy, Claude last) / the review chain or cloud fallback chain
    # diverges from the main chain (chains are defined only in runner, bl-091a6af9) / claude isn't ahead of agy before month end, or the order isn't restored after
    from gideon.agents import enginepref as EP
    end = EP.claude_first_until()
    assert AR.CHAIN == ("qwen", "codex", "agy", "claude")
    assert AR.REVIEW_CHAIN == ("codex", "agy", "claude") == AR.CLOUD_CHAIN
    assert AR.active_chain(AR.CHAIN, end - 60) == ("qwen", "codex", "claude", "agy")
    assert AR.active_chain(AR.CHAIN, end + 60) == AR.CHAIN
    assert AR.active_chain(AR.REVIEW_CHAIN, end - 60) == ("codex", "claude", "agy")
    from gideon.agents import consult as CS, high as H
    assert CS.CONSULT_CHAIN is AR.CLOUD_CHAIN and H.REVIEW_CHAIN is AR.REVIEW_CHAIN and H.DRAFT_CHAIN is AR.CHAIN


def test_first_good_backend_wins_and_later_not_called():
    q = FakeBackend("qwen", AR.Attempt("qwen", "unavailable", "not deployed"))
    c = FakeBackend("codex", ok("codex", 'explanation...\n{"verdict": "benign", "why": "x"}'))
    cl = FakeBackend("claude", ok("claude", '{"verdict": "real"}'))
    r = AR.run_agent(AR.AgentTask(**TASK), {"qwen": q, "codex": c, "claude": cl})
    assert r.ok and r.backend == "codex" and r.data["verdict"] == "benign"
    assert cl.calls == 0 and [a.status for a in r.attempts] == ["unavailable", "ok"]


def test_invalid_output_falls_through_to_next():
    q = FakeBackend("qwen", ok("qwen", "looks fine to me"))                    # no required JSON
    c = FakeBackend("codex", AR.Attempt("codex", "rate_limited", "rate limited"))
    ag = FakeBackend("agy", AR.Attempt("agy", "rate_limited", "pool Wait"))
    cl = FakeBackend("claude", ok("claude", '```json\n{"verdict": "real"}\n```'))
    r = AR.run_agent(AR.AgentTask(**TASK), {"qwen": q, "codex": c, "agy": ag, "claude": cl})
    assert r.backend == "claude" and r.summary() == "qwen:invalid_output → codex:rate_limited → agy:rate_limited → claude:ok"


def test_all_fail_is_not_ok():
    bs = {n: FakeBackend(n, AR.Attempt(n, "failed", "x")) for n in AR.CHAIN}
    r = AR.run_agent(AR.AgentTask(**TASK), bs)
    assert not r.ok and len(r.attempts) == len(AR.CHAIN)


def test_default_cwd_is_under_state_dir_not_tmp():
    # Fails if: the default cwd goes back to /tmp (codex read-only tier denies the temp dir; on Linux an ancestor deny overrides cwd read)
    seen = {}

    class B(FakeBackend):
        def run(self, task, **kw):
            seen["cwd"] = kw["cwd"]
            return AR.Attempt("x", "failed", "")
    AR.run_agent(AR.AgentTask(**TASK), {n: B(n, None) for n in AR.CHAIN})
    assert str(seen["cwd"]).startswith(os.environ["GIDEON_STATE_DIR"]) and not Path(seen["cwd"]).exists()


def test_extract_last_json_with_required_keys():
    t = 'x {"a":1} then {"verdict":"real","n":{"k":2}} end {"z":0}'
    assert AR.extract_json(t, ("verdict",)) == {"verdict": "real", "n": {"k": 2}}
    assert AR.extract_json("none", ("verdict",)) is None


def test_marker_expect():
    assert AR.judge(AR.AgentTask(name="m", prompt="", expect="marker", marker="DONE_OK"), "…\n**DONE_OK**\n")[0]


def test_default_task_has_no_tools():
    assert AR.AgentTask(name="x", prompt="p").tools == "none"


def test_qwen_unavailable_without_gateway_config(tmp_path, monkeypatch):
    from gideon.gateway import llm
    monkeypatch.setattr(llm, "CONFIG", tmp_path / "none.toml")
    att = AR.QwenBackend().run(AR.AgentTask(**TASK))
    assert att.status == "unavailable"


# ---------------------------------------------------------------- credentials: only in the pool (bl-39215d2d)

def test_error_text_is_scrubbed():
    # Red if: JWTs, sk-ant- tokens or rt. refresh tokens in errors / logs aren't masked
    jwt = "eyJ" "hbGciOiJIUzI1NiJ9.eyJ" "zdWIiOiIxMjM0NTY3ODkwIn0.abcdefgh"
    assert jwt not in CR.scrub(f"boom {jwt}")
    assert "SECRETSECRET" not in CR.scrub("sk-" "ant-oat01-SECRETSECRET")
    assert "rt.abcdefghijklmnopqrstuv" not in CR.scrub("refresh rt.abcdefghijklmnopqrstuv")
    for key in ("sk-" "proj-ABCDEFGHIJKLMNOPQRSTUVWX1234", "sk-" "ABCDEFGHIJKLMNOPQRSTUVWX1234"):     # OpenAI paid key
        assert key not in CR.scrub(f"401 bad key {key}")
    assert CR.fingerprint("x") == CR.fingerprint("x") != CR.fingerprint("y") and CR.fingerprint("") == ""


def test_gideon_no_longer_holds_credentials_itself():
    # Red if (bl-39215d2d acceptance): creds.py grows DB token fetching / a local credentials.json cache again, or codex generates managed_auth / auth.json files
    assert not hasattr(CR, "Creds") and not hasattr(CR, "SQL") and not hasattr(CX, "managed_auth")
    once = Path(CX.__file__).read_text(encoding="utf-8").split("def _once")[1].split("    def run")[0]
    assert once.count("write_private(") == 1 and "config.toml" in once and "json.dumps" not in once   # writes only its own config.toml


# ---------------------------------------------------------------- Codex tier



def _codex_exe(tmp_path, monkeypatch):
    d = tmp_path / "codexpkg" / "bin"
    d.mkdir(parents=True, exist_ok=True)
    (d / "codex").write_text("")
    monkeypatch.setenv("GIDEON_CODEX_BIN", str(d / "codex"))
    return d / "codex"


def codex_ok(text='{"verdict":"benign"}'):
    lines = [{"type": "thread.started", "thread_id": "x"},
             {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
             {"type": "turn.completed"}]
    return "\n".join(json.dumps(x) for x in lines)


def codex_fail(msg):
    return json.dumps({"type": "turn.failed", "error": {"message": msg}})


class CodexRun:
    """Fake codex: returns results per access_token in the pool-delivered auth.json and inspects the throwaway CODEX_HOME when called."""

    def __init__(self, outcomes):
        self.outcomes, self.calls = outcomes, []

    def __call__(self, argv, **kw):
        home = Path(kw["env"]["CODEX_HOME"])
        link = home / "auth.json"
        token = json.loads(link.read_text())["tokens"]["access_token"]
        self.calls.append({"argv": argv, "env": kw["env"], "token": token, "home": home, "is_link": link.is_symlink(),
                           "target": os.readlink(link) if link.is_symlink() else "",
                           "cfg": (home / "config.toml").read_text(), "home_mode": stat.S_IMODE(home.stat().st_mode)})
        out = self.outcomes[token]
        return subprocess.CompletedProcess(argv, 0 if '"agent_message"' in out else 1, out, "")


def _pool(tmp_path, **kw):
    return FakeCodexPool(tmp_path, **kw)


def _codex(run, pool, tmp_path=None):
    return CX.CodexBackend(run, now=lambda: NOW, pick_fn=pool.pick, report_fn=pool.report)


def test_codex_links_pool_delivered_auth_and_never_writes_credentials(tmp_path, monkeypatch):
    # Red if: auth.json in the throwaway CODEX_HOME isn't a symlink to the pool's copy (= Gideon generates / copies credential files again) / dir isn't 0700 /
    # no dead refresh URL / not deleted after use / a forbidden flag is passed
    exe = _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = CodexRun({"acc-1": codex_ok()})
    att, text = _codex(run, pool).run(AR.AgentTask(**TASK, tools="read"), cwd=tmp_path)
    c = run.calls[0]
    assert att.status == "ok" and "account=codex" in att.detail and text == '{"verdict":"benign"}'
    assert c["is_link"] and c["target"] == str(pool.homes["codex"] / "auth.json") and c["home_mode"] == 0o700
    assert str(c["home"]).startswith(os.environ["GIDEON_STATE_DIR"])          # never under /tmp
    assert c["env"]["CODEX_REFRESH_TOKEN_URL_OVERRIDE"].startswith("http://127.0.0.1:")
    assert c["env"]["CODEX_HOME"] == str(c["home"]) and "CODEX_API_KEY" not in c["env"]
    assert not c["home"].exists()                                                # deleted after use
    assert (pool.homes["codex"] / "auth.json").exists()                          # the pool's copy untouched
    assert pool.reports == [{"account": "codex:codex", "outcome": "ok", "reason": "", "until": None}]
    assert pool.picks[0][0] == "gideon/runner/t"
    assert c["argv"][:2] == [str(exe), "exec"] and "--ephemeral" in c["argv"]
    for bad in ("--sandbox", "-s", "--dangerously-bypass-approvals-and-sandbox", "--approve-for-me", "--add-dir",
                "--profile", "-p"):
        assert bad not in c["argv"]


def test_codex_read_profile_limits_reads_to_cwd(tmp_path, monkeypatch):
    # Fails if: the read tier's permission profile stops confining reads to cwd, or enables network / combines sandbox mode with the profile
    work = Path(os.environ["GIDEON_STATE_DIR"]) / "ev"
    work.mkdir(parents=True)
    cfg = tomllib.loads(CX.config_toml(AR.AgentTask(**TASK, tools="read"), work, str(tmp_path / "codexpkg")))
    assert cfg["default_permissions"] == CX.READ_PROFILE and "sandbox_mode" not in cfg
    assert cfg["approval_policy"] == "never" and cfg["web_search"] == "disabled"
    fs = cfg["permissions"][CX.READ_PROFILE]["filesystem"]
    assert fs[":minimal"] == "read" and fs[str(work.resolve())] == "read"
    assert [k for k, v in fs.items() if v == "write"] == []
    assert cfg["permissions"][CX.READ_PROFILE]["network"]["enabled"] is False
    assert cfg["shell_environment_policy"]["inherit"] == "core"
    for f in ("apps", "browser_use", "computer_use", "plugins", "view_image", "multi_agent", "hooks"):
        assert cfg["features"][f] is False
    assert "shell_tool" not in cfg["features"]                                   # the read tier must be able to read files


def test_codex_never_denies_an_ancestor_of_cwd(tmp_path, monkeypatch):
    # Fails if: the temp dir is still denied when cwd lives under it (on Linux deny overrides cwd read, the agent sees nothing)
    # Both "temp roots" are built under tmp_path: on server tmp_path itself is in /tmp, so using the real /tmp as the "unrelated root" would falsely fail
    other, mine = (tmp_path / "other").resolve(), (tmp_path / "mine").resolve()
    monkeypatch.setattr(CX, "tmp_roots", lambda: [str(other), str(mine)])
    cwd = mine / "x" / "ev"
    cwd.mkdir(parents=True)
    fs = tomllib.loads(CX.config_toml(AR.AgentTask(**TASK, tools="read"), cwd, ""))["permissions"][CX.READ_PROFILE][
        "filesystem"]
    assert fs.get(str(other)) == "deny" and str(mine) not in fs


def test_codex_none_disables_shell_and_write_uses_workspace(tmp_path):
    none = tomllib.loads(CX.config_toml(AR.AgentTask(**TASK, tools="none"), tmp_path, ""))
    assert none["features"]["shell_tool"] is False and none["default_permissions"] == CX.READ_PROFILE
    w = tomllib.loads(CX.config_toml(AR.AgentTask(**TASK, tools="write"), tmp_path, ""))
    assert w["default_permissions"] == ":workspace" and "permissions" not in w


def test_codex_rotates_on_quota_by_reporting_to_the_pool(tmp_path, monkeypatch):
    # Red if: a rate limit isn't reported to the pool (the pool doesn't cool the account) / switching doesn't pass avoid / a local cooldown is recorded
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = CodexRun({"acc-1": codex_fail("You've hit your usage limit. Try again later."), "acc-2": codex_ok()})
    b = _codex(run, pool)
    att, _ = b.run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and "codex_a" in att.detail
    assert [r["outcome"] for r in pool.reports] == ["limited", "ok"] and pool.reports[0]["account"] == "codex:codex"
    assert pool.picks[1][1] == ("codex:codex",)                               # the second pick passes avoid
    run.calls.clear()
    b.run(AR.AgentTask(**TASK), cwd=tmp_path)                                 # accounts cooling down in the pool are no longer handed out
    assert [c["token"] for c in run.calls] == ["acc-2"]


def test_codex_all_limited_is_rate_limited(tmp_path, monkeypatch):
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = CodexRun({"acc-1": codex_fail("rate limit reached"), "acc-2": codex_fail("usage_not_included")})
    att = _codex(run, pool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "rate_limited" and len(run.calls) == 2


def test_codex_unrelated_failure_does_not_burn_other_accounts(tmp_path, monkeypatch):
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = CodexRun({"acc-1": codex_fail("model crashed"), "acc-2": codex_ok()})
    att = _codex(run, pool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "failed" and len(run.calls) == 1 and pool.reports == []


def test_codex_auth_failure_is_reported_and_never_refetches_locally(tmp_path, monkeypatch):
    # Red if: after auth failure it refetches / refreshes the token locally (should only report auth_failed to the pool and switch); once reported, that account isn't used again
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = CodexRun({"acc-1": codex_fail("unexpected status 401 Unauthorized"), "acc-2": codex_ok()})
    att, _ = _codex(run, pool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and [c["token"] for c in run.calls] == ["acc-1", "acc-2"]
    assert [(r["account"], r["outcome"]) for r in pool.reports] == [("codex:codex", "auth_failed"), ("codex:codex_a", "ok")]


def test_codex_pool_down_or_no_account_is_unavailable_not_a_local_guess(tmp_path, monkeypatch):
    # Red if: codex is started with a locally guessed account when the pool is unreachable / full
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    pool.error = "account pool did not answer: PoolUnreachable"
    att = _codex(lambda *a, **k: pytest.fail("must not start codex"), pool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "unavailable" and "pool" in att.detail
    pool.error, pool.wait = "", (NOW + 3600, {"codex": "rate limited"})
    att = _codex(lambda *a, **k: pytest.fail("must not start codex"), pool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "rate_limited" and "pool Wait" in att.detail


def test_codex_missing_auth_json_skips_that_account_and_tries_the_next(tmp_path, monkeypatch):
    # Red if: when fleet-push hasn't delivered one account's auth.json here, the whole codex slot is given up (others would work) / the pool is told to cool it for nothing /
    # a local delivery problem is treated as a bad account
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    (pool.homes["codex"] / "auth.json").unlink()
    run = CodexRun({"acc-2": codex_ok()})
    att, _ = _codex(run, pool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and "codex_a" in att.detail and [c["token"] for c in run.calls] == ["acc-2"]
    assert pool.picks[1][1] == ("codex:codex",) and [r["outcome"] for r in pool.reports] == ["ok"]
    only = _pool(tmp_path / "one", names=("codex",), tokens=("a",))
    (only.homes["codex"] / "auth.json").unlink()
    att = _codex(lambda *a, **k: pytest.fail("must not start codex"), only).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status in ("unavailable", "rate_limited") and "auth.json" in att.detail and only.reports == []


def test_codex_notes_when_pool_auth_file_changes_during_the_run(tmp_path, monkeypatch):
    # Red if: codex writes through the symlink into the pool's auth.json (or the pool pushes a new one midway) and nothing is said
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path, names=("codex",), tokens=("acc-1",))
    target = pool.homes["codex"] / "auth.json"

    def run(argv, **kw):
        target.write_text(json.dumps({"tokens": {"access_token": "rewritten-by-codex"}}))
        return subprocess.CompletedProcess(argv, 0, codex_ok(), "")
    att, _ = _codex(run, pool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and "changed" in att.detail


def test_codex_paid_cell_uses_pool_env_key_and_no_auth_file(tmp_path, monkeypatch):
    # Red if: the paid slot (API key) also writes into CODEX_HOME / links the subscription auth.json; the key isn't passed to codex via child env
    _codex_exe(tmp_path, monkeypatch)
    seen = {}

    def run(argv, **kw):
        seen["env"], seen["has_auth"] = kw["env"], (Path(kw["env"]["CODEX_HOME"]) / "auth.json").exists()
        return subprocess.CompletedProcess(argv, 0, codex_ok(), "")
    from gideon.agents import poolcodex as PX
    pick = PX.Pick(PX.CHOICE, account="codex-api:codex_a", name="codex_a", tier="paid", key_sha="abc123",
                   env={"CODEX_API_KEY": "sk-test-paid", "OPENAI_API_KEY": "", "CODEX_HOME": "~/.codex_a"})
    reports = []
    b = CX.CodexBackend(run, now=lambda: NOW, pick_fn=lambda *a, **k: pick,
                        report_fn=lambda acct, out, **kw: reports.append((acct, out, kw.get("key_sha"))))
    att, _ = b.run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and seen["env"]["CODEX_API_KEY"] == "sk-test-paid" and seen["has_auth"] is False
    assert "CODEX_REFRESH_TOKEN_URL_OVERRIDE" not in seen["env"] and "sk-test-paid" not in att.detail
    assert reports == [("codex-api:codex_a", "ok", "abc123")]


# ---------------------------------------------------------------- retired subscription accounts (the pool decides which, bl-e00f1bf3)

def test_family_with_no_usable_account_is_dropped_from_the_chain(monkeypatch):
    # Red if: the pool says Claude has no usable account at all (retired / past retirement) yet the chain keeps a slot for it (review reserves time per chain);
    # or when the pool can't tell (unreachable / family absent) the slot is dropped (an unreachable pool must not shorten the chain)
    from gideon.agents import poolclient as PC
    monkeypatch.setattr(PC, "usable_names", lambda family, **kw: frozenset() if family == "claude" else None)
    assert AR.active_chain(AR.CHAIN, 1.9e9) == ("qwen", "codex", "agy")
    monkeypatch.setattr(PC, "usable_names", lambda family, **kw: None)
    assert AR.active_chain(AR.CHAIN, 1.9e9) == AR.CHAIN
    # all codex subscription accounts retired doesn't drop the slot (the paid key slot still works, dev-review round 1 medium)
    monkeypatch.setattr(PC, "usable_names", lambda family, **kw: frozenset())
    assert "codex" in AR.active_chain(AR.CHAIN, 1.9e9) and "claude" not in AR.active_chain(AR.CHAIN, 1.9e9)


def test_claude_with_no_usable_account_is_skipped_without_opening_a_flow(tmp_path, monkeypatch, fakepool):
    # Red if: after the pool says all of Claude is retired this slot still opens a ticket / starts claude (should be skipped, chain moves on)
    from gideon.agents import poolclient as PC
    _claude_exe(tmp_path, monkeypatch)
    monkeypatch.setattr(PC, "usable_names", lambda family, **kw: frozenset())
    att = _claude(lambda *a, **k: pytest.fail("must not start claude"), fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "unavailable" and "retired" in att.detail
    assert not [c for c in fakepool.calls if c[0] == "flow_start"]
    auth = CL.SessionAuth(now=lambda: NOW)
    assert auth.pick() is None and "retired" in auth.wait_reasons["claude"]


def test_claude_retry_after_pool_retires_the_family_does_not_start_again(tmp_path, monkeypatch, fakepool):
    # Red if: on a rate-limit account switch retry, the pool already says the family is retired yet claude is started again with the old ticket
    _claude_exe(tmp_path, monkeypatch)
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        fakepool.retired = {"claude_all", "claude"}                 # retirement time reached during this run: the pool's pick gives none of them any more
        return subprocess.CompletedProcess(argv, 1, "You've hit your session limit · resets 4pm", "")
    att = _claude(run, fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert len(calls) == 1 and att.status in ("rate_limited", "unavailable") and "停用" in att.detail


# ---------------------------------------------------------------- Claude tier

def _claude_exe(tmp_path, monkeypatch):
    (tmp_path / "claude").write_text("")
    monkeypatch.setenv("CLAUDE_BIN", str(tmp_path / "claude"))


def _claude(run, fp):
    """One-shot claude slot: account picking / switching goes through the pool flow double (`fakepool`, clock follows NOW)."""
    fp.now = lambda: NOW
    return CL.ClaudeBackend(run, now=lambda: NOW)


def test_claude_pool_with_no_ticket_never_falls_back_to_login(tmp_path, monkeypatch, fakepool):
    # Red if: when the pool gives no ticket (no account) it falls back to interactive login / finds a token itself (hangs unattended / races login refresh)
    _claude_exe(tmp_path, monkeypatch)
    fakepool.tokens = {}
    att = _claude(lambda *a, **k: pytest.fail("must not start claude"), fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "unavailable" and "pool" in att.detail


def test_claude_switches_account_on_limit_by_reporting_to_the_pool(tmp_path, monkeypatch, fakepool):
    # Red if: rate limits don't switch accounts / the outcome isn't reported to the pool (pool cools that account) / a local cooldown is recorded / config dir points back at dev-harness's ~/.<account>
    _claude_exe(tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    calls = []

    def run(argv, **kw):
        env = kw["env"]
        calls.append(env["CLAUDE_CODE_OAUTH_TOKEN"])
        assert "CLAUDECODE" not in env and env["CLAUDE_CONFIG_DIR"].startswith(os.environ["GIDEON_STATE_DIR"])
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 1, "You've hit your weekly limit · resets Feb 1, 1am (UTC)", "")
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"real"}', "")
    att, text = _claude(run, fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and calls == [TOK_A, TOK_B] and "account=claude" in att.detail
    assert fakepool.limits and fakepool.limits[0]["account"] == "claude_all" and fakepool.limits[0]["outcome"] == "limited"
    assert float(fakepool.limits[0]["until"]) > NOW                                  # reset time for the pool's cooldown (resets_at from the pool's judgement)
    assert [c["outcome"] for c in fakepool.closed] == ["ok"] and not fakepool.tickets   # settled as success, no in-flight ticket left
    assert not (Path(os.environ["GIDEON_STATE_DIR"]) / "agents" / "cooldown.json").exists()   # ⛔ no local cooldown


def test_claude_auth_failure_is_reported_and_pool_swaps_the_account(tmp_path, monkeypatch, fakepool):
    # Red if: auth failure isn't reported to the pool (account not cooled, no switch) / the token is force-refetched locally and the same account retried
    _claude_exe(tmp_path, monkeypatch)
    seen = []

    def run(argv, **kw):
        seen.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        if kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOK_A:
            return subprocess.CompletedProcess(argv, 1, "Failed to authenticate. API Error: 401", "")
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"x"}', "")
    att, _ = _claude(run, fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and seen == [TOK_A, TOK_B]
    assert fakepool.limits[0]["account"] == "claude_all" and fakepool.limits[0]["outcome"] == "auth_failed"


def test_claude_all_accounts_limited_reports_the_pool_wait_time(tmp_path, monkeypatch, fakepool):
    # Red if: the pool's earliest recovery time is lost when the whole chain has no account (caller / runner escalates on rate_limited), or it sleeps / guesses locally
    _claude_exe(tmp_path, monkeypatch)
    calls = []

    def run(argv, **kw):
        calls.append(1)
        return subprocess.CompletedProcess(argv, 1, "You've hit your weekly limit · resets Feb 1, 1am (UTC)", "")
    att = _claude(run, fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "rate_limited" and "pool Wait" in att.detail and len(calls) == 2
    assert not fakepool.tickets                                                      # no in-flight ticket left


def test_claude_unrelated_failure_does_not_rotate(tmp_path, monkeypatch, fakepool):
    _claude_exe(tmp_path, monkeypatch)
    seen = []

    def run(argv, **kw):
        seen.append(1)
        return subprocess.CompletedProcess(argv, 1, "boom", "")
    att = _claude(run, fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "failed" and len(seen) == 1
    assert fakepool.limits == [] and [c["outcome"] for c in fakepool.closed] == ["failed"]   # not about the account: pool flow ends failed, no cooldown


def test_swap_survives_the_order_lookup_failing_after_a_limit(fakepool):
    # Red if (dev-review round 3 medium): a SessionAuth without chain (dispatch / ask) recomputes the call site order before switching after a rate limit (pool order_show),
    # and its raise (pool down / bad definition) escapes limited(): old ticket not closed, account fault not reported, caller (relay / ask) crashes
    from gideon.agents import poolpick as PP
    fakepool.now = lambda: NOW
    auth = CL.SessionAuth(now=lambda: NOW, category="claude", task_id="t-swap")
    assert auth.pick() is not None and auth.ticket is not None
    real = PP.order_for

    def down(*a, **kw):
        raise PC.PoolUnreachable("test: order_show unreachable")
    PP.order_for = down
    try:
        auth.limited(NOW + 3600)                          # does not raise
    finally:
        PP.order_for = real
    assert auth.ticket is None
    auth.release()                                        # the old ticket awaiting settlement is sent
    assert not fakepool.tickets                           # old ticket closed (failed), account fault reported
    assert [c["outcome"] for c in fakepool.closed] == ["failed"] or fakepool.limits
    assert auth.next_free_at() is not None                # no account for now: ask again later, no crash


def test_active_chain_survives_a_broken_engine_prefs_file(tmp_path, monkeypatch):
    # Red if (dev-review round 3 medium): a broken preference file makes every run_agent (including local-only chains) raise EnginePrefError
    from gideon.agents import enginepref as EP
    f = tmp_path / "prefs.toml"
    f.write_text("bad [[[", encoding="utf-8")
    monkeypatch.setenv(EP.ENV, str(f))
    assert AR.active_chain(AR.CHAIN, 1.9e9) == AR.CHAIN                 # original chain (no Claude-first window), no raise


def test_claude_failed_round_still_reports_the_token_usage_it_burned(tmp_path, monkeypatch, fakepool):
    # Red if (dev-review round 2 medium): when a run finishes with bad format (failed), release writes usage as None → the pool's quota estimate misses this round
    _claude_exe(tmp_path, monkeypatch)
    out = json.dumps({"result": "Not the required JSON. " * 60, "usage": {"input_tokens": 1200, "output_tokens": 340}, "total_cost_usd": 0.02})

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, out, "")
    att = _claude(run, fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "failed" and [c["outcome"] for c in fakepool.closed] == ["failed"]
    assert fakepool.closed[0]["usage"]["input"] == 1200 and fakepool.closed[0]["usage"]["output"] == 340


def test_claude_pool_down_is_not_a_local_fallback(tmp_path, monkeypatch, fakepool):
    # Red if: the pool is unreachable and claude is started with a locally picked account (⛔ fall back to old local code)
    _claude_exe(tmp_path, monkeypatch)
    fakepool.down = True
    att = _claude(lambda *a, **k: pytest.fail("pool unreachable, must not start claude"), fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status in ("unavailable", "rate_limited") and "pool" in att.detail


@pytest.mark.parametrize("tools,want", [("none", ""), ("read", "Read,Grep,Glob")])
def test_claude_tools_isolation_and_read_guard(tmp_path, monkeypatch, tools, want, fakepool):
    # Red if: tool-less / read-only tasks load the account's MCP and user hooks, or reads outside cwd get authorized (bl-c029bde0)
    _claude_exe(tmp_path, monkeypatch)
    seen = {}

    def run(argv, **kw):
        seen["argv"], seen["cwd"] = argv, kw["cwd"]
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"benign"}', "")
    _claude(run, fakepool).run(AR.AgentTask(**TASK, tools=tools), cwd=tmp_path)
    a = seen["argv"]
    assert a[a.index("--tools") + 1] == want and seen["cwd"] == str(tmp_path)
    assert "--strict-mcp-config" in a and a[a.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert a[a.index("--setting-sources") + 1] == ""
    assert a[a.index("--permission-mode") + 1] == "dontAsk" and a[a.index("--permission-prompts") + 1] == "none"
    assert "--add-dir" not in a and "bypassPermissions" not in a
    assert TOK_A not in " ".join(a)                                           # token only via env


def test_claude_device_profile_auto_allows_tools_and_adds_dirs(tmp_path, monkeypatch, fakepool):
    # Red if: the device tier goes back to no --permission-mode (no approver = deny), drops --add-dir, or write / read tiers change with it (bl-a1289d7d)
    _claude_exe(tmp_path, monkeypatch)
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"benign"}', "")
    b = _claude(run, fakepool)
    b.run(AR.AgentTask(**TASK, tools="device", add_dirs=("/a/up", "/b/home")), cwd=tmp_path)
    b.run(AR.AgentTask(**TASK, tools="write"), cwd=tmp_path)
    dev, wr = seen
    assert dev[dev.index("--permission-mode") + 1] == "dontAsk"
    assert "Bash" in dev[dev.index("--allowedTools") + 1].split(",")
    assert [dev[i + 1] for i, x in enumerate(dev) if x == "--add-dir"] == ["/a/up", "/b/home"]
    assert "bypassPermissions" not in dev and "--permission-prompts" not in dev
    assert "--permission-mode" not in wr and "--add-dir" not in wr and "--allowedTools" not in wr


def test_codex_device_profile_opens_sandbox_but_read_write_unchanged(tmp_path):
    d = tomllib.loads(CX.config_toml(AR.AgentTask(**TASK, tools="device"), tmp_path, ""))
    assert d["default_permissions"] == ":danger-full-access" and "permissions" not in d
    assert AR.AgentTask(**TASK, tools="device").read_only is False
    assert AR.AgentTask(**TASK, tools="read").read_only is True
    r = tomllib.loads(CX.config_toml(AR.AgentTask(**TASK, tools="read"), tmp_path, ""))
    assert r["default_permissions"] == CX.READ_PROFILE and r["permissions"][CX.READ_PROFILE]["network"]["enabled"] is False


def test_classify_failure():
    assert AR.classify_failure("…You've hit your session limit · resets 4pm") == "rate_limited"
    assert AR.classify_failure("Failed to authenticate. API Error: 401") == "auth"
    assert AR.classify_failure("boom") == "failed"


# ---------------------------------------------------------------- status / CLI

def test_status_shows_accounts_without_token_values(tmp_path, monkeypatch, fakepool):
    # Red if: bin/gideon agent status prints tokens / Claude account states aren't what the pool says (retirement schedule / cooling / usable)
    _claude_exe(tmp_path, monkeypatch)
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    fakepool.now = lambda: NOW
    fakepool.cool["claude"] = NOW + 100
    fakepool.retired = {"claude_all"}
    claude_rows = PC.account_list
    monkeypatch.setattr(PC, "account_list", lambda family=None, **kw: [
        {"name": "codex", "enabled": True, "usable": True, "login": {"fp8": "00000000", "reason": "NAS managed"}}]
        if family == "codex" else claude_rows(family, **kw))
    bs = {"qwen": AR.QwenBackend(), "codex": _codex(None, pool), "claude": _claude(None, fakepool)}
    s = json.dumps(AR.status(bs), ensure_ascii=False)
    for secret in (TOK_A, TOK_B, "acc-1", "acc-2", "id-codex"):
        assert secret not in s
    assert '"account": "claude_all"' in s and "停用排期" in s and "冷却中" in s and '"account": "codex"' in s and "credentials" not in s   # status values are Chinese by contract


def test_cli_status_and_no_credential_sync(monkeypatch, capsys):
    # Red if: `gideon agent sync` (refetching the local credential copy from the NAS) comes back
    from gideon import cli
    monkeypatch.setattr(AR, "status", lambda: {"chain": list(AR.CHAIN)})
    assert cli.main(["agent", "status"]) == 0 and "qwen" in capsys.readouterr().out
    assert not hasattr(AR, "sync")
    with pytest.raises(SystemExit):
        cli.main(["agent", "sync"])


def test_cli_run_passes_cwd(tmp_path, monkeypatch):
    from gideon import cli
    seen = {}

    def fake_run(task):
        seen["task"] = task
        return AR.AgentResult(ok=True, backend="claude", text="x", data={"verdict": 1})
    monkeypatch.setattr(AR, "run_agent", fake_run)
    (tmp_path / "p.txt").write_text("hi")
    assert cli.main(["agent", "run", "--name", "n", "--prompt-file", str(tmp_path / "p.txt"), "--tools", "read",
                     "--cwd", str(tmp_path)]) == 0
    assert seen["task"].cwd == tmp_path.resolve() and seen["task"].tools == "read"


# ---------------------------------------------------------------- an exception in one tier must not break the chain

class RaisingBackend(FakeBackend):
    def __init__(self, name, exc):
        super().__init__(name, None)
        self.exc = exc

    def run(self, task, **kw):
        self.calls += 1
        raise self.exc


def test_backend_exception_degrades_to_next_tier():
    # Fails if: a tier raises (disk full writing CODEX_HOME, codex binary vanishing ...) straight out of run_agent,
    # so the Claude tier never runs and the caller's fallback (patrol still pushes / photo-backup retries next round) is skipped
    q = FakeBackend("qwen", AR.Attempt("qwen", "unavailable", "not deployed"))
    c = RaisingBackend("codex", OSError(28, "No space left on device"))
    cl = FakeBackend("claude", ok("claude", '{"verdict": "real"}'))
    r = AR.run_agent(AR.AgentTask(**TASK), {"qwen": q, "codex": c, "claude": cl})
    assert r.ok and r.backend == "claude" and cl.calls == 1
    assert r.attempts[1].status == "failed" and "OSError" in r.attempts[1].detail


def test_all_backends_raising_is_not_ok_and_never_raises():
    # Fails if: run_agent itself raises when all three tiers raise (caller never gets ok=False, fallback unreachable)
    bs = {n: RaisingBackend(n, RuntimeError(f"boom {TOK_A}")) for n in AR.CHAIN}
    r = AR.run_agent(AR.AgentTask(**TASK), bs)
    assert not r.ok and [a.status for a in r.attempts] == ["failed"] * len(AR.CHAIN)
    assert all(TOK_A not in a.detail for a in r.attempts)               # tokens in exception text are redacted


def test_stale_codex_homes_of_killed_runs_are_swept(tmp_path, monkeypatch):
    # Fails if: after the owner is kill -9 / SIGTERMed (finally skipped) the throwaway CODEX_HOME with an access_token stays forever;
    # or cleanup deletes the dir of a call still running (owner alive / just created, pid not written yet)
    import time as _t
    exe = _codex_exe(tmp_path, monkeypatch)
    root = Path(os.environ["GIDEON_STATE_DIR"]) / "agents" / "codex-run"
    root.mkdir(parents=True)
    p = subprocess.Popen(["true"])
    p.wait()                                                      # a PID known to have exited
    for name, pid in (("dead", p.pid), ("mine", os.getpid()), ("parent", os.getppid())):
        (root / name).mkdir()
        (root / name / CX.OWNER_FILE).write_text(str(pid))
        (root / name / "auth.json").write_text("{}")
    (root / "orphan-old").mkdir()
    os.utime(root / "orphan-old", (_t.time() - CX.ORPHAN_AGE_S - 60,) * 2)
    (root / "orphan-new").mkdir()
    pool = _pool(tmp_path)
    run = CodexRun({"acc-1": codex_ok()})
    att, _ = _codex(run, pool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and exe.exists()
    assert sorted(x.name for x in root.iterdir()) == ["mine", "orphan-new", "parent"]
    assert (run.calls[0]["home"] / CX.OWNER_FILE).exists() is False      # this call's dir is still deleted


def test_claude_model_answer_mentioning_auth_failure_is_not_account_failure(tmp_path, monkeypatch, fakepool):
    # Red if: a long rc=0 answer (the model analysing SSH logs that contain "Failed to authenticate" / "usage limit ... resets")
    # that merely lacks the required JSON is judged as auth failure / rate limit -> reported to the pool for cooling, next account burned, all accounts cooled in one task
    _claude_exe(tmp_path, monkeypatch)
    answer = ("Analysis: sshd log shows 1.2.3.4 repeatedly Failed to authenticate, and a line usage limit reached, resets 3am "
              "appears in the app log. " + "Evidence notes. " * 120)
    seen = []

    def run(argv, **kw):
        seen.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        return subprocess.CompletedProcess(argv, 0, answer, "")
    att = _claude(run, fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "failed" and seen == [TOK_A]
    assert fakepool.limits == [] and not [c for c in fakepool.calls if c[0] == "classify_text"]   # long answers: only stderr (empty) = pool not asked to judge account state


def test_claude_short_banner_still_rotates_even_with_rc0(tmp_path, monkeypatch, fakepool):
    # Red if: while fixing the false positive, the real short rate-limit banner is no longer recognized -> no account switch
    _claude_exe(tmp_path, monkeypatch)
    seen = []

    def run(argv, **kw):
        seen.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        if len(seen) == 1:
            return subprocess.CompletedProcess(argv, 0, "You've hit your session limit · resets 4pm", "")
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"x"}', "")
    att, _ = _claude(run, fakepool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and seen == [TOK_A, TOK_B]


def test_local_cooldown_module_is_gone():
    # Red if: the local cooldown file cooldown.py comes back (the pool is the source of truth for cooldowns, bl-b59399de; agy's DEFAULT_LIMIT_S / AUTH_COOLDOWN_S went with it)
    import importlib.util
    assert importlib.util.find_spec("gideon.agents.cooldown") is None
    assert not (Path(__file__).resolve().parents[1] / "src" / "gideon" / "agents" / "cooldown.py").exists()


# ---------------------------------------------------------------- Qwen tier: shared-service key file / rate-limit fallback

SECRET = "gk-SECRET-VALUE-123"


def _cfg(tmp_path, mode=0o600, **kw):
    from gideon.gateway.llm import LLMConfig
    f = tmp_path / "qwen.key"
    f.write_text(SECRET + "\n")
    f.chmod(mode)
    return LLMConfig(base_url="http://x/v1", model="m", api_key_file=str(f), **kw)


def test_api_key_file_read_and_preferred_over_env(tmp_path, monkeypatch):
    monkeypatch.setenv("QK", "env-key")
    c = _cfg(tmp_path, api_key_env="QK")
    assert c.api_key() == SECRET


def test_api_key_file_wrong_mode_refused_without_leaking(tmp_path):
    from gideon.gateway.llm import LLMUnavailable
    for mode in (0o644, 0o640, 0o400):
        with pytest.raises(LLMUnavailable) as ei:
            _cfg(tmp_path, mode=mode).api_key()
        assert SECRET not in str(ei.value)


class FakeClient:
    """Fake local_llm.Client: returns scripted Results; records each call's kwargs."""
    def __init__(self, *results, efforts=("low", "medium", "xhigh")):
        from local_llm.client import Result
        self.Result = Result
        self.results, self.calls, self.efforts = list(results), [], efforts

    def capabilities(self):
        class C:
            pass
        c = C()
        c.thinking_efforts = self.efforts
        return c

    def chat(self, messages, **kw):
        self.calls.append(kw)
        return self.results.pop(0)


def _res(**kw):
    from local_llm.client import Result
    return Result(**kw)


def _llm(tmp_path=None, *results, **kw):
    from gideon.gateway.llm import LLMConfig, LocalLLM
    cl = FakeClient(*results, **{k: kw.pop(k) for k in ("efforts",) if k in kw})
    return LocalLLM(LLMConfig(base_url="http://x/v1"), client=cl, **kw), cl


@pytest.mark.parametrize("failure", ["busy", "unavailable"])
def test_rate_limited_degrades_immediately_to_codex(failure):
    # Fails if: defer_or_fallback from the library does not raise LLMRateLimited (runner would record failed instead of rate_limited)
    llm, cl = _llm(None, _res(failure=failure, retry_after_s=7.0))
    q = AR.QwenBackend(llm)
    c = FakeBackend("codex", ok("codex", '{"verdict":"x"}'))
    cl2 = FakeBackend("claude", ok("claude", "{}"))
    r = AR.run_agent(AR.AgentTask(**TASK), {"qwen": q, "codex": c, "claude": cl2})
    assert r.summary() == "qwen:rate_limited → codex:ok" and len(cl.calls) == 1      # no extra retry wrapped outside


def test_config_failure_is_failed_and_key_not_in_detail():
    llm, _ = _llm(None, _res(failure="no_key", detail="no key"))
    att = AR.QwenBackend(llm).run(AR.AgentTask(**TASK))
    assert att.status == "failed" and SECRET not in att.detail


def test_truncated_output_is_not_success():
    llm, _ = _llm(None, _res(ok=True, text="half", finish_reason="length"))
    att = AR.QwenBackend(llm).run(AR.AgentTask(**TASK))
    assert att.status == "failed" and "truncated" in att.detail


def test_every_call_carries_priority_purpose_budget_and_usage_hook():
    # Fails if: any of priority/purpose/budget_s is dropped (the library has no defaults; real calls raise ValueError)
    llm, cl = _llm(None, _res(ok=True, text="x", finish_reason="stop"))
    llm.chat([{"role": "user", "content": "a"}], [], priority="background", purpose="gideon.digest", budget_s=300)
    k = cl.calls[0]
    assert k["priority"] == "background" and k["purpose"] == "gideon.digest" and k["budget_s"] == 300 and k["max_tokens"]


def test_priority_only_interactive_or_background():
    from gideon.gateway.llm import LLMConfig, LocalLLM
    with pytest.raises(ValueError):
        LocalLLM(LLMConfig(base_url="u"), priority="urgent", client=FakeClient())


def test_thinking_effort_comes_from_server_caps():
    # Server rejects medium -> look upward for a level it accepts (bl-aaa15792: ⛔ turn thinking off, send None); accepts -> sent as is. Red if: the level is hard-coded without checking caps / None again
    llm, cl = _llm(None, _res(ok=True, text="x"), _res(ok=True, text="y"), efforts=("xhigh",))
    llm.chat([], [], effort="medium")
    llm.chat([], [], effort="xhigh")
    assert [c["thinking"] for c in cl.calls] == ["xhigh", "xhigh"]
    llm2, cl2 = _llm(None, _res(ok=True, text="x"), _res(ok=True, text="y"), efforts=("low", "medium", "xhigh"))
    llm2.chat([], [], effort="medium")
    llm2.chat([], [])                         # no effort passed = medium, not None (thinking off)
    assert [c["thinking"] for c in cl2.calls] == ["medium", "medium"]


def test_tool_calls_pass_through():
    tcs = [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    llm, cl = _llm(None, _res(ok=True, text="", tool_calls=tcs))
    msg = llm.chat([], [{"type": "function"}])
    assert msg["tool_calls"] == tcs and cl.calls[0]["tools"] == [{"type": "function"}]


def test_usage_callback_appends_to_gideon_log(tmp_path, monkeypatch):
    # Fails if: record_usage does not persist / persists elsewhere
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    from gideon.gateway import llm as L
    L.record_usage({"purpose": "gideon.x", "priority": "background", "ok": True})
    row = json.loads((tmp_path / "llm_usage.jsonl").read_text().splitlines()[0])
    assert row["purpose"] == "gideon.x" and "ts" in row


def test_agent_task_priority_reaches_qwen_call():
    # Fails if: runner does not pass task.priority to Qwen
    seen = {}

    class L:
        def chat(self, m, t, effort=None, **kw):
            seen.update(kw)
            return {"content": '{"verdict":"x"}'}
    AR.QwenBackend(L()).run(AR.AgentTask(**{**TASK, "name": "Klasso Watch", "priority": "background"}))
    assert seen["priority"] == "background" and seen["purpose"] == "agent.klasso-watch" and seen["budget_s"] >= 5
    seen.clear()
    AR.QwenBackend(L()).run(AR.AgentTask(**{**TASK, "timeout_sec": 600}))
    assert seen["priority"] == "interactive" and seen["budget_s"] <= 90


def test_batch_callers_declare_background():
    import re
    from pathlib import Path
    for f in ("services/klasso_watch/watch.py", "services/home_network_monitor/triage.py", "src/gideon/sessions/distill.py"):
        assert re.search(r'priority="background"', (Path(__file__).resolve().parents[1] / f).read_text()), f


def test_qwen_still_serves_tools_none():
    class L:
        def chat(self, *a, **k):
            return {"content": '{"verdict":"x"}'}
    att, out = AR.QwenBackend(L()).run(AR.AgentTask(**TASK))
    assert att.status == "ok" and "verdict" in out


def test_runner_plain_task_asks_medium():
    seen = {}

    class L:
        def chat(self, m, t, effort=None, **kw):
            seen["e"] = effort
            return {"content": "x"}
    AR.QwenBackend(L()).run(AR.AgentTask(**TASK))
    assert seen["e"] == "medium"


# ---------------------------------------------------------------- tasks with images: only Qwen sees the image

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def test_images_go_to_qwen_as_image_url_parts(tmp_path):
    # Fails if: the images of an image task are missing from the message to Qwen (back to a plain-text prompt), so Qwen summarizes blind
    img = tmp_path / "a.png"
    img.write_bytes(PNG)
    seen = {}

    class L:
        def chat(self, messages, tools, effort=None, **kw):
            seen["m"] = messages
            return {"content": '{"verdict":"x"}'}
    r = AR.run_agent(AR.AgentTask(**TASK, images=(str(img),)), {"qwen": AR.QwenBackend(L())}, chain=("qwen",))
    content = seen["m"][-1]["content"]      # [0] is the injected capability-catalog system message
    assert r.ok and content[0]["type"] == "text" and content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_images_fall_to_codex_via_staged_copy_and_are_cleaned(tmp_path):
    # Replaces the old "images never leave this host": Qwen unavailable -> images go to Codex (copied into a throwaway dir, deleted after);
    # Fails if: cloud tiers skip image tasks again / use the original image path / the throwaway dir is not cleaned
    img = tmp_path / "a.png"
    img.write_bytes(PNG)
    seen = {}

    class Cx:
        def run(self, task, *, cwd, **kw):
            seen["imgs"] = [Path(x) for x in task.images]
            seen["existed"] = all(x.read_bytes() == PNG for x in seen["imgs"])
            seen["cwd"] = Path(cwd)
            return AR.Attempt("codex", "ok"), '{"verdict":"x"}'
    q = FakeBackend("qwen", AR.Attempt("qwen", "rate_limited", "busy"))
    cl = FakeBackend("claude", ok("claude", "{}"))
    r = AR.run_agent(AR.AgentTask(**TASK, images=(str(img),)), {"qwen": q, "codex": Cx(), "claude": cl})
    assert r.ok and r.backend == "codex" and cl.calls == 0
    assert seen["existed"] and seen["imgs"][0] != img and seen["imgs"][0].parent == seen["cwd"]
    assert not seen["cwd"].exists() and img.exists()


def test_codex_argv_has_image_flag_before_json_and_stdin_prompt_last(tmp_path, monkeypatch):
    # Fails if: `-i` is a multi-value flag, so with no flag after it the trailing "-" (stdin prompt) is swallowed as an image
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = CodexRun({"acc-1": codex_ok()})
    _codex(run, pool).run(AR.AgentTask(**TASK, images=("/x/a.png", "/x/b.png")), cwd=tmp_path)
    argv = run.calls[0]["argv"]
    assert argv[-1] == "-" and argv[argv.index("-i") + 1] == "/x/a.png" and argv[-2] == "--json"
    assert argv.count("-i") == 2


def test_claude_argv_for_images_reads_files_and_keeps_no_session(tmp_path):
    # Fails if: claude does not enable Read for image tasks (cannot see them) / the session is persisted (images linger in the cloud)
    from gideon.agents import claude as CL
    argv = CL.argv_for("claude", AR.AgentTask(**TASK, images=(str(tmp_path / "img1.png"),)))
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob" and "--no-session-persistence" in argv
    assert "img1.png" in argv[argv.index("-p") + 1]
    plain = CL.argv_for("claude", AR.AgentTask(**TASK))
    assert plain[plain.index("--tools") + 1] == "" and "--no-session-persistence" not in plain


def test_codex_always_passes_model_from_gideon_tier_table(tmp_path, monkeypatch):
    """runner always passes -m <value from Gideon's tier table> to codex; explicit values override the table; the review tier reads codex.review.
    Fails if: the -m splice is removed / back to "omit when empty" -> the normal-task assertion fails."""
    _codex_exe(tmp_path, monkeypatch)
    pool = _pool(tmp_path)
    run = CodexRun({"acc-1": codex_ok()})
    b = _codex(run, pool)
    b.run(AR.AgentTask(**TASK, tools="read", codex_model="gpt-x", codex_effort="low"), cwd=tmp_path)
    a = run.calls[0]["argv"]
    assert a[a.index("-m") + 1] == "gpt-x" and 'model_reasoning_effort="low"' in a and a[-1] == "-"
    b.run(AR.AgentTask(**TASK, tools="read"), cwd=tmp_path)
    a = run.calls[1]["argv"]
    assert a[a.index("-m") + 1] == "gpt-6.2-sol" and 'model_reasoning_effort="high"' in a
    b.run(AR.AgentTask(**TASK, tools="read", tier="review"), cwd=tmp_path)
    assert run.calls[2]["argv"][run.calls[2]["argv"].index("-m") + 1] == "gpt-6.2-sol"


def test_claude_argv_carries_effort_from_tier_and_explicit_overrides(monkeypatch):
    """The Claude fallback passes `--effort` per tier, and every cloud tier is permanently capped at high (xhigh clamped to high)."""
    from gideon.agents import modeltiers as MT
    cur = {"e": "xhigh"}
    seen = []
    monkeypatch.setattr(MT, "resolve", lambda b, p="default": seen.append((b, p)) or MT.Tier(f"{b}.{p}", b, "sonnet", cur["e"]))
    argv = CL.argv_for("claude", AR.AgentTask(**TASK))
    assert argv[argv.index("--model") + 1] == "sonnet" and argv[argv.index("--effort") + 1] == "high"
    assert ("claude", "default") in seen
    argv = CL.argv_for("claude", AR.AgentTask(**TASK, claude_effort="medium"))
    assert argv[argv.index("--effort") + 1] == "medium"
    cur["e"] = ""
    assert "--effort" not in CL.argv_for("claude", AR.AgentTask(**TASK))


def test_claude_backend_run_passes_effort_to_cli(tmp_path, monkeypatch, fakepool):
    # Red if: ClaudeBackend.run drops --effort, or does not clamp max back to high (bl-cf1a57c7)
    _claude_exe(tmp_path, monkeypatch)
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"real"}', "")
    att, _ = _claude(run, fakepool).run(
        AR.AgentTask(**TASK, tier="review", claude_model="claude-opus-5-5", claude_effort="max"), cwd=tmp_path
    )
    assert att.status == "ok"
    argv = seen[0]
    assert argv[argv.index("--effort") + 1] == "high" and argv[argv.index("--model") + 1] == "claude-opus-5-5"


def test_claude_explicit_model_survives_missing_tier(monkeypatch):
    # Fails if: a call with an explicit claude_model raises while reading the table for effort when the tier is missing (it used to work)
    from gideon.agents import modeltiers as MT

    def boom(b, p="default"):
        raise MT.ModelTierError("no such tier")
    monkeypatch.setattr(MT, "resolve", boom)
    argv = CL.argv_for("claude", AR.AgentTask(**TASK, claude_model="opus-x"))
    assert argv[argv.index("--model") + 1] == "opus-x" and "--effort" not in argv
    with pytest.raises(MT.ModelTierError):
        CL.argv_for("claude", AR.AgentTask(**TASK))


def test_claude_drops_unknown_effort_from_old_tier_rows_loudly(monkeypatch, capsys):
    # Fails if: bad effort values written to the DB / cache before validation existed are passed to --effort as is (the CLI only warns, silently ineffective)
    from gideon.agents import modeltiers as MT
    monkeypatch.setattr(MT, "resolve", lambda b, p="default": MT.Tier(f"{b}.{p}", b, "sonnet", "ultra"))
    argv = CL.argv_for("claude", AR.AgentTask(**TASK))
    assert "--effort" not in argv and "ultra" in capsys.readouterr().err
    argv = CL.argv_for("claude", AR.AgentTask(**TASK, claude_effort="nope", claude_model="m"))
    assert "--effort" not in argv


def test_claude_explicit_model_survives_broken_seed(monkeypatch):
    # Fails if: a call with only an explicit model is interrupted while reading the table for effort when the seed file is broken (not a ModelTierError)
    from gideon.agents import modeltiers as MT

    def broken(b, p="default"):
        raise ValueError("TOML broken")
    monkeypatch.setattr(MT, "resolve", broken)
    argv = CL.argv_for("claude", AR.AgentTask(**TASK, claude_model="opus-x"))
    assert argv[argv.index("--model") + 1] == "opus-x" and "--effort" not in argv
