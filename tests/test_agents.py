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
from gideon.agents import runner as AR
from gideon.agents.cooldown import Cooldowns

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

def test_chain_order_is_qwen_codex_claude():
    # Fails if: someone changed the order (local Qwen first, then Codex, then Claude)
    assert AR.CHAIN == ("qwen", "codex", "claude")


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
    cl = FakeBackend("claude", ok("claude", '```json\n{"verdict": "real"}\n```'))
    r = AR.run_agent(AR.AgentTask(**TASK), {"qwen": q, "codex": c, "claude": cl})
    assert r.backend == "claude" and r.summary() == "qwen:invalid_output → codex:rate_limited → claude:ok"


def test_all_fail_is_not_ok():
    bs = {n: FakeBackend(n, AR.Attempt(n, "failed", "x")) for n in AR.CHAIN}
    r = AR.run_agent(AR.AgentTask(**TASK), bs)
    assert not r.ok and len(r.attempts) == 3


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


# ---------------------------------------------------------------- credential source of truth (read-only)

def store_json(claude=None, codex=None) -> str:
    claude = claude if claude is not None else {"claude_all": TOK_A, "claude": TOK_B}
    codex = codex if codex is not None else {"codex": ("acc-1", NOW + 8 * 86400),
                                             "codex_a": ("acc-2", NOW + 8 * 86400)}
    return json.dumps({
        "claude": [{"account": a, "token": t, "fingerprint": CR.fingerprint(t), "check_state": "ok", "rev": 1}
                   for a, t in claude.items()],
        "codex": [{"account": a, "id_token": "id-" + a, "access_token": tok, "account_id": "aid-" + a,
                   "last_refresh": "2026-10-17T00:00:00.000Z", "refresh_state": "ok", "rev": 2, "access_exp": exp}
                  for a, (tok, exp) in codex.items()]})


class FakeStore:
    """Fake psql: records argv and stdin; can be switched to "unreachable"."""

    def __init__(self, payload=None):
        self.payload, self.calls, self.down = payload or store_json(), [], False

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw.get("input", "")))
        if self.down:
            return subprocess.CompletedProcess(argv, 2, "", "psql: error: connection to server failed")
        return subprocess.CompletedProcess(argv, 0, self.payload + "\n", "")


def test_sql_is_read_only_and_never_selects_refresh_token():
    # Fails if: anything writes to the source, or the client reads codex's refresh token (that would race dev-harness's refresher and burn tokens)
    s = CR.SQL.upper()
    assert "BEGIN READ ONLY" in s and "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY" in s
    for verb in ("INSERT", "UPDATE", "DELETE", "ALTER", "DROP", "CREATE", "GRANT", "TRUNCATE"):
        assert verb not in s
    assert "REFRESH_TOKEN" not in s and "refresh_token" not in CR.CODEX_COLS


def test_psql_secrets_never_in_argv_and_mac_goes_via_server(tmp_path):
    run = FakeStore()
    c = CR.Creds(run=run, path=tmp_path / "c.json", now=lambda: NOW, host="mac")
    c.get()
    argv, stdin = run.calls[0]
    assert argv[0] == "ssh" and "server-remote" in argv and "dev_harness_token" in argv[-1]
    assert not any(TOK_A in a or "acc-1" in a for a in argv) and "SELECT" in stdin


def test_server_runs_psql_directly(tmp_path, monkeypatch):
    (tmp_path / "psql").write_text("")
    monkeypatch.setenv("GIDEON_PSQL_BIN", str(tmp_path / "psql"))
    argv = CR.psql_argv("server")
    assert argv[0] == str(tmp_path / "psql") and argv[argv.index("-U") + 1] == "dev_harness_token" and "-w" in argv


def test_cache_is_0600_and_reused_within_ttl(tmp_path):
    run, now = FakeStore(), [NOW]
    c = CR.Creds(run=run, path=tmp_path / "agents" / "c.json", now=lambda: now[0], host="mac")
    d = c.get()
    assert d["claude"]["claude_all"]["token"] == TOK_A and "refresh_token" not in json.dumps(d)
    assert stat.S_IMODE((tmp_path / "agents" / "c.json").stat().st_mode) == 0o600
    c.get()
    assert len(run.calls) == 1                                  # no refetch within 1 hour
    now[0] += CR.CACHE_TTL_S + 1
    c.get()
    assert len(run.calls) == 2


