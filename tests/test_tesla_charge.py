# -*- coding: utf-8 -*-
"""Charge unplug reminder. The fixture is real HA history (plug-in 05:37:59 → port closed 08:45:20 → Disconnected 08:50:10).
User-facing push text asserted below is Chinese by design."""
from __future__ import annotations

import base64
import importlib.util
import json
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import chargepoint as CPMOD
from gideon import tesla_charge as T
from gideon.timeutil import home_tz

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc
CS, PORT = T.CHARGING_STATE, T.PORT_OPEN

# Real history (HA /api/history/period, state + last_changed only)
REAL = [
    (CS, "Disconnected", "2026-11-11T00:23:14.603096+00:00"),
    (PORT, "off", "2026-11-11T00:23:14.599017+00:00"),
    (PORT, "on", "2026-11-11T05:37:25.417890+00:00"),
    (CS, "Starting", "2026-11-11T05:37:59.411469+00:00"),
    (CS, "Charging", "2026-11-11T05:42:59.419353+00:00"),
    (CS, "Stopped", "2026-11-11T08:45:10.452157+00:00"),
    (PORT, "off", "2026-11-11T08:45:20.415547+00:00"),
    (CS, "Disconnected", "2026-11-11T08:50:10.423238+00:00"),
]
PLUG = datetime(2026, 11, 11, 5, 37, 59, 411469, tzinfo=UTC)
CFG = T.Cfg()


def hist(rows, now: datetime, lookback_h: int = 6) -> dict:
    """Clip to the window like HA does: the last state before the window start becomes the first entry with at = window start; nothing after now."""
    ws = now - timedelta(hours=lookback_h)
    out: dict[str, list] = {}
    for eid in {r[0] for r in rows}:
        rs = sorted([r for r in rows if r[0] == eid], key=lambda r: r[2])
        before = [r for r in rs if datetime.fromisoformat(r[2]) <= ws]
        inside = [r for r in rs if ws < datetime.fromisoformat(r[2]) <= now]
        series = ([{"state": before[-1][1], "at": ws.isoformat()}] if before else [])
        series += [{"state": r[1], "at": r[2]} for r in inside]
        out[eid] = series
    return out


class FakeHA:
    def __init__(self, rows, now, fail=False, battery="73.6", power="6.3", updated=None):
        self.rows, self.now, self.fail, self.calls = rows, now, fail, []
        self.cur = {T.BATTERY: battery, T.POWER: power}
        self.updated = updated or now

    def __call__(self, p):
        self.calls.append(p)
        if self.fail:
            raise RuntimeError("ssh unreachable")
        if p["op"] == "history":
            return {"history": hist(self.rows, self.now)}
        assert p["op"] == "state"
        return {"state": {"entity_id": p["entity_id"], "state": self.cur[p["entity_id"]],
                          "last_updated": self.updated.isoformat()}}


class FakePush:
    def __init__(self, status="succeeded"):
        self.sent, self.status = [], status

    def __call__(self, title, body, category, rid):
        self.sent.append({"title": title, "body": body, "category": category, "rid": rid})
        if isinstance(self.status, Exception):
            raise self.status
        return self.status


def run(tmp_path, rows, now, push=None, **kw):
    push = push or FakePush()
    ha = FakeHA(rows, now, **kw)
    rc = T.tick(ha, push, now, CFG, tmp_path / "state.json", log=lambda s: None)
    return rc, push, ha


def at(h, m, s=0):
    return PLUG + timedelta(hours=h, minutes=m, seconds=s)


# ---------- session detection ----------

def test_real_history_session_start_is_plug_in():
    # Fails if: start taken from Charging (5 min late) or port-open (not the same as plug-in), or read as unplugged midway
    now = at(2, 0)
    s = T.find_session(hist(REAL, now), now - timedelta(hours=6))
    assert s == {"start": PLUG, "clamped": False}


def test_port_closed_ends_session_before_disconnected_arrives():
    # Fails if: only Disconnected ends a session — it arrives 5 min after the port closes, so an unplugged car looks plugged in for 5 min
    now = datetime(2026, 11, 11, 8, 47, tzinfo=UTC)
    assert T.find_session(hist(REAL, now), now - timedelta(hours=6)) is None


def test_pause_mid_session_is_not_a_new_session():
    # Fails if: Stopped → Charging (power drops to 0 and resumes) is treated as a new plug-in and the timer restarts
    rows = REAL[:5] + [(CS, "Stopped", "2026-11-11T06:30:00+00:00"), (CS, "Charging", "2026-11-11T06:50:00+00:00")]
    now = datetime(2026, 11, 11, 7, 0, tzinfo=UTC)
    assert T.find_session(hist(rows, now), now - timedelta(hours=6))["start"] == PLUG


def test_unavailable_does_not_end_or_restart_session():
    # Fails if: unavailable/unknown from HA restart / MQTT reconnect is treated as unplug or new plug-in
    rows = REAL[:5] + [(CS, "unavailable", "2026-11-11T06:00:00+00:00"), (CS, "unknown", "2026-11-11T06:00:01+00:00"),
                       (PORT, "unavailable", "2026-11-11T06:00:00+00:00"), (CS, "Charging", "2026-11-11T06:00:02+00:00")]
    now = datetime(2026, 11, 11, 7, 0, tzinfo=UTC)
    assert T.find_session(hist(rows, now), now - timedelta(hours=6))["start"] == PLUG


