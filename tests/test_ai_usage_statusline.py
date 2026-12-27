# -*- coding: utf-8 -*-
"""Claude quota statusline pusher: claude_statusline.py (runs in each machine's statusline) and install_statusline.py (hooks it up).

Clock / sending / ssh are always faked; the --inner path really runs local /bin/sh (only cat, no network).
"""
from __future__ import annotations

import ast
import importlib.util
import io
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "ai_usage_exporter"

ORG_MAX, ACC_MAX = "e819822e-max", "2a40806a-acct"
ORG_TEAM, ACC_TEAM = "b5c16898-team", "36e44159-acct"


def _load(name: str, monkeypatch, home: Path):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AI_USAGE_HOME", str(home / "svc"))
    monkeypatch.setenv("AI_USAGE_SECRET_ENV", str(home / "secret.env"))
    spec = importlib.util.spec_from_file_location(f"_t_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _login(config: Path, email: str, org: str, acc: str) -> None:
    config.mkdir(parents=True, exist_ok=True)
    (config / ".claude.json").write_text(json.dumps({"oauthAccount": {
        "emailAddress": email, "organizationUuid": org, "accountUuid": acc, "organizationType": "claude_max"}}))


@pytest.fixture
def sl(tmp_path, monkeypatch):
    mod = _load("claude_statusline", monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "STATE_DIR", tmp_path / "state")
    return mod


def _input(five=42.0, seven=10.0, five_reset=1795000000, seven_reset=1795500000, **extra):
    data = {"model": {"display_name": "Opus"}, "version": "2.1.329",
            "rate_limits": {"five_hour": {"used_percentage": five, "resets_at": five_reset},
                            "seven_day": {"used_percentage": seven, "resets_at": seven_reset}}}
    data.update(extra)
    return data


def _opts(sl, *argv):
    return sl.parse_args(list(argv) or ["--host", "mac", "--ship", "ssh:server-remote"])


# ---------------------------------------------------------------- numbers and identity


def test_clean_limits_keeps_only_sane_windows(sl):
    # Fails if: anything in stdin is forwarded as-is (string percentages, bools, other windows, out of range) -> exporter / HA get garbage
    raw = {"five_hour": {"used_percentage": 42, "resets_at": 1795000000, "x": 1},
           "seven_day": {"used_percentage": "55", "resets_at": 1},
           "seven_day_opus": {"used_percentage": 3, "resets_at": 1}}
    assert sl.clean_limits(raw) == {"five_hour": {"used_percentage": 42.0, "resets_at": 1795000000.0}}
    assert sl.clean_limits({"five_hour": {"used_percentage": True}}) == {}
    assert sl.clean_limits({"five_hour": {"used_percentage": -1}}) == {}
    iso = sl.clean_limits({"seven_day": {"used_percentage": 5, "resets_at": "2026-11-21T00:00:00Z"}})
    assert iso["seven_day"]["resets_at"] == pytest.approx(1795219200.0)
    assert sl.clean_limits(None) == {} and sl.clean_limits([1]) == {}


def test_clean_limits_rejects_non_finite_numbers(sl):
    # Fails if: json.loads turns 1e999 / Infinity into inf and NaN into nan and they are forwarded -> the exporter stores them,
    # /status raises OverflowError converting times and stays broken; ints like 10**400 cannot even go through float()
    raw = json.loads('{"five_hour": {"used_percentage": 12, "resets_at": 1e999},'
                     ' "seven_day": {"used_percentage": NaN, "resets_at": 1795000000}}')
    assert sl.clean_limits(raw) == {"five_hour": {"used_percentage": 12.0, "resets_at": None}}
    assert sl.clean_limits({"five_hour": {"used_percentage": float("inf")}}) == {}
    assert sl.clean_limits({"five_hour": {"used_percentage": 10 ** 400}}) == {}
    assert sl.clean_limits({"five_hour": {"used_percentage": 1, "resets_at": 10 ** 400}})["five_hour"]["resets_at"] is None
    assert sl.clean_limits({"five_hour": {"used_percentage": 1, "resets_at": float("-inf")}})["five_hour"]["resets_at"] is None
    assert sl.clean_limits({"five_hour": {"used_percentage": 1, "resets_at": 4e10}})["five_hour"]["resets_at"] is None
    assert sl.finite_epoch(1795000000) == 1795000000.0 and sl.finite_epoch(True) is None


def test_identity_from_config_dir_and_token_env_is_unprovable(sl, tmp_path):
    # Fails if: login identity is not looked up via CLAUDE_CONFIG_DIR (wrong account), or .claude.json is used as identity for a setup-token session
    _login(tmp_path / ".claude_all", "alex@work.example", ORG_TEAM, ACC_TEAM)
    _login(tmp_path / ".claude", "alex2@example.com", ORG_MAX, ACC_MAX)
    ident, err = sl.local_identity({"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude_all")})
    assert err is None and ident["org_uuid"] == ORG_TEAM and ident["account_uuid"] == ACC_TEAM
    ident, err = sl.local_identity({"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude_all"),
                                    "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-secret"})
    assert ident is None and err == "auth_env:CLAUDE_CODE_OAUTH_TOKEN"
    assert "sk-ant" not in err


def test_identity_default_dir_reads_both_files_and_refuses_conflict(sl, tmp_path):
    # Fails if: without CLAUDE_CONFIG_DIR only one file is read, and it still pushes when ~/.claude.json and ~/.claude/.claude.json name different accounts
    _login(tmp_path / ".claude", "alex2@example.com", ORG_MAX, ACC_MAX)
    ident, err = sl.local_identity({})
    assert err is None and ident["email"] == "alex2@example.com"
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": ORG_TEAM, "accountUuid": ACC_TEAM}}))
    assert sl.local_identity({}) == (None, "ambiguous_identity")
    (tmp_path / ".claude" / ".claude.json").unlink()
    (tmp_path / ".claude.json").unlink()
    assert sl.local_identity({}) == (None, "no_login_identity")


# ---------------------------------------------------------------- queueing: when to send


def test_queue_first_render_spawns_with_identity_and_numbers(sl, tmp_path):
    # Fails if: the pending payload carries no identity (exporter would have to guess by dir name), or no background sender is started
    _login(tmp_path / ".claude_all", "alex@work.example", ORG_TEAM, ACC_TEAM)
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude_all")}
    spawned = []
    got = sl.queue(_opts(sl), _input(), env, 1000.0, lambda k, s: spawned.append((k, s)))
    assert got == "spawned" and spawned[0][1] == "ssh:server-remote"
    pending = json.loads(sl.pending_path(spawned[0][0]).read_text())["payload"]
    assert pending["identity"]["org_uuid"] == ORG_TEAM and pending["host"] == "mac"
    assert pending["config_dir"] == "~/.claude_all" and pending["captured_at_epoch"] == 1000.0
    assert pending["rate_limits"]["five_hour"]["used_percentage"] == 42.0
    assert pending["pusher_version"] == sl.PUSHER_VERSION


def test_queue_same_numbers_not_due_until_keepalive(sl, tmp_path):
    # Fails if: every render sends (dozens per reply, flooding ssh), or unchanged numbers are never re-sent ("N min ago" keeps aging)
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    spawned = []

    def spawn(key, ship):
        spawned.append(key)
    opts = _opts(sl)
    assert sl.queue(opts, _input(), {}, 1000.0, spawn) == "spawned"
    key = spawned[0]
    sl._record(key, json.loads(sl.pending_path(key).read_text())["sig"], "ok", "HTTP 200", 1001.0)
    assert sl.queue(opts, _input(), {}, 1100.0, spawn) == "not_due"
    assert sl.queue(opts, _input(five=43.0), {}, 1101.0, spawn) == "spawned"
    sl._record(key, json.loads(sl.pending_path(key).read_text())["sig"], "ok", "HTTP 200", 1102.0)
    assert sl.queue(opts, _input(five=43.0), {}, 1102.0 + sl.KEEPALIVE, spawn) == "spawned"


def test_queue_backoff_keeps_latest_numbers_without_spawn_storm(sl, tmp_path):
    # Fails if: pending is not updated during backoff (the stale value is sent when backoff ends, losing the last change);
    # or every render spawns a subprocess while ssh is unreachable (laptop away from home)
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    spawned = []

    def spawn(key, ship):
        spawned.append(key)
    opts = _opts(sl)
    sl.queue(opts, _input(), {}, 1000.0, spawn)
    key = spawned[0]
    sl._record(key, "whatever", "failed", "exit 255", 1000.0)          # retry_after = 1030
    assert sl.queue(opts, _input(five=50.0), {}, 1010.0, spawn) == "spawned"
    assert json.loads(sl.pending_path(key).read_text())["payload"]["rate_limits"]["five_hour"]["used_percentage"] == 50.0
    assert sl.queue(opts, _input(five=50.0), {}, 1011.0, spawn) == "backoff"   # same payload already queued
    state = json.loads(sl.state_path(key).read_text())
    state["retry_after"] = 1012.0 + sl.RETRY_WAIT_MAX + 100
    sl._write_json(sl.state_path(key), state)
    count = len(spawned)
    assert sl.queue(opts, _input(five=60.0), {}, 1012.0, spawn) == "backoff"
    assert len(spawned) == count
    assert json.loads(sl.pending_path(key).read_text())["payload"]["rate_limits"]["five_hour"]["used_percentage"] == 60.0


def test_queue_older_render_never_overwrites_newer_pending(sl, tmp_path):
    # Fails if: two renders race and the one that started first finishes last, overwriting newer pending numbers with older ones
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    spawned = []
    sl.queue(_opts(sl), _input(five=70.0), {}, 2000.0, lambda k, s: spawned.append(k))
    assert sl.queue(_opts(sl), _input(five=20.0), {}, 1999.0, lambda k, s: spawned.append(k)) == "older_render"
    assert json.loads(sl.pending_path(spawned[0]).read_text())["payload"]["rate_limits"]["five_hour"]["used_percentage"] == 70.0


def test_queue_newest_not_due_render_still_blocks_older_numbers(sl, tmp_path):
    # Fails if: when the latest render equals what was sent (not_due) nothing is recorded, so an older render that started first
    # but got the lock later writes other numbers into pending and sends them; the panel sticks on a stale value
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    spawned = []
    sl.queue(_opts(sl), _input(five=70.0), {}, 1000.0, lambda k, s: spawned.append(k))
    key = spawned[0]
    sl._record(key, json.loads(sl.pending_path(key).read_text())["sig"], "ok", "HTTP 200", 1000.0)
    assert sl.queue(_opts(sl), _input(five=70.0), {}, 1100.0, lambda k, s: spawned.append(k)) == "not_due"
    assert sl.queue(_opts(sl), _input(five=20.0), {}, 1099.0, lambda k, s: spawned.append(k)) == "older_render"
    assert json.loads(sl.pending_path(key).read_text())["payload"]["rate_limits"]["five_hour"]["used_percentage"] == 70.0
    assert sl._ship_round(key, lambda p: pytest.fail("shipped a stale render"), lambda: 1101.0) == "idle"


def test_queue_waiting_render_refreshes_capture_time(sl, tmp_path):
    # Fails if: later renders of the same numbers during backoff / in-flight return early and the capture time stays at the first;
    # on retry the exporter compares it against a newer snapshot from elsewhere (usage endpoint), drops it as stale, yet the sender records success
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    spawned = []
    sl.queue(_opts(sl), _input(), {}, 1000.0, lambda k, s: spawned.append(k))
    key = spawned[0]
    sl._record(key, "other", "failed", "exit 255", 1000.0)          # retry_after = 1030
    assert sl.queue(_opts(sl), _input(), {}, 1011.0, lambda k, s: spawned.append(k)) == "backoff"
    pending = json.loads(sl.pending_path(key).read_text())
    assert pending["payload"]["captured_at_epoch"] == 1011.0 and pending["payload"]["identity"]["account_uuid"] == ACC_MAX


