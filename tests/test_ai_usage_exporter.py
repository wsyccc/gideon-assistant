# -*- coding: utf-8 -*-
"""ai_usage_exporter (system metrics + Claude subscription usage for the HA dashboard): external runtime dir and key pure functions."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from gideon.dev import deploy as D

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "ai_usage_exporter"


def load(name, home, monkeypatch, secret_env=None, stale_env=None):
    monkeypatch.setenv("AI_USAGE_HOME", str(home))
    # Point at a nonexistent cache by default: tests must never read the real ~/.config/gideon/ai-usage.env
    monkeypatch.setenv("AI_USAGE_SECRET_ENV", str(secret_env or home / "no-secret-cache.env"))
    for k in ("CLAUDE_STATE_FILE", "CLAUDE_IDENTITY_FILE", "CREDENTIAL_ALERT_STATE_FILE", "AI_USAGE_TEST_KEY",
              "AI_USAGE_TOKEN", "CLAUDE_PUSH_TOKEN", "AI_USAGE_PORT"):
        monkeypatch.delenv(k, raising=False)
    for k, v in (stale_env or {}).items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location(f"_t_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def ex(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("AI_USAGE_TEST_KEY='from-home'\n")
    return load("exporter", tmp_path, monkeypatch)


def test_runtime_home_holds_env_and_state(ex, tmp_path):
    # Fails if: the code looks for .env / data in the code directory (secrets and state would leak into the repo)
    import os
    assert os.environ["AI_USAGE_TEST_KEY"] == "from-home"
    assert ex.STATE_FILE == tmp_path / "data" / "claude_usage.json"


def test_time_helpers(ex):
    assert ex.iso_epoch(ex.epoch_iso(1792254177)) == 1792254177
    assert ex.epoch_iso("bad") is None and ex.iso_epoch(5) is None
    assert ex.parse_reset_epoch("2026-10-17T16:00:00Z") == ex.iso_epoch("2026-10-17T16:00:00+00:00")
    assert ex.parse_reset_epoch(None) is None


def test_normalize_usage_requires_a_window(ex):
    out = ex.normalize_claude_usage("claude", {"five_hour": {"utilization": 42, "resets_at": 1792254177}}, "oauth")
    assert out["rate_limits"]["five_hour"] == {"used_percentage": 42, "resets_at": 1792254177.0}
    with pytest.raises(ValueError):
        ex.normalize_claude_usage("claude", {"other": {}}, "oauth")


def test_trusted_snapshot_rejects_unproven_remote(ex, slots):
    # Fails if: identity-less rusty remote snapshots are accepted, or another account's snapshot is loaded after restart
    ex.claude_identity.clear()
    assert not ex.trusted_snapshot("claude", {"source": "anthropic_oauth_usage_via_rusty"})
    assert ex.trusted_snapshot("claude", {"identity": {"org_uuid": ORG_MAX}})
    assert not ex.trusted_snapshot("claude", {"identity": {"org_uuid": "o2"}})
    assert not ex.trusted_snapshot("claude", {"identity": {"org_uuid": ORG_MAX, "account_uuid": "other-member"}})


def test_restart_keeps_push_after_relogin_with_stale_identity_cache(ex, slots):
    # Fails if: after a dir re-logs in to a new account, the push is stored under the new identity, but on restart
    # load_usage checks against the cached old claude_identity and drops it, leaving the panel empty until the next push
    ex.claude_identity["claude"] = {"org_uuid": "old-org", "account_uuid": "old-acct", "checked_at_epoch": 1.0}
    assert ex.accept_push(_push(ORG_MAX, ACC_MAX, captured=1000.0), now=1000.0)[1]["stored"] == ["claude"]
    ex.claude_usage.clear()
    ex.load_usage()
    assert ex.claude_usage["claude"]["identity"]["account_uuid"] == ACC_MAX


def test_statusline_reads_env_from_runtime_home(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("SOME_NAME=v1\n")
    sl = load("claude_statusline", tmp_path, monkeypatch)
    monkeypatch.delenv("SOME_NAME", raising=False)
    assert sl.env_value("SOME_NAME") == "v1"


# ---------- Both tokens come from the 0600 cache of the ai-usage.env secret ----------
def test_exporter_tokens_come_from_secret_cache_first(tmp_path, monkeypatch):
    # Fails if: the exporter ignores the secret cache (reads only the runtime .env) -> cannot start once the original
    # is retired / rotation has no effect; or stale .env / process env values override the cache
    sec = tmp_path / "ai-usage.env"
    sec.write_text("AI_USAGE_TOKEN=from-cache\nCLAUDE_PUSH_TOKEN=push-cache\n")
    (tmp_path / ".env").write_text("AI_USAGE_PORT=9999\nAI_USAGE_TOKEN=stale\n")
    # A stale token left in the process environment (e.g. pm2 env) must not override the cache either
    mod = load("exporter", tmp_path, monkeypatch, secret_env=sec, stale_env={"AI_USAGE_TOKEN": "stale-env"})
    assert mod.READ_TOKEN == "from-cache" and mod.PUSH_TOKEN == "push-cache" and mod.PORT == 9999


def test_statusline_push_token_from_secret_cache(tmp_path, monkeypatch):
    # Fails if: the statusline reads only the runtime .env -> pushes get 401 after the token moves; or stale .env / process env values override the cache
    sec = tmp_path / "ai-usage.env"
    sec.write_text("CLAUDE_PUSH_TOKEN=push-cache\n")
    (tmp_path / ".env").write_text("CLAUDE_PUSH_TOKEN=stale\nSOME_NAME=v1\n")
    sl = load("claude_statusline", tmp_path, monkeypatch, secret_env=sec, stale_env={"CLAUDE_PUSH_TOKEN": "stale-env"})
    monkeypatch.delenv("SOME_NAME", raising=False)
    assert sl.env_value("CLAUDE_PUSH_TOKEN") == "push-cache"
    assert sl.env_value("SOME_NAME") == "v1"


def test_statusline_and_exporter_parse_cache_the_same_way(tmp_path, monkeypatch):
    # Fails if: the two sides parse the cache differently (duplicate keys: first vs last; empty value: empty vs fall back
    # to the old token) -> during rotation one side uses the new value and the other the old, pushes get 401
    sec = tmp_path / "ai-usage.env"
    sec.write_text("CLAUDE_PUSH_TOKEN=old\nCLAUDE_PUSH_TOKEN='new'\nAI_USAGE_TOKEN=\n")
    ex = load("exporter", tmp_path, monkeypatch, secret_env=sec, stale_env={"AI_USAGE_TOKEN": "stale-env"})
    sl = load("claude_statusline", tmp_path, monkeypatch, secret_env=sec, stale_env={"AI_USAGE_TOKEN": "stale-env"})
    assert ex.PUSH_TOKEN == sl.env_value("CLAUDE_PUSH_TOKEN") == "new"
    assert ex.READ_TOKEN == sl.env_value("AI_USAGE_TOKEN") == ""
    # No cache, duplicate .env keys: the exporter's setdefault takes the first, so the statusline must too
    sec.unlink()
    (tmp_path / ".env").write_text("CLAUDE_PUSH_TOKEN=first\nCLAUDE_PUSH_TOKEN=second\n")
    ex = load("exporter", tmp_path, monkeypatch, secret_env=sec)
    sl = load("claude_statusline", tmp_path, monkeypatch, secret_env=sec)
    assert ex.PUSH_TOKEN == sl.env_value("CLAUDE_PUSH_TOKEN") == "first"


def test_ai_usage_env_is_known_secret():
    # Fails if: not registered in KNOWN -> `secret refresh` does not rebuild the cache and the exporter cannot start on other machines / after reinstall
    from gideon import secretstore as SS
    assert SS.KNOWN["ai-usage.env"] == "~/.config/gideon/ai-usage.env"
    assert "~/.config/gideon/ai-usage.env" in (SVC / "exporter.py").read_text()


def test_registered_as_pm2_on_server():
    sv = {s.id: s for s in D.load_services(ROOT)}["ai-usage-exporter"]
    assert sv.kind == "pm2" and sv.host == "server" and sv.script == "services/ai_usage_exporter/exporter.py"


class _R:
    def __init__(self, c):
        self.current = c


def test_cpu_temp_server_max_of_coretemp(ex, monkeypatch):
    monkeypatch.setattr(ex.psutil, "sensors_temperatures", lambda: {"coretemp": [_R(50.0), _R(57.5)]}, raising=False)
    assert ex.local_cpu_temp() == {"cpu_temp_c": 57.5, "cpu_temp_error": None}


def test_cpu_temp_unreadable_is_null_not_zero(ex, monkeypatch):
    monkeypatch.setattr(ex.psutil, "sensors_temperatures", lambda: {}, raising=False)
    assert ex.local_cpu_temp() == {"cpu_temp_c": None, "cpu_temp_error": "no_coretemp_sensor"}
    assert ex.cpu_temp_fields(0.0, None)["cpu_temp_c"] is None


def _fake_run(stdout):
    def run(*a, **k):
        class P:
            pass
        p = P()
        p.stdout = stdout
        return p
    return run


BASE = "CPU 5.0% 10.0% 85.0%\nMEM_USED_BYTES 8000000000\nMEM_TOTAL_BYTES 16000000000\nDISK_KB 100 50\nHOST rusty\n"


def test_rusty_temp_ok_missing_and_ssh_failure(ex, monkeypatch):
    monkeypatch.setattr(ex.subprocess, "run", _fake_run(BASE + "CPU_TEMP 44.26\n"))
    got = ex.remote_metrics(None)
    assert got["cpu_temp_c"] == 44.3 and got["cpu_temp_error"] is None
    monkeypatch.setattr(ex.subprocess, "run", _fake_run(BASE + "CPU_TEMP_ERR macmon_not_installed\n"))
    got = ex.remote_metrics(None)
    assert got["cpu_temp_c"] is None and got["cpu_temp_error"] == "macmon_not_installed" and got["available"]

    def boom(*a, **k):
        raise ex.subprocess.SubprocessError("ssh down")
    monkeypatch.setattr(ex.subprocess, "run", boom)
    got = ex.remote_metrics({"cpu_percent": 3})
    assert got["available"] is False and got["cpu_temp_c"] is None and got["cpu_temp_error"] == "ssh_failed"


def test_gpu_fields_parse_missing_and_ssh_failure(ex, monkeypatch):
    out = BASE + "CPU_TEMP 71.4\nGPU_TEMP 89.26\nGPU_POWER 32.88\nGPU_RATIO 0.973\n"
    monkeypatch.setattr(ex.subprocess, "run", _fake_run(out))
    got = ex.remote_metrics(None)
    assert got["gpu_percent"] == 97.3 and got["gpu_temp_c"] == 89.3 and got["gpu_power_w"] == 32.88
    assert got["gpu_error"] is None
    monkeypatch.setattr(ex.subprocess, "run", _fake_run(BASE + "CPU_TEMP_ERR macmon_not_installed\n"))
    got = ex.remote_metrics(None)
    assert got["gpu_percent"] is None and got["gpu_temp_c"] is None and got["gpu_power_w"] is None
    assert got["gpu_error"] == "macmon_not_installed"
    monkeypatch.setattr(ex.subprocess, "run", _fake_run(BASE + "CPU_TEMP 50\nGPU_TEMP \nGPU_POWER \nGPU_RATIO \n"))
    assert ex.remote_metrics(None)["gpu_percent"] is None

    def boom(*a, **k):
        raise ex.subprocess.SubprocessError("ssh down")
    monkeypatch.setattr(ex.subprocess, "run", boom)
    got = ex.remote_metrics({"gpu_percent": 5.0})
    assert got["gpu_percent"] is None and got["gpu_error"] == "ssh_failed"


def test_remote_hosts_from_machines_registry(ex):
    hosts = ex.remote_hosts()
    assert set(hosts) == {"rusty", "friday"} and hosts["friday"] == "friday"
    assert set(ex.metrics) == {"ubuntu", "rusty", "friday"}


def test_friday_offline_is_null_with_error_and_others_unaffected(ex, monkeypatch):
    seen = []

    def run(args, **k):
        seen.append(args[-2])
        if args[-2] == "friday":
            raise ex.subprocess.SubprocessError("ssh down")
        return _fake_run(BASE + "CPU_TEMP 40.0\n")(args)
    monkeypatch.setattr(ex.subprocess, "run", run)
    monkeypatch.setattr(ex.time, "sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt))
    monkeypatch.setattr(ex, "local_metrics", lambda: {"host": "u", "available": True})
    monkeypatch.setattr(ex.psutil, "cpu_percent", lambda **k: 0)
    with pytest.raises(KeyboardInterrupt):
        ex.poll_metrics()
    assert set(seen) == set(ex.REMOTE_HOSTS.values())
    fr, ru = ex.metrics["friday"], ex.metrics["rusty"]
    assert fr["available"] is False and fr["cpu_temp_c"] is None and fr["error"]
    assert ru["available"] is True and ru["cpu_temp_c"] == 40.0


def test_no_login_token_never_falls_back_to_dev_harness_oauth_token(ex, tmp_path, monkeypatch):
    # Fails if: it falls back to ~/.<account>/.oauth-token (a dev-harness file); without an access token it must skip — never use that file, never refresh
    (tmp_path / ".oauth-token").write_text("sk-should-not-be-used\n")
    (tmp_path / ".credentials.json").write_text('{"claudeAiOauth": {"refreshToken": "r"}}')
    with pytest.raises(ex.TokenUnavailable):
        ex.get_access_token(tmp_path)


# ---------- Statusline pushes are primary; the exporter never refreshes tokens or nags for login ----------
ORG_MAX, ACC_MAX = "e819822e-max", "2a40806a-acct"
ORG_TEAM, ACC_TEAM = "b5c16898-team", "36e44159-acct"


def _login(config, email, org, acc):
    config.mkdir(parents=True, exist_ok=True)
    (config / ".claude.json").write_text(json.dumps({"oauthAccount": {
        "emailAddress": email, "organizationUuid": org, "accountUuid": acc, "organizationType": "t"}}))


@pytest.fixture
def slots(ex, tmp_path, monkeypatch):
    """server's two config dirs: claude = personal Max, claude_all = team (matches the real setup)."""
    dirs = {"claude": tmp_path / "cfg_claude", "claude_all": tmp_path / "cfg_claude_all"}
    _login(dirs["claude"], "alex2@example.com", ORG_MAX, ACC_MAX)
    _login(dirs["claude_all"], "alex@work.example", ORG_TEAM, ACC_TEAM)
    monkeypatch.setattr(ex, "CLAUDE_CONFIGS", dirs)
    ex.claude_usage.clear()
    ex.claude_identity.clear()
    ex.claude_push.clear()
    return dirs