def test_disconnected_then_replug_is_new_session():
    # Fails if: unplug + replug keeps the old start (reminds too early) or the new session is missed
    rows = REAL[:5] + [(CS, "Disconnected", "2026-11-11T06:00:00+00:00"),
                       (CS, "Charging", "2026-11-11T06:10:00+00:00")]
    now = datetime(2026, 11, 11, 7, 0, tzinfo=UTC)
    assert T.find_session(hist(rows, now), now - timedelta(hours=6))["start"] == datetime(2026, 11, 11, 6, 10, tzinfo=UTC)


def test_late_plugged_report_after_port_closed_does_not_open_session():
    # Fails if: a late Stopped after the port closed is treated as a new plug-in
    rows = REAL[:5] + [(PORT, "off", "2026-11-11T08:45:00+00:00"), (CS, "Stopped", "2026-11-11T08:45:10+00:00")]
    now = datetime(2026, 11, 11, 8, 46, tzinfo=UTC)
    assert T.find_session(hist(rows, now), now - timedelta(hours=6)) is None


def test_session_older_than_window_is_clamped_and_never_sent(tmp_path):
    # Fails if: the window-start snapshot is taken as the plug-in time, so a car plugged in for 8 h looks freshly plugged
    now = PLUG + timedelta(hours=8)
    rows = REAL[:5]
    s = T.find_session(hist(rows, now), now - timedelta(hours=6))
    assert s["clamped"] is True
    rc, push, _ = run(tmp_path, rows, now)
    assert rc == 0 and push.sent == []


# ---------- whether / how often to send ----------

def test_before_warn_nothing_sent(tmp_path):
    # Fails if: reminded before 2h50m
    rc, push, ha = run(tmp_path, REAL, at(2, 49))
    assert rc == 0 and push.sent == []
    assert {c["op"] for c in ha.calls} == {"history"}   # ticks that send nothing do not even read the battery


def test_warn_once_then_overdue_once(tmp_path):
    # Fails if: duplicate sends in one session, the 3-hour message missing, or sent more than once
    push = FakePush()
    for now in (at(2, 50), at(2, 52), at(2, 58)):
        run(tmp_path, REAL, now, push=push)
    assert [p["rid"] for p in push.sent] == ["tesla-charge-warn-20261111T053759"]
    w = push.sent[0]
    assert w["category"] == "tesla.charge" and "去拔枪" in w["title"]
    plug_local = PLUG.astimezone(home_tz()).strftime("%H:%M")   # local time per tzdata; never hard-code the offset
    assert f"{plug_local} 插的枪" in w["body"] and "2 小时 50 分" in w["body"] and "电量 74%" in w["body"]
    assert "功率 6.3 kW" in w["body"] and "还剩约 10 分钟" in w["body"]
    for now in (at(3, 0), at(3, 2), at(3, 30)):
        run(tmp_path, REAL, now, push=push)
    assert [p["rid"] for p in push.sent] == ["tesla-charge-warn-20261111T053759", "tesla-charge-overdue-20261111T053759"]
    assert "3 小时限时已到" in push.sent[1]["body"]


def test_unplugged_early_sends_nothing(tmp_path):
    # Fails if: unplugged early (real 1h40m session) still triggers a reminder
    rows = [(CS, "Disconnected", "2026-11-09T12:00:00+00:00"), (PORT, "on", "2026-11-09T18:02:29.574589+00:00"),
            (CS, "Starting", "2026-11-09T18:02:46.548672+00:00"), (CS, "Charging", "2026-11-09T18:07:46.568017+00:00"),
            (CS, "Stopped", "2026-11-09T19:41:53.531383+00:00"), (PORT, "off", "2026-11-09T19:42:04.547219+00:00"),
            (CS, "Disconnected", "2026-11-09T19:46:53.583787+00:00")]
    push = FakePush()
    start = datetime(2026, 11, 9, 18, 2, 46, tzinfo=UTC)
    for m in range(0, 241, 10):
        run(tmp_path, rows, start + timedelta(minutes=m), push=push)
    assert push.sent == []


def test_real_replay_11_11_sends_warn_and_overdue_then_stops(tmp_path):
    # Fails if: replaying real history every 2 min gives the wrong count / times (one at 2h50m, one at 3h, nothing after the port closes at 08:45)
    push = FakePush()
    t = datetime(2026, 11, 11, 5, 0, tzinfo=UTC)
    sent_at = []
    while t < datetime(2026, 11, 11, 10, 0, tzinfo=UTC):
        n = len(push.sent)
        run(tmp_path, REAL, t, push=push)
        if len(push.sent) > n:
            sent_at.append(t.strftime("%H:%M"))
        t += timedelta(minutes=2)
    assert sent_at == ["08:28", "08:38"]