def test_queue_token_auth_session_has_its_own_pending(sl, tmp_path):
    # Fails if: token-authenticated and logged-in sessions in the same config dir share one pending slot, and the former's
    # identity_error overwrites the latter's valid, not-yet-sent numbers
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    keys = []
    sl.queue(_opts(sl), _input(five=33.0), {}, 1000.0, lambda k, s: keys.append(k))
    sl.queue(_opts(sl), _input(five=90.0), {"CLAUDE_CODE_OAUTH_TOKEN": "x"}, 1001.0, lambda k, s: keys.append(k))
    assert len(set(keys)) == 2 and len(keys[1]) <= 40                # --ship-pending only accepts keys up to 40 chars
    login = json.loads(sl.pending_path(keys[0]).read_text())["payload"]
    assert login["rate_limits"]["five_hour"]["used_percentage"] == 33.0 and "identity_error" not in login
    assert json.loads(sl.pending_path(keys[1]).read_text())["payload"]["identity_error"] == "auth_env:CLAUDE_CODE_OAUTH_TOKEN"


def test_queue_unprovable_identity_sends_no_numbers(sl, tmp_path):
    # Fails if: numbers are sent even when the identity cannot be proven (they would land on another account)
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    spawned = []
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-x"}
    assert sl.queue(_opts(sl), _input(), env, 1000.0, lambda k, s: spawned.append(k)) == "spawned"
    payload = json.loads(sl.pending_path(spawned[0]).read_text())["payload"]
    assert payload["identity_error"] == "auth_env:CLAUDE_CODE_OAUTH_TOKEN"
    assert "rate_limits" not in payload and "identity" not in payload and "sk-x" not in json.dumps(payload)


def test_queue_relogin_with_same_numbers_is_due(sl, tmp_path):
    # Fails if: the signature excludes identity: after re-login as another account with unchanged numbers, the new identity waits for the 5-minute keepalive
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    spawned = []
    opts = _opts(sl)
    sl.queue(opts, _input(), {}, 1000.0, lambda k, s: spawned.append(k))
    sl._record(spawned[0], json.loads(sl.pending_path(spawned[0]).read_text())["sig"], "ok", "", 1001.0)
    assert sl.queue(opts, _input(), {}, 1002.0, lambda k, s: spawned.append(k)) == "not_due"
    import os
    _login(tmp_path / ".claude", "w2@x", ORG_TEAM, ACC_TEAM)
    os.utime(tmp_path / ".claude" / ".claude.json", ns=(5, 5))
    assert sl.queue(opts, _input(), {}, 1003.0, lambda k, s: spawned.append(k)) == "spawned"
    assert json.loads(sl.pending_path(spawned[0]).read_text())["payload"]["identity"]["org_uuid"] == ORG_TEAM


def test_queue_overwrites_stale_pending_even_if_numbers_equal_shipped(sl, tmp_path):
    # Fails if: A sent, B queued, latest back to A returns early as "A already sent" and the background then sends stale B
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    spawned = []
    opts = _opts(sl)
    sl.queue(opts, _input(five=10.0), {}, 1000.0, lambda k, s: spawned.append(k))
    key = spawned[0]
    sl._record(key, json.loads(sl.pending_path(key).read_text())["sig"], "ok", "", 1001.0)
    sl.queue(opts, _input(five=20.0), {}, 1002.0, lambda k, s: None)
    assert sl.queue(opts, _input(five=10.0), {}, 1003.0, lambda k, s: None) in ("spawned", "queued")
    assert json.loads(sl.pending_path(key).read_text())["payload"]["rate_limits"]["five_hour"]["used_percentage"] == 10.0
    clock = _Clock(1004.0)
    sl.run_shipper(key, "local", ship_fn=lambda p: pytest.fail("shipped stale numbers"), clock=clock, sleep=clock.sleep)


def test_queue_without_rate_limits_does_nothing(sl):
    # Fails if: non-subscription sessions (no rate_limits) also get queued
    assert sl.queue(_opts(sl), {"model": {}}, {}, 1.0, lambda k, s: pytest.fail("spawned")) == "no_rate_limits"


# ---------------------------------------------------------------- background sending


def _pending(sl, tmp_path, five=42.0, now=1000.0):
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    spawned = []
    sl.queue(_opts(sl), _input(five=five), {}, now, lambda k, s: spawned.append(k))
    return spawned[0] if spawned else sl.state_key(tmp_path / ".claude")