def test_unreachable_store_falls_back_to_copy_with_note(tmp_path):
    run, now = FakeStore(), [NOW]
    c = CR.Creds(run=run, path=tmp_path / "c.json", now=lambda: now[0], host="mac")
    c.get()
    run.down, now[0] = True, NOW + CR.CACHE_TTL_S + 1
    d = c.get()
    assert d["claude"]["claude_all"]["token"] == TOK_A and "NAS query failed" in c.note
    c2 = CR.Creds(run=run, path=tmp_path / "none.json", now=lambda: NOW, host="mac")
    assert c2.get()["claude"] == {} and "no local copy" in c2.note


def test_parse_drops_rows_with_bad_fingerprint_or_shape():
    raw = json.loads(store_json())
    raw["claude"][0]["fingerprint"] = "0" * 16                    # fingerprint mismatch
    raw["claude"][1]["token"] = "two words"                      # whitespace in the middle
    d = CR.parse(json.dumps(raw))
    assert d["claude"] == {} and set(d["codex"]) == {"codex", "codex_a"}


def test_error_text_is_scrubbed():
    jwt = "eyJ" "hbGciOiJIUzI1NiJ9.eyJ" "zdWIiOiIxMjM0NTY3ODkwIn0.abcdefgh"
    assert jwt not in CR.scrub(f"boom {jwt}")
    assert "SECRETSECRET" not in CR.scrub("sk-" "ant-oat01-SECRETSECRET")


# ---------------------------------------------------------------- Codex tier

def _creds(tmp_path, payload=None):
    run = FakeStore(payload)
    return CR.Creds(run=run, path=tmp_path / "creds.json", now=lambda: NOW, host="mac"), run


def _cool(tmp_path, name="cd.json"):
    return Cooldowns(tmp_path / name, now=lambda: NOW)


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
    """Fake codex: returns results per access_token and inspects the throwaway CODEX_HOME when called."""

    def __init__(self, outcomes):
        self.outcomes, self.calls = outcomes, []

    def __call__(self, argv, **kw):
        home = Path(kw["env"]["CODEX_HOME"])
        auth = json.loads((home / "auth.json").read_text())
        self.calls.append({"argv": argv, "env": kw["env"], "auth": auth, "home": home,
                           "cfg": (home / "config.toml").read_text(),
                           "mode": stat.S_IMODE((home / "auth.json").stat().st_mode),
                           "home_mode": stat.S_IMODE(home.stat().st_mode)})
        out = self.outcomes[auth["tokens"]["access_token"]]
        return subprocess.CompletedProcess(argv, 0 if '"agent_message"' in out else 1, out, "")


def _codex(run, creds, tmp_path, cool=None):
    return CX.CodexBackend(run, creds, cool or _cool(tmp_path), now=lambda: NOW)


def test_codex_managed_auth_never_has_refresh_token_and_home_is_private(tmp_path, monkeypatch):
    # Fails if: a refresh token appears in the throwaway CODEX_HOME / auth mode is not managed / last_refresh is empty (empty makes every call 401)
    exe = _codex_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    run = CodexRun({"acc-1": codex_ok()})
    att, text = _codex(run, creds, tmp_path).run(AR.AgentTask(**TASK, tools="read"), cwd=tmp_path)
    c = run.calls[0]
    assert att.status == "ok" and "account=codex" in att.detail and text == '{"verdict":"benign"}'
    assert c["auth"]["auth_mode"] == "chatgptAuthTokens" and c["auth"]["tokens"]["refresh_token"] == ""
    assert c["auth"]["last_refresh"] and c["mode"] == 0o600 and c["home_mode"] == 0o700
    assert str(c["home"]).startswith(os.environ["GIDEON_STATE_DIR"])          # never under /tmp
    assert c["env"]["CODEX_REFRESH_TOKEN_URL_OVERRIDE"].startswith("http://127.0.0.1:")
    assert not c["home"].exists()                                                # deleted after use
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


def test_codex_rotates_on_quota_and_records_cooldown(tmp_path, monkeypatch):
    from model_accounts import codexauto as CA
    _codex_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    run = CodexRun({"acc-1": codex_fail("You've hit your usage limit. Try again later."), "acc-2": codex_ok()})
    b = _codex(run, creds, tmp_path)
    att, _ = b.run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and "codex_a" in att.detail
    health = CA.load_health()
    assert float(((health.get("accounts") or {}).get("codex") or {}).get("limited_until") or 0) > NOW
    run.calls.clear()
    b.run(AR.AgentTask(**TASK), cwd=tmp_path)                                 # accounts cooling down in the pool are not retried
    assert [c["auth"]["tokens"]["access_token"] for c in run.calls] == ["acc-2"]


