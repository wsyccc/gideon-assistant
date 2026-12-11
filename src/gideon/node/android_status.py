# -*- coding: utf-8 -*-
"""Runs locally on server: read-only summary of the Wandou / Wukong check-in state (state dir
~/services/android-checkin/state + crontab).

⛔ Only reads files and `crontab -l`; never connects adb, runs preflight / dry-run, touches the phone, or reads
lock_pin.txt / claude_env.sh.
Params: {"base": state root dir, "apps_dir": app config dir, "app": optional}
"""
from __future__ import annotations

import base64
import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys

SKIP = {"lock_pin.txt"}


def read(p):
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def iso_mtime(p):
    try:
        return dt.datetime.fromtimestamp(os.path.getmtime(p)).astimezone().isoformat(timespec="seconds")
    except OSError:
        return None


def phase_log(state, app, phase):
    logs = sorted(glob.glob(os.path.join(state, "alex_%s_%s_*.log" % (app, phase))))
    if not logs:
        return None
    p = logs[-1]
    with open(p, "rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - 6000))
        tail = fh.read().decode("utf-8", "replace")
    m = re.findall(r"notify\(%s/%s/(\w+)\)" % (app, phase), tail)
    rc = re.findall(r"(?:退出码|exit code)\s*(-?\d+)", tail)   # older logs wrote the Chinese label
    outcome = m[-1] if m else ("finished_rc_%s" % rc[-1] if rc else "unknown")
    return {"file": os.path.basename(p), "date": p.rsplit("_", 1)[-1][:-4], "modified": iso_mtime(p),
            "outcome": outcome, "exit_code": int(rc[-1]) if rc else None}


def main():
    p = json.loads(base64.b64decode(sys.argv[1]).decode())
    base = os.path.expanduser(p["base"])
    state = os.path.join(base, "state")
    apps_dir = os.path.expanduser(p.get("apps_dir") or os.path.join(base, "autocheckin", "apps"))
    apps = sorted(os.path.basename(x)[:-5] for x in glob.glob(os.path.join(apps_dir, "*.json"))
                  if not os.path.basename(x).startswith("_"))
    if p.get("app"):
        apps = [a for a in apps if a == p["app"]]
    out = {"host": os.uname()[1], "observed_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "apps": {}}
    for app in apps:
        due_txt = read(os.path.join(state, "%s_phase2_due.txt" % app))
        due = None
        if due_txt and due_txt.strip().isdigit():
            due = dt.datetime.fromtimestamp(int(due_txt.strip())).astimezone().isoformat(timespec="seconds")
        consumed = os.path.join(state, "%s_phase2_due.consumed" % app)
        out["apps"][app] = {
            "last_share_local": (read(os.path.join(state, "%s_last_share.txt" % app)) or "").strip() or None,
            "phase2_due_pending": due,
            "phase2_due_consumed_at": iso_mtime(consumed) if os.path.exists(consumed) else None,
            "phase1_last": phase_log(state, app, "phase1"),
            "phase2_last": phase_log(state, app, "phase2"),
        }
    pw = read(os.path.join(state, "power_watch.json"))
    try:
        out["phone_power"] = json.loads(pw) if pw else None
    except ValueError:
        out["phone_power"] = None
    out["phone_power_observed"] = iso_mtime(os.path.join(state, "power_watch.json"))
    try:
        ct = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        ct = ""
    jobs = []
    for line in ct.splitlines():
        m = re.search(r"#\s*gideon:(android-checkin-[\w-]+)\s*$", line)
        if m and not line.lstrip().startswith("#"):
            jobs.append({"tag": m.group(1), "schedule": " ".join(line.split()[:5])})
    out["cron"] = sorted(jobs, key=lambda j: j["tag"])
    return out


if __name__ == "__main__":
    try:
        res = main()
    except Exception as e:  # noqa: BLE001
        res = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print(json.dumps(res, ensure_ascii=False))