class _Clock:
    def __init__(self, t=2000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_shipper_ships_and_records(sl, tmp_path):
    # Fails if: shipped is not recorded after success (next render resends everything)
    key = _pending(sl, tmp_path)
    sent, clock = [], _Clock()
    assert sl.run_shipper(key, "local", ship_fn=lambda p: sent.append(p) or ("ok", "HTTP 200"),
                          clock=clock, sleep=clock.sleep) == "done"
    assert len(sent) == 1 and sent[0]["identity"]["org_uuid"] == ORG_MAX
    state = json.loads(sl.state_path(key).read_text())
    assert state["shipped_sig"] and state["last_result"].startswith("ok")


def test_shipper_failure_retries_on_backoff_then_gives_up(sl, tmp_path):
    # Fails if: retries hammer without backoff; or it exits on failure (the session's last render is lost even once the network is back); or it waits forever
    key = _pending(sl, tmp_path)
    calls, clock = [], _Clock()
    sl.run_shipper(key, "local", ship_fn=lambda p: calls.append(clock.t) or ("failed", "exit 255"), clock=clock, sleep=clock.sleep)
    state = json.loads(sl.state_path(key).read_text())
    assert len(calls) == 3 and calls[1] - calls[0] >= sl.BACKOFF_BASE and calls[2] - calls[1] >= 2 * sl.BACKOFF_BASE
    assert clock.t - 2000.0 <= sl.RETRY_WAIT_MAX + sl.LINGER and "shipped_sig" not in state
    sent, clock = [], _Clock(3000.0)
    outcomes = iter([("failed", "exit 255"), ("ok", "")])
    other = _pending(sl, tmp_path, five=55.0, now=3000.0)
    json.loads(sl.state_path(other).read_text())
    sl._write_json(sl.state_path(other), {})
    sl.run_shipper(other, "local", ship_fn=lambda p: sent.append(clock.t) or next(outcomes), clock=clock, sleep=clock.sleep)
    assert len(sent) == 2 and json.loads(sl.state_path(other).read_text())["shipped_sig"]


def test_shipper_rejected_is_not_resent(sl, tmp_path):
    # Fails if: after an explicit exporter rejection (identity mismatch) the same payload is resent on every render
    key = _pending(sl, tmp_path)
    clock = _Clock()
    sl.run_shipper(key, "local", ship_fn=lambda p: ("rejected", "HTTP 409"), clock=clock, sleep=clock.sleep)
    calls = []
    sl.run_shipper(key, "local", ship_fn=lambda p: calls.append(1) or ("ok", ""), clock=clock, sleep=clock.sleep)
    assert calls == []


def test_shipper_lingers_and_picks_up_newer_numbers(sl, tmp_path):
    # Fails if: it exits right after sending, so new numbers arriving immediately after (the reply's last render) wait for the next session
    key = _pending(sl, tmp_path)
    sent, clock = [], _Clock()

    def sleep(s):
        clock.sleep(s)
        if len(sent) == 1 and clock.t < 2003:
            _pending(sl, tmp_path, five=77.0, now=clock.t)  # the render process wrote new numbers while the sender subprocess was still alive
    sl.run_shipper(key, "local", ship_fn=lambda p: sent.append(p) or ("ok", ""), clock=clock, sleep=sleep)
    assert [p["rate_limits"]["five_hour"]["used_percentage"] for p in sent] == [42.0, 77.0]


def test_shipper_busy_lock_exits(sl, tmp_path):
    # Fails if: no lock, so two sender subprocesses send the same payload
    import fcntl
    key = _pending(sl, tmp_path)
    holder = sl._lock_file(key)
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert sl.run_shipper(key, "local", ship_fn=lambda p: pytest.fail("shipped while locked")) == "busy"
        assert sl._lock_free(key) is False
    finally:
        holder.close()
    assert sl._lock_free(key) is True


def test_ship_ssh_argv_and_exit_codes(sl):
    # Fails if: payload goes into ssh args (visible in the process table), no BatchMode (hangs on a password prompt), or exit codes inverted
    seen = []

    def run(argv, **kw):
        seen.append((argv, kw))
        return subprocess.CompletedProcess(argv, run.rc, stdout=run.out, stderr="")
    ok, rejected = '{"ok": true, "status": "ok"}', '{"ok": false, "status": "rejected", "detail": "HTTP 409"}'
    for rc, out, want in ((0, ok, "ok"), (3, rejected, "rejected"), (255, "", "failed"),
                          # a wrong gideon-python interpreter also exits 3 (no relay JSON line) / the outer fallback prints [Claude] and exits 0:
                          # both are environment failures: back off and retry, never treat as rejected / accepted
                          (3, "runtime: .venv python 3.15 not found", "failed"), (0, "[Claude]", "failed")):
        run.rc, run.out = rc, out
        assert sl.ship_ssh("server-remote", {"identity": {"org_uuid": "o"}}, run=run)[0] == want
    argv, kw = seen[0]
    assert argv[:4] == ["ssh", "-T", "-o", "BatchMode=yes"] and argv[-1] == sl.RELAY_COMMAND
    assert "org_uuid" in kw["input"] and not any("org_uuid" in a for a in argv)
    assert sl.ship_ssh("bad target; rm", {}, run=run)[0] == "failed"


def test_relay_forwards_and_maps_exit_codes(sl):
    # Fails if: the server-side relay omits the relayed marker, treats bad input as success, or mixes up reject / failure exit codes (the remote decides on resending by them)
    got = []
    code, out = sl.relay(json.dumps({"host": "mac"}), ship_fn=lambda p: got.append(p) or ("ok", "HTTP 200"))
    assert code == 0 and got[0]["relayed"] == "ssh" and json.loads(out)["ok"] is True
    assert sl.relay("not json", ship_fn=lambda p: pytest.fail("sent"))[0] == 3
    assert sl.relay("[1]", ship_fn=lambda p: pytest.fail("sent"))[0] == 3
    assert sl.relay("x" * (sl.MAX_PAYLOAD + 1), ship_fn=lambda p: pytest.fail("sent"))[0] == 3
    assert sl.relay("{}", ship_fn=lambda p: ("rejected", "HTTP 409"))[0] == 3
    assert sl.relay("{}", ship_fn=lambda p: ("failed", "URLError"))[0] == 1
    assert json.loads(sl.relay("not json", ship_fn=lambda p: None)[1])["status"] == "rejected"


def test_relay_crash_is_a_failure_not_statusline_success(sl, monkeypatch):
    # Fails if: an exception inside --relay falls through to the statusline fallback (prints [Claude], exit 0) and the remote sender treats it as delivered
    monkeypatch.setattr(sl, "ship_local", lambda p: (_ for _ in ()).throw(RuntimeError("boom")))
    out = io.StringIO()
    assert sl.main(["--relay"], stdin=io.StringIO("{}"), stdout=out, env={}) == 1
    assert json.loads(out.getvalue())["status"] == "failed"
    result = subprocess.run([sys.executable, str(SVC / "claude_statusline.py"), "--relay"], input="{}",
                            capture_output=True, text=True, timeout=30,
                            env={"HOME": "/nonexistent", "AI_USAGE_SECRET_ENV": "/nonexistent/x",
                                 "AI_USAGE_HOME": "/nonexistent", "PATH": "/usr/bin:/bin"})
    assert result.returncode == 1 and json.loads(result.stdout)["ok"] is False   # no push token: failure, not 0


# ---------------------------------------------------------------- display


def _main(sl, argv, data, env=None, spawn=None):
    out = io.StringIO()
    raw = data if isinstance(data, str) else json.dumps(data)
    sl.main(argv, stdin=io.StringIO(raw), stdout=out, env=env or {}, spawn=spawn or (lambda k, s: None), clock=lambda: 5000.0)
    return out.getvalue()


def test_display_own_line_and_broken_input(sl):
    # Fails if: without --inner no quota is shown, or broken stdin blanks the statusline
    assert _main(sl, ["--host", "server"], _input()) == "[Opus] 5h 42% | 7d 10%\n"
    assert _main(sl, ["claude"], "not json") == "[Claude]\n"


def test_display_inner_gets_same_stdin_and_its_output_is_shown(sl):
    # Fails if: after wrapping the dev harness's usage-wrapper.sh it no longer gets the verbatim stdin (telemetry breaks) or its output is overwritten by ours
    data = _input()
    raw = json.dumps(data)
    assert _main(sl, ["--host", "mac", "--inner", "cat"], raw) == raw
    assert _main(sl, ["--host", "mac", "--inner", "exit 7"], data) == "[Opus] 5h 42% | 7d 10%\n"


def test_inner_backgrounded_telemetry_neither_blocks_nor_dies(sl, tmp_path):
    # Fails if: --inner output is read via a pipe -> a background subshell like the dev-harness wrapper's `( telemetry ) & disown`
    # inherits stdout and EOF only comes when it finishes (statusline hangs); or timeout cleanup kills the whole process group, cutting its telemetry
    import time as _time
    done = tmp_path / "telemetry-done"
    started = _time.monotonic()
    out = sl.run_inner("(sleep 1; touch %s) & printf 'line'" % shlex.quote(str(done)), "{}", timeout=8)
    assert out == "line" and _time.monotonic() - started < 0.9   # did not wait for the 1 s background job
    deadline = _time.monotonic() + 5
    while not done.exists() and _time.monotonic() < deadline:
        _time.sleep(0.05)
    assert done.exists()                                         # background telemetry still completes
    late = tmp_path / "late-telemetry"
    started = _time.monotonic()
    out = sl.run_inner("(sleep 1; touch %s) & printf 'part'; exec sleep 5" % shlex.quote(str(late)), "{}", timeout=0.3)
    assert out == "part" and _time.monotonic() - started < 2.5   # hung itself: timeout kills only it, its partial output is still shown
    deadline = _time.monotonic() + 5
    while not late.exists() and _time.monotonic() < deadline:
        _time.sleep(0.05)
    assert late.exists()                                         # the telemetry it backgrounded was not killed along with it


def test_display_survives_push_errors(sl, monkeypatch):
    # Fails if: an exception in the push step blanks the statusline
    monkeypatch.setattr(sl, "queue", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert _main(sl, ["--host", "mac"], _input()) == "[Opus] 5h 42% | 7d 10%\n"


def test_bad_ship_arg_falls_back_to_local(sl):
    # Fails if: a corrupted --ship in settings lets an arbitrary string become the ssh target
    assert sl.parse_args(["--ship", "ssh:a;b"]).ship == "local"
    assert sl.parse_args(["--ship", "ssh:server-remote"]).ship == "ssh:server-remote"


def test_scripts_run_on_python38(sl):
    # Fails if: pusher / installer use 3.10+ syntax -> rusty's system 3.9 cannot run them and the statusline silently breaks
    for name in ("claude_statusline.py", "install_statusline.py"):
        ast.parse((SVC / name).read_text(encoding="utf-8"), feature_version=(3, 8))


# ---------------------------------------------------------------- installer


@pytest.fixture
def ins(tmp_path, monkeypatch):
    return _load("install_statusline", monkeypatch, tmp_path)


WRAPPER = "bash /Users/alex/code/claude-team-telemetry/statusline/usage-wrapper.sh npx -y ccstatusline@latest"


def test_plan_wraps_foreign_command_verbatim(ins):
    # Fails if: the dev harness's statusline command is replaced / mangled (its telemetry breaks), or quoting is wrong
    new, info = ins.plan_settings({"statusLine": {"type": "command", "command": WRAPPER, "padding": 1}, "model": "x"},
                                  "apply", "/usr/bin/python3", "/h/p/claude_statusline.py", "mac", "ssh:server-remote")
    tokens = shlex.split(new["statusLine"]["command"])
    assert tokens == ["/usr/bin/python3", "/h/p/claude_statusline.py", "--host", "mac", "--ship", "ssh:server-remote",
                      "--inner", WRAPPER]
    assert new["statusLine"]["padding"] == 1 and new["model"] == "x" and info["changed"]


def test_plan_is_idempotent_and_upgrades_legacy(ins):
    # Fails if: each rerun wraps once more (double pushes); or the legacy server form (pushing by dir name `claude`) is not replaced
    args = ("apply", "/usr/bin/python3", "/h/p/claude_statusline.py", "server", "local")
    new, _ = ins.plan_settings({"statusLine": {"type": "command", "command": WRAPPER}}, *args)
    again, info = ins.plan_settings(new, *args)
    assert again is None and info["changed"] is False
    legacy = {"statusLine": {"type": "command", "command": "python3 /home/alex/services/ai_usage/claude_statusline.py claude"}}
    new, _ = ins.plan_settings(legacy, *args)
    assert new["statusLine"]["command"] == "/usr/bin/python3 /h/p/claude_statusline.py --host server --ship local"


def test_plan_refuses_unknown_nesting(ins):
    # Fails if: we wrap again when our script is already someone else's downstream (duplicate pushes / garbled display)
    nested = {"statusLine": {"type": "command", "command": "bash wrapper.sh python3 /x/claude_statusline.py claude"}}
    new, info = ins.plan_settings(nested, "apply", "py", "/p/claude_statusline.py", "mac", "local")
    assert new is None and "fix by hand" in info["problem"]


def test_uninstall_restores_inner_or_removes(ins):
    # Fails if: uninstall cannot restore the original command verbatim
    args = ("/usr/bin/python3", "/h/p/claude_statusline.py", "mac", "ssh:server-remote")
    wrapped, _ = ins.plan_settings({"statusLine": {"type": "command", "command": WRAPPER}}, "apply", *args)
    restored, _ = ins.plan_settings(wrapped, "uninstall", *args)
    assert restored["statusLine"]["command"] == WRAPPER
    own, _ = ins.plan_settings({}, "apply", *args)
    gone, _ = ins.plan_settings(own, "uninstall", *args)
    assert "statusLine" not in gone


def test_run_local_apply_backs_up_writes_and_reads_back(ins, tmp_path):
    # Fails if: settings.json is changed without backup, other keys are dropped, no read-back; or a missing ~/.claude_all is touched
    (tmp_path / ".claude").mkdir()
    settings = tmp_path / ".claude" / "settings.json"
    settings.write_text(json.dumps({"statusLine": {"type": "command", "command": WRAPPER}, "hooks": {"a": 1}}))
    _login(tmp_path / ".claude", "w@x", ORG_MAX, ACC_MAX)
    report = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")
    [entry] = report["dirs"]
    assert entry["verified"] is True and entry["login"] == "w@x" and Path(entry["backup"]).exists()
    assert json.loads(Path(entry["backup"]).read_text())["statusLine"]["command"] == WRAPPER
    doc = json.loads(settings.read_text())
    assert doc["hooks"] == {"a": 1} and "--inner" in doc["statusLine"]["command"]
    pusher = tmp_path / ".local/share/gideon/ai-usage/claude_statusline.py"
    assert pusher.read_bytes() == (SVC / "claude_statusline.py").read_bytes()
    inode = pusher.stat().st_ino
    again = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")
    assert again["dirs"][0]["changed"] is False and "backup" not in again["dirs"][0]
    assert pusher.stat().st_ino != inode   # atomic replace, not truncating the script while it may be running
    check = ins.run_local("rusty", "check", home=tmp_path, source_dir=SVC)
    assert check["dirs"][0]["changed"] is False


def test_installed_command_is_valid_shell_and_keeps_inner_output(ins, tmp_path):
    # Fails if: the command string written to settings does not run in a shell (quoting / path wrong) -> statusline disappears
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"statusLine": {"type": "command", "command": "cat"}}))
    ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python=sys.executable)
    command = json.loads((tmp_path / ".claude" / "settings.json").read_text())["statusLine"]["command"]
    raw = json.dumps({"model": {"display_name": "Opus"}})  # no rate_limits -> nothing queued, no ssh
    out = subprocess.run(["/bin/sh", "-c", command], input=raw, capture_output=True, text=True, timeout=30,
                         env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert out.returncode == 0 and out.stdout == raw


def test_run_remote_copies_then_runs_installer_over_ssh(ins):
    # Fails if: the remote pusher is not copied first, the installer goes in argv instead of stdin, or the remote script is not checked against the repo
    calls = []
    pusher_sha = __import__("hashlib").sha256((SVC / "claude_statusline.py").read_bytes()).hexdigest()

    def run(argv, **kw):
        calls.append((argv, kw))
        if "python3" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"dirs": [], "pusher_sha256": pusher_sha}), stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    report = ins.run_remote("rusty", "rusty", "apply", run=run, source_dir=SVC)
    assert report["pusher_matches_repo"] is True and report["target"] == "rusty"
    (copy_argv, copy_kw), (run_argv, run_kw) = calls
    assert "BatchMode=yes" in copy_argv and copy_kw["input"] == (SVC / "claude_statusline.py").read_text()
    assert run_argv[-6:] == ["python3", "-", "--host", "rusty", "--mode", "apply"] or "--no-copy" in run_argv
    assert run_kw["input"] == (SVC / "install_statusline.py").read_text()
    calls.clear()
    check = ins.run_remote("rusty", "rusty", "check", run=run, source_dir=SVC)
    assert len(calls) == 1 and check["pusher_matches_repo"] is None   # only apply checks the script matches


# ---------------------------------------------------------------- HA cards / REST sensors (ha_usage_cards.py); card text is Chinese by design (family-facing)


@pytest.fixture
def cards(tmp_path, monkeypatch):
    return _load("ha_usage_cards", monkeypatch, tmp_path)


def _dashboard(heading="AI 额度"):
    def card(entity):
        return {"type": "custom:mushroom-template-card", "entity": entity, "primary": entity,
                "secondary": "{% set usage = states('" + entity + "') %}\n暂无额度数据"}
    return {"views": [{"cards": [{"type": "vertical-stack", "cards": [
        {"type": "heading", "heading": heading},
        {"type": "grid", "cards": [card("sensor.claude_5_hour_usage"), card("sensor.claude_weekly_usage")]},
        {"type": "grid", "cards": [card("sensor.claude_all_5_hour_usage"), card("sensor.claude_all_weekly_usage")]},
        {"type": "custom:mushroom-template-card", "entity": "sensor.ubuntu_cpu", "secondary": "keep"}]}]}]}


def test_cards_read_the_quota_sensor_and_families_are_added_once(cards):
    # Red if: the two accounts / windows are swapped; a card computes usage itself or says "剩" (left); codex / agy cards are not added, or a rerun adds another
    config = _dashboard()
    assert cards.patch_config(config) == (cards.WANTED, 6)
    stack = config["views"][0]["cards"][0]["cards"]
    five, weekly = stack[1]["cards"]
    all_weekly = stack[2]["cards"][1]
    for card, account, window in ((five, "claude:claude", "5h"), (weekly, "claude:claude", "7d"),
                                  (all_weekly, "claude:claude_all", "7d")):
        for field in ("secondary", "icon_color"):
            assert "accounts.get('" + account + "')" in card[field] and "'eq', '" + window + "'" in card[field]
        assert card["multiline_secondary"] is True and "剩" not in card["secondary"]
    assert stack[3]["secondary"] == "keep"
    assert [(c["primary"], c["entity"]) for c in stack[4:]] == [("Codex", "sensor.ai_quota"), ("agy", "sensor.ai_quota")]
    assert "'family', 'eq', 'codex'" in stack[4]["secondary"] and "'family', 'eq', 'agy'" in stack[5]["secondary"]
    assert "还没有读数{%- endfor -%}" in stack[5]["secondary"]          # account present with no window: ⛔ not just a bare name
    assert cards.patch_config(config) == (cards.WANTED, 0) and len(stack) == 6
    stack[4]["primary"] = "my own title"
    assert cards.patch_config(config) == (cards.WANTED, 1) and len(stack) == 6
    assert cards.patch_config(_dashboard("Other section"))[0] == set(cards.CARDS)     # heading not found: ⛔ do not guess


