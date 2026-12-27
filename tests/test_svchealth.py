# -*- coding: utf-8 -*-
"""Watchdog for "time since last success": declaration checks, auto-stamp after commands, single push on overdue, push again after recovery + new silence."""
from __future__ import annotations

import dataclasses
import io
import plistlib
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import deploy as D
from gideon.dev import svchealth as H

ROOT = Path(__file__).resolve().parents[1]
H0 = 1_800_000_000.0


def _sv(**kw) -> D.Service:
    base = dict(id="photo-backup", title="Photo backup", owner="gideon-calendar", host="server", kind="cron",
                command="bin/gideon-python x.py", schedule="*/30 * * * *", log="", success="exit0", max_silence="3h")
    base.update(kw)
    return D.Service(**base)


# ---------------- Declarations ----------------

def test_every_registered_service_declares_success_and_silence():
    # Red when: a service in services.toml declares no success criterion / max silence (load_services stopped validating, or the entry omits it)
    for sv in D.load_services(ROOT):
        assert sv.success in H.SUCCESS_KINDS, sv.id
        if sv.success == "none":
            assert sv.kind in ("manual", "external") and sv.success_note, sv.id
        else:
            assert H.parse_duration(sv.max_silence) > 0, sv.id
    ids = {s.id: s for s in D.load_services(ROOT)}
    assert ids["android-checkin-gate"].success == "exit0"               # the one that went unnoticed for a month must be monitored
    for sid, h in (("service-health-server", "server"),):   # server has its own watchdog (Rusty retired); mac runs nothing resident, so no watchdog
        assert ids[sid].host == h and ids[sid].command == "bin/gideon-dev health check"


@pytest.mark.parametrize("kw,needle", [
    (dict(success=""), "success must declare a success criterion"),
    (dict(success="none"), "success for kind=cron must be one of"),
    (dict(kind="manual", success="none"), "requires success_note"),
    (dict(max_silence=""), "max_silence"),
    (dict(max_silence="90"), "max_silence"),
    (dict(max_silence="45m"), "at least two periods"),                    # */30 job: a 45 min limit false-alarms on a single failure
    (dict(kind="pm2", success="exit0"), "success for kind=pm2 must be one of"),
    (dict(kind="launchd", interval_sec=900, max_silence="20m"), "at least two periods"),
])
def test_validate_rejects_bad_declarations(kw, needle):
    # Red when: validation accepts a missing / unreasonable monitoring declaration
    errs = H.validate(_sv(**kw))
    assert any(needle in e for e in errs), errs


def test_validate_accepts_good_ones():
    assert H.validate(_sv()) == []
    assert H.validate(_sv(kind="manual", success="none", success_note="disabled")) == []
    assert H.validate(_sv(kind="pm2", success="pm2_online", max_silence="30m")) == []


def test_parse_duration_and_cron_period():
    assert H.parse_duration("30m") == 1800 and H.parse_duration("2d") == 172800
    with pytest.raises(ValueError):
        H.parse_duration("0h")
    assert H.cron_period_sec("*/5 * * * *") == 300 and H.cron_period_sec("0 3 * * *") == 86400
    assert H.cron_period_sec("0 3 * * 1") is None
    # staggered spelling: H/N = N minutes, H = hourly / daily, * = every minute; misread and the max_silence floor is validated wrongly
    assert H.cron_period_sec("H/5 * * * *") == 300 and H.cron_period_sec("H * * * *") == 3600
    assert H.cron_period_sec("H 4 * * *") == 86400 and H.cron_period_sec("* * * * *") == 60


# ---------------- Stamp after the command ----------------

def test_cron_line_stamps_exit_code_in_the_same_process():
    # Red when: the cron line no longer stamps via cronrun (no health light), or spawns a separate `health stamp` process after the command again
    root = Path("/home/alex/Personal/Gideon")
    ln = D.cron_line(_sv(log="/var/log/n.log"), root)
    assert f"cd {root} && bin/gideon-python {D.CRONRUN} photo-backup -- bin/gideon-python x.py >> /var/log/n.log 2>&1" in ln
    assert "health stamp" not in ln and "$?" not in ln
    assert ln.endswith("# gideon:photo-backup")
    assert D.CRONRUN not in D.cron_line(_sv(kind="manual", success="none", success_note="x"), root)