def test_past_overdue_without_warn_sends_only_overdue(tmp_path):
    # Fails if: after a server outage, the first run past 3h sends both messages back to back
    rc, push, _ = run(tmp_path, REAL[:5], at(3, 10))
    assert [p["rid"].split("-")[2] for p in push.sent] == ["overdue"]
    run(tmp_path, REAL[:5], at(3, 12), push=push)
    assert len(push.sent) == 1


def test_give_up_after_four_hours(tmp_path):
    # Fails if: after a long outage / HA disconnect, stale reminders are sent late
    rc, push, _ = run(tmp_path, REAL[:5], at(4, 1))
    assert rc == 0 and push.sent == []


def test_unknown_push_is_never_resent(tmp_path):
    # Fails if: an unknown push result is treated as failure and resent (rule safety.write-needs-readback)
    push = FakePush("unknown")
    run(tmp_path, REAL, at(2, 50), push=push)
    run(tmp_path, REAL, at(2, 52), push=push)
    assert len(push.sent) == 1


def test_crash_during_push_is_unknown_not_resent(tmp_path):
    # Fails if: a push that raised is resent next tick
    push = FakePush(RuntimeError("boom"))
    run(tmp_path, REAL, at(2, 50), push=push)
    st = json.loads((tmp_path / "state.json").read_text())
    assert st["sessions"]["2026-11-11T05:37:59+00:00"]["warn"]["status"] == "unknown"
    push.status = "succeeded"
    run(tmp_path, REAL, at(2, 52), push=push)
    assert len(push.sent) == 1


def test_sending_marker_blocks_resend(tmp_path):
    # Fails if: previous tick persisted sending then crashed (unknown result) and this tick pushes again
    (tmp_path / "state.json").write_text(json.dumps({"sessions": {"2026-11-11T05:37:59+00:00": {
        "warn": {"status": "sending", "attempts": 1}}}}))
    rc, push, _ = run(tmp_path, REAL, at(2, 54))
    assert push.sent == []


def test_failed_push_retried_with_new_request_id_up_to_three(tmp_path):
    # Fails if: a pre-effect failure is not retried, a retry reuses the request_id (the executor would replay the old failure), or retries are unbounded
    push = FakePush("failed")
    for m in (50, 51, 52, 53, 54):
        run(tmp_path, REAL, at(2, m), push=push)
    assert [p["rid"] for p in push.sent] == ["tesla-charge-warn-20261111T053759",
                                             "tesla-charge-warn-20261111T053759-r2",
                                             "tesla-charge-warn-20261111T053759-r3"]


def test_state_file_lost_reuses_same_request_id(tmp_path):
    # Fails if: request_id changes after the state file is lost — executor dedup could not catch it and the session would be sent again
    p1 = FakePush()
    run(tmp_path, REAL, at(2, 50), push=p1)
    (tmp_path / "state.json").unlink()
    run(tmp_path, REAL, at(2, 52), push=p1)
    assert p1.sent[0]["rid"] == p1.sent[1]["rid"]


def test_ha_failure_exits_nonzero_only_after_consecutive_failures(tmp_path):
    # Fails if: a sporadic HA read failure exits non-zero (noisy service-health), or persistent failures are never reported
    exs = [run(tmp_path, REAL, at(2, 50), fail=True)[0] for _ in range(T.HA_FAIL_EXIT_AFTER)]
    assert exs == [0] * (T.HA_FAIL_EXIT_AFTER - 1) + [1]
    rc, push, _ = run(tmp_path, REAL, at(2, 50))
    assert rc == 0 and len(push.sent) == 1
    assert json.loads((tmp_path / "state.json").read_text())["ha_fail"] == 0


def test_battery_read_failure_still_reminds(tmp_path):
    # Fails if: an unreadable battery level suppresses the reminder
    class HA(FakeHA):
        def __call__(self, p):
            if p["op"] == "state":
                raise RuntimeError("x")
            return super().__call__(p)
    push = FakePush()
    T.tick(HA(REAL, at(2, 50)), push, at(2, 50), CFG, tmp_path / "s.json", log=lambda s: None)
    assert len(push.sent) == 1 and "电量" not in push.sent[0]["body"]


def test_message_stale_and_stopped_notes():
    # Fails if: a long-silent car is not flagged (may be unplugged), or power 0 is shown as "0.0 kW"
    now = at(2, 50)
    cur = {T.BATTERY: {"state": "80", "last_updated": (now - timedelta(minutes=45)).isoformat()},
           T.POWER: {"state": "0.0", "last_updated": (now - timedelta(minutes=45)).isoformat()}}
    _, body = T.message("warn", PLUG, now, cur, CFG)
    assert "已停充" in body and "45 分钟没上报" in body


def test_only_read_ops_sent_to_ha(tmp_path):
    # Fails if: the reminder sends HA any non-read op (waking the car / commands would need a service call)
    _, _, ha = run(tmp_path, REAL, at(2, 50))
    assert {c["op"] for c in ha.calls} <= {"history", "state"}


# ---------- config / registration ----------

def test_config_loads_and_validates(tmp_path):
    # Fails if: the repo config cannot be read, or bad ordering (warn ≥ overdue / window shorter than give-up) is accepted
    cfg = T.load_cfg()
    assert (cfg.warn_after_min, cfg.overdue_after_min) == (170, 180)
    bad = tmp_path / "c.toml"
    bad.write_text("warn_after_min = 190\noverdue_after_min = 180\n")
    with pytest.raises(ValueError):
        T.load_cfg(bad)
    bad.write_text("lookback_hours = 3\n")
    with pytest.raises(ValueError):
        T.load_cfg(bad)


