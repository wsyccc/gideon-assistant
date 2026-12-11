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
import sys
import urllib.error
import urllib.parse
import urllib.request

TOKEN_FILE = "/run/s6/container_environment/SUPERVISOR_TOKEN"
BASE = "http://supervisor/core/api"
ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


def get(path):
    with open(TOKEN_FILE) as fh:
        token = fh.read().strip()
    req = urllib.request.Request(BASE + path, headers={"Authorization": "Bearer " + token})
    last = None
    for _ in range(3):              # HA occasionally returns 502 when busy (AGENT_NOTES §2); GET is safe to retry
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (502, 503, 504):
                raise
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
