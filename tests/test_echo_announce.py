# -*- coding: utf-8 -*-
"""Echo announcements for the unplug-charger reminders: the ha.echo_announce node script / connector, and tesla_charge's announcement timing.
Fake http / fake ctx.run / fake say; no network. Chinese strings below are the family-facing push text and Chinese-input rejection cases (by design)."""
from __future__ import annotations

import importlib.util
import json
import urllib.error
from datetime import timedelta
from pathlib import Path

import pytest

from gideon import tesla_charge as T
from gideon.connectors import echo
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from tests.test_connectors import Ctx, fake_run, payload_of
from tests.test_tesla_charge import CFG, FREE_END, P0, REAL_PRICE, FakeCP, FakeHA2, FakePush, kinds, rows_cp

ROOT = Path(__file__).resolve().parents[1]


def _node():
    spec = importlib.util.spec_from_file_location("ha_announce", ROOT / "src/gideon/node/ha_announce.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


N = _node()


class Http:
    """Fake HA REST: states gives the echo state, error_log returns logs by call count, POSTs are recorded."""
    def __init__(self, state="idle", logs=("", ""), post_err=None, state_err=None):
        self.state, self.logs, self.post_err, self.state_err = state, list(logs), post_err, state_err
        self.posts, self.log_reads = [], 0

    def __call__(self, path, data=None, timeout=30):
        if data is not None:
            self.posts.append((path, data))
            if self.post_err:
                raise self.post_err
            return "[]"
        if path == "/error_log":
            self.log_reads += 1
            return self.logs[min(self.log_reads - 1, len(self.logs) - 1)]
        if self.state_err:
            raise self.state_err
        return json.dumps({"state": self.state})


ERR = "2026-11-16 01:00:00.000 ERROR (MainThread) [custom_components.alexa_media.notify] boom\n"


# ---------- node script ----------

def test_node_fixed_service_and_announce_type():
    # Red: service / entity changeable by params, type isn't announce (Chinese tts returns 200 but is silent), clean logs not counted as clean
    h = Http()
    r = N.announce("Please unplug.", http=h, sleep=lambda s: None)
    assert r["call"] == "ok" and r["log"] == "clean"
    assert h.posts == [("/services/notify/alexa_media_echo_dot", {"message": "Please unplug.", "data": {"type": "announce"}})]


@pytest.mark.parametrize("state,err", [("unavailable", None), ("unknown", None), (None, RuntimeError("down"))])
def test_node_offline_never_calls(state, err):
    # Red: Echo offline / state unreadable but the service is still called (should be offline without a call)
    h = Http(state=state, state_err=err)
    r = N.announce("Please unplug.", http=h, sleep=lambda s: None)
    assert r["call"] == "offline" and h.posts == []


def test_node_new_alexa_error_in_log_flags_readback():
    # Red: HA logs gain an alexa_media ERROR after the call but it still reports clean
    h = Http(logs=(ERR, ERR + ERR))
    r = N.announce("Please unplug.", http=h, sleep=lambda s: None)
    assert r["log"] == "alexa_error" and r["new_errors"] == 1


def test_node_http_error_rejected_timeout_unknown():
    # Red: an explicit HA rejection isn't rejected / a timeout or dropped connection is treated as not played
    # Also red: details written into the top-level error key (_remote would treat the whole run as "script failed", misjudging a rejection as unclear)
    r = N.announce("x", http=Http(post_err=urllib.error.HTTPError("u", 400, "bad", {}, None)), sleep=lambda s: None)
    assert r["call"] == "rejected" and "error" not in r
    r = N.announce("x", http=Http(post_err=TimeoutError()), sleep=lambda s: None)
    assert r["call"] == "unknown" and "error" not in r
    # Also red: 5xx treated as not played (it may already have been forwarded to Amazon)
    r = N.announce("x", http=Http(post_err=urllib.error.HTTPError("u", 502, "bad", {}, None)), sleep=lambda s: None)
    assert r["call"] == "unknown"


@pytest.mark.parametrize("msg", ["", "  ", "车快到免费时间了", "x" * 201, None])
def test_node_rejects_non_ascii_or_bad_length(msg):
    # Red: Chinese / empty / overlong text reaches Alexa (Chinese returns 200 but is silent)
    assert not N.ascii_ok(msg)


# ---------- connector ----------

def _ctx(reply):
    seen = []
    return Ctx(run=fake_run(reply, seen)), seen


def test_connector_maps_outcomes(monkeypatch):
    # Red: offline isn't failed with echo-offline / rejection isn't failed / unclear isn't unknown / log errors still read back as success
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    ctx, seen = _ctx({"call": "ok", "log": "clean", "state": "idle"})
    r = echo.echo_announce({"text": "Please unplug."}, ctx)
    assert echo.verify_announce({}, r, ctx)[0] is True
    assert payload_of(seen[0][0]) == {"message": "Please unplug."}
    with pytest.raises(BeforeEffectError, match=echo.OFFLINE_TAG):
        echo.echo_announce({"text": "x"}, _ctx({"call": "offline", "state": "unavailable"})[0])
    with pytest.raises(BeforeEffectError):
        echo.echo_announce({"text": "x"}, _ctx({"call": "rejected", "detail": "HTTP 400"})[0])
    with pytest.raises(RemoteOutcomeUnknown):
        echo.echo_announce({"text": "x"}, _ctx({"call": "unknown"})[0])
    r = echo.echo_announce({"text": "x"}, _ctx({"call": "ok", "log": "alexa_error", "new_errors": 2})[0])
    assert echo.verify_announce({}, r, None)[0] is False


def test_connector_rejects_chinese_before_any_call(monkeypatch):
    # Red: Chinese text is also sent to HA
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    ctx, seen = _ctx({"call": "ok"})
    with pytest.raises(BeforeEffectError, match="English"):
        echo.echo_announce({"text": "去拔枪"}, ctx)
    assert seen == []


def test_connector_dev_session_dry_run(monkeypatch):
    # Red: a dev session without real plays for real
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "s1")
    ctx, seen = _ctx({"call": "ok"})
    with pytest.raises(BeforeEffectError, match="dry-run"):
        echo.echo_announce({"text": "Please unplug."}, ctx)
    assert seen == []