def test_cron_and_notify_category_registered():
    # Fails if: the cron is not registered on server / the notify class is missing (executor refuses) / the class is not owner-DM only /
    # it is sent by the system bot again (life reminders always go via Elsa)
    svc = {s["id"]: s for s in tomllib.loads((ROOT / "config/services.toml").read_text())["service"]}
    s = svc["tesla-charge-remind"]
    assert s["host"] == "server" and s["kind"] == "cron" and "tesla_charge_remind/run.py" in s["command"]
    cat = {c["id"]: c for c in tomllib.loads((ROOT / "config/notify.toml").read_text())["category"]}["tesla.charge"]
    assert cat["feishu_to"] == "dm" and not cat.get("notify_sam") and cat.get("kind") == "life" and cat.get("bot") == "elsa"


# ---------- ha_api history op ----------

def _ha_api(monkeypatch, payload, rows):
    spec = importlib.util.spec_from_file_location("ha_api_hist", ROOT / "src/gideon/node/ha_api.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    seen = []
    monkeypatch.setattr(m, "get", lambda path: (seen.append(path), rows)[1])
    monkeypatch.setattr(sys, "argv", ["x", base64.b64encode(json.dumps(payload).encode()).decode()])
    return m.main(), seen


def test_ha_api_history_op(monkeypatch):
    # Fails if: the history op does not validate input (arbitrary path / entity), omits end_time (HA then returns only 24h after start), or output is not grouped by entity
    rows = [[{"entity_id": CS, "state": "Disconnected", "last_changed": "2026-11-11T00:00:00+00:00"},
             {"state": "Charging", "last_changed": "2026-11-11T05:42:59+00:00"}]]
    out, seen = _ha_api(monkeypatch, {"op": "history", "entity_ids": [CS], "start": "2026-11-11T00:00:00+00:00",
                                      "end": "2026-11-11T09:00:00+00:00"}, rows)
    assert out == {"history": {CS: [{"state": "Disconnected", "at": "2026-11-11T00:00:00+00:00"},
                                    {"state": "Charging", "at": "2026-11-11T05:42:59+00:00"}]}}
    assert seen[0].startswith("/history/period/2026-11-11T00%3A00%3A00%2B00%3A00?") and "end_time=" in seen[0]
    for bad in ({"entity_ids": ["../x"], "start": "2026-11-11T00:00:00+00:00"},
                {"entity_ids": [CS], "start": "yesterday"},
                {"entity_ids": [CS] * 6, "start": "2026-11-11T00:00:00+00:00"},
                {"entity_ids": [CS], "start": "2026-11-11T00:00:00+00:00", "end": "/states"}):
        assert "error" in _ha_api(monkeypatch, {"op": "history", **bad}, rows)[0]


# ---------- review fixes, part 1 ----------

def test_plugged_state_before_port_on_still_starts_session():
    # Fails if: with async telemetry a plugged-in state arriving before port-on is dropped and not revisited — no reminder for the whole session
    rows = [(CS, "Disconnected", "2026-11-11T00:00:00+00:00"), (PORT, "off", "2026-11-11T00:00:00+00:00"),
            (CS, "Starting", "2026-11-11T05:37:00+00:00"), (PORT, "on", "2026-11-11T05:38:00+00:00")]
    now = datetime(2026, 11, 11, 6, 0, tzinfo=UTC)
    assert T.find_session(hist(rows, now), now - timedelta(hours=6))["start"] == datetime(2026, 11, 11, 5, 37, tzinfo=UTC)
    # early state too far before port-open (stale state from the previous unplug): count from port-open, not earlier
    rows[2] = (CS, "Stopped", "2026-11-11T05:00:00+00:00")
    assert T.find_session(hist(rows, now), now - timedelta(hours=6))["start"] == datetime(2026, 11, 11, 5, 38, tzinfo=UTC)


def test_missing_entity_in_history_counts_as_ha_failure(tmp_path):
    # Fails if: a renamed / missing entity is silently treated as "not plugged in", so the consecutive-failure alert never fires
    rows = [r for r in REAL[:5] if r[0] == CS]   # no charge-port entity
    exs = [run(tmp_path, rows, at(2, 50))[0] for _ in range(T.HA_FAIL_EXIT_AFTER)]
    assert exs[-1] == 1
    assert json.loads((tmp_path / "state.json").read_text())["ha_fail"] == T.HA_FAIL_EXIT_AFTER


def test_overlapping_run_is_skipped(tmp_path):
    # Fails if: this tick still reads-modifies-writes state / pushes while the previous one holds the lock (cron overlap)
    import fcntl
    (tmp_path / "tick.lock").touch()
    with (tmp_path / "tick.lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        rc, push, ha = run(tmp_path, REAL, at(2, 50))
    assert rc == 0 and push.sent == [] and ha.calls == []
    rc, push, _ = run(tmp_path, REAL, at(2, 50))
    assert len(push.sent) == 1


# ---------- review fixes, part 2 ----------

def test_port_reopened_with_unchanged_plugged_state_starts_session():
    # Fails if: port closes and reopens while charging_state stays at the same plugged-in value (no new history change) → new session missed
    rows = [(CS, "Disconnected", "2026-11-11T00:00:00+00:00"), (PORT, "off", "2026-11-11T00:00:00+00:00"),
            (PORT, "on", "2026-11-11T01:00:00+00:00"), (CS, "Charging", "2026-11-11T01:01:00+00:00"),
            (PORT, "off", "2026-11-11T03:00:00+00:00"), (PORT, "on", "2026-11-11T03:20:00+00:00")]
    now = datetime(2026, 11, 11, 4, 0, tzinfo=UTC)
    assert T.find_session(hist(rows, now), now - timedelta(hours=6))["start"] == datetime(2026, 11, 11, 3, 20, tzinfo=UTC)


def test_late_disconnected_right_after_replug_does_not_drop_session():
    # Fails if: a quick unplug/replug lets the late Disconnected wipe the newly inferred session, missing all reminders
    rows = [(CS, "Disconnected", "2026-11-11T00:00:00+00:00"), (PORT, "off", "2026-11-11T00:00:00+00:00"),
            (PORT, "on", "2026-11-11T01:00:00+00:00"), (CS, "Charging", "2026-11-11T01:01:00+00:00"),
            (CS, "Stopped", "2026-11-11T03:00:00+00:00"), (PORT, "off", "2026-11-11T03:00:10+00:00"),
            (PORT, "on", "2026-11-11T03:02:00+00:00"), (CS, "Disconnected", "2026-11-11T03:05:00+00:00")]
    now = datetime(2026, 11, 11, 4, 0, tzinfo=UTC)
    assert T.find_session(hist(rows, now), now - timedelta(hours=6))["start"] == datetime(2026, 11, 11, 3, 2, tzinfo=UTC)
    # port open, Disconnected arrives much later: a real unplug
    rows[-1] = (CS, "Disconnected", "2026-11-11T03:40:00+00:00")
    assert T.find_session(hist(rows, now), now - timedelta(hours=6)) is None


# ==================== ChargePoint pricing====================

P0 = datetime(2026, 11, 15, 2, 0, tzinfo=UTC)          # plug-in (UTC 02:00 = local evening)
CP_START = P0 + timedelta(minutes=1)                   # ChargePoint session starts 1 min after plug-in
FREE_END = CP_START + timedelta(hours=3)
REAL_PRICE = {
    "currencyCode": "CAD",
    "energyFee": {"fixedFee": {"amount": 2.0, "unit": "HOUR"}},
    "parkingFee": {"durationBasedFee": {"initialFee": {"amount": 0.0, "unit": "HOUR", "duration": 10800},
                                        "nextFee": {"amount": 3.0, "unit": "HOUR"}}},
    "guestFee": {"amount": 1.0, "unit": "SESSION"}, "serviceFee": {"amount": 0.25, "unit": "SESSION"},
}


def rows_cp(unplug_at=None, complete_at=None):
    r = [(CS, "Disconnected", (P0 - timedelta(hours=8)).isoformat()), (PORT, "off", (P0 - timedelta(hours=8)).isoformat()),
         (PORT, "on", (P0 - timedelta(seconds=30)).isoformat()), (CS, "Starting", P0.isoformat()),
         (CS, "Charging", (P0 + timedelta(minutes=5)).isoformat())]
    if complete_at:
        r.append((CS, "Complete", complete_at.isoformat()))
    if unplug_at:
        r += [(PORT, "off", unplug_at.isoformat()), (CS, "Disconnected", (unplug_at + timedelta(minutes=5)).isoformat())]
    return r


class FakeCP:
    """Fake ChargePoint: active = current session (None = not charging), detail = session detail, err = raise CPError(kind)."""

    def __init__(self, active=True, detail=None, price=REAL_PRICE, err=None, station_err=None):
        self.active, self.price, self.err, self.station_err, self.calls = active, price, err, station_err, []
        self.detail = detail or {"session_id": 881, "device_id": 1000001, "company_name": "EPS0001 EXAMPLE",
                                 "address1": "617-8333 Example Ave", "city": "Example City", "current_charging": "in_use",
                                 "charging_time": 3600000, "total_amount": 2.25, "currency_iso_code": "CAD",
                                 "payment_completed": False, "start_time": int(CP_START.timestamp() * 1000)}

    def _chk(self, name):
        self.calls.append(name)
        if self.err:
            raise CPMOD.CPError(self.err, "fake")

    def user_status(self):
        self._chk("user_status")
        if not self.active:
            return None
        return {"session_id": 881, "start": CP_START.isoformat(timespec="seconds"), "device_id": 1000001, "state": "in_use"}

    def session(self, sid):
        self._chk("session")
        return dict(self.detail)

    def station(self, dev):
        self._chk("station")
        if self.station_err:
            raise CPMOD.CPError("http", "500")
        return {"stationPrice": self.price}


CUR = {T.BATTERY: "45", T.POWER: "6.3", T.LIMIT: "80", T.TTF: "2.5", T.PACK: "75", T.ENERGY: "12.3", T.HOME: "on"}


class FakeHA2(FakeHA):
    def __init__(self, rows, now, cur=None):
        super().__init__(rows, now)
        self.cur = dict(cur or CUR)

    def __call__(self, p):
        if p["op"] == "state" and p["entity_id"] not in self.cur:
            raise RuntimeError("no such entity")
        return super().__call__(p)


def run_cp(tmp_path, rows, now, cp, push=None, cur=None, cfg=CFG):
    push = push or FakePush()
    rc = T.tick(FakeHA2(rows, now, cur), push, now, cfg, tmp_path / "state.json", log=lambda s: None, cp=cp)
    return rc, push


def kinds(push):
    return [s["rid"].split("-")[2] for s in push.sent]


def loc(t):
    return t.astimezone(home_tz()).strftime("%H:%M")


def test_cp_plug_message_has_where_eta_price_and_free_end(tmp_path):
    # Fails if: the plug-in push lacks location / expected full (and basis) / pricing / unplug-by time, or the free period is not counted from the ChargePoint session start
    now = P0 + timedelta(minutes=2)
    _, push = run_cp(tmp_path, rows_cp(), now, FakeCP())
    assert kinds(push) == ["plug"]
    m = push.sent[0]
    assert loc(FREE_END) in m["title"] and "ChargePoint" in m["title"]
    b = m["body"]
    assert "EPS0001 EXAMPLE" in b and "617-8333 Example Ave" in b
    assert f"预计 {loc(now + timedelta(hours=2.5))} 充满(Tesla 估算还要 2 小时 30 分)" in b
    assert "充电 2 CAD/小时,每次 0.25 服务费,停车前 3 小时免费、之后 3 CAD/小时" in b
    assert f"我 {loc(FREE_END - timedelta(minutes=10))} 提醒你去拔" in b
    assert "电量 45%(上限 80%)" in b and m["category"] == "tesla.charge"


def test_cp_unplug_reminder_10_min_before_free_end_then_overdue_once(tmp_path):
    # Fails if: the unplug nudge is not sent 10 min before the free period ends / sent twice / not made up after the deadline / spams afterwards / the fixed 2h50 one is still sent
    cp, rows = FakeCP(), rows_cp()
    seen = []
    t = P0 + timedelta(minutes=2)
    while t < FREE_END + timedelta(minutes=30):
        _, push = run_cp(tmp_path, rows, t, cp)
        seen += [(k, t) for k in kinds(push)]
        t += timedelta(minutes=2)
    ks = [k for k, _ in seen]
    assert ks == ["plug", "unplug", "cpover"]
    unplug_t = dict((k, t) for k, t in seen)["unplug"]
    assert FREE_END - timedelta(minutes=10) <= unplug_t < FREE_END - timedelta(minutes=8)
    assert dict((k, t) for k, t in seen)["cpover"] >= FREE_END


def test_cp_unplug_message_mentions_fee_after(tmp_path):
    # Fails if: the unplug nudge lacks the deadline / hourly fee afterwards / current app amount
    cp = FakeCP()
    run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=2), cp)
    _, push = run_cp(tmp_path, rows_cp(), FREE_END - timedelta(minutes=9), cp)
    m = push.sent[0]
    assert kinds(push) == ["unplug"] and loc(FREE_END) in m["title"]
    assert "之后每小时 3 CAD" in m["body"] and "App 记 2.25 CAD" in m["body"]


