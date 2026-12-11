#!/usr/bin/env python3
"""HA side: set the display unit of MQTT sensors to a given unit (tire pressure in psi). Run on the HA host with `sudo python3` (stdlib only).

  ha_units.py <unique_id>=<unit> ...    idempotent: no change if already that unit; backs up core.entity_registry before changing, reads each back after

Why: HA's metric unit system auto-displays device_class pressure in kPa instead of psi (recorded at entity registration as the
sensor.private suggested unit in options); only the entity registry's options.sensor.unit_of_measurement (= "display unit" in the UI entity settings) can change it back.
The real entity_id is found in the registry by MQTT unique_id (so a renamed entity / taken default id never hits the wrong entity); which ones to set comes from
`ha_entities.py --display-units` (source of truth ha_entities.TIRES); deployment steps in docs/design/tesla-telemetry-tpms.md.
The websocket client reuses WS / call from services/ai_usage_exporter/ha_usage_cards.py: both files sit in the same dir on HA.

Known window: the HA registry has no If-Match and options are replaced per domain wholesale — if someone changes the same entity's display precision in the UI
during the read → write round trip, this write overwrites it (the pre-change backup allows recovery). The tire-pressure entities are new, so the window is acceptable.
"""
import json
import os
import re
import shutil
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [_HERE, os.path.join(_HERE, "..", "ai_usage_exporter")]  # same dir on HA; sibling dir in the repo
from ha_usage_cards import WS, call

REGISTRY = "/config/.storage/core.entity_registry"
_UID = re.compile(r"^[a-z0-9_]+$")


def _sensor(entry):
    return dict((entry.get("options") or {}).get("sensor") or {})


def _find(entries, uid):
    """entity_id of the sensor with platform=mqtt and unique_id=uid in the registry; none or more than one → None (⛔ never guess)."""
    hits = [e.get("entity_id") for e in entries if e.get("platform") == "mqtt" and e.get("unique_id") == uid
            and str(e.get("entity_id") or "").startswith("sensor.")]
    return hits[0] if len(hits) == 1 else None


def _same(entry, uid):
    """Is the entry from get still that MQTT unique_id (if the entity was renamed between list and get and the old id reused by another entity → no)."""
    return entry.get("platform") == "mqtt" and entry.get("unique_id") == uid


def set_units(ws, token, wants):
    """wants = {MQTT unique_id: unit}. Returns {unique_id: {entity_id, before, after, changed, verified[, error]}};
    other options in the sensor domain (e.g. display precision) are preserved."""
    if ws.recv().get("type") != "auth_required":
        raise RuntimeError("unexpected greeting")
    ws.send({"type": "auth", "access_token": token})
    if ws.recv().get("type") != "auth_ok":
        raise RuntimeError("auth failed")
    ids = iter(range(1, 10000))  # HA requires increasing ids within one connection
    entries = call(ws, next(ids), type="config/entity_registry/list")["result"]
    out = {}
    for uid, unit in wants.items():
        eid = _find(entries, uid)
        if eid is None:
            out[uid] = {"entity_id": None, "before": None, "after": None, "changed": False, "verified": False,
                        "error": "no single mqtt sensor with this unique_id"}
            continue
        entry = call(ws, next(ids), type="config/entity_registry/get", entity_id=eid)["result"]
        if not _same(entry, uid):
            out[uid] = {"entity_id": eid, "before": None, "after": None, "changed": False, "verified": False,
                        "error": "entity_id now belongs to another entity"}
            continue
        before = _sensor(entry)
        if before.get("unit_of_measurement") != unit:
            call(ws, next(ids), type="config/entity_registry/update", entity_id=eid, options_domain="sensor",
                 options=dict(before, unit_of_measurement=unit))
        back = call(ws, next(ids), type="config/entity_registry/get", entity_id=eid)["result"]
        after = _sensor(back)
        out[uid] = {"entity_id": eid, "before": before.get("unit_of_measurement"), "after": after.get("unit_of_measurement"),
                    "changed": before.get("unit_of_measurement") != unit,
                    "verified": _same(back, uid) and after == dict(before, unit_of_measurement=unit)}
    return out


def parse(argv):
    wants = {}
    for a in argv:
        uid, sep, unit = a.partition("=")
        if not sep or not unit or not _UID.match(uid):
            return None
        wants[uid] = unit
    return wants or None


def backup(path):
    """Backup before changing; a rerun within the same second (even two concurrent processes) never overwrites the previous one: O_EXCL claims the name first, adding a sequence number if taken."""
    base = path + ".bak_" + time.strftime("%Y%m%d_%H%M%S")
    dst, n = base, 1
    while True:
        try:
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            dst, n = "%s_%d" % (base, n), n + 1
    with os.fdopen(fd, "wb") as out, open(path, "rb") as src:
        shutil.copyfileobj(src, out)
    shutil.copystat(path, dst)
    return dst


def main(argv):
    wants = parse(argv)
    if wants is None:
        print(__doc__)
        return 2
    token = open("/run/s6/container_environment/SUPERVISOR_TOKEN").read().strip()  # credgate: ok — the supervisor token provided by the HA host, read only on HA, never persisted or sent elsewhere (same as ha_usage_cards.py)
    bak = backup(REGISTRY)
    result = set_units(WS(), token, wants)
    print(json.dumps({"backup": bak, "result": result}))
    return 0 if all(r["verified"] for r in result.values()) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