def test_card_templates_only_use_fields_the_exporter_sends(cards, tmp_path, monkeypatch):
    # Red if: the exporter renames quota fields and the card still reads the old ones (silently blank in HA); read-time buckets disagree with age_text
    ex = _load("exporter", monkeypatch, tmp_path)
    row = {"account": "codex:a", "family": "codex", "windows": {"7d": {"used_pct": 1}}}
    account = ex.quota_view({"accounts": [row]}, error=None, now=1.0)["accounts"]["codex:a"]
    keys = set(account) | set(account["windows"][0])
    templates = [cards.family_card("codex", "Codex")] + [cards.claude_card(e) for e in cards.CARDS]
    text = "".join(c["secondary"] + c["icon_color"] for c in templates)
    used = set(re.findall(r"\['(\w+)'\]", text)) | set(re.findall(r"selectattr\('(\w+)'", text))
    assert used and used <= keys and {"text", "reset_at", "read_at", "used"} <= used
    for edge in (120, 3600, 48 * 3600):
        assert f"s < {edge}" in cards.MACROS and ex.age_text(edge - 1) != ex.age_text(edge)


def test_rest_yaml_adds_note_sensors_once(cards):
    # Fails if: REST sensors are inserted twice (HA unique_id clash), in the wrong place, or written even when the anchor is gone
    text = "  sensor:\n    - name: Claude All Weekly Reset\n      device_class: timestamp\n" \
           "    - name: Claude Active Sessions\n      x: 1\n"
    new, changed = cards.patch_rest_yaml(text)
    assert changed and new.index("ai_usage_claude_note") < new.index("Claude Active Sessions")
    assert "    - name: Claude Usage Note\n      unique_id: ai_usage_claude_note\n" in new
    assert "value_json.claude.claude_all.data_note" in new
    assert ('    - name: AI Quota\n      unique_id: ai_usage_quota\n' in new
            and '      json_attributes_path: "$.quota"\n      json_attributes:\n        - accounts\n' in new)
    assert yaml.safe_load(new)["sensor"][-2]["name"] == "AI Quota"
    assert cards.patch_rest_yaml(new) == (new, False)
    with pytest.raises(ValueError):
        cards.patch_rest_yaml("nothing here")


def test_rest_yaml_readme_style_anchor_and_partial_install(cards):
    # Fails if: the README style (quoted, 6-space indent) is not found as an anchor / indentation mismatches; or one installed sensor counts as all
    readme = '      - name: "Claude All Weekly Reset"\n        device_class: timestamp\n' \
             '      - name: "Claude Active Sessions"\n        x: 1\n'
    new, changed = cards.patch_rest_yaml(readme)
    assert changed and '      - name: Claude Usage Note\n        unique_id: ai_usage_claude_note\n' in new
    half = readme.replace('      - name: "Claude Active Sessions"', cards.rest_sensor_block("      ", *cards.REST_SENSORS[0])
                          + '      - name: "Claude Active Sessions"')
    new, changed = cards.patch_rest_yaml(half)
    assert changed and new.count("ai_usage_claude_note") == 1 and new.count("ai_usage_claude_all_note") == 1
    assert new.count("ai_usage_quota") == 1
    # hand-edited with quotes / a trailing comment: ⛔ do not treat as absent and insert a second one with the same id
    for written in ('unique_id: "ai_usage_quota"', "unique_id: 'ai_usage_quota'  # quota", "unique_id: ai_usage_quota # x"):
        edited = new.replace("unique_id: ai_usage_quota", written)
        assert cards.patch_rest_yaml(edited) == (edited, False), written


class _FakeWS:
    """The entity registry / state queries are answered from `entry` / `states` (entry=None = no such entity); others reply in order, id following the request."""

    def __init__(self, replies, entry={"unique_id": "ai_usage_quota", "platform": "rest"},
                 states=({"entity_id": "sensor.ai_quota", "state": "ok", "attributes": {"accounts": {}}},)):
        self.replies, self.sent, self.entry, self.pending = list(replies), [], entry, None
        self.states = list(states)

    def send(self, obj):
        self.sent.append(obj)
        if "id" in obj:
            self.pending = obj

    def recv(self):
        if self.pending and self.pending["type"] == "config/entity_registry/get":
            sent, self.pending = self.pending, None
            if self.entry is None:
                return {"id": sent["id"], "success": False, "error": {"code": "not_found"}}
            return {"id": sent["id"], "success": True, "result": dict(self.entry, entity_id=sent["entity_id"])}
        if self.pending and self.pending["type"] == "get_states":
            sent, self.pending = self.pending, None
            return {"id": sent["id"], "success": True, "result": self.states}
        reply = self.replies.pop(0)
        return dict(reply, id=self.pending["id"]) if "id" in reply else reply


def test_update_dashboard_saves_then_reads_back(cards):
    # Fails if: success is claimed without read-back; or it saves even when the layout changed (4 cards not found)
    config = _dashboard()
    patched = json.loads(json.dumps(config))
    cards.patch_config(patched)
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"},
                  {"id": 1, "success": True, "result": config},
                  {"id": 2, "success": True, "result": config},
                  {"id": 3, "success": True, "result": None},
                  {"id": 4, "success": True, "result": patched}])
    assert cards.update_dashboard(ws, "tok") == {"found": 6, "changed": 6, "verified": True,
                                                 "readback_matches_saved": True, "backup": None}
    assert [m.get("type") for m in ws.sent] == ["auth", "config/entity_registry/get", "get_states", "lovelace/config",
                                                "lovelace/config", "lovelace/config/save", "lovelace/config",
                                                "config/entity_registry/get", "get_states"]
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"}, {"id": 1, "success": True, "result": config},
                  {"id": 2, "success": True, "result": config}, {"id": 3, "success": True, "result": None},
                  {"id": 4, "success": True, "result": patched}])

    def renamed(config):
        ws.entry = None                  # renamed during the save, after the initial check

    assert cards.update_dashboard(ws, "tok", backup=renamed)["verified"] is False
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"}, {"id": 1, "success": True, "result": config},
                  {"id": 2, "success": True, "result": config}, {"id": 3, "success": True, "result": None},
                  {"id": 4, "success": True, "result": {"views": []}}])
    assert cards.update_dashboard(ws, "tok")["verified"] is False   # an empty read-back does not count as success
    dup = _dashboard()
    dup["views"][0]["cards"][0]["cards"][2]["cards"][1]["entity"] = "sensor.claude_all_5_hour_usage"
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"}, {"id": 1, "success": True, "result": dup}])
    with pytest.raises(RuntimeError):   # duplicate among the 4 cards / claude_all_weekly missing: must not save
        cards.update_dashboard(ws, "tok")
    broken = {"views": []}
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"}, {"id": 1, "success": True, "result": broken}])
    with pytest.raises(RuntimeError):
        cards.update_dashboard(ws, "tok")
    assert all(m.get("type") != "lovelace/config/save" for m in ws.sent)


def test_family_cards_are_recognised_after_hand_edits_and_old_install(cards):
    # Red if: after hand edits to filter quotes / spaces or a move out of the section, a rerun appends another; the previous install (no family tag) is not recognised; a user's own card is overwritten
    config = _dashboard()
    cards.patch_config(config)
    stack = config["views"][0]["cards"][0]["cards"]
    codex, agy = stack[4], stack[5]
    codex["secondary"] = codex["secondary"].replace("'family', 'eq', 'codex'", '"family",  "eq",  "codex"')
    agy["secondary"] = agy["secondary"].replace(cards._family_tag("agy"), "")          # as the previous install left it
    own = {"type": cards.TEMPLATE_CARD, "entity": cards.QUOTA_SENSOR,
           "secondary": "{{ accounts.values() | selectattr('family', 'eq', 'codex') | list | count }}"}
    config["views"][0]["cards"].append({"type": "vertical-stack", "cards": [own, stack.pop(4)]})
    before = dict(own)
    codex["entity"] = "sensor.ubuntu_cpu"                       # only the bound entity changed: still recognised while the tag is there
    assert cards.patch_config(config) == (cards.WANTED, 2)
    assert codex["entity"] == cards.QUOTA_SENSOR
    assert own == before
    managed = [c for c in cards._cards(config) if c.get("entity") == cards.QUOTA_SENSOR and c is not own]
    assert sorted(c["secondary"] for c in managed) == sorted(
        cards.family_card(f, t)["secondary"] for f, t in cards.FAMILY_CARDS)
    assert cards.patch_config(config) == (cards.WANTED, 0)
    copy = dict(managed[0], secondary=managed[0]["secondary"] + " old")        # a copy that was not updated
    stack.append(copy)
    assert cards.patch_config(config) == (cards.WANTED, 1) and copy["secondary"] == managed[0]["secondary"]


def test_dashboard_backup_holds_what_the_save_replaces(cards, tmp_path):
    # Red if: another backup slips between the recheck read and the save (others' saves from then get overwritten); the backup is the stale on-disk version, not the one in HA
    # about to be replaced; or the save goes ahead after a failed backup
    old = _dashboard()
    newer = _dashboard()
    newer["title"] = "just saved by someone else"
    patched = json.loads(json.dumps(newer))
    cards.patch_config(patched)
    storage = tmp_path / "lovelace.mushroom_dashboard"
    storage.write_text(json.dumps({"version": 1, "key": "lovelace.mushroom_dashboard", "data": {"config": old}}),
                       encoding="utf-8")                              # disk stays old (HA has not flushed)
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"},
                  {"id": 1, "success": True, "result": old},
                  {"id": 2, "success": True, "result": newer},
                  {"id": 3, "success": True, "result": newer},
                  {"id": 4, "success": True, "result": None},
                  {"id": 5, "success": True, "result": patched}])

    def backup(config):
        ws.sent.append({"type": "backup"})
        return cards.backup_storage(config, str(storage))

    result = cards.update_dashboard(ws, "tok", backup=backup)
    assert [m["type"] for m in ws.sent if m["type"] in ("backup", "lovelace/config", "lovelace/config/save")][-4:] == [
        "backup", "lovelace/config", "lovelace/config/save", "lovelace/config"]
    assert json.loads(Path(result["backup"]).read_text(encoding="utf-8")) == {
        "version": 1, "key": "lovelace.mushroom_dashboard", "data": {"config": newer}}   # same envelope, config is HA's version
    assert cards.backup_storage(newer, str(tmp_path / "nope")) is None

    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"},
                  {"id": 1, "success": True, "result": old}, {"id": 2, "success": True, "result": old}])

    def broken(config):
        raise OSError("disk full")

    with pytest.raises(OSError):
        cards.update_dashboard(ws, "tok", backup=broken)
    assert all(m.get("type") != "lovelace/config/save" for m in ws.sent)


@pytest.mark.parametrize("entry", [None, {"unique_id": "someone_elses", "platform": "rest"},
                                   {"unique_id": "ai_usage_quota", "platform": "template"},
                                   {"unique_id": "ai_usage_quota", "platform": "rest", "disabled_by": "user"}])
def test_dashboard_refuses_when_the_quota_sensor_is_not_ours(cards, entry):
    # Red if: the sensor was renamed / got a suffix (sensor.ai_quota missing or someone else's) and the card is saved, reads the wrong entity and still reports verified
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"},
                  {"id": 1, "success": True, "result": _dashboard()}], entry=entry)
    with pytest.raises(RuntimeError, match="sensor.ai_quota|not_found"):
        cards.update_dashboard(ws, "tok")
    assert [m.get("type") for m in ws.sent] == ["auth", "config/entity_registry/get"]