def test_launchd_plist_stamps_exit_code():
    sv = next(s for s in D.load_services(ROOT) if s.id == "logship-mac")
    pa = plistlib.loads(D.launchd_plist(sv, Path("/Users/rusty/Personal/Gideon")))["ProgramArguments"]
    assert pa[-1].endswith("; /Users/rusty/Personal/Gideon/bin/gideon-dev health stamp logship-mac $?")


def test_apply_creates_log_dirs(tmp_path, monkeypatch):
    # Red when: a new service's log dir is missing and cron's `>> log` breaks the whole line (no stamp either)
    monkeypatch.setenv("HOME", str(tmp_path))
    sv = _sv(kind="launchd", interval_sec=600, log="~/.local/state/gideon/health/check.log")
    D.apply(D.Plan(host="server", mine=[sv], elsewhere=[]))
    assert (tmp_path / ".local/state/gideon/health").is_dir()


def test_stamp_keeps_last_ok_on_failure(tmp_path):
    # Red when: a failed run clobbers last_ok / failures aren't counted (can't report "N failures since")
    H.stamp("photo-backup", 0, now=H0, d=tmp_path)
    r = H.stamp("photo-backup", 1, now=H0 + 60, d=tmp_path)
    r = H.stamp("photo-backup", 1, now=H0 + 120, d=tmp_path)
    assert r["last_ok"] == H0 and r["last_rc"] == 1 and r["fails_since_ok"] == 2
    assert H.stamp("photo-backup", 0, now=H0 + 180, d=tmp_path)["fails_since_ok"] == 0
    with pytest.raises(ValueError):
        H.stamp("../x", 0, d=tmp_path)


def test_cli_stamp_writes_state(tmp_path, monkeypatch):
    from gideon.dev import cli
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    assert cli.main(["health", "stamp", "photo-backup", "1"]) == 0
    assert (tmp_path / "health" / "photo-backup.json").exists()


# ---------------- Single push on overdue ----------------

class FakePush:
    def __init__(self, result="succeeded"):
        self.calls, self.result = [], result

    def __call__(self, title, body, rid):
        self.calls.append((title, body, rid))
        return self.result


def test_silence_alerts_once_then_recovers_then_alerts_again(tmp_path):
    # Red when: overdue not pushed / pushed every round / no push on a new silence after recovery / first monitoring treated as overdue (a screenful on deploy day)
    sv, push = _sv(), FakePush()
    H.check([sv], "server", now=H0, d=tmp_path, push=push)                 # first seen: not overdue
    assert push.calls == []
    sts, _ = H.check([sv], "server", now=H0 + 3 * 3600 + 1, d=tmp_path, push=push)
    assert sts[0].overdue and len(push.calls) == 1
    title, body, rid = push.calls[0]
    assert "photo-backup" in title and "server" in title and "Photo backup" in body
    assert rid == f"svc-silence-server-photo-backup-{int(H0)}"
    H.check([sv], "server", now=H0 + 5 * 3600, d=tmp_path, push=push)      # same silent period: no second push
    assert len(push.calls) == 1
    H.stamp("photo-backup", 0, now=H0 + 6 * 3600, d=tmp_path)
    _, acts = H.check([sv], "server", now=H0 + 6 * 3600 + 10, d=tmp_path, push=push)
    assert any("recovered" in a for a in acts) and len(push.calls) == 1
    H.check([sv], "server", now=H0 + 10 * 3600, d=tmp_path, push=push)     # new silent period: push again with a new request_id
    assert len(push.calls) == 2 and push.calls[1][2] != rid


def test_failing_runs_count_as_silence(tmp_path):
    # Red when: only "is it running" is checked, not "did it succeed" — the photo backup ran every round and failed every round
    sv, push = _sv(), FakePush()
    H.stamp("photo-backup", 0, now=H0, d=tmp_path)
    H.check([sv], "server", now=H0, d=tmp_path, push=push)
    for i in range(1, 8):
        H.stamp("photo-backup", 1, now=H0 + i * 1800, d=tmp_path)
    sts, _ = H.check([sv], "server", now=H0 + 7 * 1800 + 5, d=tmp_path, push=push)
    assert sts[0].overdue and len(push.calls) == 1 and "7 failures" in push.calls[0][1]


