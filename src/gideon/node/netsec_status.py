# -*- coding: utf-8 -*-
"""Runs on the server: read-only summary of the home network monitor's latest result and recent runs."""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import sys

HOME = os.path.expanduser("~/services/home-network-monitor")


def main():
    p = json.loads(base64.b64decode(sys.argv[1]).decode()) if len(sys.argv) > 1 else {}
    home = os.path.expanduser(p.get("home") or HOME)
    with open(os.path.join(home, "latest.json"), encoding="utf-8") as fh:
        d = json.load(fh)
    checked = d.get("checked_utc")
    age = None
    if checked:
        age = round((dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(checked)).total_seconds() / 60, 1)
    probes = d.get("health_probes") or []
    alerts = [{"kind": a.get("kind"), "level": a.get("level"), "summary": str(a.get("summary") or a.get("message") or "")[:200]}
              for a in d.get("alerts") or []]
    runs = []
    try:
        with open(os.path.join(home, "cron.log"), encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()[-12:]
        runs = [ln.strip()[:160] for ln in lines if ln.strip()]
    except OSError:
        pass
    tf = d.get("threat_feed") or {}
    state = os.path.join(home, "state")
    qdir = os.path.join(state, "triage-queue")
    triage = {"queued": len([f for f in os.listdir(qdir) if f.endswith(".json")]) if os.path.isdir(qdir) else 0,
              "recent": []}
    try:
        with open(os.path.join(state, "triage-log.jsonl"), encoding="utf-8") as fh:
            for ln in fh.readlines()[-5:]:
                r = json.loads(ln)
                triage["recent"].append({"at": r.get("at"), "chain": r.get("chain"), "pushed": r.get("pushed"),
                                         "verdicts": [v.get("verdict") for v in r.get("verdicts") or []]})
    except (OSError, ValueError):
        pass
    return {"status": d.get("status"), "checked_utc": checked, "age_min": age, "alerts": alerts,
            "services": d.get("services"), "probes_pass": sum(1 for x in probes if x.get("ok") or x.get("pass")),
            "probes_total": len(probes), "threat_feed": {k: tf.get(k) for k in ("status", "age_hours", "updated") if k in tf},
            "visibility": d.get("visibility"), "recent_runs": runs, "triage": triage}


if __name__ == "__main__":
    try:
        res = main()
    except Exception as e:  # noqa: BLE001
        res = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print(json.dumps(res, ensure_ascii=False))