@pytest.mark.parametrize("states", [(), ({"entity_id": "sensor.ai_quota", "state": "unavailable",
                                          "attributes": {"restored": True}},),
                                    ({"entity_id": "sensor.ai_quota", "state": "ok", "attributes": {}},)])
def test_dashboard_refuses_when_the_quota_sensor_has_no_data(cards, states):
    # Red if: the REST config is gone but the registration remains (or the exporter is unreadable), and switching the card still reports verified
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"},
                  {"id": 1, "success": True, "result": _dashboard()}], states=states)
    with pytest.raises(RuntimeError, match="no data"):
        cards.update_dashboard(ws, "tok")
    assert all(not str(m.get("type")).startswith("lovelace/") for m in ws.sent)


def test_ws_frames_roundtrip_large_fragmented_and_ping(cards):
    # Fails if: large messages (dashboard 80 KB+, 127-byte length header) / fragments / an interleaved ping are mis-read
    import socket
    import struct
    import threading
    a, b = socket.socketpair()
    try:
        ws = cards.WS(sock=a)
        b.settimeout(3)
        body = json.dumps({"id": 1, "result": "x" * 70000}).encode()
        half = len(body) // 2
        frames = bytes([0x01, 127]) + struct.pack("!Q", half) + body[:half]
        frames += bytes([0x89, 0])                                      # ping
        frames += bytes([0x80, 127]) + struct.pack("!Q", len(body) - half) + body[half:]
        err: list[OSError] = []

        def _send() -> None:
            try:
                b.sendall(frames)
            except OSError as exc:
                err.append(exc)

        t = threading.Thread(target=_send, daemon=True)
        t.start()
        assert ws.recv()["result"] == "x" * 70000
        t.join(timeout=3)
        assert not t.is_alive() and not err
        assert b.recv(6)[:2] == bytes([0x8A, 0x80])   # the ping in the middle got an empty-payload pong (2-byte header + 4-byte mask)
        ws.send({"type": "auth", "access_token": "t"})
        head = b.recv(2)
        assert head[0] == 0x81 and head[1] & 0x80   # client frames must be masked
    finally:
        a.close()
        b.close()


def test_rest_yaml_ignores_commented_sensor_and_cards_fix_multiline(cards):
    # Fails if: a commented-out unique_id counts as installed (not added, read-back still succeeds); or the template is right but multiline is off (note truncated) and still counts
    text = "    # unique_id: ai_usage_claude_note\n    # unique_id: ai_usage_claude_all_note\n" \
           "    - name: Claude Active Sessions\n"
    new, changed = cards.patch_rest_yaml(text)
    assert changed and "\n      unique_id: ai_usage_claude_note\n" in new
    config = _dashboard()
    cards.patch_config(config)
    config["views"][0]["cards"][0]["cards"][1]["cards"][0]["multiline_secondary"] = False
    assert cards.patch_config(config)[1] == 1


def test_split_existing_refuses_extra_tail(ins):
    # Fails if: a hand-added `&& ...` after our wrapped command is silently dropped on reinstall / uninstall
    tail = "/usr/bin/python3 /h/p/claude_statusline.py --host mac --ship local && echo hi"
    assert "extra parts" in ins.split_existing(tail)[2]
    assert "extra parts" in ins.split_existing(tail.replace("&& echo hi", "&& true"))[2]   # an even-token tail is blocked too
    assert ins.split_existing("/usr/bin/python3 /h/p/claude_statusline.py --host mac --ship local --inner cat") == (True, "cat", None)
    assert ins.split_existing("python3 /h/claude_statusline.py claude") == (True, "", None)


def test_backup_unique_within_same_second(ins, tmp_path):
    # Fails if: install then uninstall in the same second makes the second backup overwrite the original settings.json
    path = tmp_path / "settings.json"
    path.write_text('{"v": 1}')
    first = ins.write_settings(path, {"v": 2}, "20261120000000")
    second = ins.write_settings(path, {"v": 3}, "20261120000000")
    assert first != second and json.loads(Path(first).read_text()) == {"v": 1}
    assert json.loads(Path(second).read_text()) == {"v": 2}


def _settings(home: Path, name: str = ".claude", command: str = "cat") -> Path:
    (home / name).mkdir(parents=True, exist_ok=True)
    path = home / name / "settings.json"
    path.write_text(json.dumps({"statusLine": {"type": "command", "command": command}}))
    return path


def test_concurrent_settings_save_is_not_overwritten(ins, tmp_path, monkeypatch):
    # Fails if: Claude Code / another installer saved between our settings.json read and the atomic replace, and our stale snapshot overwrote it
    path = _settings(tmp_path)
    theirs = json.dumps({"statusLine": {"type": "command", "command": "cat"}, "model": "opus"})
    real_plan = ins.plan_settings

    def plan_then_someone_saves(*a, **k):
        out = real_plan(*a, **k)
        path.write_text(theirs)                 # someone saved after our read and before our write
        return out
    monkeypatch.setattr(ins, "plan_settings", plan_then_someone_saves)
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert "changed while installing" in entry["problem"] and path.read_text() == theirs
    assert not list(tmp_path.glob(".claude/settings.json.bak-gideon-*"))
    monkeypatch.setattr(ins, "plan_settings", real_plan)
    real_make_temp = ins._make_temp

    def make_temp_then_someone_saves(*a, **k):
        out = real_make_temp(*a, **k)
        path.write_text(theirs + " ")           # saved again after backup, before replace
        return out
    monkeypatch.setattr(ins, "_make_temp", make_temp_then_someone_saves)
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, copy_pusher=False, python="/usr/bin/python3")["dirs"]
    assert "changed while installing" in entry["problem"] and path.read_text() == theirs + " "
    assert sorted(p.name for p in (tmp_path / ".claude").iterdir() if not p.name.startswith("settings.json.bak")) \
        == ["settings.json"]                    # the temp file is cleaned up too