def test_failed_push_retries_unknown_does_not(tmp_path):
    # Red when: Bark didn't accept but it's recorded as pushed (never reminds again); or an unclear result is re-pushed (violates no-rerun on unknown)
    sv = _sv()
    H.check([sv], "server", now=H0, d=tmp_path, push=FakePush())
    bad = FakePush("failed")
    H.check([sv], "server", now=H0 + 4 * 3600, d=tmp_path, push=bad)
    H.check([sv], "server", now=H0 + 4 * 3600 + 600, d=tmp_path, push=bad)
    assert len(bad.calls) == 2
    unk = FakePush("unknown")
    H.check([sv], "server", now=H0 + 4 * 3600 + 1200, d=tmp_path, push=unk)
    H.check([sv], "server", now=H0 + 4 * 3600 + 1800, d=tmp_path, push=unk)
    assert len(unk.calls) == 1


def test_dry_run_neither_pushes_nor_records(tmp_path):
    sv, push = _sv(), FakePush()
    H.check([sv], "server", now=H0, d=tmp_path, push=push)
    _, acts = H.check([sv], "server", now=H0 + 4 * 3600, d=tmp_path, push=push, dry_run=True)
    assert push.calls == [] and any("dry-run" in a for a in acts)
    H.check([sv], "server", now=H0 + 4 * 3600 + 1, d=tmp_path, push=push)
    assert len(push.calls) == 1


def test_pm2_online_is_sampled_each_check(tmp_path):
    # Red when: a resident pm2 service dies (offline / not running the repo script) and the watchdog can't see it
    sv = _sv(id="bark-server", kind="pm2", success="pm2_online", max_silence="30m", schedule="", command="")
    push = FakePush()
    H.check([sv], "server", now=H0, d=tmp_path, push=push, pm2_ok=lambda s: True)
    H.check([sv], "server", now=H0 + 1200, d=tmp_path, push=push, pm2_ok=lambda s: False)
    assert push.calls == []
    sts, _ = H.check([sv], "server", now=H0 + 1801, d=tmp_path, push=push, pm2_ok=lambda s: False)
    assert sts[0].overdue and len(push.calls) == 1


def test_none_is_not_watched(tmp_path):
    sv = _sv(id="telegram-hezu", kind="manual", success="none", success_note="disabled")
    sts, _ = H.check([sv], "server", now=H0, d=tmp_path, push=FakePush())
    assert sts == []


def test_main_check_returns_0_even_when_overdue(tmp_path, monkeypatch):
    # Red when: any overdue → rc 1 → the watchdog's own stamp records failure → one silent service cascades into "watchdog itself silent"
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    d = tmp_path / "health"
    mac = [s for s in D.load_services(ROOT) if s.host == "mac"]
    H.evaluate(mac, now=H0, d=d)
    push = FakePush()
    monkeypatch.setattr(H, "executor_push", push)
    monkeypatch.setattr(H.time, "time", lambda: H0 + 30 * 86400)
    monkeypatch.setattr(D, "boot_status", lambda host, *a, **k: ([], []))   # this test is about silence alerts, not boot autostart
    assert H.main_check("mac") == 0
    assert {c[0] for c in push.calls} == {f"Gideon service silent: {s.id} (mac)" for s in mac if s.success != "none"}


def test_owner_push_runs_on_every_host_with_a_watcher():
    # Red when: a machine has service-health-<host> but the executor rejects its push by runs_on (alerts can never go out)
    cap = C.load(ROOT / "config").capability("notify.owner_push")
    watchers = {s.host for s in D.load_services(ROOT) if s.id.startswith("service-health-")}
    assert watchers <= set(cap.runs_on)


def test_status_line_is_readable():
    st = H.Status("x", "t", 3600, H0, None, None, 0, True)
    assert "no success since monitoring began" in st.line(H0 + 7200)
    assert dataclasses.asdict(st)["overdue"] is True