def test_cp_full_before_free_end_once(tmp_path):
    # Fails if: full is not notified / notified repeatedly / lacks the unplug-by time
    cp = FakeCP()
    full = P0 + timedelta(hours=2)
    run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=2), cp)
    _, push = run_cp(tmp_path, rows_cp(complete_at=full), full + timedelta(minutes=1), cp, cur={**CUR, T.POWER: "0", T.BATTERY: "80"})
    assert kinds(push) == ["full"] and f"{loc(FREE_END)} 前拔不额外收费" in push.sent[0]["body"]
    _, push = run_cp(tmp_path, rows_cp(complete_at=full), full + timedelta(minutes=3), cp, cur={**CUR, T.POWER: "0"})
    assert push.sent == []


def test_non_cp_waits_then_plug_and_never_nags_unplug(tmp_path):
    # Fails if: classified non-ChargePoint without waiting / non-ChargePoint still nudged (2h50, 3h, free period) / full not notified
    cp, rows = FakeCP(active=False), rows_cp()
    _, push = run_cp(tmp_path, rows, P0 + timedelta(minutes=2), cp)
    assert push.sent == []                                   # still waiting for a ChargePoint session
    _, push = run_cp(tmp_path, rows, P0 + timedelta(minutes=4), cp)
    assert kinds(push) == ["plug"] and "不是 ChargePoint" in push.sent[0]["title"]
    assert "不催拔枪" in push.sent[0]["body"] and "车在家" in push.sent[0]["body"]
    sent = []
    for m in range(6, 240, 2):
        _, push = run_cp(tmp_path, rows, P0 + timedelta(minutes=m), cp)
        sent += kinds(push)
    assert sent == []
    _, push = run_cp(tmp_path, rows_cp(complete_at=P0 + timedelta(hours=4)), P0 + timedelta(hours=4, minutes=1), cp)
    assert kinds(push) == ["full"] and "拔不拔随你" in push.sent[0]["body"]


