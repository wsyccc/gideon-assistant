# -*- coding: utf-8 -*-
"""ai_usage_exporter (system metrics + Claude subscription usage for the HA dashboard): external runtime dir and key pure functions."""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from gideon.dev import deploy as D

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "ai_usage_exporter"


def load(name, home, monkeypatch, secret_env=None, stale_env=None):
    monkeypatch.setenv("AI_USAGE_HOME", str(home))
    # Point at a nonexistent cache by default: tests must never read the real ~/.config/gideon/ai-usage.env
    monkeypatch.setenv("AI_USAGE_SECRET_ENV", str(secret_env or home / "no-secret-cache.env"))
    for k in ("CREDENTIAL_ALERT_STATE_FILE", "AI_USAGE_TEST_KEY",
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
    exporter = load("exporter", tmp_path, monkeypatch)
    # Snapshot tests use an empty board / empty usage (⛔ tests never touch the real pool). Cases for pool data or read failures inject their own.
    monkeypatch.setattr(exporter, "fetch_model_accounts_board", lambda: {"accounts": {}, "collectors": {}})
    monkeypatch.setattr(exporter, "fetch_pool_usage", lambda: {"accounts": []})
    monkeypatch.setattr(exporter, "fetch_pool_accounts", lambda: {"accounts": []})
    return exporter


def test_runtime_home_holds_env_and_state(ex, tmp_path):
    # Fails if: the code looks for .env / data in the code directory (secrets and state would leak into the repo)
    import os
    assert os.environ["AI_USAGE_TEST_KEY"] == "from-home"
    assert not hasattr(ex, "STATE_FILE")   # the exporter no longer keeps quota snapshots on disk


def test_time_helpers(ex):
    assert ex.epoch_iso(1792254177) == "2026-10-17T16:22:57+00:00"
    assert ex.epoch_iso("bad") is None and ex.epoch_iso(float("inf")) is None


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


def test_no_login_alerts_anywhere(ex):
    # Red if: a "please re-login" push / alert thread comes back, or claude auth login is coded as a recovery step
    src = (SVC / "exporter.py").read_text()
    for name in ("poll_credential_alerts", "notify_owner", "load_alert_state"):
        assert not hasattr(ex, name)
    assert "notifyclient" not in src and "auth login" not in src and "needs_login" not in src


def test_remote_storage_uses_data_volume_replay(ex, monkeypatch):
    # replay of a real df /System/Volumes/Data; goes red if it measures / again or uses the Use% column
    for total, avail, want in ((239362496, 66419804, 72.3), (460 * 1024**2, 61 * 1024**2, 86.7)):
        out = BASE.replace("DISK_KB 100 50", f"DISK_KB {total} {avail}")
        monkeypatch.setattr(ex.subprocess, "run", _fake_run(out + "CPU_TEMP 40\n"))
        assert ex.remote_metrics(None)["storage_percent"] == want


def test_remote_command_measures_data_volume(ex):
    assert "df -k /System/Volumes/Data" in ex.REMOTE_COMMAND


# ---------- Quota reads all go through the pool (usage_read / usage_report); the exporter never touches local credentials ----------
def _cell(used, resets, captured=1_799_999_950.0, **extra):
    return {"used_pct": used, "resets_at": resets, "captured_at": captured, "source": "C2",
            "stale": False, "stale_reason": None, "null_reason": None, "resets_at_iso": "", **extra}


def _usage_row(name, five, seven, *, plan="claude-max", reserve=None, line=None):
    return {"account": f"claude:{name}", "family": "claude", "plan": plan,
            "windows": {"5h": five, "7d": seven}, "limits": [], "reserve": reserve, "credit": None,
            "line": line or f"claude:{name} 5h x | 7d y"}


def test_status_claude_comes_from_pool_usage_read_not_local_files(ex, monkeypatch):
    # Red if: claude.<account> in /status reads local snapshots / credentials again, usage_read is not mapped to the old keys (HA sensors break), or the reserve line says "用尽" (exhausted)
    usage = {"generated_at": 1.0, "accounts": [
        _usage_row("claude", _cell(None, None, null_reason="服务端没回这个窗"), _cell(92.0, 1_800_500_000.0),
                   reserve={"reserved": True, "note": "到保留线(留给 owner)"}),
        _usage_row("claude_all", _cell(5.0, 1_800_010_000.0), _cell(40.0, 1_800_500_000.0)),
        {"account": "codex:x", "family": "codex", "windows": {"7d": _cell(1.0, 2.0)}},
    ]}
    calls = []
    monkeypatch.setattr(ex, "fetch_pool_usage", lambda: calls.append(1) or usage)
    t = [100.0]
    monkeypatch.setattr(ex.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(ex.time, "time", lambda: 1_800_000_000.0)
    ex._usage_cache.update(at=0.0, data=None)
    snap = ex.public_snapshot()
    main = snap["claude"]["claude"]
    assert main["source"] == "model_accounts" and main["plan"] == "claude-max"
    assert main["rate_limits"]["five_hour"]["used_percentage"] is None
    assert main["rate_limits"]["five_hour"]["null_reason"] == "服务端没回这个窗"
    assert main["rate_limits"]["seven_day"]["used_percentage"] == 92.0
    assert main["reserved"] is True and "到保留线" in main["data_note"] and "用尽" not in main["data_note"]
    assert snap["claude"]["claude_all"]["rate_limits"]["seven_day"]["used_percentage"] == 40.0
    assert snap["claude"]["claude_all"]["data_note"] == "来自号池 · 刚刚"
    assert snap["usage_pool"]["ok"] is True and set(snap["claude"]) == {"claude", "claude_all"}
    assert "claude_poll" not in snap and "token_fp" not in json.dumps(snap)
    # 5 s cache: a second read in the window does not re-read the pool; it does after 5 s
    ex.public_snapshot()
    assert len(calls) == 1
    t[0] += ex.BOARD_CACHE_TTL_S + 0.1
    ex.public_snapshot()
    assert len(calls) == 2


def test_pool_usage_matches_old_board_mapping_numbers(ex, monkeypatch):
    # Reconciliation (before vs after): the same pool reading mapped through the old path (board windows) and the new one (usage_read) gives identical panel numbers
    # Red if: the new mapping changes numbers (usage / reset time / null reason), so Grafana / HA panels no longer match
    cells = {"5h": _cell(0.0, 1_797_767_400.0), "7d": _cell(100.0, 1_797_944_400.0)}
    board_cells = {k: {**v, "host": "friday", "identity": "token:x", "before_reset": None, "primary_stale": False} for k, v in cells.items()}
    monkeypatch.setattr(ex, "fetch_model_accounts_board", lambda: {"accounts": {"claude:claude_all": {"windows": board_cells}}})
    monkeypatch.setattr(ex, "fetch_pool_usage", lambda: {"accounts": [_usage_row("claude_all", cells["5h"], cells["7d"])]})
    ex._board_cache.update(at=0.0, data=None)
    ex._usage_cache.update(at=0.0, data=None)
    new = ex.public_snapshot()["claude"]["claude_all"]["rate_limits"]
    old = {"five_hour": ex._map_pool_window(board_cells["5h"]), "seven_day": ex._map_pool_window(board_cells["7d"])}
    for w in ("five_hour", "seven_day"):
        for key in ("used_percentage", "resets_at", "resets_at_iso", "null_reason", "stale", "captured_at_epoch"):
            assert new[w][key] == old[w][key], (w, key)
    assert new["seven_day"]["used_percentage"] == 100.0 and new["five_hour"]["used_percentage"] == 0.0


def test_status_survives_pool_down_and_says_so(ex, monkeypatch):
    # Red if: an unreadable pool turns /status into a 500, falls back to a stale local snapshot posing as data, or gives no reason
    monkeypatch.setattr(ex, "fetch_pool_usage", lambda: (_ for _ in ()).throw(RuntimeError("pool down")))
    monkeypatch.setattr(ex, "fetch_model_accounts_board", lambda: (_ for _ in ()).throw(RuntimeError("pool down")))
    ex._usage_cache.update(at=0.0, data=None)
    ex._board_cache.update(at=0.0, data=None)
    snap = ex.public_snapshot()
    json.dumps(snap, allow_nan=False)
    assert snap["usage_pool"]["ok"] is False and "pool down" in snap["usage_pool"]["error"]
    assert "error" in snap["model_accounts"]
    for name in ("claude", "claude_all"):
        c = snap["claude"][name]
        assert c["source"] == "unavailable" and c["rate_limits"]["five_hour"]["used_percentage"] is None
        assert "号池读不到" in c["data_note"]


def _push(email="alex@example.com", five=42.0, captured=1000.0, host="mac", **extra):
    payload = {"pusher_version": "2026-11-20.1", "host": host, "config_dir": "~/.claude",
               "captured_at_epoch": captured, "identity": {"org_uuid": "o", "account_uuid": "a", "email": email},
               "rate_limits": {"five_hour": {"used_percentage": five, "resets_at": 1795000000},
                               "seven_day": {"used_percentage": 10, "resets_at": 1795500000}}}
    payload.update(extra)
    return payload


class _Report:
    def __init__(self, reply=None, exc=None):
        self.calls, self.reply, self.exc = [], reply, exc

    def __call__(self, machine, limits, **kw):
        self.calls.append((machine, limits, kw))
        if self.exc:
            raise self.exc
        return self.reply


def test_push_is_forwarded_to_pool_usage_report(ex):
    # Red if: a push writes a local snapshot / routes by dir name again; login email (lowercase) + host + cleaned windows are not handed to the pool; the account the pool recognised is not returned
    rep = _Report({"recorded": 2, "account": "claude:claude"})
    code, body = ex.accept_push(_push(email="Alex@Example.com"), now=1000.0, report=rep)
    assert (code, body) == (200, {"ok": True, "stored": ["claude:claude"]})
    machine, limits, kw = rep.calls[0]
    assert machine == "mac" and kw == {"login_email": "alex@example.com", "timeout": ex.PUSH_FORWARD_TIMEOUT_S}
    assert ex.PUSH_FORWARD_TIMEOUT_S < 3.0          # the pusher's ship_local waits only 3 s: forwarding must time out first, else the pool records it and the pusher resends
    assert limits["five_hour"] == {"used_percentage": 42.0, "resets_at": 1795000000.0}
    assert "forwarded to pool" in ex.claude_push["mac:~/.claude"]["result"]
    assert not hasattr(ex, "claude_usage") and not hasattr(ex, "store_snapshot")


def test_push_pool_cannot_place_login_is_rejected_and_pool_down_is_retryable(ex):
    # Red if: a login the pool does not recognise still gets 200; or an unreachable pool returns 4xx (the pusher treats it as rejected: data lost for good)
    assert ex.accept_push(_push(), now=1000.0, report=_Report({"recorded": 0, "account": "", "why": "email mismatch"}))[0] == 409
    assert "email mismatch" in ex.claude_push["mac:~/.claude"]["result"]
    pool = ex._pool()
    code, body = ex.accept_push(_push(), now=1000.0, report=_Report(exc=pool.PoolUnreachable("down")))
    assert code == 503 and body == {"error": "pool_unavailable"}
    # Auth / tool errors are not "temporarily unreachable": 502 (the pusher still retries), reason kept in claude_push; a client load failure must not become a 500
    assert ex.accept_push(_push(), now=1000.0, report=_Report(exc=pool.PoolToolError("usage_report", "x")))[0] == 502
    assert "PoolToolError" in ex.claude_push["mac:~/.claude"]["result"]
    assert ex.accept_push(_push(), now=1000.0, report=_Report(exc=pool.PoolAuthError("key")))[0] == 502


def test_push_validation_before_forwarding(ex):
    # Red if: pushes with no email / no window / non-finite / too old / unprovable identity are still forwarded to the pool
    rep = _Report({"recorded": 1, "account": "claude:claude"})
    assert ex.accept_push({**_push(), "identity": {"org_uuid": "o"}}, now=1000.0, report=rep)[0] == 400
    assert ex.accept_push({**_push(), "rate_limits": {"bogus": {}}}, now=1000.0, report=rep)[0] == 400
    nan = json.loads(json.dumps(_push()).replace("1000.0", "NaN"))
    assert ex.accept_push(nan, now=1000.0, report=rep)[0] == 400
    assert ex.accept_push(_push(captured=1000.0), now=1000.0 + 9 * 86400, report=rep)[0] == 400
    inf = json.loads(json.dumps(_push()).replace("1795000000", "1e999"))
    code, _ = ex.accept_push(inf, now=1000.0, report=rep)
    assert code == 200 and rep.calls[-1][1]["five_hour"]["resets_at"] is None     # a bad reset time is scrubbed, not sent to the pool
    n = len(rep.calls)
    code, body = ex.accept_push({"host": "rusty", "config_dir": "~/.claude", "identity_error": "auth_env:CLAUDE_CODE_OAUTH_TOKEN",
                                 "pusher_version": "old"}, now=1000.0, report=rep)
    assert code == 200 and body["stored"] == [] and len(rep.calls) == n
    assert ex.claude_push["rusty:~/.claude"]["pusher_outdated"] is True
    code, body = ex.accept_push(_push(captured=1000.0), now=1000.0 + ex.PUSH_FORWARD_MAX_AGE_S + 1, report=rep)
    assert code == 200 and body["stored"] == [] and len(rep.calls) == n            # old data resent after the machine slept is not recorded as new
    assert "stale (301s old)" in ex.claude_push["mac:~/.claude"]["result"]          # diagnosis shows the lag (clock skew / backlog)
    json.dumps(ex.public_snapshot(), allow_nan=False)


def test_http_push_end_to_end_with_real_pusher(ex, tmp_path, monkeypatch):
    # Red if: the pusher / exporter contract (field names / auth header / rejection codes) drifts and real pushes never reach the pool
    import threading
    from http.server import ThreadingHTTPServer
    from types import SimpleNamespace
    from gideon.agents import poolclient as PC
    sec = tmp_path / "push.env"
    sec.write_text("CLAUDE_PUSH_TOKEN=push-secret\n")
    monkeypatch.setattr(ex.pusher, "SECRET_ENV", sec)
    monkeypatch.setattr(ex, "PUSH_TOKEN", "push-secret")
    seen = []

    def usage_report(machine, limits, **kw):
        seen.append((machine, kw["login_email"]))
        if kw["login_email"] == "stranger@x.example":
            return {"recorded": 0, "account": "", "why": "mismatch"}
        if kw["login_email"] == "down@x.example":
            raise PC.PoolUnreachable("down")
        return {"recorded": 2, "account": "claude:claude_all"}
    monkeypatch.setattr(ex, "_pool", lambda: SimpleNamespace(usage_report=usage_report, PoolError=PC.PoolError))
    server = ThreadingHTTPServer(("127.0.0.1", 0), ex.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/claude"
    try:
        now = ex.time.time()
        assert ex.pusher.ship_local(_push(email="alex@work.example", captured=now), url=url)[0] == "ok"
        assert seen == [("mac", "alex@work.example")]
        assert ex.pusher.ship_local(_push(email="stranger@x.example", captured=now), url=url)[0] == "rejected"
        assert ex.pusher.ship_local(_push(email="down@x.example", captured=now), url=url)[0] == "failed"   # 503 = back off and retry
        sec.write_text("CLAUDE_PUSH_TOKEN=wrong\n")
        assert ex.pusher.ship_local(_push(captured=now), url=url)[0] == "failed"   # 401 = auth problem, not a rejection
    finally:
        server.shutdown()
        server.server_close()


def test_nothing_in_gideon_reads_local_claude_credentials_or_official_usage_api():
    # Red if: exporter / statusline / quota panel read ~/.claude*/.credentials.json or .oauth-token again,
    # or call api.anthropic.com oauth usage / profile / code sessions: quota is read only via the pool usage_read / usage_report
    banned = (".credentials.json", ".oauth-token", "claudeAiOauth", "oauth/usage", "oauth/profile", "v1/code/sessions",
              "api.anthropic.com")
    allowed = {"src/gideon/dev/diskclean.py"}      # just the protected-filename list for disk cleanup; contents are never read
    # The only exception: the model list (metadata, not quota; credentials still come from the pool), this exact URL; other endpoints on the domain still fail
    models_url = '"https://api.anthropic.com/v1/models?limit=100"'
    hits = []
    for base in ("src", "services"):
        for p in (ROOT / base).rglob("*.py"):
            rel = str(p.relative_to(ROOT))
            if rel in allowed:
                continue
            text = p.read_text(encoding="utf-8")
            # ⛔ notes in comments / docstrings do not count: only non-comment, non-⛔ lines
            for no, line in enumerate(text.splitlines(), 1):
                code = line.split("#", 1)[0]
                if rel == "src/gideon/agents/claude.py":
                    code = code.replace(models_url, "")
                if any(b in code for b in banned) and "⛔" not in line:
                    hits.append(f"{rel}:{no}")
    assert not hits, f"local credentials / official usage API read directly again: {hits[:8]}"


def test_pool_garbage_values_never_break_status(ex, monkeypatch):
    # Red if: the pool returns a non-number / inf / nan for captured_at / used_pct / resets_at and
    # /status 500s or puts inf / nan into the JSON (HA gets invalid JSON)
    bad = {"used_pct": float("nan"), "resets_at": float("inf"), "captured_at": "oops", "source": "C2"}
    monkeypatch.setattr(ex, "fetch_pool_usage", lambda: {"accounts": [_usage_row("claude", bad, {**bad, "used_pct": "x"})]})
    ex._usage_cache.update(at=0.0, data=None)
    snap = ex.public_snapshot()
    json.dumps(snap, allow_nan=False)
    five = snap["claude"]["claude"]["rate_limits"]["five_hour"]
    assert five["used_percentage"] is None and five["resets_at"] is None
    assert snap["claude"]["claude"]["captured_at_epoch"] == 0


def test_concurrent_status_reads_hit_the_pool_once_and_a_push_invalidates(ex, monkeypatch):
    # Red if: concurrent /status requests each query the pool (HA polls stack up); or a push recorded mid-read is overwritten by the old result going into the cache for another 5 s
    import threading
    started, release, calls = threading.Event(), threading.Event(), []

    def slow():
        calls.append(1)
        started.set()
        release.wait(5)
        return {"accounts": [_usage_row("claude", _cell(1.0, 2.0), _cell(3.0, 4.0))]}
    monkeypatch.setattr(ex, "fetch_pool_usage", slow)
    ex._usage_cache.update(at=0.0, data=None, gen=0)
    results = []
    threads = [threading.Thread(target=lambda: results.append(ex.load_pool_usage())) for _ in range(4)]
    for th in threads:
        th.start()
    started.wait(5)
    release.set()
    for th in threads:
        th.join(5)
    assert len(calls) == 1 and len(results) == 4
    # recorded during the read → this result is not cached
    started.clear()
    release.clear()
    t = threading.Thread(target=lambda: ex.load_pool_usage(force=True))
    t.start()
    started.wait(5)
    ex.invalidate(ex._usage_cache)
    release.set()
    t.join(5)
    assert ex._usage_cache["data"] is None


def test_board_is_skipped_when_usage_read_already_failed(ex, monkeypatch):
    # Red if: during a pool outage each /status queries twice (double timeout, filling HA's 5 s polling)
    monkeypatch.setattr(ex, "fetch_pool_usage", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    board_calls = []
    monkeypatch.setattr(ex, "fetch_model_accounts_board", lambda: board_calls.append(1) or {"accounts": {}})
    ex._usage_cache.update(at=0.0, data=None)
    ex._board_cache.update(at=0.0, data=None)
    snap = ex.public_snapshot()
    assert board_calls == [] and "down" in snap["model_accounts"]["error"] and snap["usage_pool"]["ok"] is False


def test_status_survives_pool_client_import_failure(ex, monkeypatch):
    # Red if (review round 2): a pool client load failure (ImportError) escapes the cached read, taking down all of /status, quota and board alike
    def boom():
        raise ImportError("no poolclient")
    monkeypatch.setattr(ex, "fetch_pool_usage", boom)
    monkeypatch.setattr(ex, "fetch_model_accounts_board", boom)
    ex._usage_cache.update(at=0.0, data=None)
    snap = ex.public_snapshot()
    assert snap["usage_pool"]["ok"] is False and "ImportError" in snap["usage_pool"]["error"]
    assert ex.accept_push(_push(), now=1000.0, report=lambda *a, **k: boom())[0] == 502


def test_snapshot_carries_account_enable_state_without_login_reason(tmp_path, monkeypatch):
    # Red if: /status lacks account enable state (model panel cannot read it); or a login reason with a token fingerprint is passed through
    ex = load("exporter", tmp_path, monkeypatch)
    rows = [{"name": "codex_b", "family": "codex", "enabled": False, "usable": False,
             "retire": {"at": "2026-12-31T00:00:00+00:00"},
             "login": {"ok": True, "reason": "access_token fingerprint daacf9b2", "fp8": "daacf9b2"}}]
    monkeypatch.setattr(ex, "_pool", lambda: types.SimpleNamespace(account_list=lambda timeout: rows))
    monkeypatch.setattr(ex, "fetch_model_accounts_board", lambda: {"accounts": {}, "collectors": {}})
    monkeypatch.setattr(ex, "fetch_pool_usage", lambda: {"accounts": []})
    ex.refresh_pool_accounts()
    snap = ex.public_snapshot()
    assert snap["pool_accounts"] == {"error": None, "accounts": [
        {"name": "codex_b", "family": "codex", "enabled": False, "usable": False,
         "retiring": True, "retire_at": "2026-12-31T00:00:00+00:00", "login_ok": True}]}
    assert "daacf9b2" not in json.dumps(snap["pool_accounts"])


def test_status_never_waits_for_the_account_list(ex, monkeypatch):
    # Red if: the /status response path queries the account list (slow answers time out HA sensors and queue requests)
    def never(*a, **k):
        raise AssertionError("/status queried the account list")
    monkeypatch.setattr(ex, "fetch_pool_accounts", never)
    assert "还没读到" in ex.public_snapshot()["pool_accounts"]["error"]


def test_usage_read_failure_keeps_account_enable_state(ex, monkeypatch):
    # Red if: one failing usage_read tool makes every account's enable state vanish
    def broken():
        raise RuntimeError("usage_read broken")
    monkeypatch.setattr(ex, "fetch_pool_usage", broken)
    monkeypatch.setattr(ex, "fetch_pool_accounts", lambda: {"accounts": [{"name": "codex"}]})
    ex.refresh_pool_accounts()
    snap = ex.public_snapshot()
    assert snap["usage_pool"]["ok"] is False
    assert snap["pool_accounts"] == {"error": None, "accounts": [{"name": "codex"}]}


def test_failed_or_stuck_account_list_is_not_shown_as_current(ex, monkeypatch):
    # Red if: after the account list read fails / the refresh thread hangs, old enable state is still served as current
    monkeypatch.setattr(ex, "fetch_pool_accounts", lambda: {"accounts": [{"name": "codex"}]})
    ex.refresh_pool_accounts(now=1000.0)
    assert ex.pool_accounts_view(now=1000.0 + ex.ACCOUNTS_STALE_S)["accounts"]
    stale = ex.pool_accounts_view(now=1001.0 + ex.ACCOUNTS_STALE_S)
    assert stale["accounts"] == [] and "没更新" in stale["error"]

    def down():
        raise OSError("pool unreachable")
    monkeypatch.setattr(ex, "fetch_pool_accounts", down)
    ex.refresh_pool_accounts()
    out = ex.public_snapshot()["pool_accounts"]
    assert out["accounts"] == [] and "pool unreachable" in out["error"]


def test_the_server_starts_the_account_list_poller(ex, monkeypatch):
    # Red if: nobody starts the background thread and enable state stays "not read yet" forever
    started: list = []
    monkeypatch.setattr(ex, "READ_TOKEN", "r")
    monkeypatch.setattr(ex, "PUSH_TOKEN", "p")
    monkeypatch.setattr(ex.threading, "Thread",
                        lambda target, **k: types.SimpleNamespace(start=lambda: started.append(target)))
    monkeypatch.setattr(ex, "ThreadingHTTPServer", lambda *a: types.SimpleNamespace(
        serve_forever=lambda: None, server_close=lambda: None))
    ex.main()
    assert ex.poll_pool_accounts in started


# ---------- The quota display section shared by the two HA views (card texts and pool reasons are Chinese by design) ----------
def _quota_row(aid, windows, plan="claude-max", **extra):
    return {"account": aid, "family": aid.split(":")[0], "plan": plan, "windows": windows, **extra}


def _quota(ex, *rows):
    out = ex.quota_view({"accounts": list(rows)}, error=None, now=1_800_000_000.0)["accounts"]
    return {aid: {w["key"]: w for w in a["windows"]} for aid, a in out.items()}


def test_quota_says_used_percent_and_missing_five_hour_window_plainly(ex):
    # Red if: "剩" (left) is written again; Ultra (formerly Max 20x) / 7d-only codex accounts show as unreadable / not returned;
    # one missed read of another account is reported as "no such window"
    gone = _cell(None, None, null_reason="服务端没回这个窗(额度头里没有它)")
    out = _quota(
        ex,
        _quota_row("claude:claude", {"5h": gone, "7d": _cell(63.4, 1_800_500_000.0)}, plan="claude-ultra"),
        _quota_row("claude:claude_all", {"5h": gone, "7d": _cell(1.0, 1_800_500_000.0)}),
        _quota_row("codex:only_week", {"7d": _cell(48.0, 1_800_500_000.0, source="X1")}, plan="chatgpt-plus"),
        _quota_row("codex:partial", {"7d": _cell(48.0, 1_800_500_000.0, source="C4")}),
        _quota_row("codex:week_reset", {"7d": _cell(None, 1_799_000_000.0, source="X1", null_reason="已重置")},
                   plan="chatgpt-plus"),
        _quota_row("codex:just_reset", {"5h": _cell(None, 1_799_000_000.0, captured=1_798_990_000.0),
                                        "7d": _cell(48.0, 1_800_500_000.0)}),
        _quota_row("codex:declares", {"7d": _cell(48.0, None)}, no_windows=[]),
        _quota_row("codex:gap", {"5h": _cell(None, None, null_reason="app-server 没给这个窗的用量百分比"),
                                 "7d": _cell(48.0, None)}, plan="chatgpt-business"),
        _quota_row("agy:google", {"5h@gemini": _cell(5.71, 1_800_000_100.0), "7d@claude_gpt": _cell(100.0, None)}),
    )
    for aid in ("claude:claude", "codex:only_week", "codex:week_reset"):       # same for a 7d just reset with usage cleared
        five = out[aid]["5h"]
        assert five["text"] == "这个号没有 5 小时窗" and five["used"] is None and five["read_at"] is None, aid
    assert out["claude:claude"]["7d"] == {"key": "7d", "label": "7 天", "used": 63, "text": "已用 63%",
                                          "reset_at": 1_800_500_000.0, "read_at": 1_799_999_950.0}
    assert out["claude:claude_all"]["5h"]["text"].startswith("还没有读数:")
    assert out["codex:just_reset"]["5h"]["text"] == "重置后还没有新读数"   # 7d was read later: ⛔ do not treat as no 5h
    assert out["codex:declares"]["5h"]["text"] == "还没有读数"             # the pool says no window is missing, so don't infer one
    assert out["codex:gap"]["5h"]["text"].startswith("还没有读数:")        # the ledger has a 5h key: temporarily missing ⛔ not absent
    assert out["codex:partial"]["5h"]["text"] == "还没有读数"               # 7d did not come from a full read: no conclusion
    assert list(out["agy:google"]) == ["5h@gemini", "7d@claude_gpt"]
    assert out["agy:google"]["5h@gemini"]["text"] == "已用 6%"


def test_quota_shows_a_real_reading_even_if_the_plan_says_no_window(ex):
    # Red if: a stale plan registration (account changed plan) hides a real reading; the pool's no_windows is ignored; old readings are not marked
    out = _quota(
        ex,
        _quota_row("claude:claude", {"5h": _cell(7.0, 1_800_000_100.0, stale=True), "7d": _cell(2.0, None)},
                   plan="claude-ultra"),
        _quota_row("claude:declared", {"7d": _cell(2.0, None)}, plan="x", no_windows=["5h"]),
        _quota_row("claude:held", {"5h": _cell(1.0, None), "7d": _cell(92.0, None, reserved=True)}),
    )
    assert out["claude:claude"]["5h"]["text"] == "已用 7%(旧读数)"
    assert out["claude:declared"]["5h"]["text"] == "这个号没有 5 小时窗"
    assert out["claude:held"]["7d"]["text"] == "已用 92%(到保留线,留给 owner)"
    assert out["claude:held"]["5h"]["text"] == "已用 1%"


def test_quota_keeps_the_reserve_note_when_only_the_account_says_so(ex):
    # Red if: the account hit its reserve line but cells are unmarked and neither view says so; a marked cell also marks others; a bad reserve.windows 500s /status
    def row(aid, reserve, seven=None):
        return _quota_row(aid, {"5h": _cell(1.0, None), "7d": seven or _cell(92.0, None)}, reserve=reserve)

    out = _quota(
        ex,
        row("claude:named", {"reserved": True, "windows": ["7d", {}]}),
        row("claude:unnamed", {"reserved": True}),
        row("claude:cell", {"reserved": True, "windows": ["5h"]}, _cell(92.0, None, reserved=True)),
        row("claude:no", {"reserved": False, "windows": ["7d"]}),
        row("claude:blank", {"reserved": True, "windows": ["7d"]}, _cell(None, None, reserved=True)),
    )
    held = {aid: [k for k, w in out[aid].items() if "到保留线" in w["text"]] for aid in out}
    assert held == {"claude:named": ["7d"], "claude:unnamed": ["5h", "7d"], "claude:cell": ["7d"], "claude:no": [],
                    "claude:blank": ["7d"]}                                  # written even for a cell without a percentage
    # Account marked, no window named, cells missing or none at all: the filled-in 5h / 7d placeholders carry the note too
    out = _quota(ex, _quota_row("claude:bare", {}, reserve={"reserved": True}),
                 _quota_row("codex:half", {"7d": _cell(92.0, None)}, reserve={"reserved": True}, plan="x"))
    assert {aid: [k for k, w in out[aid].items() if "到保留线" in w["text"]] for aid in out} == {
        "claude:bare": ["5h", "7d"], "codex:half": ["5h", "7d"]}
    # agy with no window reading at all: the note still needs a place (the named window, if any)
    out = _quota(ex, _quota_row("agy:bare", {}, reserve={"reserved": True}),
                 _quota_row("agy:named", {}, reserve={"reserved": True, "windows": ["5h@gemini"]}),
                 _quota_row("agy:free", {}))
    assert {aid: [k for k, w in out[aid].items() if "到保留线" in w["text"]] for aid in out} == {
        "agy:bare": ["5h", "7d"], "agy:named": ["5h@gemini"], "agy:free": []}
    # The named window has no reading yet, others do: still add that cell
    out = _quota(ex, _quota_row("agy:partial", {"5h@gemini": _cell(95.0, None)},
                                reserve={"reserved": True, "windows": ["7d@gemini"]}))
    assert [(k, "到保留线" in w["text"]) for k, w in out["agy:partial"].items()] == [
        ("5h@gemini", False), ("7d@gemini", True)]
    # Marked on a window that is not shown (e.g. 7d_oi): ⛔ do not count it as "cell already marked" and swallow the account note
    out = _quota(ex, _quota_row("claude:hidden", {"5h": _cell(1.0, None), "7d": _cell(2.0, None),
                                                   "7d_oi": _cell(99.0, None, reserved=True)},
                                reserve={"reserved": True}))
    assert [k for k, w in out["claude:hidden"].items() if "到保留线" in w["text"]] == ["5h", "7d"]
    out = _quota(ex, _quota_row("claude:hidden", {"5h": _cell(1.0, None), "7d": _cell(2.0, None)},
                                reserve={"reserved": True, "windows": ["7d_oi"]}))     # naming only hidden windows = not naming any
    assert [k for k, w in out["claude:hidden"].items() if "到保留线" in w["text"]] == ["5h", "7d"]


def test_quota_marks_an_old_basis_for_the_missing_window_and_keeps_the_failure_reason(ex):
    # Red if: "没有 5 小时窗" (no 5h window) is concluded from a very old weekly reading without marking it old or giving its read time (the plan may have changed);
    # or the full-read failure reason (recorded on the all window) is dropped, leaving only "还没有读数" in both views
    out = _quota(
        ex,
        _quota_row("codex:old", {"7d": _cell(48.0, 1_800_500_000.0, source="X1", stale=True,
                                             captured=1_799_900_000.0)}, plan="x"),
        _quota_row("codex:dead", {"all": _cell(None, None, null_reason="这台机上没有可用凭据")}, plan="x"),
    )
    assert out["codex:old"]["5h"]["text"] == "这个号没有 5 小时窗(旧读数)"
    assert out["codex:old"]["5h"]["read_at"] == 1_799_900_000.0
    assert {w["text"] for w in out["codex:dead"].values()} == {"还没有读数:这台机上没有可用凭据"}
    assert {w["read_at"] for w in out["codex:dead"].values()} == {None}      # the time of a failed read ⛔ is not a reading time
    # agy full read failed with no window cell at all: both views still show the reason
    out = _quota(ex, _quota_row("agy:dead", {"all": _cell(None, None, null_reason="agy 没登录")}))
    assert {k: w["text"] for k, w in out["agy:dead"].items()} == {
        "5h": "还没有读数:agy 没登录", "7d": "还没有读数:agy 没登录"}


def test_quota_does_not_infer_a_dropped_window_from_how_old_the_five_hour_reading_is(ex):
    # Red if: after collection resumes, one read without 5h is enough to claim "没有 5 小时窗" from the time gap between cells (the pool must declare a missing window)
    out = _quota(ex, _quota_row("codex:gap", {
        "5h": _cell(None, 1_700_000_000.0, source="X1", captured=1_799_000_000.0),
        "7d": _cell(10.0, 1_800_500_000.0, source="X1", captured=1_800_000_000.0)}, plan="x"))
    assert out["codex:gap"]["5h"]["text"] == "重置后还没有新读数"


def test_quota_in_status_reads_every_family_once_and_reports_pool_errors(ex, monkeypatch):
    # Red if: usage_read asks only Claude (codex / agy cards empty); an unreadable pool serves old numbers / gives no reason; bad data 500s /status
    calls = []

    class Pool:
        def usage_read(self, **kw):
            calls.append(kw)
            return {"accounts": [_quota_row("codex:a", {"7d": _cell(float("inf"), 10 ** 400)}), None,
                                 {"account": "codex-api:k", "family": "codex-api", "windows": {}},
                                 {"account": "codex:b", "family": "codex", "plan": ["x"], "windows": None}]}

    real = load("exporter", Path(ex.__file__).parent, monkeypatch)
    monkeypatch.setattr(real, "_pool", lambda: Pool())
    assert real.fetch_pool_usage()["accounts"] and calls == [{}]
    monkeypatch.setattr(ex, "fetch_pool_usage", lambda: Pool().usage_read())
    ex._usage_cache.update(at=0.0, data=None)
    quota = ex.public_snapshot()["quota"]
    json.dumps(quota, allow_nan=False)
    assert quota["error"] is None and set(quota["accounts"]) == {"codex:a", "codex:b"}
    monkeypatch.setattr(ex, "fetch_pool_usage", lambda: (_ for _ in ()).throw(RuntimeError("pool down")))
    ex._usage_cache.update(at=0.0, data=None)
    quota = ex.public_snapshot()["quota"]
    assert quota["accounts"] == {} and "pool down" in quota["error"]