def test_installers_on_same_dir_are_serialized(ins, tmp_path):
    # Fails if: two installers edit the same config dir concurrently and overwrite each other with stale snapshots
    import fcntl
    import os
    import threading
    _settings(tmp_path)
    ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")   # copy the pusher first
    fd = os.open(str(tmp_path / ".claude"), os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    done = []
    worker = threading.Thread(target=lambda: done.append(ins.run_local("rusty", "uninstall", home=tmp_path)))
    worker.start()
    worker.join(0.5)
    assert not done                             # waits for the directory lock without touching settings.json
    os.close(fd)
    worker.join(10)
    assert done and done[0]["dirs"][0]["verified"] is True


def test_symlinked_settings_stays_a_symlink(ins, tmp_path):
    # Fails if: settings.json is a symlink to centrally managed config and os.replace turns it into a regular file;
    # uninstall cannot restore the symlink either, so later config sync breaks
    import os
    shared = tmp_path / "dotfiles" / "claude-settings.json"
    shared.parent.mkdir()
    shared.write_text(json.dumps({"statusLine": {"type": "command", "command": "cat"}}))
    (tmp_path / ".claude").mkdir()
    link = tmp_path / ".claude" / "settings.json"
    os.symlink(str(shared), str(link))
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert entry["verified"] is True and link.is_symlink() and "--inner" in json.loads(shared.read_text())["statusLine"]["command"]
    ins.run_local("rusty", "uninstall", home=tmp_path)
    assert link.is_symlink() and json.loads(shared.read_text())["statusLine"]["command"] == "cat"


def _shared_settings(tmp_path: Path, name: str = "settings.json") -> Path:
    shared = tmp_path / "dotfiles" / name
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_text(json.dumps({"statusLine": {"type": "command", "command": "cat"}, "model": "opus"}))
    return shared


def test_installers_on_dirs_symlinked_to_same_settings_are_serialized(ins, tmp_path, monkeypatch):
    # Fails if: ~/.claude and ~/.claude_all settings.json symlink to one file and each installer locks only its own config dir --
    # b has passed its comparison and is about to replace while a reads -> compares -> replaces, then b overwrites a wholesale; both report verified.
    # Two homes with one dir each so each thread touches one config dir (the real case is two dirs in one home; same for the lock)
    import os
    import threading
    shared = _shared_settings(tmp_path)
    homes = {}
    for who, name in (("b", ".claude"), ("a", ".claude_all")):
        (tmp_path / who / name).mkdir(parents=True)
        os.symlink(str(shared), str(tmp_path / who / name / "settings.json"))
        homes[who] = tmp_path / who
    real_replace = os.replace
    b_at_replace, release = threading.Event(), threading.Event()

    def replace(src, dst, *a, **k):
        if threading.current_thread().name == "b" and str(dst).endswith("settings.json"):
            b_at_replace.set()                  # b's final comparison passed; parked right before replacing
            release.wait(10)
        return real_replace(src, dst, *a, **k)
    monkeypatch.setattr(ins.os, "replace", replace)
    reports = {}

    def run(who):
        reports[who] = ins.run_local("rusty", "apply", home=homes[who], source_dir=SVC, python="/usr/bin/python3")
    b = threading.Thread(target=run, args=("b",), name="b", daemon=True)
    a = threading.Thread(target=run, args=("a",), name="a", daemon=True)
    try:
        b.start()
        assert b_at_replace.wait(10)
        a.start()
        a.join(0.5)
        waited = a.is_alive()
    finally:
        release.set()
        b.join(10)
        a.join(10)
    assert waited                               # b holds the lock on the shared settings.json, so a must wait
    [entry_b], [entry_a] = reports["b"]["dirs"], reports["a"]["dirs"]
    assert entry_b["verified"] is True and entry_a["verified"] is True
    final = json.loads(shared.read_text())
    assert final["statusLine"]["command"] == entry_a["after"] and final["model"] == "opus"   # a, running later, was not overwritten by b


def _probe_locked(ins, directory: Path) -> bool:
    """Whether another installer could lock this directory right now (False = someone holds it)."""
    import os
    probe = os.open(str(directory), os.O_RDONLY)
    try:
        ins.fcntl.flock(probe, ins.fcntl.LOCK_EX | ins.fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(probe)


@pytest.mark.parametrize("how", ["repoint", "swap_dir"])
def test_target_changed_before_lock_relocks_what_is_written(ins, tmp_path, monkeypatch, how):
    # Fails if: the symlink is retargeted (repoint) / the real dir is swapped wholesale (swap_dir, path string unchanged) between resolve and lock,
    # and it writes holding the old dir's lock -- the written file is unlocked; fails without re-resolving / checking the dir inode after locking. Must release and relock the new one
    import os
    old = _shared_settings(tmp_path, "old.json")
    (tmp_path / ".claude").mkdir()
    link = tmp_path / ".claude" / "settings.json"
    os.symlink(str(old), str(link))
    if how == "repoint":
        written, untouched = _shared_settings(tmp_path / "x", "new.json"), old
    else:
        written, untouched = old, tmp_path / "moved" / "old.json"
    real_flock, real_replace, locks, held = ins.fcntl.flock, os.replace, [], []

    def flock(fd, op):
        if not locks:                           # after resolving, before locking
            if how == "repoint":
                link.unlink()
                os.symlink(str(written), str(link))
            else:
                os.rename(str(old.parent), str(untouched.parent))
                _shared_settings(tmp_path, "old.json")
        locks.append(fd)
        return real_flock(fd, op)

    def replace(src, dst, *a, **k):
        if str(dst).endswith(".json"):          # at the moment of replacing: which dir got it, and can another installer lock it
            dir_fd = k.get("dst_dir_fd")
            into = os.fstat(dir_fd) if dir_fd is not None else os.stat(os.path.dirname(str(dst)))
            held.append((os.path.basename(str(dst)), os.path.samestat(into, os.stat(str(written.parent))),
                         _probe_locked(ins, written.parent)))
        return real_replace(src, dst, *a, **k)
    monkeypatch.setattr(ins.fcntl, "flock", flock)
    monkeypatch.setattr(ins.os, "replace", replace)
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert entry["verified"] is True and held == [(written.name, True, True)]   # the file written is in a directory we hold
    assert "--inner" in json.loads(written.read_text())["statusLine"]["command"]
    assert json.loads(untouched.read_text())["statusLine"]["command"] == "cat"


@pytest.mark.parametrize("how", ["repoint", "swap_dir"])
@pytest.mark.parametrize("when", ["after_read", "before_replace"])
def test_target_changed_while_installing_writes_nothing(ins, tmp_path, monkeypatch, when, how):
    # Fails if: after lock + read, the symlink is retargeted to an identical copy (repoint) / the locked dir is replaced by a new one at the same path (swap_dir,
    # undetectable by path string) and it still writes the unlocked copy -- another installer editing it is overwritten;
    # must record a problem and touch neither (after_read is caught before backup -- dropping that check leaves an extra backup; before_replace relies on the pre-replace check)
    import os
    old = _shared_settings(tmp_path, "old.json")
    (tmp_path / ".claude").mkdir()
    link = tmp_path / ".claude" / "settings.json"
    os.symlink(str(old), str(link))
    if how == "repoint":
        live, kept = _shared_settings(tmp_path / "x", "new.json"), old
    else:
        live, kept = old, tmp_path / "moved" / "old.json"      # after the swap, the old path holds the same-named file in the new dir
    pristine = old.read_bytes()

    def change():
        if how == "repoint":
            link.unlink()
            os.symlink(str(live), str(link))
        else:
            os.rename(str(old.parent), str(kept.parent))
            _shared_settings(tmp_path, "old.json")
    attr = "plan_settings" if when == "after_read" else "_make_temp"
    real = getattr(ins, attr)

    def then_change(*a, **k):
        out = real(*a, **k)
        change()
        return out
    monkeypatch.setattr(ins, attr, then_change)
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert "changed while installing" in entry["problem"]
    assert live.read_bytes() == pristine and kept.read_bytes() == pristine
    backups = list((tmp_path / ".claude").glob("settings.json.bak-gideon-*"))
    assert len(backups) == (0 if when == "after_read" else 1)
    # temp file cleaned up even if the dir moved (deleting by the old path would leave a full settings copy in the moved dir)
    assert [p.name for d in {live.parent, kept.parent} for p in d.iterdir() if p.name.startswith(".")] == []


def test_symlink_flipped_away_and_back_never_writes_unlocked_file(ins, tmp_path, monkeypatch):
    # Fails if: the symlink is re-resolved at write time: it points to B at resolve time and back to the locked A at check time, same content ->
    # writes the unlocked B; only the locked file may be written (detecting the retarget at check time and recording a problem is also fine)
    import os
    old, other = _shared_settings(tmp_path, "old.json"), _shared_settings(tmp_path / "x", "other.json")
    (tmp_path / ".claude").mkdir()
    link = tmp_path / ".claude" / "settings.json"
    os.symlink(str(old), str(link))
    pristine = other.read_bytes()
    real_plan, real_realpath = ins.plan_settings, ins.os.path.realpath
    state = {"armed": False, "flipped": False}

    def plan(*a, **k):
        out = real_plan(*a, **k)
        state["armed"] = True                   # after locking and reading
        return out

    def realpath(p, *a, **k):
        if state["armed"] and not state["flipped"] and str(p) == str(link):
            state["flipped"] = True
            link.unlink()
            os.symlink(str(other), str(link))   # points to B at resolve time ...
            try:
                return real_realpath(p, *a, **k)
            finally:
                link.unlink()
                os.symlink(str(old), str(link))  # ... then right back to A
        return real_realpath(p, *a, **k)
    monkeypatch.setattr(ins, "plan_settings", plan)
    monkeypatch.setattr(ins.os.path, "realpath", realpath)
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert state["flipped"] and other.read_bytes() == pristine
    wrapped = "--inner" in json.loads(old.read_text())["statusLine"]["command"]
    assert (entry.get("verified") is True and wrapped) or ("changed while installing" in entry["problem"] and not wrapped)


def test_lock_target_dir_briefly_missing_is_retried(ins, tmp_path, monkeypatch):
    # Fails if: os.open raises FileNotFoundError while the real dir is renamed away and back; without a retry the whole dir install fails;
    # only a dir that stays missing should be reported as FileNotFoundError (not as "changing")
    import os
    shared = _shared_settings(tmp_path)
    (tmp_path / ".claude").mkdir()
    os.symlink(str(shared), str(tmp_path / ".claude" / "settings.json"))
    away = tmp_path / "away"
    os.rename(str(shared.parent), str(away))   # the dir is missing at the start
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            os.rename(str(away), str(shared.parent))   # back after a moment
    monkeypatch.setattr(ins.time, "sleep", sleep)
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert entry["verified"] is True and "--inner" in json.loads(shared.read_text())["statusLine"]["command"]
    os.rename(str(shared.parent), str(away))
    monkeypatch.setattr(ins.time, "sleep", lambda seconds: None)
    [entry] = ins.run_local("rusty", "uninstall", home=tmp_path)["dirs"]
    assert entry["problem"].startswith("FileNotFoundError")


def test_dir_swapped_out_and_back_around_final_check_never_writes_unlocked_dir(ins, tmp_path, monkeypatch):
    # Fails if: temp file / replace use absolute paths -- the path holds another dir Y when the temp file is created, the locked
    # X is back at the final check (passes), and it is Y again at replace, so the stale snapshot lands in unlocked Y. Writes may only land in the locked dir inode;
    # X is then gone from the path, read-back shows it did not take effect (verified False), and Y is untouched
    import os
    shared = _shared_settings(tmp_path)
    (tmp_path / ".claude").mkdir()
    os.symlink(str(shared), str(tmp_path / ".claude" / "settings.json"))
    stage, moved = tmp_path / "stage" / "dotfiles", tmp_path / "moved"
    _shared_settings(tmp_path / "stage")
    pristine = shared.read_bytes()

    def to_y():                                  # path now holds Y (X moved to moved)
        os.rename(str(shared.parent), str(moved))
        os.rename(str(stage), str(shared.parent))

    def to_x():
        os.rename(str(shared.parent), str(stage))
        os.rename(str(moved), str(shared.parent))
    real_backup, real_holds, state = ins._backup, ins._lock_holds, {"armed": False}

    def backup(*a, **k):
        out = real_backup(*a, **k)
        to_y()                                   # after backup, before creating the temp file
        state["armed"] = True
        return out

    def holds(*a, **k):
        if not state["armed"]:
            return real_holds(*a, **k)
        state["armed"] = False
        to_x()                                   # X is back at the final check ...
        try:
            return real_holds(*a, **k)
        finally:
            to_y()                               # ... and swapped to Y again right after
    monkeypatch.setattr(ins, "_backup", backup)
    monkeypatch.setattr(ins, "_lock_holds", holds)
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert shared.read_bytes() == pristine                                    # Y (now at the path) was not written
    assert entry.get("verified") is not True
    assert [p.name for d in (shared.parent, moved) for p in d.iterdir() if p.name.startswith(".")] == []


def test_symlink_through_missing_dir_is_not_written(ins, tmp_path):
    # Fails if: the symlink points at missing/../settings.json; realpath folds missing/.. lexically onto a real
    # file while the kernel resolves the symlink to ENOENT; the installer edits that file and only read-back errors. Must write nothing and record a problem
    import os
    shared = _shared_settings(tmp_path)
    (tmp_path / ".claude").mkdir()
    os.symlink(str(shared.parent / "missing" / ".." / "settings.json"), str(tmp_path / ".claude" / "settings.json"))
    pristine = shared.read_bytes()
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert entry.get("problem") and entry.get("verified") is not True
    assert shared.read_bytes() == pristine and list(shared.parent.iterdir()) == [shared]


def test_symlink_repointed_after_lock_before_read_is_not_reported_done(ins, tmp_path, monkeypatch):
    # Fails if: the symlink is retargeted after locking and before the first read, the old target is read; it is already installed -> "no change"
    # while the live file is left uninstalled. Must record a problem and leave the new target alone
    import os
    old, new = _shared_settings(tmp_path, "old.json"), _shared_settings(tmp_path / "x", "new.json")
    (tmp_path / ".claude").mkdir()
    link = tmp_path / ".claude" / "settings.json"
    os.symlink(str(old), str(link))
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert entry["verified"] is True                                          # old target already installed
    pristine, real_lock = new.read_bytes(), ins._lock_target

    def lock_then_repoint(path):
        out = real_lock(path)
        link.unlink()
        os.symlink(str(new), str(link))
        return out
    monkeypatch.setattr(ins, "_lock_target", lock_then_repoint)
    [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    assert "changed while installing" in (entry.get("problem") or "") and new.read_bytes() == pristine


def test_unreadable_target_dir_is_refused_with_clear_reason(ins, tmp_path):
    # Fails if: the real directory is write + execute only, not readable -- the lock and dir-fd reads/writes need to open it;
    # must not silently fall back to unlocked writes (clobbering again); write nothing and say read permission is missing
    import os
    shared = _shared_settings(tmp_path)
    (tmp_path / ".claude").mkdir()
    os.symlink(str(shared), str(tmp_path / ".claude" / "settings.json"))
    pristine = shared.read_bytes()
    os.chmod(str(shared.parent), 0o300)
    try:
        [entry] = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")["dirs"]
    finally:
        os.chmod(str(shared.parent), 0o755)
    assert "read permission" in entry["problem"] and shared.read_bytes() == pristine


def test_server_install_requires_symlinked_pusher_matches_checkout(ins, tmp_path):
    # Fails if: server does not copy, the symlinked main clone is still old, and it writes new args and reports success that the old script cannot parse
    path = _settings(tmp_path)
    pusher = tmp_path / "services" / "ai_usage" / "claude_statusline.py"
    pusher.parent.mkdir(parents=True)
    pusher.write_text("# old pusher\n")
    report = ins.run_local("server", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")
    assert "does not match" in report["error"] and json.loads(path.read_text())["statusLine"]["command"] == "cat"
    pusher.write_bytes((SVC / "claude_statusline.py").read_bytes())
    report = ins.run_local("server", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")
    assert "error" not in report and report["dirs"][0]["verified"] is True


def test_one_dir_io_error_still_reports_the_other(ins, tmp_path, monkeypatch):
    # Fails if: an OSError reading/writing the second dir crashes the process, and the first dir's backup and result (already changed) are lost
    first = _settings(tmp_path, ".claude")
    _settings(tmp_path, ".claude_all")
    real = ins._read_bytes

    def flaky(path, *a, **k):
        if ".claude_all" in str(path):
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **k)
    monkeypatch.setattr(ins, "_read_bytes", flaky)
    report = ins.run_local("rusty", "apply", home=tmp_path, source_dir=SVC, python="/usr/bin/python3")
    ok, bad = report["dirs"]
    assert ok["verified"] is True and Path(ok["backup"]).exists() and "--inner" in first.read_text()
    assert bad["dir"] == "~/.claude_all" and bad["problem"].startswith("PermissionError")


def test_expect_sha_mismatch_leaves_settings_alone(ins, tmp_path):
    # Fails if: settings are changed even though the copied remote pusher differs from the repo (corrupted / overwritten concurrently)
    (tmp_path / ".claude").mkdir()
    settings = tmp_path / ".claude" / "settings.json"
    settings.write_text(json.dumps({"statusLine": {"type": "command", "command": "cat"}}))
    pusher = tmp_path / ".local/share/gideon/ai-usage/claude_statusline.py"
    pusher.parent.mkdir(parents=True)
    pusher.write_text("broken")
    report = ins.run_local("rusty", "apply", copy_pusher=False, home=tmp_path, expect_sha="0" * 64)
    assert "does not match" in report["error"] and json.loads(settings.read_text())["statusLine"]["command"] == "cat"


def test_remote_copy_uses_unique_temp_and_mismatch_fails(ins, monkeypatch):
    # Fails if: remote copy uses a fixed .tmp (concurrent installs clobber each other); or a read-back hash mismatch still exits 0
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if "python3" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"dirs": [], "pusher_sha256": "bad"}), stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    report = ins.run_remote("rusty", "rusty", "apply", run=run, source_dir=SVC)
    assert "mktemp" in calls[0][-1] and "--expect-sha" in calls[1]
    assert report["pusher_matches_repo"] is False
    monkeypatch.setattr(ins, "run_remote", lambda *a, **k: report)
    assert ins.main(["--host", "rusty", "--target", "rusty", "--apply"]) == 1


def test_remote_partial_failure_keeps_full_report(ins, monkeypatch, capsys):
    # Fails if: on a non-zero remote exit (one dir changed, another failed) the caller drops the full report and only says "remote run failed",
    # hiding that ~/.claude was changed
    remote = {"dirs": [{"dir": "~/.claude", "changed": True, "verified": True, "backup": "/b"},
                       {"dir": "~/.claude_all", "problem": "settings.json unreadable: x"}], "pusher_sha256": "s"}

    def run(argv, **kw):
        if "python3" in argv:
            return subprocess.CompletedProcess(argv, 1, stdout=json.dumps(remote), stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    report = ins.run_remote("rusty", "rusty", "uninstall", run=run, source_dir=SVC)
    assert "error" not in report and report["remote_exit"] == 1 and report["dirs"] == remote["dirs"]
    monkeypatch.setattr(ins, "run_remote", lambda *a, **k: report)
    assert ins.main(["--host", "rusty", "--target", "rusty", "--uninstall"]) == 1
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["dirs"][0]["verified"] is True and printed["dirs"][0]["backup"] == "/b"
    clean = dict(report, dirs=report["dirs"][:1])                     # report shows no problem but the remote exited non-zero: still a failure
    monkeypatch.setattr(ins, "run_remote", lambda *a, **k: clean)
    assert ins.main(["--host", "rusty", "--target", "rusty", "--uninstall"]) == 1


def test_remote_uninstall_does_not_require_current_pusher(ins, monkeypatch):
    # Fails if: a successful uninstall is reported as failed only because the remote pusher is missing / old
    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(
            {"dirs": [{"dir": "~/.claude", "changed": True, "verified": True}], "pusher_sha256": None}), stderr="")
    report = ins.run_remote("rusty", "rusty", "uninstall", run=run, source_dir=SVC)
    assert report["pusher_matches_repo"] is None and report["remote_exit"] == 0
    monkeypatch.setattr(ins, "run_remote", lambda *a, **k: report)
    assert ins.main(["--host", "rusty", "--target", "rusty", "--uninstall"]) == 0


def test_ws_ping_is_answered_with_pong(cards):
    # Fails if: no pong for a ping (a server with heartbeats drops the connection, failing dashboard save / read-back)
    import socket
    a, b = socket.socketpair()
    try:
        ws = cards.WS(sock=a)
        b.settimeout(3)                                              # fail rather than hang when no pong arrives
        b.sendall(bytes([0x89, 2]) + b"hb" + bytes([0x81, 2]) + b"{}")
        assert ws.recv() == {}
        head = b.recv(2)
        assert head[0] == 0x8A and head[1] == 0x80 | 2           # FIN + pong, masked, 2-byte payload
        mask, body = b.recv(4), b.recv(2)
        assert bytes(x ^ mask[i % 4] for i, x in enumerate(body)) == b"hb"
    finally:
        a.close()
        b.close()


def test_update_dashboard_rereads_before_save_and_keeps_concurrent_edit(cards):
    # Fails if: someone edited another card in the UI between read -> edit -> save and we save our original copy wholesale, silently overwriting it
    first = _dashboard()
    edited = _dashboard()
    edited["views"][0]["cards"].append({"type": "markdown", "content": "someone else's edit"})
    want = json.loads(json.dumps(edited))
    cards.patch_config(want)
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"},
                  {"id": 1, "success": True, "result": first},
                  {"id": 2, "success": True, "result": edited},      # re-read before saving: changed
                  {"id": 3, "success": True, "result": edited},      # re-read after redoing on the new version: unchanged
                  {"id": 4, "success": True, "result": None},
                  {"id": 5, "success": True, "result": want}])
    result = cards.update_dashboard(ws, "tok")
    [save] = [m for m in ws.sent if m.get("type") == "lovelace/config/save"]
    assert save["config"] == want and save["id"] == 6                 # what is saved includes the other person's change
    assert result == {"found": 6, "changed": 6, "verified": True, "readback_matches_saved": True, "backup": None}
    ids = [m["id"] for m in ws.sent if "id" in m]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)           # HA requires increasing ids
    ws = _FakeWS([{"type": "auth_required"}, {"type": "auth_ok"},     # reread finds someone already installed it: nothing changed this time
                  {"id": 1, "success": True, "result": first}, {"id": 2, "success": True, "result": want},
                  {"id": 3, "success": True, "result": want}])
    result = cards.update_dashboard(ws, "tok", backup=lambda config: "/x.bak")
    assert result["changed"] == 0 and result["backup"] is None        # ⛔ do not point at the old snapshot of the abandoned attempt
    busy = [{"type": "auth_required"}, {"type": "auth_ok"}]
    for i in range(1, 1 + 2 * cards.SAVE_ATTEMPTS):                   # someone keeps editing: never save
        version = _dashboard()
        version["views"][0]["cards"].append({"type": "markdown", "content": str(i)})
        busy.append({"id": i, "success": True, "result": version})
    ws = _FakeWS(busy)
    with pytest.raises(RuntimeError, match="kept changing"):
        cards.update_dashboard(ws, "tok")
    assert all(m.get("type") != "lovelace/config/save" for m in ws.sent)