class _Out:
    def __init__(self, status, message=""):
        self.status, self.message = status, message


def test_echo_say_wrapper_maps_offline():
    # Red: Echo offline isn't mapped to offline (so the push won't note it wasn't played) / no request_id
    calls = []
    def ex(cap, params, **kw):
        calls.append((cap, params, kw["request_id"]))
        return _Out("failed", f"{echo.OFFLINE_TAG}: Echo offline")
    assert T.echo_say("Please unplug.", "rid-1", execute=ex) == "offline"
    assert calls == [("ha.echo_announce", {"text": "Please unplug."}, "rid-1")]
    assert T.echo_say("x", "r", execute=lambda *a, **k: _Out("succeeded")) == "succeeded"
    assert T.echo_say("x", "r", execute=lambda *a, **k: _Out("failed", "HA rejected")) == "failed"


# ---------- tesla_charge announcement timing ----------

class FakeSay:
    def __init__(self, status="succeeded"):
        self.calls, self.status = [], status

    def __call__(self, text, rid):
        self.calls.append((text, rid))
        if isinstance(self.status, Exception):
            raise self.status
        return self.status


def tick(tmp_path, now, cp, say, push=None, rows=None, cfg=CFG):
    push = push or FakePush()
    T.tick(FakeHA2(rows or rows_cp(), now), push, now, cfg, tmp_path / "state.json", log=lambda s: None, cp=cp, say=say)
    return push


def sweep(tmp_path, cp, say, until, rows=None, step=2):
    t, pushes = P0 + timedelta(minutes=2), []
    while t < until:
        pushes += kinds(tick(tmp_path, t, cp, say, rows=rows))
        t += timedelta(minutes=step)
    return pushes


def slots(say):
    return [rid.rsplit("-", 1)[-1] if "cpover" in rid else "unplug" for _, rid in say.calls]


def test_unplug_and_cpover_each_announce_in_english(tmp_path):
    # Red: unplug / cpover not announced on the Echo / announced in Chinese / not at push time / text says free charging (it's an idle fee)
    say = FakeSay()
    pushes = sweep(tmp_path, FakeCP(), say, FREE_END + timedelta(minutes=2))
    assert pushes == ["plug", "unplug", "cpover"]
    assert slots(say) == ["unplug", "n0"]
    (u, _), (o, _) = say.calls
    assert u.startswith("Your car's free parking time at the charger ends in ") and u.endswith("minutes. Please unplug.")
    assert o == "Free parking time at the charger is over. You are now paying 3 dollars per hour. Please unplug."
    assert all(t.isascii() for t, _ in say.calls)