def _push(org, acc, five=42.0, captured=1000.0, host="mac", hint="claude", **extra):
    payload = {"pusher_version": "2026-11-20.1", "host": host, "config_dir": "~/.claude", "account_hint": hint,
               "captured_at_epoch": captured, "identity": {"org_uuid": org, "account_uuid": acc, "email": "e"},
               "rate_limits": {"five_hour": {"used_percentage": five, "resets_at": 1795000000},
                               "seven_day": {"used_percentage": 10, "resets_at": 1795500000}}}
    payload.update(extra)
    return payload


def test_push_routed_by_identity_not_dir_name(ex, slots):
    # Fails if: accounts are assigned by account_hint / dir name — a mislabelled `claude` statusline in ~/.claude_all once put team numbers on the personal panel
    code, body = ex.accept_push(_push(ORG_TEAM, ACC_TEAM, hint="claude"), now=1000.0)
    assert code == 200 and body["stored"] == ["claude_all"]
    assert "claude" not in ex.claude_usage
    stored = ex.claude_usage["claude_all"]
    assert stored["source_host"] == "mac" and stored["source_kind"] == "statusline"
    assert stored["rate_limits"]["five_hour"]["used_percentage"] == 42.0
    assert stored["identity"]["org_uuid"] == ORG_TEAM


