# -*- coding: utf-8 -*-
"""A quick unplug-replug is not recognized as a new session: history replay.
Stopped → Charging five minutes later, port stays on, no Disconnected in between (telemetry reports every 5 min, Disconnected lost to throttling);
the system still sent "3 hours reached" for the old session. A new session needs signals beyond telemetry: ChargePoint session id changed, car energy counter reset.
Stopping and resuming charging (same session) still does not split."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from gideon import tesla_charge as T
from tests.test_tesla_charge import CFG, CUR, FakeCP, FakeHA2, FakePush, hist, kinds, run

UTC = timezone.utc
CS, PORT, EN = T.CHARGING_STATE, T.PORT_OPEN, T.ENERGY


def t(h, m, s=0):
    return datetime(2026, 12, 21, h, m, s, tzinfo=UTC)


PLUG = t(16, 30, 11)


def rows_1221(*, replug=False, reset=True):
    """Plug at 16:30; 19:28:43 Stopped; with replug, 19:33:43 Charging (port stays on, no Disconnected);
    reset = the car's charge energy counter restarts from zero with the new session."""
    r = [(CS, "Disconnected", t(12, 0).isoformat()), (PORT, "off", t(12, 0).isoformat()),
         (PORT, "on", t(16, 30).isoformat()), (CS, "Starting", PLUG.isoformat()), (CS, "Charging", t(16, 35, 11).isoformat()),
         (EN, "0.4", t(16, 35, 11).isoformat()), (EN, "7.2", t(17, 35, 11).isoformat()),
         (EN, "14.0", t(18, 35, 11).isoformat()), (EN, "21.5", t(19, 23, 43).isoformat()),
         (CS, "Stopped", t(19, 28, 43).isoformat())]
    if replug:
        r += [(CS, "Charging", t(19, 33, 43).isoformat()), (EN, "0.8" if reset else "22.3", t(19, 33, 43).isoformat())]
    return r


