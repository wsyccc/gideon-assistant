# -*- coding: utf-8 -*-
"""Runs on the HA host: set the thermostat / open-close the living-room curtain (used by Grok in the car via the public MCP gateway). The token is read only inside this process and never printed.

Args: {"op": "climate", "temp_c": 18..26} / {"op": "cover", "action": "open"|"close"}
Hard scope: entities are hard-coded (climate.nest / cover.living_room_curtain); only the three services climate.set_temperature,
cover.open_cover / cover.close_cover; temperature must be an integer 18-26; refuses when the HVAC is off (never turns it on).
In heat_cool mode HA needs target_temp_low / high: temp_c +/- BAND; in heat / cool mode set temperature directly.
Readback: poll the entity after the call (up to ~20 s); applied only when the setpoint matches / the curtain reaches the target motion or end state.
call = ok (HTTP 2xx) / rejected (HA refused) / refused (this script refused, not called) / unknown (timeout / disconnect, may have taken effect).
"""
from __future__ import annotations

import base64
import json
import sys
import time
import urllib.error
import urllib.request

TOKEN_FILE = "/run/s6/container_environment/SUPERVISOR_TOKEN"
BASE = "http://supervisor/core/api"
CLIMATE = "climate.nest"
COVER = "cover.living_room_curtain"
TEMP_MIN, TEMP_MAX, BAND, TOL = 18, 26, 1.5, 0.6
POLL_SECONDS = 20
NET_ERRORS = (OSError, ValueError)  # URLError / timeout / disconnect / bad JSON all fall into these two
COVER_OK = {"open": ("opening", "open"), "close": ("closing", "closed")}


def _req(path, data=None, timeout=30):
    with open(TOKEN_FILE) as fh:
        token = fh.read().strip()
    headers = {"Authorization": "Bearer " + token}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _post(req, path, data, out):
    """-> True = call succeeded; False = result already written to out (rejected / unknown)."""
    try:
        req(path, data, 40)
        out["call"] = "ok"
        return True
    except urllib.error.HTTPError as e:
        out["call"] = "rejected"
        out["reason"] = "HTTP %s" % e.code
    except NET_ERRORS as e:  # timeout / disconnect: request may have taken effect
        out["reason"] = type(e).__name__
    return False


def _near(a, b):
    return isinstance(a, (int, float)) and abs(a - b) <= TOL


def set_climate(temp_c, req=_req, sleep=time.sleep, clock=time.monotonic):
    out = {"entity_id": CLIMATE, "call": "unknown", "applied": False}
    if isinstance(temp_c, bool) or not isinstance(temp_c, int) or not TEMP_MIN <= temp_c <= TEMP_MAX:
        out.update(call="refused", reason="temp_c must be an integer %d-%d" % (TEMP_MIN, TEMP_MAX))
        return out
    st = req("/states/" + CLIMATE, None, 10)
    mode = st.get("state")
    out["mode"] = mode
    if mode == "heat_cool":
        want = {"target_temp_low": temp_c - BAND, "target_temp_high": temp_c + BAND}
    elif mode in ("heat", "cool"):
        want = {"temperature": temp_c}
    else:
        out.update(call="refused", reason="HVAC is currently %s; will not turn it on / change mode" % mode)
        return out
    out["want"] = want
    if not _post(req, "/services/climate/set_temperature", dict(want, entity_id=CLIMATE), out):
        return out
    deadline = clock() + POLL_SECONDS
    while clock() < deadline:
        try:
            a = req("/states/" + CLIMATE, None, 10).get("attributes") or {}
        except NET_ERRORS:
            sleep(1)
            continue
        out["readback"] = {k: a.get(k) for k in want}
        if all(_near(a.get(k), v) for k, v in want.items()):
            out["applied"] = True
            break
        sleep(1)
    return out


def set_cover(action, req=_req, sleep=time.sleep, clock=time.monotonic):
    out = {"entity_id": COVER, "call": "unknown", "applied": False}
    if action not in COVER_OK:
        out.update(call="refused", reason="action must be open / close")
        return out
    if not _post(req, "/services/cover/%s_cover" % action, {"entity_id": COVER}, out):
        return out
    deadline = clock() + POLL_SECONDS
    while clock() < deadline:
        try:
            s = req("/states/" + COVER, None, 10).get("state")
        except NET_ERRORS:
            sleep(1)
            continue
        out["state"] = s
        if s in COVER_OK[action]:
            out["applied"] = True
            break
        sleep(1)
    return out


def main():
    p = json.loads(base64.b64decode(sys.argv[1]).decode())
    if p.get("op") == "climate":
        return set_climate(p.get("temp_c"))
    if p.get("op") == "cover":
        return set_cover(p.get("action"))
    return {"error": "op must be climate / cover"}


if __name__ == "__main__":
    try:
        out = main()
    except (*NET_ERRORS, AttributeError, TypeError) as e:  # bad input / network error
        out = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print(json.dumps(out, ensure_ascii=False))