def test_cpover_repeats_every_15_min_up_to_6(tmp_path):
    # Red: the repeat interval isn't 15 minutes / announces beyond 6 times / the push repeats too
    say = FakeSay()
    pushes = sweep(tmp_path, FakeCP(), say, FREE_END + timedelta(hours=3))
    assert pushes == ["plug", "unplug", "cpover"]
    assert slots(say) == ["unplug"] + [f"n{i}" for i in range(7)]
    st = json.loads((tmp_path / "state.json").read_text())
    rec = next(iter(st["sessions"].values()))
    for i in range(7):   # round i is 15·i minutes after the free period ends (cron every 2 minutes)
        at = T._ts(rec["say"]["cpover"][str(i)]["at"])
        assert FREE_END + timedelta(minutes=15 * i) <= at < FREE_END + timedelta(minutes=15 * i + 2)


def test_unplug_stops_repeats(tmp_path):
    # Red: still repeating after unplugging
    say = FakeSay()
    un = FREE_END + timedelta(minutes=20)
    sweep(tmp_path, FakeCP(), say, FREE_END + timedelta(hours=2), rows=rows_cp(unplug_at=un))
    assert slots(say) == ["unplug", "n0", "n1"]


def test_chargepoint_session_done_stops_repeats(tmp_path):
    # Red: still repeating after the ChargePoint session ended (done)
    say, cp = FakeSay(), FakeCP()
    sweep(tmp_path, cp, say, FREE_END + timedelta(minutes=20))
    assert slots(say) == ["unplug", "n0", "n1"]
    cp.detail["current_charging"] = "done"
    t = FREE_END + timedelta(minutes=20)
    while t < FREE_END + timedelta(hours=2):
        tick(tmp_path, t, cp, say)
        t += timedelta(minutes=2)
    assert slots(say) == ["unplug", "n0", "n1"]


def test_chargepoint_done_between_polls_reread_before_repeat(tmp_path):
    # Red: at a repeat slot only the ChargePoint state cached at the last poll is checked (announces even though the session became done within cp_poll_min)
    import dataclasses
    cfg = dataclasses.replace(CFG, cp_poll_min=60, cp_keepalive_min=120)
    say, cp = FakeSay(), FakeCP()
    t = P0 + timedelta(minutes=2)
    while t < FREE_END + timedelta(minutes=29):
        tick(tmp_path, t, cp, say, cfg=cfg)
        t += timedelta(minutes=2)
    assert slots(say) == ["unplug", "n0", "n1"]
    cp.detail["current_charging"] = "done"
    tick(tmp_path, FREE_END + timedelta(minutes=30), cp, say, cfg=cfg)
    assert slots(say) == ["unplug", "n0", "n1"]


def test_late_first_slot_keeps_15_min_gap(tmp_path):
    # Red: the first announcement delayed by a missed run to minute 14 after the end, then slot 1 fires again at minute 15 (only 1 minute apart)
    say, cp = FakeSay(), FakeCP()
    tick(tmp_path, P0 + timedelta(minutes=2), cp, say)
    t, seen = FREE_END + timedelta(minutes=14), []
    while t < FREE_END + timedelta(minutes=60):
        n = len(say.calls)
        tick(tmp_path, t, cp, say)
        if len(say.calls) > n:
            seen.append(t)
        t += timedelta(minutes=1)
    assert len(seen) >= 3
    assert all(b - a >= timedelta(minutes=13) for a, b in zip(seen, seen[1:]))


def test_remote_timeout_covers_node_steps():
    # Red: the connector's total remote timeout isn't larger than the sum of the node script's step timeouts (a played announcement cut to unknown on slow responses)
    assert echo.REMOTE_TIMEOUT >= N.STEP_BUDGET + 20


def test_missed_slots_not_backfilled(tmp_path):
    # Red: after cron stopped for a while, missed slots are all replayed at once on resume
    say, cp = FakeSay(), FakeCP()
    tick(tmp_path, P0 + timedelta(minutes=2), cp, say)
    tick(tmp_path, FREE_END + timedelta(minutes=1), cp, say)
    tick(tmp_path, FREE_END + timedelta(minutes=50), cp, say)
    tick(tmp_path, FREE_END + timedelta(minutes=52), cp, say)
    assert slots(say) == ["n0", "n3"]