def test_push_unknown_or_other_member_rejected(ex, slots):
    # Fails if: another account's numbers (or another member of the same team org) are accepted and shown
    assert ex.accept_push(_push("someone-else", "a"), now=1000.0)[0] == 409
    assert ex.accept_push(_push(ORG_TEAM, "another-member"), now=1000.0)[0] == 409
    assert ex.claude_usage == {}
    assert "is not a panel account" in ex.claude_push["mac:~/.claude"]["result"]


def test_push_without_identity_rejected_and_unprovable_recorded(ex, slots):
    # Fails if: legacy (identity-less) pushes are accepted; unprovable reports leave no diagnostic
    legacy = {"account": "claude", "captured_at_epoch": 1000.0,
              "rate_limits": {"five_hour": {"used_percentage": 5, "resets_at": 1}}}
    assert ex.accept_push(legacy, now=1000.0)[0] == 400
    code, body = ex.accept_push({"host": "rusty", "config_dir": "~/.claude", "identity_error": "auth_env:CLAUDE_CODE_OAUTH_TOKEN",
                                 "pusher_version": "old"}, now=1000.0)
    assert code == 200 and body["stored"] == [] and ex.claude_usage == {}
    diag = ex.claude_push["rusty:~/.claude"]
    assert "identity unprovable" in diag["result"] and diag["pusher_outdated"] is True


def test_push_requires_account_uuid_both_sides(ex, slots):
    # Fails if: with no account_uuid it accepts on org_uuid alone (another member of the same team org could write to the panel)
    assert ex.accept_push(_push(ORG_TEAM, None), now=1000.0)[0] == 409
    _login(slots["claude_all"], "alex@work.example", ORG_TEAM, None)
    assert ex.accept_push(_push(ORG_TEAM, ACC_TEAM), now=1000.0)[0] == 409
    assert ex.claude_usage == {}


