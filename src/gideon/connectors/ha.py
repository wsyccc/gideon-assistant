# -*- coding: utf-8 -*-
"""gideon-ha read-only capabilities. The HA token never leaves HA: node/ha_api.py runs on HA over SSH."""
from __future__ import annotations

from ._remote import run_node_script

HA_SSH = "hassio@10.0.1.252"


def call(ctx, payload: dict) -> dict:
    return run_node_script(ctx, HA_SSH, "ha_api.py", payload, timeout=60)


def entity_state(params: dict, ctx) -> dict:
    return call(ctx, {"op": "state", "entity_id": params["entity_id"]})["state"]


def home_flag(state: str) -> bool | None:
    """home -> True; unknown / unavailable -> None (unknown, ⛔ not "away"); anything else (not_home / zone names) -> False."""
    if state == "home":
        return True
    if state in ("unknown", "unavailable", "", None):
        return None
    return False


def config_entry_domains(ctx) -> list[str]:
    """Domain names of integrations configured in HA (used by the expert capability catalog to judge "configured"). ⛔ Not a capability (not in
    capabilities.toml): only called by the dev-time collector `catalog_collect.collect_ha`, never exposed to Qwen."""
    return call(ctx, {"op": "config_entries"})["domains"]


def presence(params: dict, ctx) -> dict:
    states = call(ctx, {"op": "states", "prefix": "person."})["states"]
    names = {a.id: a.name for a in ctx.registry.actors}
    out = []
    for s in states:
        aid = s["entity_id"].split(".", 1)[1]
        out.append({"who": names.get(aid, s["attributes"].get("friendly_name", aid)), "entity_id": s["entity_id"],
                    "state": s["state"], "home": home_flag(s["state"]), "since": s.get("last_changed")})
    return {"people": out, "note": "person entities are a snapshot; unknown = no reliable location source"}


def find_entities(params: dict, ctx) -> dict:
    """Fuzzy-find entities by name / entity_id keywords, domain and device_class, with current state (so the model never guesses ids)."""
    r = call(ctx, {"op": "find", "query": params.get("query", ""), "domain": params.get("domain", ""),
                   "device_class": params.get("device_class", ""), "limit": 20})
    return {"entities": r["states"], "total": r["total"], "truncated": r["total"] > len(r["states"])}


def indoor_temperatures(params: dict, ctx) -> dict:
    """Indoor temperature = thermostats (current_temperature of climate.*). Temperature sensors (device_class=temperature) are almost all
    device / CPU / disk / car / outdoor temperatures (measured ~50 of them), ⛔ never mixed in as room temperature; use ha.find_entities for other sensors.
    Unreadable values are None, ⛔ never invented. HA climate attributes carry no unit; labelled with the HA system unit (°C here)."""
    out = []
    for s in call(ctx, {"op": "find", "domain": "climate", "limit": 50})["states"]:
        a = s["attributes"]
        out.append({"entity_id": s["entity_id"], "name": a.get("friendly_name", s["entity_id"]),
                    "value": a.get("current_temperature"), "unit": a.get("unit_of_measurement") or "°C",
                    "target": a.get("temperature"), "mode": s["state"]})
    return {"temperatures": out, "note": "from thermostat current_temperature; query other temperature sensors with ha.find_entities"}