def test_cp_unreadable_falls_back_to_fixed_3h_and_says_so(tmp_path):
    # Fails if: an unreadable ChargePoint is not stated / does not fall back to the fixed 3 h (2h50 warn, 3h overdue)
    cp, rows = FakeCP(err="net"), rows_cp()
    _, push = run_cp(tmp_path, rows, P0 + timedelta(minutes=4), cp)
    assert kinds(push) == ["plug"] and "读不到" in push.sent[0]["title"] and "固定 3 小时" in push.sent[0]["body"]
    _, push = run_cp(tmp_path, rows, P0 + timedelta(minutes=171), cp)
    assert kinds(push) == ["warn"]
    _, push = run_cp(tmp_path, rows, P0 + timedelta(minutes=181), cp)
    assert kinds(push) == ["overdue"]


def test_late_cp_session_upgrades_and_reminds(tmp_path):
    # Fails if: after a non-ChargePoint verdict, a later session gets no follow-up push / no pricing-based nudge
    cp, rows = FakeCP(active=False), rows_cp()
    run_cp(tmp_path, rows, P0 + timedelta(minutes=4), cp)
    cp.active = True
    _, push = run_cp(tmp_path, rows, P0 + timedelta(minutes=12), cp)
    assert kinds(push) == ["cplate"] and "ChargePoint 会话开始了" in push.sent[0]["title"]
    _, push = run_cp(tmp_path, rows, FREE_END - timedelta(minutes=9), cp)
    assert kinds(push) == ["unplug"]


