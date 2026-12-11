# -*- coding: utf-8 -*-
"""ha.climate_set / ha.cover_set: node-script range locks + readback criteria + connector dry-run / failure classification. Fake req / fake ctx.run, no network."""
from __future__ import annotations

import base64
import importlib.util
import json
import urllib.error
from pathlib import Path

import pytest

from gideon.connectors import haset
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from tests.test_connectors import Ctx

ROOT = Path(__file__).resolve().parents[1]


def _node():
    spec = importlib.util.spec_from_file_location("ha_set", ROOT / "src/gideon/node/ha_set.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


N = _node()


class Ha:
    """Fake HA: records calls; state comes from `states`."""
    def __init__(self, climate=None, cover=None, post_err=None):
        self.calls, self.climate, self.cover, self.post_err = [], climate or {"state": "heat_cool", "attributes": {}}, cover, post_err

    def __call__(self, path, data=None, timeout=30):
        if data is not None:
            self.calls.append((path, data))
            if self.post_err:
                raise self.post_err
            if path.startswith("/services/climate"):      # assume HA applies immediately
                self.climate["attributes"].update({k: v for k, v in data.items() if k != "entity_id"})
            return []
        if path.endswith(N.CLIMATE):
            return self.climate
        return {"state": self.cover}


def _clock():
    t = [0.0]
    def clock():
        t[0] += 1
        return t[0]
    return clock


def test_climate_heat_cool_sets_band_around_target_and_reads_back():
    # red if: reports applied without readback / writes temperature in heat_cool mode (HA would reject)
    ha = Ha()
    r = N.set_climate(24, req=ha, sleep=lambda s: None, clock=_clock())
    assert ha.calls == [("/services/climate/set_temperature", {"entity_id": "climate.nest", "target_temp_low": 22.5, "target_temp_high": 25.5})]
    assert r["applied"] and r["call"] == "ok"


def test_climate_heat_mode_uses_single_temperature():
    ha = Ha(climate={"state": "heat", "attributes": {}})
    r = N.set_climate(20, req=ha, sleep=lambda s: None, clock=_clock())
    assert ha.calls[0][1] == {"entity_id": "climate.nest", "temperature": 20} and r["applied"]


@pytest.mark.parametrize("bad", [17, 27, True, "24", 24.5, None])
def test_climate_out_of_range_never_calls_ha(bad):
    # red if: range check removed -> out-of-range value actually sent to HA
    ha = Ha()
    r = N.set_climate(bad, req=ha)
    assert r["call"] == "refused" and ha.calls == []


def test_climate_off_is_refused_not_turned_on():
    # red if: turns the HVAC on when it is off
    ha = Ha(climate={"state": "off", "attributes": {}})
    r = N.set_climate(24, req=ha)
    assert r["call"] == "refused" and ha.calls == []


def test_climate_readback_mismatch_is_not_applied():
    class Stuck(Ha):
        def __call__(self, path, data=None, timeout=30):
            if data is None and path.endswith(N.CLIMATE):
                return {"state": "heat_cool", "attributes": {"target_temp_low": 21.3, "target_temp_high": 26.4}}
            return super().__call__(path, data, timeout)
    r = N.set_climate(24, req=Stuck(), sleep=lambda s: None, clock=_clock())
    assert r["call"] == "ok" and not r["applied"]


def test_cover_only_fixed_entity_and_service():
    # red if: action not constrained -> arbitrary service names / other covers
    ha = Ha(cover="open")
    assert N.set_cover("open", req=ha, sleep=lambda s: None, clock=_clock())["applied"]
    assert ha.calls == [("/services/cover/open_cover", {"entity_id": "cover.living_room_curtain"})]
    for bad in ("stop", "toggle", "open_cover", "", None):
        ha2 = Ha()
        assert N.set_cover(bad, req=ha2)["call"] == "refused" and ha2.calls == []


def test_cover_rejected_and_unknown_call_classification():
    r = N.set_cover("close", req=Ha(post_err=urllib.error.HTTPError("u", 400, "bad", {}, None)))
    assert r["call"] == "rejected" and not r["applied"]
    r = N.set_cover("close", req=Ha(post_err=TimeoutError()))
    assert r["call"] == "unknown"


def test_cover_not_reaching_target_state_not_applied():
    r = N.set_cover("close", req=Ha(cover="open"), sleep=lambda s: None, clock=_clock())
    assert r["call"] == "ok" and not r["applied"]


# ---------- Connector ----------
def _ctx(reply):
    seen = []
    def run(argv, input=None, timeout=60):
        seen.append(argv)
        return 0, json.dumps(reply) + "\n", ""
    return Ctx(run=run), seen


def test_connector_dev_session_defaults_to_dry_run(monkeypatch):
    # red if: a dev session moves real devices without real=true
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "s1")
    ctx, seen = _ctx({"call": "ok", "applied": True})
    with pytest.raises(BeforeEffectError, match="dry-run"):
        haset.climate_set({"temp_c": 24}, ctx)
    with pytest.raises(BeforeEffectError, match="dry-run"):
        haset.cover_set({"action": "open"}, ctx)
    assert seen == []


def test_connector_validates_before_any_call(monkeypatch):
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    ctx, seen = _ctx({"call": "ok", "applied": True})
    for p in ({"temp_c": 30}, {"temp_c": True}, {"temp_c": "24"}):
        with pytest.raises(BeforeEffectError):
            haset.climate_set(p, ctx)
    with pytest.raises(BeforeEffectError):
        haset.cover_set({"action": "stop"}, ctx)
    assert seen == []


def test_connector_result_mapping(monkeypatch):
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    ctx, seen = _ctx({"call": "ok", "applied": True, "mode": "heat_cool", "readback": {"target_temp_low": 22.5}})
    r = haset.climate_set({"temp_c": 24}, ctx)
    assert r["ok"] and r["temp_c"] == 24
    payload = json.loads(base64.b64decode(seen[0][-1]).decode()) if seen[0][0] != "ssh" else None
    ok, _ = haset.verify_set({}, r, ctx)
    assert ok
    ctx, _ = _ctx({"call": "refused", "reason": "HVAC is currently off"})
    with pytest.raises(BeforeEffectError, match="off"):
        haset.climate_set({"temp_c": 24}, ctx)
    ctx, _ = _ctx({"call": "unknown"})
    with pytest.raises(RemoteOutcomeUnknown):
        haset.cover_set({"action": "open"}, ctx)
    ctx, _ = _ctx({"error": "boom"})
    with pytest.raises(RemoteOutcomeUnknown):
        haset.cover_set({"action": "open"}, ctx)