def test_codex_skips_expiring_token(tmp_path, monkeypatch):
    # Fails if: a near-expiry access_token is used (certain 401; skip it when the NAS copy has not been refreshed)
    _codex_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path, store_json(codex={"codex": ("acc-1", NOW + 600), "codex_a": ("acc-2", NOW + 9e5)}))
    run = CodexRun({"acc-2": codex_ok()})
    att, _ = _codex(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and len(run.calls) == 1


def test_codex_all_limited_is_rate_limited(tmp_path, monkeypatch):
    _codex_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    run = CodexRun({"acc-1": codex_fail("rate limit reached"), "acc-2": codex_fail("usage_not_included")})
    att = _codex(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "rate_limited" and len(run.calls) == 2


def test_codex_unrelated_failure_does_not_burn_other_accounts(tmp_path, monkeypatch):
    _codex_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    run = CodexRun({"acc-1": codex_fail("model crashed"), "acc-2": codex_ok()})
    att = _codex(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "failed" and len(run.calls) == 1


def test_codex_auth_failure_refetches_store_and_uses_new_token(tmp_path, monkeypatch):
    _codex_exe(tmp_path, monkeypatch)
    creds, store = _creds(tmp_path)
    creds.get()
    store.payload = store_json(codex={"codex": ("acc-new", NOW + 8 * 86400)})
    run = CodexRun({"acc-1": codex_fail("unexpected status 401 Unauthorized"), "acc-new": codex_ok()})
    att, _ = _codex(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and [c["auth"]["tokens"]["access_token"] for c in run.calls] == ["acc-1", "acc-new"]


def test_codex_unavailable_without_store_rows(tmp_path, monkeypatch):
    _codex_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path, store_json(codex={}))
    att = _codex(lambda *a, **k: pytest.fail("must not start codex"), creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "unavailable"


# ---------------------------------------------------------------- retired subscription accounts

def test_retire_schedule_month_end_codex_main_and_all_claude(monkeypatch):
    # Fails if: the retirement instant is not local 12-31 24:00 / codex_a / codex_b get retired / some Claude account is missed / retired too early
    from gideon.agents import retire as RT
    monkeypatch.setattr(RT, "RETIRED", RT.SCHEDULE)
    end = RT.MONTH_END
    assert end == 1798786800.0                                    # local 2027-01-01 00:00 (BC year-round UTC-7) = 07:00 UTC
    assert RT.retired("codex", "codex", end - 1) == "" and "end of December" in RT.retired("codex", "codex", end)
    assert RT.retired("codex", "codex_a", end + 86400) == "" and RT.retired("codex", "codex_b", end + 86400) == ""
    assert RT.retired("claude", "claude_all", end) and RT.retired("claude", "", end) and not RT.retired("claude", "claude", end - 1)
    assert RT.keep("codex", {"codex": 1, "codex_a": 2}, end) == {"codex_a": 2}


def test_codex_pool_accounts_drop_retired_main_after_month_end(monkeypatch):
    # Fails if: after December the main codex account is still handed to the pool (the pool would keep probing a dead account) / removed too early
    from gideon.agents import retire as RT
    monkeypatch.setattr(RT, "RETIRED", RT.SCHEDULE)
    row = {"access_token": "acc", "access_exp": RT.MONTH_END + 30 * 86400}
    rows = {"codex": row, "codex_a": row, "codex_b": row}
    before = [a.name for a in CX._pool_accounts_from_rows(rows, RT.MONTH_END - 60, 0)]
    after = [a.name for a in CX._pool_accounts_from_rows(rows, RT.MONTH_END + 60, 0)]
    assert "codex" in before and "codex" not in after and set(after) == {"codex_a", "codex_b"}


def test_claude_after_month_end_is_skipped_without_asking_pool_or_store(tmp_path, monkeypatch):
    # Fails if: after Claude retires this slot still asks the pool / the "store" fallback picks a retired account again (it should be skipped and the chain moves on)
    from gideon.agents import poolpick as PP
    from gideon.agents import retire as RT
    monkeypatch.setattr(RT, "RETIRED", RT.SCHEDULE)
    _claude_exe(tmp_path, monkeypatch)
    monkeypatch.setattr(PP, "pick_task", lambda *a, **k: pytest.fail("must not ask the pool after retirement"))
    monkeypatch.setattr(PP, "ask_owner_for_order", lambda *a, **k: pytest.fail("must not ask the owner for an order after retirement"))
    monkeypatch.setattr(CL.ClaudeBackend, "_order_for_task", lambda self, task: [])
    creds, _ = _creds(tmp_path)
    att = _claude(lambda *a, **k: pytest.fail("must not start claude"), creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "unavailable" and "Claude retired" in att.detail
    auth = CL.SessionAuth(creds, now=lambda: NOW)
    assert auth.pick() is None and "retired" in auth.wait_reasons["claude"]


def test_claude_retry_across_retire_time_does_not_start_again(tmp_path, monkeypatch):
    # Fails if: a rate-limit retry crosses the retirement instant and still starts claude with the old ticket
    from gideon.agents import retire as RT
    monkeypatch.setattr(RT, "RETIRED", RT.SCHEDULE)
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    clock, calls = [RT.MONTH_END - 600], []

    def run(argv, **kw):
        calls.append(argv)
        clock[0] = RT.MONTH_END + 60
        return subprocess.CompletedProcess(argv, 1, "You've hit your weekly limit · resets Feb 1, 1am (UTC)", "")
    b = CL.ClaudeBackend(run, creds, _cool(tmp_path), now=lambda: clock[0])
    att = b.run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert len(calls) == 1 and att.status == "unavailable" and "retired" in att.detail


# ---------------------------------------------------------------- Claude tier

def _claude_exe(tmp_path, monkeypatch):
    (tmp_path / "claude").write_text("")
    monkeypatch.setenv("CLAUDE_BIN", str(tmp_path / "claude"))


def _claude(run, creds, tmp_path, cool=None):
    return CL.ClaudeBackend(run, creds, cool or _cool(tmp_path), now=lambda: NOW)


def test_claude_without_store_tokens_never_falls_back_to_login(tmp_path, monkeypatch):
    # Fails if: no setup-token falls back to interactive login (hangs unattended / races login refresh)
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path, store_json(claude={}))
    att = _claude(lambda *a, **k: pytest.fail("must not start claude"), creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "unavailable" and "setup-token" in att.detail


def test_claude_switches_account_on_limit_with_cooldown_and_own_config_dir(tmp_path, monkeypatch):
    # Fails if: rate limits do not switch accounts / pool cooldown not recorded / config dir points back at dev-harness's ~/.<account>
    from model_accounts import claudepool as CP
    _claude_exe(tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    creds, _ = _creds(tmp_path)
    calls = []

    def run(argv, **kw):
        env = kw["env"]
        calls.append(env["CLAUDE_CODE_OAUTH_TOKEN"])
        assert "CLAUDECODE" not in env and env["CLAUDE_CONFIG_DIR"].startswith(os.environ["GIDEON_STATE_DIR"])
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 1, "You've hit your weekly limit · resets Feb 1, 1am (UTC)", "")
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"real"}', "")
    att, text = _claude(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and calls == [TOK_A, TOK_B] and "account=claude" in att.detail
    cd = ((CP.load().get("cooldowns") or {}).get("claude:claude_all") or {}).get("all")
    assert cd and float(cd.get("until") or 0) > NOW


def test_claude_auth_failure_refetches_and_cools_down_by_fingerprint(tmp_path, monkeypatch):
    from model_accounts import claudepool as CP
    _claude_exe(tmp_path, monkeypatch)
    creds, store = _creds(tmp_path)
    creds.get()
    seen = []

    def run(argv, **kw):
        seen.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        if kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOK_A:
            return subprocess.CompletedProcess(argv, 1, "Failed to authenticate. API Error: 401", "")
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"x"}', "")
    att, _ = _claude(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and seen == [TOK_A, TOK_B] and len(store.calls) == 2   # forced one refetch of the source
    cd = ((CP.load().get("cooldowns") or {}).get("claude:claude_all") or {}).get("all")
    assert cd and float(cd.get("until") or 0) > NOW and cd.get("fp") == CR.fingerprint(TOK_A)


def test_claude_auth_failure_with_new_token_in_store_retries_same_account(tmp_path, monkeypatch):
    _claude_exe(tmp_path, monkeypatch)
    creds, store = _creds(tmp_path)
    creds.get()
    store.payload = store_json(claude={"claude_all": "sk-" "ant-oat01-NEWNEWNEWNEW"})
    seen = []

    def run(argv, **kw):
        seen.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        if len(seen) == 1:
            return subprocess.CompletedProcess(argv, 1, "OAuth token has expired", "")
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"x"}', "")
    att, _ = _claude(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and seen == [TOK_A, "sk-" "ant-oat01-NEWNEWNEWNEW"]


def test_claude_unrelated_failure_does_not_rotate(tmp_path, monkeypatch):
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    seen = []

    def run(argv, **kw):
        seen.append(1)
        return subprocess.CompletedProcess(argv, 1, "boom", "")
    att = _claude(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "failed" and len(seen) == 1


@pytest.mark.parametrize("tools,want", [("none", ""), ("read", "Read,Grep,Glob")])
def test_claude_tools_isolation_and_read_guard(tmp_path, monkeypatch, tools, want):
    # Fails if: tool-less / read-only tasks load the account's MCP and user hooks, or reads outside cwd get authorized
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    seen = {}

    def run(argv, **kw):
        seen["argv"], seen["cwd"] = argv, kw["cwd"]
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"benign"}', "")
    _claude(run, creds, tmp_path).run(AR.AgentTask(**TASK, tools=tools), cwd=tmp_path)
    a = seen["argv"]
    assert a[a.index("--tools") + 1] == want and seen["cwd"] == str(tmp_path)
    assert "--strict-mcp-config" in a and a[a.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert a[a.index("--setting-sources") + 1] == ""
    assert a[a.index("--permission-mode") + 1] == "dontAsk" and a[a.index("--permission-prompts") + 1] == "none"
    assert "--add-dir" not in a and "bypassPermissions" not in a
    assert TOK_A not in " ".join(a)                                           # token only via env


def test_claude_device_profile_auto_allows_tools_and_adds_dirs(tmp_path, monkeypatch):
    # Fails if: the device tier loses --permission-mode (no approver = deny), drops --add-dir, or write / read tiers change with it
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"benign"}', "")
    b = _claude(run, creds, tmp_path)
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

def test_status_shows_accounts_without_token_values(tmp_path, monkeypatch):
    # Fails if: bin/gideon agent status prints tokens
    from model_accounts import claudepool as CP
    _claude_exe(tmp_path, monkeypatch)
    _codex_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    CP.report("claude:claude", {"outcome": "limited", "until": NOW + 100, "reason": "rate limited"},
              token_fp=CR.fingerprint(TOK_B), now=NOW)
    bs = {"qwen": AR.QwenBackend(), "codex": _codex(FakeStore(), creds, tmp_path),
          "claude": _claude(FakeStore(), creds, tmp_path)}
    s = json.dumps(AR.status(bs), ensure_ascii=False)
    for secret in (TOK_A, TOK_B, "acc-1", "acc-2", "id-codex"):
        assert secret not in s
    assert '"account": "claude_all"' in s and "冷却到" in s and "access_left_days" in s   # status values are Chinese by contract


def test_cli_status_and_sync(monkeypatch, capsys):
    from gideon import cli
    monkeypatch.setattr(AR, "status", lambda: {"chain": list(AR.CHAIN)})
    monkeypatch.setattr(AR, "sync", lambda: {"ok": False, "note": "NAS query failed"})
    assert cli.main(["agent", "status"]) == 0 and "qwen" in capsys.readouterr().out
    assert cli.main(["agent", "sync"]) == 1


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
    assert not r.ok and [a.status for a in r.attempts] == ["failed"] * 3
    assert all(TOK_A not in a.detail for a in r.attempts)               # tokens in exception text are redacted


@pytest.mark.parametrize("stdout", ["[]", '{"claude": ["not-a-row"]}', '{"codex": "oops"}', "{}" + "x",
                                    '{"codex": [{"access_token": "a", "account_id": "b", "access_exp": 1}]}'])
def test_malformed_store_output_is_creds_error_not_crash(tmp_path, stdout):
    # Fails if: a malformed source structure makes parse raise AttributeError / KeyError / TypeError past Creds.get's fallback
    with pytest.raises(CR.CredsError):
        CR.parse(stdout)

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, stdout + "\n", "")
    c = CR.Creds(run=run, path=tmp_path / "c.json", now=lambda: NOW, host="mac")
    assert c.get() == {"claude": {}, "codex": {}, "fetched_at": 0} and "NAS query failed" in c.note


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
    creds, _ = _creds(tmp_path)
    run = CodexRun({"acc-1": codex_ok()})
    att, _ = _codex(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and exe.exists()
    assert sorted(x.name for x in root.iterdir()) == ["mine", "orphan-new", "parent"]
    assert (run.calls[0]["home"] / CX.OWNER_FILE).exists() is False      # this call's dir is still deleted


def test_claude_model_answer_mentioning_auth_failure_is_not_account_failure(tmp_path, monkeypatch):
    # Fails if: a long rc=0 answer (the model analysing SSH logs that contain "Failed to authenticate" / "usage limit ... resets")
    # that merely lacks the required JSON is judged as auth failure / rate limit -> forced refetch, 6h fingerprint cooldown, next account burned, all accounts cooled in one task
    _claude_exe(tmp_path, monkeypatch)
    creds, store = _creds(tmp_path)
    creds.get()
    cool = _cool(tmp_path)
    answer = ("Analysis: sshd log shows 1.2.3.4 repeatedly Failed to authenticate, and a line usage limit reached, resets 3am "
              "appears in the app log. " + "Evidence notes. " * 120)
    seen = []

    def run(argv, **kw):
        seen.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        return subprocess.CompletedProcess(argv, 0, answer, "")
    att = _claude(run, creds, tmp_path, cool).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "failed" and seen == [TOK_A] and len(store.calls) == 1
    assert cool.all() == {}


def test_claude_short_banner_still_rotates_even_with_rc0(tmp_path, monkeypatch):
    # Fails if: while fixing the false positive, the real short rate-limit banner is no longer recognized -> no account switch
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    seen = []

    def run(argv, **kw):
        seen.append(kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"])
        if len(seen) == 1:
            return subprocess.CompletedProcess(argv, 0, "You've hit your session limit · resets 4pm", "")
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"x"}', "")
    att, _ = _claude(run, creds, tmp_path).run(AR.AgentTask(**TASK), cwd=tmp_path)
    assert att.status == "ok" and seen == [TOK_A, TOK_B]


def test_cooldown_set_holds_file_lock_against_concurrent_writers(tmp_path):
    # Fails if: set() read-modify-write is unlocked so concurrent writes clobber each other; or codex was not removed from cooldown.py
    import fcntl
    import threading
    cool = _cool(tmp_path)
    with pytest.raises(ValueError, match="model_accounts"):
        cool.set("codex", "codex", NOW + 60, "rate limited")
    cool.set("agy", "rusty", NOW + 60, "rate limited")
    lock = open(cool.lock_path, "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    t = threading.Thread(target=cool.set, args=("agy", "friday", NOW + 60, "rate limited"))
    t.start()
    t.join(0.3)
    assert t.is_alive() and "agy:friday" not in cool.all()       # waits for the lock, never writes behind its back
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()
    t.join(5)
    assert set(cool.all()) == {"agy:rusty", "agy:friday"}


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
    # Server rejects medium -> thinking off (not sent); accepts -> sent. Fails if: the level is hard-coded without checking caps
    llm, cl = _llm(None, _res(ok=True, text="x"), _res(ok=True, text="y"), efforts=("xhigh",))
    llm.chat([], [], effort="medium")
    llm.chat([], [], effort="xhigh")
    assert [c["thinking"] for c in cl.calls] == [None, "xhigh"]
    llm2, cl2 = _llm(None, _res(ok=True, text="x"), _res(ok=True, text="y"), efforts=("low", "medium", "xhigh"))
    llm2.chat([], [], effort="medium")
    llm2.chat([], [])
    assert [c["thinking"] for c in cl2.calls] == ["medium", None]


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
    creds, _ = _creds(tmp_path)
    run = CodexRun({"acc-1": codex_ok()})
    _codex(run, creds, tmp_path).run(AR.AgentTask(**TASK, images=("/x/a.png", "/x/b.png")), cwd=tmp_path)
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
    creds, _ = _creds(tmp_path)
    run = CodexRun({"acc-1": codex_ok()})
    b = _codex(run, creds, tmp_path)
    b.run(AR.AgentTask(**TASK, tools="read", codex_model="gpt-x", codex_effort="low"), cwd=tmp_path)
    a = run.calls[0]["argv"]
    assert a[a.index("-m") + 1] == "gpt-x" and 'model_reasoning_effort="low"' in a and a[-1] == "-"
    b.run(AR.AgentTask(**TASK, tools="read"), cwd=tmp_path)
    a = run.calls[1]["argv"]
    assert a[a.index("-m") + 1] == "gpt-6-luna" and 'model_reasoning_effort="high"' in a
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


def test_claude_backend_run_passes_effort_to_cli(tmp_path, monkeypatch):
    # Fails if: ClaudeBackend.run drops --effort, or does not clamp max back to high
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"verdict":"real"}', "")
    att, _ = _claude(run, creds, tmp_path).run(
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
