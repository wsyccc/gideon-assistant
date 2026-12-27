# -*- coding: utf-8 -*-
"""Runs on the HA host: read-only HA REST API calls with the supervisor token. The token is read only inside this process and never printed.

Args: {"op": "state", "entity_id": ...} / {"op": "states", "prefix": "person."}
      {"op": "calendar", "entity_id": ..., "start": ISO, "end": ISO}
      {"op": "find", "query": "living temperature", "domain": "sensor", "device_class": "temperature", "limit": 20}
      -- fuzzy entity search by name / entity_id (all space-separated query terms must match; domain, device_class optional), read-only
      {"op": "history", "entity_ids": [...≤5], "start": ISO, "end": ISO?} -- state history (state + last_changed only,
      `GET /api/history/period`; the charger-unplug reminder uses it to find the plug-in time)
      {"op": "config_entries"}  -- the expert capability catalog uses it to tell whether an integration is configured in HA;
      domain names only (`GET /api/config/config_entries/entry`, the read-only endpoint HA's own frontend uses)
GET only; the path is determined by op; no arbitrary URLs.
"""
from __future__ import annotations

import base64
import json
import re
import signal
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_FILE = "/run/s6/container_environment/SUPERVISOR_TOKEN"
BASE = "http://supervisor/core/api"
ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


TIMEOUT_S = 20          # per-request cap: HA usually takes about 8 s, 20 s = stuck, raising it doesn't help (retry once more instead)
BUDGET_S = 50           # total budget of one get: the outer ssh (connectors/ha.py) kills the process at 60 s; 10 s left to return an error
MAX_TRIES = 3           # up to 3 tries on 502/503/504; at most 1 more on timeout (timeouts below)


class Wall(object):
    """Wall-clock cap of one request: urlopen's timeout only limits each blocking step (connect / headers / each body chunk, 20 s each), which can add
    up to far more; SIGALRM holds the whole request to `seconds` (TimeoutError). Off the main thread / without setitimer: not set (socket timeout only)."""

    def __init__(self, seconds):
        self.seconds, self.armed, self.old = seconds, False, None

    def _fire(self, *_):
        raise TimeoutError("request exceeded %s seconds" % self.seconds)

    def __enter__(self):
        if hasattr(signal, "setitimer"):
            try:
                self.old = signal.signal(signal.SIGALRM, self._fire)
                signal.setitimer(signal.ITIMER_REAL, self.seconds)
                self.armed = True
            except ValueError:      # not on the main thread
                self.armed = False
        return self

    def __exit__(self, *exc):
        if self.armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self.old)
        return False


def _is_timeout(e):
    """Timeout: a read request got no answer (socket.timeout / TimeoutError, or those wrapped in URLError by urllib)."""
    r = e.reason if isinstance(e, urllib.error.URLError) else e
    return isinstance(r, (socket.timeout, TimeoutError))


def get(path):
    with open(TOKEN_FILE) as fh:
        token = fh.read().strip()
    req = urllib.request.Request(BASE + path, headers={"Authorization": "Bearer " + token})
    last = None
    t0 = time.monotonic()
    timeouts = 0
    for i in range(MAX_TRIES):      # HA occasionally returns 502 when busy (AGENT_NOTES §2) or read-times out; GET is safe to retry
        if i and time.monotonic() - t0 + TIMEOUT_S > BUDGET_S:
            break                   # another try would exceed the budget: don't let the outer ssh kill the process (then there's not even an error text)
        try:
            with Wall(TIMEOUT_S):
                with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
                    return json.load(r)
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (502, 503, 504):
                raise
        except (socket.timeout, TimeoutError, urllib.error.URLError) as e:
            if not _is_timeout(e):
                raise
            last = e
            timeouts += 1
            if timeouts > 1:        # only one extra try on timeout
                break
    raise last


def slim_state(s):
    attrs = s.get("attributes") or {}
    keep = {k: attrs[k] for k in ("friendly_name", "unit_of_measurement", "device_class", "current_temperature", "temperature", "hvac_action") if k in attrs}
    # last_updated: HA bumps it on every state write even if the value is unchanged (last_changed moves only on real
    # changes). Freshness of telemetry must use last_updated, not last_changed (a car reporting the same charge level
    # keeps last_changed frozen, while last_updated keeps moving as long as data arrives).
    return {"entity_id": s.get("entity_id"), "state": s.get("state"), "attributes": keep,
            "last_changed": s.get("last_changed"), "last_updated": s.get("last_updated")}


def main():
    p = json.loads(base64.b64decode(sys.argv[1]).decode())
    op = p.get("op")
    if op == "state":
        eid = p.get("entity_id", "")
        if not ENTITY_RE.match(eid):
            return {"error": "malformed entity_id"}
        return {"state": slim_state(get("/states/" + eid))}
    if op == "states":
        prefix = p.get("prefix", "")
        if not re.match(r"^[a-z_]+\.$", prefix):
            return {"error": "prefix must look like person."}
        return {"states": [slim_state(s) for s in get("/states") if s.get("entity_id", "").startswith(prefix)]}
    if op == "find":
        words = str(p.get("query", "")).lower().split()
        dom, dc = str(p.get("domain", "")), str(p.get("device_class", ""))
        if (dom and not re.match(r"^[a-z_]+$", dom)) or (dc and not re.match(r"^[a-z_]+$", dc)):
            return {"error": "malformed domain / device_class"}
        limit = max(1, min(int(p.get("limit") or 20), 50))
        hits = []
        for s in get("/states"):
            eid = s.get("entity_id", "")
            a = s.get("attributes") or {}
            hay = (eid + " " + str(a.get("friendly_name", ""))).lower()
            if dom and not eid.startswith(dom + "."):
                continue
            if dc and a.get("device_class") != dc:
                continue
            if all(w in hay for w in words):
                hits.append(slim_state(s))
        return {"states": hits[:limit], "total": len(hits)}
    if op == "calendar":
        eid = p.get("entity_id", "")
        if not ENTITY_RE.match(eid) or not eid.startswith("calendar."):
            return {"error": "malformed calendar entity_id"}
        q = urllib.parse.urlencode({"start": p["start"], "end": p["end"]})
        return {"events": get("/calendars/" + eid + "?" + q)}
    if op == "history":
        ids = p.get("entity_ids") or []
        if not isinstance(ids, list) or not 1 <= len(ids) <= 5 or not all(ENTITY_RE.match(str(i)) for i in ids):
            return {"error": "entity_ids must be 1-5 valid entity_ids"}
        start, end = str(p.get("start", "")), str(p.get("end", ""))
        if not ISO_RE.match(start) or (end and not ISO_RE.match(end)):
            return {"error": "start / end must be ISO timestamps"}
        q = {"filter_entity_id": ",".join(ids), "minimal_response": "", "no_attributes": "",
             "significant_changes_only": "0"}
        if end:
            q["end_time"] = end
        rows = get("/history/period/" + urllib.parse.quote(start) + "?" + urllib.parse.urlencode(q))
        out = {}
        for series in rows or []:
            eid = series[0].get("entity_id") if series else None
            if eid:
                out[eid] = [{"state": s.get("state"), "at": s.get("last_changed")} for s in series]
        return {"history": out}
    if op == "config_entries":
        entries = get("/config/config_entries/entry")
        domains = sorted(set(e.get("domain", "") for e in entries if e.get("domain")))
        return {"domains": domains}
    return {"error": "unknown op"}


if __name__ == "__main__":
    try:
        out = main()
    except Exception as e:  # noqa: BLE001
        out = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print(json.dumps(out, ensure_ascii=False))