def test_rest_yaml_write_is_atomic_and_keeps_mode(cards, tmp_path, monkeypatch, capsys):
    # Fails if: the original is truncated then written, so a mid-write failure (disk full / power loss) leaves an empty / partial HA REST config; or the replace loses permissions
    import os
    path = tmp_path / "ai_usage_rest.yaml"
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    path.write_text(text)
    os.chmod(path, 0o640)
    real_fsync = os.fsync
    monkeypatch.setattr(cards.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(OSError):
        cards.main(["rest-yaml", str(path)])
    assert path.read_text() == text                                   # original untouched
    assert sorted(p.name for p in tmp_path.iterdir() if not p.name.startswith("ai_usage_rest.yaml.bak_")) \
        == ["ai_usage_rest.yaml"]                                     # temp file cleaned up too
    monkeypatch.setattr(cards.os, "fsync", real_fsync)
    assert cards.main(["rest-yaml", str(path)]) == 0
    assert "ai_usage_claude_note" in path.read_text() and (path.stat().st_mode & 0o777) == 0o640
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["verified"] is True


def test_rest_yaml_does_not_clobber_edit_saved_while_patching(cards, tmp_path, monkeypatch, capsys):
    # Fails if: rest-yaml no longer re-reads and compares between its read and the atomic replace -- a save by someone else (HA file editor / another run)
    # at that moment is overwritten by old content + two sensors while read-back still says verified; or the comparison moved before writing the temp file (window not narrowed);
    # or the backup is not the original that was actually replaced
    import os
    path = tmp_path / "ai_usage_rest.yaml"
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    edited = "  sensor:\n    - name: Someone Else\n      y: 2\n    - name: Claude Active Sessions\n      x: 1\n"
    path.write_text(text)
    real_fsync, hits = os.fsync, []

    def fsync(fd):                     # someone saved a version after the temp file was written, before it was swapped in
        if not hits:
            path.write_text(edited)
        hits.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(cards.os, "fsync", fsync)
    assert cards.main(["rest-yaml", str(path)]) == 0
    final = path.read_text()
    assert "name: Someone Else" in final and final.count("unique_id: ai_usage_claude_note") == 1   # the other person's edit survives
    assert final.count("unique_id: ai_usage_claude_all_note") == 1 and len(hits) == 2               # redone once on the new version
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["changed"] is True and out["verified"] is True
    assert open(out["backup"]).read() == edited                       # backup = the file that was actually replaced
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".")) == []   # temp files cleaned up


def test_rest_yaml_gives_up_when_file_keeps_changing(cards, tmp_path, monkeypatch):
    # Fails if: it replaces even while the file keeps changing (overwriting the latest save), or retries are unbounded
    import os
    path = tmp_path / "ai_usage_rest.yaml"
    path.write_text("  sensor:\n    - name: Claude Active Sessions\n      x: 1\n")
    real_fsync, n = os.fsync, []

    def fsync(fd):
        n.append(fd)
        path.write_text("  sensor:\n    - name: Edit %d\n    - name: Claude Active Sessions\n      x: 1\n" % len(n))
        return real_fsync(fd)

    monkeypatch.setattr(cards.os, "fsync", fsync)
    with pytest.raises(RuntimeError, match="kept changing"):
        cards.main(["rest-yaml", str(path)])
    assert len(n) == cards.SAVE_ATTEMPTS
    assert path.read_text() == "  sensor:\n    - name: Edit %d\n    - name: Claude Active Sessions\n      x: 1\n" % len(n)
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".")) == []


def test_rest_yaml_retry_sees_other_run_already_installed(cards, tmp_path, monkeypatch, capsys):
    # Fails if: two concurrent runs: the later one does not see the earlier one's install and inserts again (duplicate HA unique_id), or reverts it
    import os
    path = tmp_path / "ai_usage_rest.yaml"
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    path.write_text(text)
    installed = cards.patch_rest_yaml(text)[0]
    real_fsync, hits = os.fsync, []

    def fsync(fd):                     # another run installed and swapped in first
        if not hits:
            path.write_text(installed)
        hits.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(cards.os, "fsync", fsync)
    assert cards.main(["rest-yaml", str(path)]) == 0
    assert path.read_text() == installed and len(hits) == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"changed": False}