def test_pm2_online_staying_up_never_alerts(tmp_path):
    # Red when: check stops recording pm2 online every round (a healthy resident service reports silence after max_silence)
    sv = _sv(id="ai-usage-exporter", kind="pm2", success="pm2_online", max_silence="30m", schedule="", command="")
    push = FakePush()
    for i in range(10):
        sts, _ = H.check([sv], "server", now=H0 + i * 600, d=tmp_path, push=push, pm2_ok=lambda s: True)
    assert not sts[0].overdue and push.calls == []


def test_recovery_reported_once(tmp_path):
    # Red when: the alert record isn't cleared after recovery ("recovered" every round, records pile up)
    sv, push = _sv(), FakePush()
    H.check([sv], "server", now=H0, d=tmp_path, push=push)
    H.check([sv], "server", now=H0 + 4 * 3600, d=tmp_path, push=push)
    H.stamp("photo-backup", 0, now=H0 + 4 * 3600 + 60, d=tmp_path)
    _, a1 = H.check([sv], "server", now=H0 + 4 * 3600 + 120, d=tmp_path, push=push)
    _, a2 = H.check([sv], "server", now=H0 + 4 * 3600 + 720, d=tmp_path, push=push)
    assert any("recovered" in a for a in a1) and a2 == []


def test_load_services_rejects_missing_declaration(tmp_path):
    # Red when: load_services stops calling svchealth.validate, so a missing success criterion can ship
    import shutil
    shutil.copytree(ROOT / "config", tmp_path / "config")
    f = tmp_path / "config" / "services.toml"
    f.write_text(f.read_text(encoding="utf-8").replace('max_silence = "3h"\n', "", 1), encoding="utf-8")
    for s in D.load_services(ROOT):
        if s.kind == "pm2":
            (tmp_path / s.script).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / s.script).write_text("")
    with pytest.raises(C.ConfigError, match="procguard-server: max_silence"):
        D.load_services(tmp_path)


# ---------------- Boot autostart reconciliation, Bark on failure (check_boot) ----------------

def test_check_boot_pushes_once_for_same_problem_set_then_again_if_it_changes(tmp_path):
    push = FakePush()
    probs1, unjudge1 = H.check_boot("server", d=tmp_path, push=push, status=(["p1 broken"], []))
    assert probs1 == ["p1 broken"] and unjudge1 == [] and len(push.calls) == 1
    H.check_boot("server", d=tmp_path, push=push, status=(["p1 broken"], []))      # same problem set: no second push
    assert len(push.calls) == 1
    H.check_boot("server", d=tmp_path, push=push, status=(["p1 broken", "p2 broken too"], []))   # problems changed: push again
    assert len(push.calls) == 2


def test_check_boot_clears_alert_when_problems_resolve(tmp_path):
    push = FakePush()
    H.check_boot("server", d=tmp_path, push=push, status=(["p1 broken"], []))
    assert len(push.calls) == 1
    H.check_boot("server", d=tmp_path, push=push, status=([], []))               # recovered
    H.check_boot("server", d=tmp_path, push=push, status=(["p1 broken"], []))      # broken again: record was cleared, should push again
    assert len(push.calls) == 2


def test_check_boot_skips_push_on_dry_run(tmp_path):
    push = FakePush()
    probs, _ = H.check_boot("server", d=tmp_path, push=push, dry_run=True, status=(["p1 broken"], []))
    assert probs == ["p1 broken"] and push.calls == []


def test_check_boot_does_not_push_for_unjudgeable_only(tmp_path):
    # Red when: unjudgeable is pushed to Bark like a problem
    push = FakePush()
    probs, unjudge = H.check_boot("server", d=tmp_path, push=push, status=([], ["unreadable, unjudgeable"]))
    assert probs == [] and unjudge == ["unreadable, unjudgeable"] and push.calls == []


def test_main_check_prints_boot_problems_and_unjudgeable(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(H, "executor_push", FakePush())
    monkeypatch.setattr(D, "boot_status", lambda host, *a, **k: (["pm2 boot autostart: broken"], ["the unjudgeable one"]))
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])   # without the stub it really runs pm2 jlist and spawns an unkillable God Daemon in the temp PM2_HOME
    assert H.main_check("server") == 0
    out = capsys.readouterr().out
    assert "⛔ boot autostart: pm2 boot autostart: broken" in out and "❓ boot autostart unjudgeable: the unjudgeable one" in out