def test_single_window_push_keeps_other_window(ex, slots):
    # Fails if: a single-window push overwrites the whole snapshot and the other window is lost / HA templates miss the field
    ex.accept_push(_push(ORG_MAX, ACC_MAX, five=30.0, captured=1000.0), now=1000.0)
    only_five = _push(ORG_MAX, ACC_MAX, five=35.0, captured=1100.0)
    del only_five["rate_limits"]["seven_day"]
    assert ex.accept_push(only_five, now=1100.0)[1]["stored"] == ["claude"]
    limits = ex.claude_usage["claude"]["rate_limits"]
    assert limits["five_hour"]["used_percentage"] == 35.0 and limits["seven_day"]["used_percentage"] == 10


def test_snapshot_fills_missing_window_with_null(ex, slots):
    # Fails if: /status omits a window key missing from the snapshot, breaking HA path-based templates
    ex.claude_usage["claude"] = {"source": "statusline", "source_kind": "statusline", "source_host": "mac",
                                 "captured_at_epoch": ex.time.time(),
                                 "rate_limits": {"seven_day": {"used_percentage": 5.0, "resets_at": 9e12}}}
    five = ex.public_snapshot()["claude"]["claude"]["rate_limits"]["five_hour"]
    assert five["used_percentage"] is None and "resets_at_iso" in five


def test_push_newest_wins_and_future_clock_clamped(ex, slots):
    # Fails if: a late older push overwrites newer data, or a pusher with a fast clock blocks all later real data
    ex.accept_push(_push(ORG_MAX, ACC_MAX, five=50.0, captured=2000.0), now=2000.0)
    assert ex.accept_push(_push(ORG_MAX, ACC_MAX, five=40.0, captured=1500.0), now=2001.0)[1]["stored"] == []
    assert ex.claude_usage["claude"]["rate_limits"]["five_hour"]["used_percentage"] == 50.0
    ex.accept_push(_push(ORG_MAX, ACC_MAX, five=60.0, captured=99999.0), now=2002.0)
    assert ex.claude_usage["claude"]["captured_at_epoch"] == 2002.0
    assert ex.accept_push(_push(ORG_MAX, ACC_MAX, five=61.0, captured=2003.0), now=2003.0)[1]["stored"] == ["claude"]


def test_expired_token_is_never_refreshed(ex, tmp_path, monkeypatch):
    # Fails if: the exporter refreshes tokens itself (races the CLI over refresh-token rotation; refresh endpoint 429s -> periodic re-login nags)
    creds = tmp_path / ".credentials.json"
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 1000,
                                                    "scopes": ["user:profile"]}}))
    before = creds.read_bytes()
    monkeypatch.setattr(ex.urllib.request, "urlopen", lambda *a, **k: pytest.fail("network call"))
    with pytest.raises(ex.TokenUnavailable):
        ex.get_access_token(tmp_path)
    assert creds.read_bytes() == before
    for name in ("refresh_oauth", "CLAUDE_TOKEN_URL", "CLAUDE_OAUTH_CLIENT_ID"):
        assert not hasattr(ex, name)
    assert "/v1/oauth/token" not in (SVC / "exporter.py").read_text()