@pytest.mark.parametrize("status", ["unknown", "failed", RuntimeError("crash")])
def test_same_slot_never_replayed(tmp_path, status):
    # Red: after an unclear / failed / crashed slot, the next round plays again (the same event repeated)
    say, cp = FakeSay(status), FakeCP()
    tick(tmp_path, P0 + timedelta(minutes=2), cp, say)
    for m in (-9, -7, -5):
        tick(tmp_path, FREE_END + timedelta(minutes=m), cp, say)
    for m in (1, 3, 5):
        tick(tmp_path, FREE_END + timedelta(minutes=m), cp, say)
    assert slots(say) == ["unplug", "n0"]
    assert len({rid for _, rid in say.calls}) == 2


def test_echo_offline_push_still_sent_with_note(tmp_path):
    # Red: Echo offline means no push / the push doesn't note it wasn't played
    say, cp = FakeSay("offline"), FakeCP()
    tick(tmp_path, P0 + timedelta(minutes=2), cp, say)
    p = tick(tmp_path, FREE_END - timedelta(minutes=9), cp, say)
    assert kinds(p) == ["unplug"] and p.sent[0]["body"].endswith("Echo 不在线,没播。")
    p = tick(tmp_path, FREE_END + timedelta(minutes=1), cp, say)
    assert kinds(p) == ["cpover"] and "Echo 不在线,没播。" in p.sent[0]["body"]
    ok = FakeSay()
    tick(tmp_path / "b", P0 + timedelta(minutes=2), cp, ok)
    p = tick(tmp_path / "b", FREE_END - timedelta(minutes=9), cp, ok)
    assert "Echo" not in p.sent[0]["body"]


def test_offline_note_survives_crash_between_say_and_push(tmp_path):
    # Red: the announcement result was saved, the process exited before the push, and the next round's catch-up push omits the "Echo offline, not played" note
    say, cp = FakeSay("offline"), FakeCP()
    tick(tmp_path, P0 + timedelta(minutes=2), cp, say)
    tick(tmp_path, FREE_END - timedelta(minutes=9), cp, say)
    st = json.loads((tmp_path / "state.json").read_text())
    rec = next(iter(st["sessions"].values()))
    rec.pop("unplug")                                  # simulate the push step not being saved (process exited before the push)
    (tmp_path / "state.json").write_text(json.dumps(st))
    p = tick(tmp_path, FREE_END - timedelta(minutes=7), cp, say)
    assert kinds(p) == ["unplug"] and p.sent[0]["body"].endswith("Echo 不在线,没播。")
    assert slots(say) == ["unplug"]


def test_no_say_or_disabled_never_announces(tmp_path):
    # Red: still announces with echo_enabled = 0
    say = FakeSay()
    cfg = T.Cfg(echo_enabled=0)
    t = P0 + timedelta(minutes=2)
    while t < FREE_END + timedelta(minutes=40):
        tick(tmp_path, t, FakeCP(), say, cfg=cfg)
        t += timedelta(minutes=2)
    assert say.calls == []


def test_non_cp_session_never_announces(tmp_path):
    # Red: announces on the Echo even when not ChargePoint (no unplug nudge)
    say, cp = FakeSay(), FakeCP(active=False)
    sweep(tmp_path, cp, say, P0 + timedelta(hours=5))
    assert say.calls == []


def test_config_repeat_values_from_toml():
    # Red: the repeat interval / cap in config isn't read or drifts from 15 / 6
    cfg = T.load_cfg()
    assert (cfg.cpover_repeat_min, cfg.cpover_repeat_max, cfg.echo_enabled) == (15, 6, 1)


# ---------- the fixed 3-hour rule (warn / overdue) is announced on Echo too ----------

def fixed_sweep(tmp_path, cp, say, until, cfg=CFG, rows=None):
    t, pushes = P0 + timedelta(minutes=2), []
    while t < until:
        pushes += tick(tmp_path, t, cp, say, rows=rows, cfg=cfg).sent
        t += timedelta(minutes=2)
    return pushes


def fixed_kinds(say):
    return [rid.split("say-")[1].split("-")[0] for _, rid in say.calls]