def test_rest_yaml_backup_never_overwrites_existing_backup(cards, tmp_path, monkeypatch, capsys):
    # Fails if: backup names only have second resolution and open with truncation -- another attempt / run in the same second overwrites a backup,
    # so the original actually replaced cannot be restored; or the returned backup is not the one actually replaced
    import os
    monkeypatch.setattr(cards.time, "strftime", lambda fmt, *a: "20261202_120000")
    path = tmp_path / "ai_usage_rest.yaml"
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    path.write_text(text)
    taken = tmp_path / "ai_usage_rest.yaml.bak_20261202_120000"
    taken.write_text("earlier run's original\n")
    real_fsync, hits = os.fsync, []

    def fsync(fd):                     # first attempt collides with someone's save and gives up
        if not hits:
            path.write_text(text + "# edited\n")
        hits.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(cards.os, "fsync", fsync)
    assert cards.main(["rest-yaml", str(path)]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert taken.read_text() == "earlier run's original\n"            # the other run's backup is intact
    assert open(out["backup"]).read() == text + "# edited\n" and out["backup"] != str(taken)
    backups = sorted(p.name for p in tmp_path.iterdir() if ".bak_" in p.name)
    assert backups == ["ai_usage_rest.yaml.bak_20261202_120000", "ai_usage_rest.yaml.bak_20261202_120000_1",
                       "ai_usage_rest.yaml.bak_20261202_120000_2"]          # the abandoned attempt's backup is kept (not deleted)
    assert (tmp_path / backups[1]).read_text() == text and out["backup"].endswith(backups[2])


def test_rest_yaml_backup_is_owner_only(cards, tmp_path, monkeypatch, capsys):
    # Fails if: the backup copies the *current* file's mode bits -- if someone widens 0600 to 0644 after our read,
    # the backup of that original becomes world-readable; copying mode bits also drops ACLs. Backups are always 0600, never wider than the original
    import os
    path = tmp_path / "ai_usage_rest.yaml"
    path.write_text("  sensor:\n    - name: Claude Active Sessions\n      x: 1\n")
    os.chmod(path, 0o600)
    real_patch, calls = cards.patch_rest_yaml, []

    def patch(text):                   # after the first read, before backup: someone only widened permissions (content unchanged)
        if not calls:
            os.chmod(path, 0o644)
        calls.append(text)
        return real_patch(text)

    monkeypatch.setattr(cards, "patch_rest_yaml", patch)
    assert cards.main(["rest-yaml", str(path)]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["verified"] is True and (os.stat(out["backup"]).st_mode & 0o777) == 0o600
    assert (path.stat().st_mode & 0o777) == 0o644                     # a permission change counts as a change: redo on the new version; the new file keeps its mode


def test_rest_yaml_detects_rename_save_during_final_check(cards, tmp_path, monkeypatch, capsys):
    # Fails if: the final check compares content only -- an editor rename-saves a new version while we read, the old fd still reads
    # the original, and os.replace then overwrites the new version; must stat and compare inode after reading
    import os
    path = tmp_path / "ai_usage_rest.yaml"
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    path.write_text(text)
    real_fsync, real_fstat, armed = os.fsync, os.fstat, []

    def fsync(fd):                     # temp file written: the editor acts during the next check
        armed.append(True)
        return real_fsync(fd)

    def fstat(fd):                     # the moment the check has read the original and takes the fd's stat: the editor rename-saves a new version
        if len(armed) == 1:
            armed.append(False)
            (tmp_path / "editor.tmp").write_text(text + "# saved by editor\n")
            os.replace(tmp_path / "editor.tmp", path)
        return real_fstat(fd)

    monkeypatch.setattr(cards.os, "fsync", fsync)
    monkeypatch.setattr(cards.os, "fstat", fstat)
    assert cards.main(["rest-yaml", str(path)]) == 0
    final = path.read_text()
    assert "# saved by editor" in final and "unique_id: ai_usage_claude_note" in final


@pytest.mark.parametrize("when", ["before_write", "during_write"])
def test_rest_yaml_file_moved_away_is_a_change_not_a_crash_with_stray_backup(cards, tmp_path, monkeypatch, when):
    # Fails if: the file is moved away before replacing (after backup, before / while writing the temp file) and FileNotFoundError
    # escapes the retry (bypassing FileChanged); or the moved file is recreated at the original path, leaving temp files
    import os
    path = tmp_path / "ai_usage_rest.yaml"
    path.write_text("  sensor:\n    - name: Claude Active Sessions\n      x: 1\n")
    real_fsync, real_backup, real_snapshot, snaps = os.fsync, cards.write_backup, cards.read_snapshot, []

    def move():
        if path.exists():
            os.replace(path, tmp_path / "moved.yaml")

    def snapshot(p):                   # count: after the move, does it go back and re-read (= retry as "changed" instead of crashing)
        snaps.append(p)
        return real_snapshot(p)

    monkeypatch.setattr(cards, "read_snapshot", snapshot)
    if when == "before_write":
        monkeypatch.setattr(cards, "write_backup", lambda *a: (real_backup(*a), move())[0])
    else:
        monkeypatch.setattr(cards.os, "fsync", lambda fd: (move(), real_fsync(fd))[1])
    with pytest.raises(FileNotFoundError):
        cards.main(["rest-yaml", str(path)])
    assert len(snaps) == 2                                            # the retry is where the missing file is noticed
    assert not path.exists() and (tmp_path / "moved.yaml").exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []   # no leftover temp files


def test_rest_yaml_does_not_write_old_target_after_symlink_repointed(cards, tmp_path, monkeypatch, capsys):
    # Fails if: the config symlink is retargeted to a new file while the temp file is written; the final comparison still reads the old target, passes and edits it,
    # leaving the new file the config path points to uninstalled
    import os
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    old, new = tmp_path / "old.yaml", tmp_path / "new.yaml"
    old.write_text(text)
    new.write_text(text)
    link = tmp_path / "ai_usage_rest.yaml"
    link.symlink_to(old)
    real_fsync, hits = os.fsync, []

    def fsync(fd):
        if not hits:
            (tmp_path / "next").symlink_to(new)
            os.replace(tmp_path / "next", link)
        hits.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(cards.os, "fsync", fsync)
    assert cards.main(["rest-yaml", str(link)]) == 0
    assert old.read_text() == text                                    # the no-longer-referenced old target is untouched
    assert "unique_id: ai_usage_claude_note" in new.read_text() and link.is_symlink() and len(hits) == 2


def test_rest_yaml_symlink_repointed_and_back_does_not_write_wrong_file(cards, tmp_path, monkeypatch):
    # Fails if: the check does not use the real path from snapshot time -- the symlink is retargeted to B before writing starts (temp file next to B,
    # replacing B), then back to A before the check: A's content is unchanged so it passes, and B gets A's content
    import os
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    a, b = tmp_path / "a.yaml", tmp_path / "b.yaml"
    a.write_text(text)
    b.write_text("b: untouched\n")
    link = tmp_path / "ai_usage_rest.yaml"
    link.symlink_to(a)
    real_fsync, real_backup, flips = os.fsync, cards.write_backup, []

    def point(target):
        (tmp_path / "next").symlink_to(target)
        os.replace(tmp_path / "next", link)

    def backup(*args):                 # after backup, before atomic_write resolves the symlink: point to B
        if not flips:
            flips.append("b")
            point(b)
        return real_backup(*args)

    def fsync(fd):                     # temp file written, before the check: point back to A
        if flips == ["b"]:
            flips.append("a")
            point(a)
        return real_fsync(fd)

    monkeypatch.setattr(cards, "write_backup", backup)
    monkeypatch.setattr(cards.os, "fsync", fsync)
    assert cards.main(["rest-yaml", str(link)]) == 0
    assert b.read_text() == "b: untouched\n" and "unique_id: ai_usage_claude_note" in a.read_text()


def _arm_final_check(cards, monkeypatch, act):
    """The first os.fstat after the temp-file fsync = the moment the final check has read the original and stats the fd: run act there (simulated editor)."""
    import os
    real_fsync, real_fstat, state = os.fsync, os.fstat, []

    def fsync(fd):
        if not state:
            state.append("armed")
        return real_fsync(fd)

    def fstat(fd):
        if state == ["armed"]:
            state.append("fired")
            act()
        return real_fstat(fd)

    monkeypatch.setattr(cards.os, "fsync", fsync)
    monkeypatch.setattr(cards.os, "fstat", fstat)
    return state


def test_rest_yaml_detects_in_place_edit_during_final_check(cards, tmp_path, monkeypatch):
    # Fails if: the final check compares only content + inode -- an editor rewrites the same file in place after our read
    # (inode unchanged), we still read the original, and os.replace overwrites that edit; must compare the snapshot's size / mtime / ctime
    path = tmp_path / "ai_usage_rest.yaml"
    path.write_text("  sensor:\n    - name: Claude Active Sessions\n      x: 1\n")

    def edit_in_place():
        with open(path, "a") as handle:
            handle.write("# edited in place\n")

    state = _arm_final_check(cards, monkeypatch, edit_in_place)
    assert cards.main(["rest-yaml", str(path)]) == 0
    final = path.read_text()
    assert state == ["armed", "fired"] and "# edited in place" in final and "unique_id: ai_usage_claude_note" in final


def test_rest_yaml_detects_same_bytes_stricter_file_swapped_in(cards, tmp_path, monkeypatch):
    # Fails if: after writing starts, an editor swaps in a byte-identical file with stricter mode (0600); a check that only compares
    # "fd and path are the same file" passes and os.replace brings back the original 0644; must compare the snapshot's inode / mode
    import os
    path = tmp_path / "ai_usage_rest.yaml"
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    path.write_text(text)
    os.chmod(path, 0o644)
    real_fsync, hits = os.fsync, []

    def fsync(fd):
        if not hits:
            strict = tmp_path / "strict.tmp"
            strict.write_text(text)
            os.chmod(strict, 0o600)
            os.replace(strict, path)
        hits.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(cards.os, "fsync", fsync)
    assert cards.main(["rest-yaml", str(path)]) == 0
    assert (path.stat().st_mode & 0o777) == 0o600 and len(hits) == 2
    assert "unique_id: ai_usage_claude_note" in path.read_text()


def test_rest_yaml_detects_symlink_repointed_during_final_read(cards, tmp_path, monkeypatch):
    # Fails if: the symlink is resolved only before reading -- it is retargeted to B during the read (old target A still exists), the check passes,
    # and A, which the config path no longer points to, is edited; must resolve again after reading
    import os
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    a, b = tmp_path / "a.yaml", tmp_path / "b.yaml"
    a.write_text(text)
    b.write_text(text)
    link = tmp_path / "ai_usage_rest.yaml"
    link.symlink_to(a)

    def repoint():
        (tmp_path / "next").symlink_to(b)
        os.replace(tmp_path / "next", link)

    _arm_final_check(cards, monkeypatch, repoint)
    assert cards.main(["rest-yaml", str(link)]) == 0
    assert a.read_text() == text and "unique_id: ai_usage_claude_note" in b.read_text()


@pytest.mark.parametrize("what", ["replaced", "gone"])
def test_rest_yaml_abandoned_attempt_never_deletes_backup_name(cards, tmp_path, monkeypatch, what):
    # Fails if: an abandoned attempt deletes its backup by name -- even when that name now holds someone else's file
    # (parent symlink retargeted / replaced); or a vanished backup's FileNotFoundError aborts the retry. Abandoned backups are never deleted now
    import os
    path = tmp_path / "ai_usage_rest.yaml"
    text = "  sensor:\n    - name: Claude Active Sessions\n      x: 1\n"
    path.write_text(text)
    real_fsync, real_backup, made = os.fsync, cards.write_backup, []

    def backup(*args):
        made.append(real_backup(*args))
        return made[-1]

    def fsync(fd):                     # first attempt: someone saved a version (must redo), and meanwhile our backup name now belongs to someone else / is gone
        if len(made) == 1:
            path.write_text(text + "# edited\n")
            name = made[0]
            if what == "replaced":
                (tmp_path / "other").write_text("someone else's backup\n")
                os.replace(tmp_path / "other", name)
            else:
                os.unlink(name)
            made.append(None)
        return real_fsync(fd)

    monkeypatch.setattr(cards, "write_backup", backup)
    monkeypatch.setattr(cards.os, "fsync", fsync)
    assert cards.main(["rest-yaml", str(path)]) == 0
    assert "# edited" in path.read_text() and "unique_id: ai_usage_claude_note" in path.read_text()
    first = made[0]
    if what == "replaced":
        assert open(first).read() == "someone else's backup\n"        # the other person's file was not deleted
    else:                                                             # the name was freed, so the second attempt reuses it for the file actually replaced
        assert open(first).read() == text + "# edited\n"


def test_rest_yaml_target_swapped_for_fifo_does_not_hang(cards, tmp_path, monkeypatch):
    # Fails if: check / snapshot open the target blocking -- the target is swapped for a FIFO with no writer while the temp file is written,
    # so open hangs; must open with O_NONBLOCK, treat a type change as "changed", and report "not a regular file" on re-read
    import os
    import threading
    path = tmp_path / "ai_usage_rest.yaml"
    path.write_text("  sensor:\n    - name: Claude Active Sessions\n      x: 1\n")
    real_fsync = os.fsync

    def fsync(fd):
        if path.is_file():
            os.mkfifo(tmp_path / "fifo")
            os.replace(tmp_path / "fifo", path)
        return real_fsync(fd)

    monkeypatch.setattr(cards.os, "fsync", fsync)
    outcome = []

    def run():
        try:
            cards.main(["rest-yaml", str(path)])
        except RuntimeError as exc:    # the expected "not a regular file"; any other exception kills the thread, outcome stays empty -> main thread fails
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    if worker.is_alive():              # hung: attach a writer to the FIFO to release it, then fail
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(5)
        pytest.fail("rest-yaml hung opening a FIFO")
    assert len(outcome) == 1 and "not a regular file" in str(outcome[0])