def test_valid_token_is_used_as_is(ex, tmp_path):
    # Fails if: a valid token is not used either (supplementary source broken)
    (tmp_path / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok", "expiresAt": 9e12}}))
    assert ex.get_access_token(tmp_path) == "tok"


def test_no_login_alerts_anywhere(ex):
    # Fails if: a "please re-login" push / alert thread comes back, or `claude auth login` is coded as a recovery step
    src = (SVC / "exporter.py").read_text()
    for name in ("poll_credential_alerts", "notify_owner", "load_alert_state"):
        assert not hasattr(ex, name)
    assert "notifyclient" not in src and "auth login" not in src and "needs_login" not in src


def test_oauth_usage_supplement_removed_and_board_exposed(ex, slots, monkeypatch):
    # Fails if: the removed OAuth supplementary functions come back, or /status lacks model_accounts / the reserve-line note / credit_est.lots
    for gone in ("poll_claude_usage", "fetch_claude_usage", "fetch_remote_claude_usage", "credential_health"):
        assert not hasattr(ex, gone), f"{gone} should have been removed from the exporter"
    fake_board = {
        "generated_at": 1_800_000_000.0,
        "collectors": {"server:claude-probe": {"ok": True, "last_run_at": 1_799_999_950.0}},
        "accounts": {
            "claude:claude": {
                "windows": {
                    "5h": {"used_pct": 12.0, "resets_at": 1_800_010_000.0, "captured_at": 1_799_999_950.0, "source": "C2"},
                    "7d": {"used_pct": 92.0, "resets_at": 1_800_500_000.0, "captured_at": 1_799_999_950.0, "source": "C2",
                           "reserved": True, "reserve_pct": 90.0},
                },
                "reserve": {"lines": {"7d": 90.0}, "reserved": True, "windows": ["7d"]},
                "limits": [],
                "credits": [],
            },
            "claude:claude_all": {
                "windows": {
                    "5h": {"used_pct": 5.0, "resets_at": 1_800_010_000.0, "captured_at": 1_799_999_950.0, "source": "C2"},
                    "7d": {"used_pct": 40.0, "resets_at": 1_800_500_000.0, "captured_at": 1_799_999_950.0, "source": "C2"},
                },
                "limits": [],
                "credits": [],
            },
            "claude-api:claude": {
                "windows": {},
                "limits": [],
                "credits": [],
                "credit_est": {
                    "tier": "paid", "promote": False, "usable": True, "reason": "ok",
                    "lots": [{"lot": "monthly-200", "kind": "grant", "currency": "USD", "face": 200.0,
                              "used": 12.5, "remaining": 187.5, "remaining_basis": "reported",
                              "source": "console", "reported_at": 1_799_990_000.0,
                              "expires_at": 1_802_000_000.0, "next_grant_at": 1_802_000_000.0}],
                },
            },
        },
    }
    calls = []
    monkeypatch.setattr(ex, "fetch_model_accounts_board", lambda: calls.append(1) or fake_board)
    t = [100.0]
    monkeypatch.setattr(ex.time, "monotonic", lambda: t[0])
    ex._board_cache.update(at=0.0, data=None)
    snap = ex.public_snapshot()
    assert snap["model_accounts"] == fake_board
    # 5 s cache: a second read within the window does not hit the DB; it re-queries after 5 s
    ex.public_snapshot()
    assert len(calls) == 1
    t[0] += ex.BOARD_CACHE_TTL_S + 0.1
    ex.public_snapshot()
    assert len(calls) == 2
    # Transitional legacy-key mapping; the reserve line shows "到保留线(留给 owner)" (reserved for owner), never "用尽" (exhausted)
    c_main = snap["claude"]["claude"]
    assert c_main["rate_limits"]["seven_day"]["used_percentage"] == 92.0
    assert c_main["rate_limits"]["seven_day"]["reserved"] is True
    assert c_main["reserved"] is True and "到保留线" in c_main["data_note"] and "用尽" not in c_main["data_note"]
    assert snap["claude"]["claude_all"]["rate_limits"]["seven_day"]["used_percentage"] == 40.0
    assert snap["credit_lots"]["claude-api:claude"][0]["face"] == 200.0
    assert snap["credit_lots"]["claude-api:claude"][0]["remaining"] == 187.5
    assert "claude_credentials" not in snap


def test_snapshot_notes_source_age_and_reset(ex, slots, monkeypatch):
    # Expected data_note strings are the Chinese dashboard text the family reads (Chinese by design).
    # Fails if: the panel omits source host and age; a reset window still shows the old percentage; long silence shows an error instead of "no new data"
    now = 1_800_000_000.0
    monkeypatch.setattr(ex.time, "time", lambda: now)
    ex.claude_usage["claude"] = {"source": "statusline", "source_kind": "statusline", "source_host": "mac",
                                 "captured_at_epoch": now - 12 * 60, "identity": {"email": "alex2@example.com"},
                                 "rate_limits": {"five_hour": {"used_percentage": 80.0, "resets_at": now - 1},
                                                 "seven_day": {"used_percentage": 30.0, "resets_at": now + 86400}}}
    snap = ex.public_snapshot()
    claude = snap["claude"]["claude"]
    assert claude["data_note"] == "来自 mac · 12 分钟前" and claude["account_email"] == "alex2@example.com"
    five = claude["rate_limits"]["five_hour"]
    assert five["used_percentage"] is None and five["window_reset"] and five["used_percentage_before_reset"] == 80.0
    assert claude["rate_limits"]["seven_day"]["used_percentage"] == 30.0
    assert snap["claude"]["claude_all"]["data_note"] == ex.NO_DATA_NOTE
    assert "credentials_need_login" not in snap
    ex.claude_usage["claude"]["captured_at_epoch"] = now - 3 * 86400
    assert ex.public_snapshot()["claude"]["claude"]["data_note"] == "来自 mac · 3 天前,之后没有新会话数据"


def test_snapshot_origin_for_oauth_and_legacy(ex):
    # Fails if: usage-endpoint / legacy snapshots cannot state their source
    assert ex.snapshot_origin({"source": "anthropic_oauth_usage_local"}) == (ex.HOST_LABEL, "oauth_usage")
    assert ex.snapshot_origin({"source": "anthropic_oauth_usage_via_rusty"}) == ("rusty", "oauth_usage")
    assert ex.snapshot_origin({"source": "Rustys-Mac-mini.local"}) == ("Rustys-Mac-mini", "statusline")
    note = ex.data_note({"source": "anthropic_oauth_usage_local", "captured_at_epoch": 100.0}, 160.0)
    assert note == f"来自 {ex.HOST_LABEL} 用量接口 · 刚刚"
    assert ex.age_text(3 * 3600) == "3 小时前"


def test_status_keeps_push_fallback_when_board_unavailable(ex, slots, monkeypatch):
    # Fails if: a temporarily unreachable board makes /status 500 or wipes existing statusline pushes
    now = 1_794_000_000.0
    monkeypatch.setattr(ex.time, "time", lambda: now)
    monkeypatch.setattr(ex, "fetch_model_accounts_board", lambda: (_ for _ in ()).throw(RuntimeError("pg down")))
    ex._board_cache.update(at=0.0, data=None)
    ex.accept_push(_push(ORG_MAX, ACC_MAX, five=22.0, captured=now), now=now)
    snap = ex.public_snapshot()
    assert "error" in snap["model_accounts"] and snap["claude"]["claude"]["rate_limits"]["five_hour"]["used_percentage"] == 22.0


def test_http_push_end_to_end_with_real_pusher(ex, slots, tmp_path, monkeypatch):
    # Fails if: pusher and exporter disagree on the contract (field names / auth header / reject codes), so real pushes never reach the panel
    import threading
    from http.server import ThreadingHTTPServer
    sec = tmp_path / "push.env"
    sec.write_text("CLAUDE_PUSH_TOKEN=push-secret\n")
    monkeypatch.setattr(ex.pusher, "SECRET_ENV", sec)
    monkeypatch.setattr(ex, "PUSH_TOKEN", "push-secret")
    server = ThreadingHTTPServer(("127.0.0.1", 0), ex.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/claude"
    try:
        good = _push(ORG_TEAM, ACC_TEAM, captured=ex.time.time())
        assert ex.pusher.ship_local(good, url=url)[0] == "ok"
        assert ex.claude_usage["claude_all"]["source_host"] == "mac"
        assert ex.pusher.ship_local(_push("nobody", "x", captured=ex.time.time()), url=url)[0] == "rejected"
        sec.write_text("CLAUDE_PUSH_TOKEN=wrong\n")
        assert ex.pusher.ship_local(good, url=url)[0] == "failed"   # 401 = auth problem: back off and retry, not a rejection
    finally:
        server.shutdown()
        server.server_close()


def test_remote_storage_uses_data_volume_replay(ex, monkeypatch):
    # Replays real `df /System/Volumes/Data` output; fails if switched back to the old metric or to the Use% column
    for total, avail, want in ((239362496, 66419804, 72.3), (460 * 1024**2, 61 * 1024**2, 86.7)):
        out = BASE.replace("DISK_KB 100 50", f"DISK_KB {total} {avail}")
        monkeypatch.setattr(ex.subprocess, "run", _fake_run(out + "CPU_TEMP 40\n"))
        assert ex.remote_metrics(None)["storage_percent"] == want


def test_remote_command_measures_data_volume(ex):
    assert "df -k /System/Volumes/Data" in ex.REMOTE_COMMAND


def test_slot_identity_default_dir_reads_home_claude_json(ex, slots, tmp_path, monkeypatch):
    # Fails if: when the default ~/.claude login is only in ~/.claude.json the exporter cannot recognize it and rejects
    # with 409 an account the pusher recognizes; or it still accepts when the two identity files disagree
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setitem(ex.CLAUDE_CONFIGS, "claude", home / ".claude")
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": ORG_MAX, "accountUuid": ACC_MAX}}))
    assert ex.accept_push(_push(ORG_MAX, ACC_MAX), now=1000.0)[1]["stored"] == ["claude"]
    _login(home / ".claude", "other@x", ORG_TEAM, "someone-else")
    ex.claude_identity["claude"] = {"org_uuid": ORG_MAX, "account_uuid": ACC_MAX}
    assert ex.accept_push(_push(ORG_MAX, ACC_MAX, captured=1001.0), now=1001.0)[0] == 409


def test_single_window_push_after_relogin_drops_old_window(ex, slots):
    # Fails if: after a dir switches accounts, a single-window push inherits the previous account's other window
    ex.claude_usage["claude"] = {"captured_at_epoch": 500.0, "identity": {"org_uuid": "old-org", "account_uuid": "old"},
                                 "rate_limits": {"seven_day": {"used_percentage": 99.0, "resets_at": 9e12}}}
    only_five = _push(ORG_MAX, ACC_MAX, five=35.0, captured=1000.0)
    del only_five["rate_limits"]["seven_day"]
    ex.accept_push(only_five, now=1000.0)
    assert "seven_day" not in ex.claude_usage["claude"]["rate_limits"]


def test_non_finite_push_never_breaks_status(ex, slots):
    # Fails if: a push with resets_at = 1e999 (parsed as inf) is stored and /status epoch_iso raises OverflowError,
    # breaking the status endpoint; or captured_at_epoch = NaN is accepted (breaking all later freshness comparisons)
    payload = json.loads(json.dumps(_push(ORG_MAX, ACC_MAX)).replace("1795000000", "1e999"))
    assert ex.accept_push(payload, now=1000.0)[1]["stored"] == ["claude"]
    assert ex.claude_usage["claude"]["rate_limits"]["five_hour"]["resets_at"] is None
    snap = ex.public_snapshot()
    json.dumps(snap, allow_nan=False)                                   # HA receives valid JSON
    nan = json.loads(json.dumps(_push(ORG_MAX, ACC_MAX, captured=2000.0)).replace("2000.0", "NaN"))
    assert ex.accept_push(nan, now=2000.0)[0] == 400
    assert ex.claude_usage["claude"]["captured_at_epoch"] == 1000.0
    assert ex.epoch_iso(float("inf")) is None


def test_persisted_non_finite_snapshot_is_cleaned_on_load(ex, slots):
    # Fails if: bad data persisted before the fix is reloaded as-is on restart, still breaking /status
    ex.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    ex.STATE_FILE.write_text(
        '{"claude": {"source": "statusline", "source_kind": "statusline", "source_host": "mac",'
        ' "captured_at_epoch": 1000.0, "rate_limits": {"five_hour": {"used_percentage": 5, "resets_at": Infinity},'
        ' "seven_day": {"used_percentage": NaN, "resets_at": 1795500000}}},'
        ' "claude_all": {"source": "statusline", "captured_at_epoch": NaN, "rate_limits": {}}}')
    ex.load_usage()
    assert set(ex.claude_usage) == {"claude"}
    limits = ex.claude_usage["claude"]["rate_limits"]
    assert limits["five_hour"] == {"used_percentage": 5.0, "resets_at": None}
    assert limits["seven_day"] == {"used_percentage": None, "resets_at": 1795500000.0}
    json.dumps(ex.public_snapshot(), allow_nan=False)


def test_window_left_out_keeps_its_own_capture_time(ex, slots, monkeypatch):
    # Fails if: a 5-hour-only push stamps the whole snapshot's capture time / source, so the inherited old 7-day value
    # looks fresh; and a later 7-day update from another machine (older overall but newer for that window) is rejected
    ex.accept_push(_push(ORG_MAX, ACC_MAX, five=30.0, captured=1000.0, host="server"), now=1000.0)
    only_five = _push(ORG_MAX, ACC_MAX, five=35.0, captured=5000.0, host="mac")
    del only_five["rate_limits"]["seven_day"]
    ex.accept_push(only_five, now=5000.0)
    limits = ex.claude_usage["claude"]["rate_limits"]
    assert limits["seven_day"]["captured_at_epoch"] == 1000.0 and limits["seven_day"]["source_host"] == "server"
    assert limits["five_hour"]["captured_at_epoch"] == 5000.0 and ex.claude_usage["claude"]["source_host"] == "mac"
    note = ex.data_note(ex.claude_usage["claude"], 5060.0)
    assert note.startswith("来自 mac · 刚刚") and "(7 天窗口 来自 server · 1 小时前)" in note
    only_seven = _push(ORG_MAX, ACC_MAX, captured=3000.0, host="rusty")
    del only_seven["rate_limits"]["five_hour"]
    only_seven["rate_limits"]["seven_day"]["used_percentage"] = 44.0
    assert ex.accept_push(only_seven, now=5001.0)[1]["stored"] == ["claude"]   # newer for this window: accepted
    limits = ex.claude_usage["claude"]["rate_limits"]
    assert limits["seven_day"]["used_percentage"] == 44.0 and limits["five_hour"]["used_percentage"] == 35.0
    assert ex.claude_usage["claude"]["captured_at_epoch"] == 5000.0 and ex.claude_usage["claude"]["source_host"] == "mac"
    assert ex.claude_usage["claude"]["received_at_epoch"] == 5000.0   # other snapshot-level fields still come from the latest push (mac)
    stale = _push(ORG_MAX, ACC_MAX, five=1.0, captured=2000.0)
    assert ex.accept_push(stale, now=5002.0)[1]["stored"] == []                # both windows are newer: rejected


# ---------- Store gate: check org_uuid + account_uuid against the slot's current login ----------
OTHER_MEMBER = "9f0c1d2e-other-member"


def _api_snapshot(ex, account, org, acc, five=88.0, captured=2000.0, host="rusty"):
    snap = ex.normalize_claude_usage(account, {"five_hour": {"utilization": five, "resets_at": 1795000000}},
                                     "anthropic_oauth_usage_via_rusty", captured_at=captured)
    snap.update({"source_host": host, "source_kind": "oauth_usage",
                 "identity": {"org_uuid": org, "account_uuid": acc, "email": "teammate@work.example"}})
    return snap


def test_store_snapshot_refuses_identity_not_in_slot(ex, slots):
    # Fails if: store_snapshot itself does not gate, so any path that forgets to check lets another login write; or it accepts when slot identity is unprovable
    ex.accept_push(_push(ORG_TEAM, ACC_TEAM, five=42.0, captured=1000.0), now=1000.0)
    with ex.state_lock, pytest.raises(ex.IdentityMismatch):
        ex.store_snapshot("claude_all", _api_snapshot(ex, "claude_all", ORG_TEAM, OTHER_MEMBER, captured=5000.0))
    (slots["claude_all"] / ".claude.json").unlink()
    ex.claude_identity.clear()
    with ex.state_lock, pytest.raises(ex.IdentityMismatch):
        ex.store_snapshot("claude_all", _api_snapshot(ex, "claude_all", ORG_TEAM, ACC_TEAM, captured=5000.0))
    assert ex.claude_usage["claude_all"]["rate_limits"]["five_hour"]["used_percentage"] == 42.0


def test_previous_login_snapshot_never_blocks_current_login(ex, slots):
    # Fails if: while the slot still holds the previous login's (newer-timestamped) snapshot, current-login numbers are rejected as "older" and the panel keeps showing the previous account
    ex.claude_usage["claude_all"] = {"captured_at_epoch": 9000.0, "source_kind": "statusline", "source_host": "mac",
                                     "identity": {"org_uuid": ORG_TEAM, "account_uuid": OTHER_MEMBER},
                                     "rate_limits": {"five_hour": {"used_percentage": 99.0, "resets_at": 9e12}}}
    assert ex.accept_push(_push(ORG_TEAM, ACC_TEAM, five=42.0, captured=1000.0), now=1000.0)[1]["stored"] == ["claude_all"]
    assert ex.claude_usage["claude_all"]["identity"]["account_uuid"] == ACC_TEAM
    assert ex.claude_usage["claude_all"]["rate_limits"]["five_hour"]["used_percentage"] == 42.0


def test_push_survives_relogin_between_routing_and_store(ex, slots, monkeypatch):
    # Fails if: the dir re-logs in as someone else between routing and storing and store_snapshot's rejection surfaces
    # as HTTP 500; or the response is 200 (sender records it as sent) instead of a rejection
    answers = iter([{"org_uuid": ORG_TEAM, "account_uuid": ACC_TEAM}])
    real = ex.slot_identity
    monkeypatch.setattr(ex, "slot_identity", lambda account: next(answers, None) if account == "claude_all"
                        else real(account))
    code, body = ex.accept_push(_push(ORG_TEAM, ACC_TEAM, captured=1000.0), now=1000.0)
    assert code == 409 and body["error"] == "identity_mismatch" and "claude_all" not in ex.claude_usage
    assert "re-logged" in ex.claude_push["mac:~/.claude"]["result"]



def _creds(config, token):
    (config / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": token, "expiresAt": 9e15, "scopes": ["user:profile"]}}))


def _profiles(ex, monkeypatch, by_token):
    asked = []

    def http_json(request, timeout=10):
        token = request.get_header("Authorization").split(" ", 1)[1]
        asked.append(token)
        if token not in by_token:
            raise ex.urllib.error.HTTPError(request.full_url, 429, "rate limited", {}, None)
        org, acc = by_token[token]
        return {"account": {"uuid": acc, "email": f"{acc}@x"}, "organization": {"uuid": org}}
    monkeypatch.setattr(ex, "http_json", http_json)
    return asked


def test_token_identity_is_cached_by_token_without_raw_token(ex, slots, monkeypatch):
    team = slots["claude_all"]
    _creds(team, "tok-b")
    asked = _profiles(ex, monkeypatch, {"tok-b": (ORG_TEAM, OTHER_MEMBER)})
    got = ex.token_identity("claude_all", team, "tok-b")
    assert got["account_uuid"] == OTHER_MEMBER
    ex.token_identity("claude_all", team, "tok-b")
    assert asked == ["tok-b"]
    assert "tok-b" not in ex.IDENTITY_FILE.read_text()


def test_org_only_login_file_completed_by_token_profile(ex, slots, monkeypatch):
    # Fails if: with an org_uuid-only login file the slot keeps that incomplete record and rejects everything even after the
    # profile returned a full identity; or records from another org / another token are used to fill it in
    team = slots["claude_all"]
    _login(team, "alex@work.example", ORG_TEAM, None)
    _creds(team, "tok-a")
    ex.claude_identity["claude_all"] = {"org_uuid": ORG_TEAM, "account_uuid": ACC_TEAM, "email": "alex@work.example",
                                        "token_fp": ex.token_fingerprint("tok-a")}
    assert ex.accept_push(_push(ORG_TEAM, ACC_TEAM), now=1000.0)[1]["stored"] == ["claude_all"]
    # File names member A's email but the token belongs to member B of the same org -> unprovable; B's numbers never enter A's slot
    ex.claude_identity["claude_all"].update(account_uuid=OTHER_MEMBER, email="teammate@work.example")
    assert ex.accept_push(_push(ORG_TEAM, OTHER_MEMBER, captured=1000.5), now=1000.5)[0] == 409
    ex.claude_identity["claude_all"].update(account_uuid=ACC_TEAM, email="alex@work.example")
    ex.claude_identity["claude_all"]["org_uuid"] = "another-org"      # token profile conflicts with the login file's org
    assert ex.accept_push(_push("another-org", ACC_TEAM, captured=1001.0), now=1001.0)[0] == 409
    ex.claude_identity["claude_all"].update(org_uuid=ORG_TEAM, token_fp=ex.token_fingerprint("tok-old"))
    assert ex.accept_push(_push(ORG_TEAM, ACC_TEAM, captured=1002.0), now=1002.0)[0] == 409


def test_default_dir_identity_files_disagree_is_unprovable(ex, slots, tmp_path, monkeypatch):
    # Fails if: offline_identity for the default dir reads only ~/.claude/.claude.json — when the two identity files name
    # different members of one team it overwrites the cache with the latter; an account switch recorded only in ~/.claude.json is missed
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setitem(ex.CLAUDE_CONFIGS, "claude", home / ".claude")
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": ORG_MAX, "accountUuid": ACC_MAX}}))
    _login(home / ".claude", "x@y", ORG_MAX, OTHER_MEMBER)
    assert ex.offline_identity(home / ".claude") is None and ex.slot_identity("claude") is None
    ex.claude_identity["claude"] = {"org_uuid": ORG_MAX, "account_uuid": ACC_MAX, "checked_at_epoch": 7.0}
    ex.sync_identity_cache()
    assert ex.claude_identity["claude"]["account_uuid"] == ACC_MAX            # unprovable: overwrite with neither
    (home / ".claude" / ".claude.json").unlink()
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": ORG_MAX,
                                                                     "accountUuid": OTHER_MEMBER}}))
    assert ex.offline_identity(home / ".claude")["account_uuid"] == OTHER_MEMBER
    ex.sync_identity_cache()
    assert ex.claude_identity["claude"]["account_uuid"] == OTHER_MEMBER       # same org, different member: cache follows