# ---------------- Sustained high temperature ----------------

def _hot(**kw):
    return {"rusty": {"cpu_temp_c": 80.0, "gpu_temp_c": 80.0, **kw}}


def test_temp_sustained_over_limit_pushes_once_and_resets(tmp_path):
    sent = []
    def push(t, b, rid):
        sent.append((t, rid))
        return "succeeded"

    def run(hosts, t):
        return H.check_temps(hosts, now=H0 + t, d=tmp_path, push=push)
    run(_hot(cpu_temp_c=105.0), 0)
    run(_hot(cpu_temp_c=105.0), 600)
    assert sent == []                                   # 10 min: not yet 15
    run(_hot(cpu_temp_c=105.0), 901)
    run(_hot(cpu_temp_c=105.0), 1500)
    assert len(sent) == 1 and "CPU" in sent[0][0]       # pushed once only
    run(_hot(), 1600)                                   # back down → reset
    run(_hot(gpu_temp_c=101.0), 2000)
    run(_hot(gpu_temp_c=101.0), 2000 + 901)
    assert len(sent) == 2 and "GPU" in sent[1][0]


def test_temp_spike_or_unreadable_does_not_push(tmp_path):
    sent = []
    def push(t, b, rid):
        sent.append(rid)
        return "succeeded"

    H.check_temps(_hot(cpu_temp_c=110.0), now=H0, d=tmp_path, push=push)
    H.check_temps(_hot(), now=H0 + 600, d=tmp_path, push=push)            # dropped midway: timer reset
    H.check_temps(_hot(cpu_temp_c=110.0), now=H0 + 1000, d=tmp_path, push=push)
    H.check_temps(_hot(cpu_temp_c=None), now=H0 + 1600, d=tmp_path, push=push)  # unreadable: no push, no reset
    assert sent == []
    H.check_temps(_hot(cpu_temp_c=110.0), now=H0 + 1000 + 901, d=tmp_path, push=push)
    assert len(sent) == 1                               # the unreadable round didn't touch the timer


def test_temp_failed_push_retries_next_round(tmp_path):
    res = iter(["failed", "succeeded"])
    sent = []
    def push(t, b, rid):
        sent.append(rid)
        return next(res)

    for t in (0, 901, 1500, 2100):
        H.check_temps(_hot(cpu_temp_c=120.0), now=H0 + t, d=tmp_path, push=push)
    assert len(sent) == 2 and sent[0] == sent[1]


def test_fetch_host_metrics_token_from_secret_cache(tmp_path, monkeypatch):
    # Red when: fetch_host_metrics only reads the run dir .env → after the token moved to the secret table the temperature alert
    # is forever "unjudgeable"; or an old .env token overrides the cache; or non-secret settings like port stop being read from .env
    env, sec = tmp_path / "run.env", tmp_path / "ai-usage.env"
    env.write_text("AI_USAGE_PORT=9876\nAI_USAGE_TOKEN=stale\n")
    sec.write_text("AI_USAGE_TOKEN=from-cache\n")
    monkeypatch.setattr(H, "AI_USAGE_ENV", str(env))
    monkeypatch.setattr(H, "AI_USAGE_SECRET_ENV", str(tmp_path / "default-not-used.env"))
    monkeypatch.setenv("AI_USAGE_SECRET_ENV", str(sec))    # same override variable as the exporter
    seen = {}

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
        return _Resp(b'{"hosts": {"rusty": {"cpu_temp_c": 50}}}')
    assert H.fetch_host_metrics(urlopen=urlopen) == {"rusty": {"cpu_temp_c": 50}}
    assert seen == {"url": "http://127.0.0.1:9876/status", "auth": "Bearer from-cache"}
    sec.unlink()                                        # cache missing → use what's left in .env (empty after migration → unjudgeable)
    env.write_text("AI_USAGE_PORT=9876\n")
    with pytest.raises(ValueError):
        H.fetch_host_metrics(urlopen=urlopen)