def test_price_unreadable_cp_uses_fixed_rule(tmp_path):
    # Fails if: unreadable pricing still uses a free period / no reminder, instead of saying so and using the fixed 3 h
    cp, rows = FakeCP(station_err=True), rows_cp()
    _, push = run_cp(tmp_path, rows, P0 + timedelta(minutes=2), cp)
    assert kinds(push) == ["plug"] and "计价没读全" in push.sent[0]["title"]
    _, push = run_cp(tmp_path, rows, P0 + timedelta(minutes=171), cp)
    assert kinds(push) == ["warn"]


def test_cp_summary_after_unplug_with_settled_fee(tmp_path):
    # Fails if: no summary after unplug / unsettled cost reported as paid / paid amount is not the app total_amount
    cp = FakeCP()
    un = P0 + timedelta(hours=2, minutes=41)
    run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=2), cp)
    cp.active = False
    _, push = run_cp(tmp_path, rows_cp(unplug_at=un), un + timedelta(minutes=2), cp)
    assert push.sent == []                                       # not settled yet, wait
    cp.detail.update(current_charging="done", payment_completed=True, total_amount=3.72, energy_kwh=10.2,
                     charging_time=6245000)
    _, push = run_cp(tmp_path, rows_cp(unplug_at=un), un + timedelta(minutes=4), cp, cur={**CUR, T.BATTERY: "78"})
    assert kinds(push) == ["summary"]
    b = push.sent[0]["body"]
    assert "实付 3.72 CAD" in b and "2 小时 41 分" in b and "电量 45% → 78%" in b and "10.2 度" in b
    _, push = run_cp(tmp_path, rows_cp(unplug_at=un), un + timedelta(minutes=6), cp)
    assert push.sent == []


def test_cp_summary_unsettled_after_wait_says_so(tmp_path):
    # Fails if: still unsettled after 30 min means never sending / sending it as paid
    cp = FakeCP()
    un = P0 + timedelta(hours=2)
    run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=2), cp)
    cp.active = False
    _, push = run_cp(tmp_path, rows_cp(unplug_at=un), un + timedelta(minutes=31), cp)
    assert kinds(push) == ["summary"] and "还没结算完" in push.sent[0]["body"] and "实付" not in push.sent[0]["body"]


def test_non_cp_summary_immediate(tmp_path):
    # Fails if: no summary for non-ChargePoint unplug / a made-up cost
    cp = FakeCP(active=False)
    un = P0 + timedelta(hours=1)
    run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=4), cp)
    _, push = run_cp(tmp_path, rows_cp(unplug_at=un), un + timedelta(minutes=2), cp)
    assert kinds(push) == ["summary"] and "没有费用记录" in push.sent[0]["body"] and "CAD" not in push.sent[0]["body"]


def test_no_summary_for_sessions_never_announced(tmp_path):
    # Fails if: a session whose plug-in push was never sent (pre-launch / unplugged within cp_wait_min) still gets a summary
    cp = FakeCP(active=False)
    un = P0 + timedelta(hours=1)
    _, push = run_cp(tmp_path, rows_cp(unplug_at=un), un + timedelta(minutes=2), cp)
    assert push.sent == []
    late = P0 + timedelta(minutes=70)                    # server outage: first identified 70 min after plug-in → no late plug-in push
    _, push = run_cp(tmp_path / "b", rows_cp(), late, cp)
    assert push.sent == [] and json.loads((tmp_path / "b" / "state.json").read_text())["sessions"]
    un2 = late + timedelta(minutes=10)
    _, push = run_cp(tmp_path / "b", rows_cp(unplug_at=un2), un2 + timedelta(minutes=2), cp)
    assert push.sent == []