def test_status_never_shows_token_fingerprint(ex, slots, monkeypatch):
    # Fails if: the token fingerprint leaks into /status with the snapshot identity (readable by HA), or the identity cache file is not 0600
    _creds(slots["claude"], "tok-m")
    _profiles(ex, monkeypatch, {"tok-m": (ORG_MAX, ACC_MAX)})
    ex.token_identity("claude", slots["claude"], "tok-m")
    assert "token_fp" in ex.claude_identity["claude"]
    assert "token_fp" not in json.dumps(ex.public_snapshot())
    assert ex.IDENTITY_FILE.stat().st_mode & 0o777 == 0o600


def test_round3_small_identity_guards(ex, slots, monkeypatch):
    # Fails if: (1) a null / array top level in .credentials.json makes current_token raise AttributeError and
    # accept_push routing returns 500; (2) a profile without account.uuid is cached per token and reused forever, never
    # re-asked after recovery; (3) an org-only login file overwrites the full token-bound identity at startup
    team = slots["claude_all"]
    (team / ".claude.json").unlink()
    for bad in ("null", "[]"):
        (team / ".credentials.json").write_text(bad)
        assert ex.current_token(team) is None
        assert ex.accept_push(_push(ORG_MAX, ACC_MAX, captured=1000.0), now=1000.0)[1]["stored"] == ["claude"]
    _creds(team, "tok-a")
    answers = iter([{"account": {}, "organization": {"uuid": ORG_TEAM}},
                    {"account": {"uuid": ACC_TEAM, "email": "alex@work.example"}, "organization": {"uuid": ORG_TEAM}}])
    monkeypatch.setattr(ex, "http_json", lambda request, timeout=10: next(answers))
    assert ex.token_identity("claude_all", team, "tok-a").get("account_uuid") is None
    assert "token_fp" not in (ex.claude_identity.get("claude_all") or {})
    assert ex.token_identity("claude_all", team, "tok-a")["account_uuid"] == ACC_TEAM      # asks again and gets the full identity
    _login(team, "alex@work.example", ORG_TEAM, None)
    ex.sync_identity_cache()
    assert ex.claude_identity["claude_all"]["account_uuid"] == ACC_TEAM
    assert ex.slot_identity("claude_all")["account_uuid"] == ACC_TEAM