def test_fixed_3h_warn_and_overdue_announce_in_english(tmp_path):
    # Red: warn / overdue of the fixed 3-hour rule only push, no Echo announcement; announced in Chinese; timing not at push time
    say, cp = FakeSay(), FakeCP(price={**REAL_PRICE, "energyFee": {"touFeeList": [1]}})   # pricing unreadable → fixed 3h
    pushes = fixed_sweep(tmp_path, cp, say, P0 + timedelta(minutes=190))
    assert [m["rid"].split("-")[2] for m in pushes] == ["plug", "warn", "overdue"]
    assert fixed_kinds(say) == ["warn", "overdue"]
    (w, wr), (o, orid) = say.calls
    assert w == "Your car has been charging at the charger for almost 3 hours. Please unplug."
    assert o == "The 3 hour limit at the charger has been reached. Please unplug."
    assert wr.startswith("tesla-charge-say-warn-") and orid.startswith("tesla-charge-say-overdue-")
    assert all(t.isascii() for t, _ in say.calls)
    assert all("Echo" not in m["body"] for m in pushes)


def test_fixed_3h_when_chargepoint_unreadable_announces_too(tmp_path):
    # Red: warn / overdue when ChargePoint is unreadable (fallback) not announced
    say = FakeSay()
    fixed_sweep(tmp_path, FakeCP(err="net"), say, P0 + timedelta(minutes=190))
    assert fixed_kinds(say) == ["warn", "overdue"]


def test_real_1221_price_with_priceSetBy_takes_unplug_path_not_fixed_3h(tmp_path):
    # Red: an extra priceSetBy in station pricing makes the whole record unreadable, falling back to fixed 3 hours (warn / overdue didn't take the unplug / cpover path)
    say, cp = FakeSay(), FakeCP(price={**REAL_PRICE, "priceSetBy": "OWNER"})
    pushes = fixed_sweep(tmp_path, cp, say, FREE_END + timedelta(minutes=2))
    assert [m["rid"].split("-")[2] for m in pushes] == ["plug", "unplug", "cpover"]
    assert slots(say) == ["unplug", "n0"]


def test_fixed_3h_say_once_per_kind_never_replayed(tmp_path):
    # Red: each warn / overdue announcement is tried once; no replay next round after failure / unknown result / crash
    for status in ("failed", "unknown", RuntimeError("crash")):
        d = tmp_path / str(type(status).__name__ + str(status))
        say = FakeSay(status)
        fixed_sweep(d, FakeCP(err="net"), say, P0 + timedelta(minutes=200))
        assert fixed_kinds(say) == ["warn", "overdue"], status


def test_fixed_3h_offline_push_still_sent_with_note(tmp_path):
    # Red: warn / overdue not pushed when Echo is offline, or the push lacks the "没播" (not announced) note
    say = FakeSay("offline")
    pushes = fixed_sweep(tmp_path, FakeCP(err="net"), say, P0 + timedelta(minutes=190))
    by = {m["rid"].split("-")[2]: m["body"] for m in pushes}
    assert by["warn"].endswith("Echo 不在线,没播。") and by["overdue"].endswith("Echo 不在线,没播。")


def test_fixed_3h_offline_note_survives_crash_between_say_and_push(tmp_path):
    # Red: the warn announcement result was saved, the process exited before pushing, and the resend drops "Echo 不在线,没播"
    say, cp = FakeSay("offline"), FakeCP(err="net")
    fixed_sweep(tmp_path, cp, say, P0 + timedelta(minutes=172))
    st = json.loads((tmp_path / "state.json").read_text())
    rec = next(iter(st["sessions"].values()))
    rec.pop("warn")
    (tmp_path / "state.json").write_text(json.dumps(st))
    p = tick(tmp_path, P0 + timedelta(minutes=174), cp, say)
    assert [m["rid"].split("-")[2] for m in p.sent] == ["warn"] and p.sent[0]["body"].endswith("Echo 不在线,没播。")
    assert fixed_kinds(say) == ["warn"]


def test_fixed_3h_disabled_or_no_say_never_announces(tmp_path):
    # Red: warn / overdue still announced with echo_enabled = 0
    say = FakeSay()
    pushes = fixed_sweep(tmp_path, FakeCP(err="net"), say, P0 + timedelta(minutes=190), cfg=T.Cfg(echo_enabled=0))
    assert say.calls == [] and [m["rid"].split("-")[2] for m in pushes] == ["plug", "warn", "overdue"]


def test_legacy_cp_disabled_warn_overdue_announce(tmp_path):
    # Red: the pure fixed-3-hour path with cp_enabled = 0 not announced
    say = FakeSay()
    fixed_sweep(tmp_path, None, say, P0 + timedelta(minutes=190), cfg=T.Cfg(cp_enabled=0))
    assert fixed_kinds(say) == ["warn", "overdue"]