def test_auth_failure_notifies_once_until_recovered(tmp_path):
    # Fails if: a captcha-blocked login is not reported / reported every tick / not reported again after recovery and a new failure
    cp = FakeCP(err="captcha")
    no_rows = rows_cp(unplug_at=P0 - timedelta(hours=1))[:2]
    _, push = run_cp(tmp_path, no_rows, P0, cp)
    assert kinds(push) == ["notice"] and "coulomb_sess" in push.sent[0]["body"]
    assert "chargepoint.coulomb_sess" in push.sent[0]["body"]
    _, push = run_cp(tmp_path, no_rows, P0 + timedelta(minutes=30), cp)
    assert push.sent == []
    cp.err = None
    run_cp(tmp_path, no_rows, P0 + timedelta(minutes=60), cp)
    cp.err = "blocked"
    _, push = run_cp(tmp_path, no_rows, P0 + timedelta(minutes=90), cp)
    assert kinds(push) == ["notice"]


def test_net_error_does_not_notify(tmp_path):
    # Fails if: transient network errors bother the owner
    _, push = run_cp(tmp_path, rows_cp(unplug_at=P0 - timedelta(hours=1))[:2], P0, FakeCP(err="net"))
    assert push.sent == []


def test_keepalive_cadence_when_idle(tmp_path):
    # Fails if: ChargePoint is called every 2 min when idle (bot detection) / not often enough to keep the rolling token alive
    cp = FakeCP(active=False)
    idle = rows_cp(unplug_at=P0 - timedelta(hours=1))[:2]
    for m in range(0, 54, 2):
        run_cp(tmp_path, idle, P0 + timedelta(minutes=m), cp)
    assert cp.calls.count("user_status") == 3                  # once around 0, 26 and 52 min (25-min interval)


def test_poll_cadence_while_charging(tmp_path):
    # Fails if: still polled every 2 min after identification, or not refreshed within 10 min
    cp = FakeCP()
    for m in range(2, 42, 2):
        run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=m), cp)
    assert 4 <= cp.calls.count("user_status") <= 5
    assert cp.calls.count("station") == 1                      # pricing read once per session


def test_cp_session_far_before_plug_not_matched(tmp_path):
    # Fails if: a ChargePoint session starting over 1 h before plug-in (previous car / leftover) is matched to this one
    cp = FakeCP()
    cp.user_status = lambda: {"session_id": 7, "start": (P0 - timedelta(hours=2)).isoformat(), "device_id": 1, "state": "x"}
    _, push = run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=4), cp)
    assert "不是 ChargePoint" in push.sent[0]["title"]


def test_cp_only_read_calls(tmp_path):
    # Fails if: the reminder calls a non-read ChargePoint method (stop / start)
    class Strict(FakeCP):
        def __getattr__(self, name):
            raise AssertionError(f"called {name}")
    cp = Strict()
    un = P0 + timedelta(hours=3, minutes=20)
    for m in range(2, 200, 2):
        run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=m), cp)
    cp.active = False
    run_cp(tmp_path, rows_cp(unplug_at=un), un + timedelta(minutes=40), cp)
    assert set(cp.calls) <= {"user_status", "session", "station"}


def test_plug_unknown_not_resent(tmp_path):
    # Fails if: a plug-in push with unknown result is resent
    cp = FakeCP()
    run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=2), cp, push=FakePush("unknown"))
    _, push = run_cp(tmp_path, rows_cp(), P0 + timedelta(minutes=4), cp)
    assert push.sent == []


def test_eta_fallback_formula_and_basis():
    # Fails if: without Tesla time-to-full it does not compute SoC gap × pack ÷ power / omits the basis / forces an estimate at power 0
    now = P0
    ha = FakeHA2([], now, {**CUR, T.TTF: "0"})
    eta, basis = T.eta_full(T._Cur(ha, lambda s: None), now)
    assert abs((eta - now).total_seconds() / 3600 - (80 - 45) / 100 * 75 / 6.3) < 0.01 and "÷ 6.3 kW" in basis
    eta, basis = T.eta_full(T._Cur(FakeHA2([], now, {**CUR, T.POWER: "0"}), lambda s: None), now)
    assert eta is None and "已停充" in basis
    eta, basis = T.eta_full(T._Cur(FakeHA2([], now, {**CUR, T.BATTERY: "80"}), lambda s: None), now)
    assert eta is None and "已到上限" in basis


def test_cp_config_keys_validated(tmp_path):
    # Fails if: bad ChargePoint durations (wait ≥ late-push cap, lead ≥ 60) are accepted
    cfg = T.load_cfg()
    assert cfg.cp_enabled == 1 and cfg.unplug_lead_min == 10
    bad = tmp_path / "c.toml"
    bad.write_text("cp_wait_min = 90\n")
    with pytest.raises(ValueError):
        T.load_cfg(bad)
    bad.write_text("summary_wait_min = 200\n")
    with pytest.raises(ValueError):
        T.load_cfg(bad)