def test_login_file_with_non_string_uuid_never_crashes(ex, slots):
    # Fails if: an array / object accountUuid in the login file raises TypeError in set comparison — sync_identity_cache
    # crashes at startup and the exporter cannot start; push routing crashes too
    for bad in ([1, 2], {"a": 1}):
        (slots["claude_all"] / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "organizationUuid": ORG_TEAM, "accountUuid": bad}}))
        ex.sync_identity_cache()
        assert ex.offline_identity(slots["claude_all"])["account_uuid"] is None
        assert ex.accept_push(_push(ORG_MAX, ACC_MAX, captured=1000.0), now=1000.0)[1]["stored"] == ["claude"]
        assert ex.accept_push(_push(ORG_TEAM, ACC_TEAM, captured=1000.0), now=1000.0)[0] == 409
    (slots["claude_all"] / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": ["x"]}}))
    assert ex.offline_identity(slots["claude_all"]) is None and ex.slot_identity("claude_all") is None


def test_status_shows_slot_email_over_stale_token_cache(ex, slots):
    # Fails if: a slot without a snapshot shows, on /status, the email of someone else (another member of the same org) cached from a token profile
    ex.claude_identity["claude_all"] = {"org_uuid": ORG_TEAM, "account_uuid": OTHER_MEMBER,
                                        "email": "teammate@work.example", "token_fp": ex.token_fingerprint("tok-b")}
    assert ex.public_snapshot()["claude"]["claude_all"]["account_email"] == "alex@work.example"