class CPSeq(FakeCP):
    """ChargePoint session id can change: act = the session in progress, details = each session's detail."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.act = {"session_id": 881, "start": t(16, 31).isoformat(), "device_id": 1000001, "state": "in_use"}
        self.details = {881: dict(self.detail, session_id=881, start_time=int(t(16, 31).timestamp() * 1000))}

    def user_status(self):
        self._chk("user_status")
        return dict(self.act) if self.act else None

    def session(self, sid):
        self._chk("session")
        return dict(self.details[int(sid)])

    def new_session(self, start, sid=882):
        self.act = {"session_id": sid, "start": start.isoformat(), "device_id": 1000001, "state": "in_use"}
        self.details[sid] = dict(self.detail, session_id=sid, start_time=int(start.timestamp() * 1000))


def tick_cp(tmp_path, rows, now, cp, push):
    T.tick(FakeHA2(rows, now, CUR), push, now, CFG, tmp_path / "state.json", log=lambda s: None, cp=cp)


def state(tmp_path):
    return json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))


def _plug_to_warn(tmp_path, cp, push):
    """Plug → 19:23 warn (fixed 3 hours: station pricing unreadable), another round at 19:25."""
    rows = rows_1221()
    for now in (t(16, 32), t(19, 23), t(19, 25)):
        tick_cp(tmp_path, rows, now, cp, push)
    assert kinds(push) == ["plug", "warn"]
    push.sent.clear()


# ---------- ChargePoint session id ----------

def test_replay_1221_new_chargepoint_session_resets_timer_and_no_overdue(tmp_path):
    # Red if: at 19:31 the 3 hours are still counted from the old 16:30 session and "3 hours reached, not unplugged" is sent; or timing doesn't restart
    cp, push = CPSeq(station_err=True), FakePush()
    _plug_to_warn(tmp_path, cp, push)
    cp.new_session(t(19, 30, 20))
    tick_cp(tmp_path, rows_1221(), t(19, 31, 30), cp, push)    # only Stopped, port on, no Disconnected: rely on the ChargePoint session id
    assert "overdue" not in kinds(push) and kinds(push) == ["plug"]
    assert push.sent[0]["rid"] == "tesla-charge-plug-20261221T193020"
    new_key = "2026-12-21T19:30:20+00:00"
    assert new_key in state(tmp_path)["sessions"] and state(tmp_path)["splits"] == [new_key]
    # new session counted from 19:30:20: warn at 170 minutes, not the old session's 19:20
    push.sent.clear()
    tick_cp(tmp_path, rows_1221(replug=True), t(22, 20, 0), cp, push)
    assert "warn" not in kinds(push)
    tick_cp(tmp_path, rows_1221(replug=True), t(22, 21, 0), cp, push)
    assert kinds(push) == ["warn"] and push.sent[0]["rid"] == "tesla-charge-warn-20261221T193020"


def test_chargepoint_split_sends_old_session_summary_once_settled(tmp_path):
    # Red if: after splitting the old session gets no summary (or the new one's current energy is taken as its end value), or counted as paid before settlement
    cp, push = CPSeq(station_err=True), FakePush()
    _plug_to_warn(tmp_path, cp, push)
    cp.new_session(t(19, 30, 20))
    tick_cp(tmp_path, rows_1221(), t(19, 31, 30), cp, push)
    assert "summary" not in kinds(push)                       # ChargePoint hasn't settled the old session, wait
    cp.details[881].update(current_charging="done", payment_completed=True, total_amount=4.5, energy_kwh=22.0)
    push.sent.clear()
    tick_cp(tmp_path, rows_1221(replug=True), t(19, 36), cp, push)
    s = [m for m in push.sent if m["rid"].startswith("tesla-charge-summary")]
    assert len(s) == 1 and s[0]["rid"] == "tesla-charge-summary-20261221T163011"
    assert "实付 4.50" in s[0]["body"] and "电量" not in s[0]["body"]
    push.sent.clear()
    tick_cp(tmp_path, rows_1221(replug=True), t(19, 38), cp, push)
    assert not [m for m in push.sent if "summary" in m["rid"]]


def test_stopped_then_charging_same_chargepoint_session_is_not_split(tmp_path):
    # Red if: split on Stopped → Charging alone (stop-and-resume is common): timing restarts midway and the 19:31 3-hour reminder is swallowed
    cp, push = CPSeq(station_err=True), FakePush()
    _plug_to_warn(tmp_path, cp, push)
    tick_cp(tmp_path, rows_1221(replug=True, reset=False), t(19, 36), cp, push)
    assert kinds(push) == ["overdue"]                          # same session, counter still rising → the 3 hours arrive as usual
    assert state(tmp_path).get("splits", []) == []


def test_chargepoint_session_older_than_current_is_not_a_split(tmp_path):
    # Red if: another session id that ChargePoint reads back from before this plug-in also splits as new
    cp, push = CPSeq(station_err=True), FakePush()
    _plug_to_warn(tmp_path, cp, push)
    cp.new_session(t(16, 5))
    tick_cp(tmp_path, rows_1221(), t(19, 31, 30), cp, push)
    assert state(tmp_path).get("splits", []) == []


def test_stopped_triggers_fresh_chargepoint_read(tmp_path):
    # Red if: ChargePoint is not read right after entering Stopped (the unplug signature) but at the usual 10-min rate → the 3-hour reminder goes out first
    cp, push = CPSeq(station_err=True), FakePush()
    _plug_to_warn(tmp_path, cp, push)
    cp.calls.clear()
    tick_cp(tmp_path, rows_1221(), t(19, 31, 30), cp, push)
    assert "user_status" in cp.calls


# ---------- car charge energy counter ----------

def test_replay_1221_energy_counter_reset_is_new_session_no_overdue(tmp_path):
    # Red if: the new session is not recognized (no Disconnected, no ChargePoint) and "3 hours reached" is sent at 19:36
    rc, push, _ = run(tmp_path, rows_1221(replug=True), t(19, 36))
    assert rc == 0 and push.sent == []
    sp = state(tmp_path)["splits"]
    assert sp == ["2026-12-21T19:33:43+00:00"]
    run(tmp_path, rows_1221(replug=True), t(19, 38))           # another round: the split point is stable, not recorded twice
    assert state(tmp_path)["splits"] == sp
    _, push, _ = run(tmp_path, rows_1221(replug=True), t(22, 24))   # 170 minutes after the new session began at 19:33:43
    assert [m["rid"] for m in push.sent] == ["tesla-charge-warn-20261221T193343"]


def test_energy_reset_ignored_without_fall_or_with_stale_first_reading():
    # Red if: split although the counter only rises slowly / the first reading of a new session is the stale previous value (then resets)
    now = t(19, 0)
    ws = now - timedelta(hours=6)
    base = [(CS, "Disconnected", t(12, 0).isoformat()), (PORT, "off", t(12, 0).isoformat()), (PORT, "on", t(16, 30).isoformat()),
            (CS, "Starting", PLUG.isoformat())]
    stale = base + [(EN, "30.0", t(16, 31).isoformat()), (EN, "0.2", t(16, 35).isoformat()), (EN, "1.0", t(17, 0).isoformat())]
    assert T.scan(hist(stale, now), ws)["current"]["resets"] == []
    flat = base + [(EN, "1.0", t(17, 0).isoformat()), (EN, "1.0", t(17, 5).isoformat()), (EN, "unavailable", t(17, 10).isoformat()),
                   (EN, "1.2", t(17, 15).isoformat())]
    assert T.scan(hist(flat, now), ws)["current"]["resets"] == []
    fall = base + [(EN, "10.0", t(17, 0).isoformat()), (EN, "0.5", t(17, 20).isoformat())]
    assert [r["at"] for r in T.scan(hist(fall, now), ws)["current"]["resets"]] == [t(17, 20)]


def test_energy_reset_and_chargepoint_signal_same_replug_split_once(tmp_path):
    # Red if: the counter finds the split and ChargePoint finds it later: one replug recorded as two / the new session state restarts and plug-in is resent
    cp, push = CPSeq(station_err=True), FakePush()
    _plug_to_warn(tmp_path, cp, push)
    tick_cp(tmp_path, rows_1221(replug=True), t(19, 35), cp, push)     # counter reset recognized first (new session 19:33:43; ChargePoint still the old id)
    assert state(tmp_path)["splits"] == ["2026-12-21T19:33:43+00:00"]
    cp.new_session(t(19, 32, 30))                                       # ChargePoint then gives the new id (starts 1 minute before the counter reset)
    push.sent.clear()
    tick_cp(tmp_path, rows_1221(replug=True), t(19, 37), cp, push)
    tick_cp(tmp_path, rows_1221(replug=True), t(19, 39), cp, push)
    assert state(tmp_path)["splits"] == ["2026-12-21T19:33:43+00:00"]
    assert kinds(push).count("plug") + kinds(push).count("cplate") <= 1 and "overdue" not in kinds(push)


def test_ha_history_query_asks_for_session_energy(tmp_path):
    # Red if: the charge energy entity is not in the history query (the counter reset goes unrecognized)
    _, _, ha = run(tmp_path, rows_1221(), t(19, 0))
    q = [c for c in ha.calls if c["op"] == "history"][0]
    assert EN in q["entity_ids"] and len(q["entity_ids"]) <= 5


def test_missing_energy_history_is_not_ha_failure(tmp_path):
    # Red if: an energy entity with no history (renamed / never pushed) counts as an HA read failure and the whole reminder stalls
    rows = [r for r in rows_1221() if r[0] != EN]
    rc, push, _ = run(tmp_path, rows, t(19, 21))
    assert rc == 0 and kinds(push) == ["warn"]


# ---------- recorded history ----------

REAL_EN_1221 = [  # sensor.tesla_charge_session_energy history (state + time only, UTC; every 5 minutes, reset at 19:30:11)
    ("0.0", "16:30:11"), ("0.41", "16:35:11"), ("0.91", "16:40:11"), ("1.41", "16:45:11"), ("1.92", "16:50:11"),
    ("2.42", "16:55:11"), ("2.92", "17:00:11"), ("3.43", "17:05:11"), ("3.93", "17:10:11"), ("4.43", "17:15:11"),
    ("4.93", "17:20:11"), ("5.43", "17:25:11"), ("5.94", "17:30:11"), ("6.44", "17:35:11"), ("6.94", "17:40:11"),
    ("7.45", "17:45:11"), ("7.95", "17:50:11"), ("8.46", "17:55:11"), ("8.96", "18:00:11"), ("9.47", "18:05:11"),
    ("9.97", "18:10:11"), ("10.47", "18:15:11"), ("10.97", "18:20:11"), ("11.48", "18:25:11"), ("11.98", "18:30:11"),
    ("12.49", "18:35:11"), ("12.99", "18:40:11"), ("13.49", "18:45:11"), ("14.0", "18:50:11"), ("14.5", "18:55:11"),
    ("15.01", "19:00:11"), ("15.51", "19:05:11"), ("16.02", "19:10:11"), ("16.52", "19:15:11"), ("17.03", "19:20:11"),
    ("17.54", "19:25:11"), ("0.0", "19:30:11"), ("0.51", "19:35:11"), ("1.01", "19:40:11"), ("1.52", "19:45:11"),
]


def rows_real_1221():
    """HA history: port on 16:29:47; NoPower 16:30:11, Charging 16:35:11, Stopped 19:28:43, Charging 19:33:43."""
    en = [(EN, s, t(*map(int, hms.split(":"))).isoformat()) for s, hms in REAL_EN_1221]
    return [(CS, "Disconnected", t(12, 0).isoformat()), (PORT, "off", t(12, 0).isoformat()),
            (PORT, "on", t(16, 29, 47).isoformat()), (CS, "NoPower", PLUG.isoformat()),
            (CS, "Charging", t(16, 35, 11).isoformat()), (CS, "Stopped", t(19, 28, 43).isoformat()),
            (CS, "Charging", t(19, 33, 43).isoformat())] + en


def test_real_history_1221_energy_reset_at_1930_no_overdue_at_1931(tmp_path):
    # Red if: at 19:31 only Stopped is seen and the counter reset at 19:30:11 → must count as a new session, no "3 hours reached"
    _, push, _ = run(tmp_path, rows_real_1221(), t(19, 31, 10))
    assert push.sent == []
    assert state(tmp_path)["splits"] == ["2026-12-21T19:30:11+00:00"]
    # Charging again at 19:33:43, reading up at 19:35: still the same new session from 19:30:11, no further split, no overdue
    _, push, _ = run(tmp_path, rows_real_1221(), t(19, 36))
    assert push.sent == [] and state(tmp_path)["splits"] == ["2026-12-21T19:30:11+00:00"]
    # 170 minutes from the new session start 19:30:11 = 22:20:11 before the warn
    _, push, _ = run(tmp_path, rows_real_1221(), t(22, 21))
    assert [m["rid"] for m in push.sent] == ["tesla-charge-warn-20261221T193011"]


# ---------- edge cases from dev-review round 1 ----------

def _rows(plug, *extra, energy=()):
    """Plugged in at plug, port stays on; extra = (entity, state, time); energy = (kWh, time)."""
    r = [(CS, "Disconnected", (plug - timedelta(hours=1)).isoformat()), (PORT, "off", (plug - timedelta(hours=1)).isoformat()),
         (PORT, "on", (plug - timedelta(seconds=20)).isoformat()), (CS, "Starting", plug.isoformat()),
         (CS, "Charging", (plug + timedelta(minutes=5)).isoformat())]
    return r + [(e, v, at.isoformat()) for e, v, at in extra] + [(EN, v, at.isoformat()) for v, at in energy]


def test_split_new_segment_does_not_bind_stale_old_chargepoint_session(tmp_path):
    # Red if: the counter reset splits first while ChargePoint still reports the old session started under an hour before → the new segment binds the old id, the real new id then looks the same
    cp, push = CPSeq(station_err=True), FakePush()
    plug = t(18, 50)
    cp.act["start"] = t(18, 51).isoformat()
    cp.details[881]["start_time"] = int(t(18, 51).timestamp() * 1000)
    rows = _rows(plug, (CS, "Stopped", t(19, 28, 43)), (CS, "Charging", t(19, 33, 43)),
                 energy=[("0.5", t(18, 55, 11)), ("8.0", t(19, 25, 11)), ("0.0", t(19, 33, 43))])
    tick_cp(tmp_path, rows, t(18, 52), cp, push)
    tick_cp(tmp_path, rows, t(19, 36), cp, push)              # split recorded; ChargePoint still 881 (started 18:51, 42 minutes from the new segment)
    new = state(tmp_path)["sessions"]["2026-12-21T19:33:43+00:00"]
    assert (new.get("cp") or {}).get("session_id") != 881
    cp.new_session(t(19, 34, 30), sid=890)
    tick_cp(tmp_path, rows, t(19, 38), cp, push)
    assert state(tmp_path)["sessions"]["2026-12-21T19:33:43+00:00"]["cp"]["session_id"] == 890
    assert state(tmp_path)["splits"] == ["2026-12-21T19:33:43+00:00"]


def test_split_survives_original_plug_sliding_out_of_history_window(tmp_path):
    # Red if: the split point hangs on the original plug time; once the 6-hour window slides past it the split is lost and the new segment is "before the window" again, no reminder
    cp, push = CPSeq(station_err=True), FakePush()
    plug = t(11, 0)
    cp.act["start"] = t(11, 1).isoformat()
    cp.details[881]["start_time"] = int(t(11, 1).timestamp() * 1000)
    rows = _rows(plug)
    tick_cp(tmp_path, rows, t(11, 3), cp, push)
    cp.new_session(t(16, 0))
    tick_cp(tmp_path, rows, t(16, 5), cp, push)                # window starts 10:05, original plug 11:00 still inside: ChargePoint recognizes the new session
    assert state(tmp_path)["splits"] == ["2026-12-21T16:00:00+00:00"]
    push.sent.clear()
    tick_cp(tmp_path, rows, t(18, 52), cp, push)               # window start 12:52 > original plug: it slid out, the new segment (16:00) unchanged
    assert kinds(push) == ["warn"] and push.sent[0]["rid"] == "tesla-charge-warn-20261221T160000"


def test_chargepoint_split_then_ha_reports_the_real_unplug_replug_is_same_session(tmp_path):
    # Red if: ChargePoint recognizes the new session first, HA later reports unplug + replug → the same plug-in opens another record (plug-in resent / old unplug time after the split)
    cp, push = CPSeq(station_err=True), FakePush()
    _plug_to_warn(tmp_path, cp, push)
    cp.new_session(t(19, 30, 20))
    tick_cp(tmp_path, rows_1221(), t(19, 31, 30), cp, push)
    push.sent.clear()
    rows = rows_1221() + [(PORT, "off", t(19, 29, 5).isoformat()), (CS, "Disconnected", t(19, 29, 50).isoformat()),
                          (PORT, "on", t(19, 30, 50).isoformat()), (CS, "Starting", t(19, 31, 0).isoformat())]
    tick_cp(tmp_path, rows, t(19, 33), cp, push)
    assert push.sent == []
    assert set(state(tmp_path)["sessions"]) == {"2026-12-21T16:30:11+00:00", "2026-12-21T19:30:20+00:00"}


def test_two_real_quick_replugs_within_ten_minutes_both_split(tmp_path):
    # Red if: a second real ChargePoint id change within 10 minutes is taken as a repeat of the last split and timing carries over
    cp, push = CPSeq(station_err=True), FakePush()
    _plug_to_warn(tmp_path, cp, push)
    cp.new_session(t(19, 30, 20), sid=882)
    tick_cp(tmp_path, rows_1221(), t(19, 31, 30), cp, push)
    cp.new_session(t(19, 36, 0), sid=883)
    tick_cp(tmp_path, rows_1221(), t(19, 37), cp, push)
    assert state(tmp_path)["splits"] == ["2026-12-21T19:30:20+00:00", "2026-12-21T19:36:00+00:00"]
    assert state(tmp_path)["sessions"]["2026-12-21T19:36:00+00:00"]["cp"]["session_id"] == 883


def test_new_segment_does_not_inherit_old_segment_complete_state(tmp_path):
    # Red if: the old segment's charging_state = Complete is carried to the new one, told "fully charged" right after plug-in
    cp, push = CPSeq(station_err=True), FakePush()
    rows = _rows(PLUG, (CS, "Complete", t(19, 0)),
                 energy=[("0.4", t(16, 35, 11)), ("17.5", t(19, 0))])
    tick_cp(tmp_path, rows, t(16, 32), cp, push)
    push.sent.clear()
    cp.new_session(t(19, 30, 20))
    tick_cp(tmp_path, rows, t(19, 31, 30), cp, push)
    assert kinds(push) == ["plug"]


def test_last_segment_ending_in_real_unplug_is_not_marked_split():
    # Red if: the last segment, ended by a real unplug, is also marked split=True → the summary gets no end level / energy added
    sc = {"current": None, "cs": None, "cs_at": None,
          "ended": [{"start": t(16, 30), "end": t(20, 0), "clamped": False, "resets": []}]}
    st = {"splits": ["2026-12-21T19:30:20+00:00"]}
    T.apply_splits(sc, st)
    assert [(e["start"], e["end"], e["split"]) for e in sc["ended"]] == [
        (t(16, 30), t(19, 30, 20), True), (t(19, 30, 20), t(20, 0), False)]


def test_energy_split_new_segment_does_not_inherit_old_complete_state(tmp_path):
    # Red if: after a counter split the new segment keeps the old Complete and sends "fully charged" at plug-in (and none when really full)
    cp, push = CPSeq(station_err=True), FakePush()
    rows = _rows(PLUG, (CS, "Complete", t(19, 0)),
                 energy=[("0.4", t(16, 35, 11)), ("17.5", t(19, 0)), ("0.0", t(19, 30, 11)), ("0.5", t(19, 35, 11))])
    tick_cp(tmp_path, rows, t(16, 32), cp, push)
    push.sent.clear()
    tick_cp(tmp_path, rows, t(19, 36), cp, push)               # ChargePoint still the old session id → the new segment judged other
    assert "full" not in kinds(push)
    assert state(tmp_path)["splits"] == ["2026-12-21T19:30:11+00:00"]


def test_chargepoint_split_then_ha_records_late_port_off_after_split_is_same_session(tmp_path):
    # Red if: ChargePoint recognizes the new session first (19:30:20), HA later records port off (19:30:40, after the split) and replug → old session recorded as unplugged at 19:30:40,
    # another record opened for the new one (early summary + repeated plug-in)
    cp, push = CPSeq(station_err=True), FakePush()
    _plug_to_warn(tmp_path, cp, push)
    cp.new_session(t(19, 30, 20))
    tick_cp(tmp_path, rows_1221(), t(19, 31, 30), cp, push)
    push.sent.clear()
    rows = rows_1221() + [(PORT, "off", t(19, 30, 40).isoformat()), (CS, "Disconnected", t(19, 31, 0).isoformat()),
                          (PORT, "on", t(19, 31, 20).isoformat()), (CS, "Starting", t(19, 31, 30).isoformat())]
    tick_cp(tmp_path, rows, t(19, 33), cp, push)
    assert push.sent == []
    assert set(state(tmp_path)["sessions"]) == {"2026-12-21T16:30:11+00:00", "2026-12-21T19:30:20+00:00"}


def test_stale_chargepoint_session_with_start_only_in_detail_is_not_bound_to_new_segment(tmp_path):
    # Red if: user_status gives no start, the start is only in session detail → a stale old session bypasses the "started too early" check and binds to the split segment
    cp, push = CPSeq(station_err=True), FakePush()
    plug = t(18, 50)
    rows = _rows(plug, (CS, "Stopped", t(19, 28, 43)), (CS, "Charging", t(19, 33, 43)),
                 energy=[("0.5", t(18, 55, 11)), ("8.0", t(19, 25, 11)), ("0.0", t(19, 33, 43))])
    cp.act = {"session_id": 870, "device_id": 1000001, "state": "in_use"}                    # no start, never bound
    cp.details[870] = dict(cp.detail, session_id=870, start_time=int(t(17, 0).timestamp() * 1000))   # detail: started 17:00, long stale
    tick_cp(tmp_path, rows, t(19, 36), cp, push)
    new = state(tmp_path)["sessions"]["2026-12-21T19:33:43+00:00"]
    assert (new.get("cp") or {}).get("session_id") != 870
