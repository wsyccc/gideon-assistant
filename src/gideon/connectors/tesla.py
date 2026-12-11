# -*- coding: utf-8 -*-
"""Read-only capability over the self-hosted Tesla fleet-telemetry feed. Reads only entity states cached
in HA (the car pushes them via MQTT into HA). It NEVER wakes the car or sends commands. This is structurally
guaranteed by `ha.call` / `node/ha_api.py`: that script only accepts four read-only ops (state / states /
calendar / config_entries) and has no branch that can issue an HA service call (which waking / commanding
would require). Entity naming follows `docs/design/tesla-telemetry.md` §8; gideon-ha creates the MQTT sensors
with the same names, so rename both sides together.
"""
from __future__ import annotations

from . import ha

#: key -> HA entity id (`docs/design/tesla-telemetry.md` §8 "Entity naming"). Until the real MQTT entities
#: exist and are verified on the device, `tesla.status` stays `status = "disabled"` in `capabilities.toml`.
ENTITIES = {
    "battery_level": "sensor.tesla_battery_level",
    "battery_range_km": "sensor.tesla_battery_range",
    "charging_state": "sensor.tesla_charging_state",
    "locked": "binary_sensor.tesla_locked",
    "located_at_home": "binary_sensor.tesla_located_at_home",
}

#: HA binary_sensors use "on"/"off"; unknown / unavailable / empty all map to None (unknown, NOT false).
_BINARY = {"on": True, "off": False}


def status(params: dict, ctx) -> dict:
    """Read the current state of every entity in `ENTITIES` into one dict. `last_updated` is the newest of
    them and tells how fresh the data is (a long-asleep car or a broken MQTT link leaves it far in the past;
    that is expected, not a fault -- see design doc §7). Any failed read (entity not configured yet / HA
    unreachable) propagates `BeforeEffectError` unchanged (like `ha.entity_state`); never swallow it and
    pretend the lookup succeeded."""
    raw: dict[str, str | None] = {}
    last_updated: list[str] = []
    for key, entity_id in ENTITIES.items():
        s = ha.call(ctx, {"op": "state", "entity_id": entity_id})["state"]
        raw[key] = s.get("state")
        lu = s.get("last_updated") or s.get("last_changed")
        if lu:
            last_updated.append(lu)
    out: dict = {
        "battery_level": raw["battery_level"],
        "battery_range_km": raw["battery_range_km"],
        "charging_state": raw["charging_state"],
        "locked": _BINARY.get(raw["locked"]),
        "located_at_home": _BINARY.get(raw["located_at_home"]),
        "last_updated": max(last_updated) if last_updated else None,
        "note": "read-only HA cache of the car's pushed state; never wakes the car or sends commands",
    }
    return out
