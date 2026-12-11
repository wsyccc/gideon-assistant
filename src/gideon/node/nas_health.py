# -*- coding: utf-8 -*-
"""Runs on the Synology NAS (Python 3.8, unprivileged ai_agent user): read-only health check -- RAID, volume space, load, memory, PG port. No root needed."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time

HB_CONF = "/volume1/@appconf/HyperBackup/synobackup.conf"
HB_LAST = "/volume1/@appdata/HyperBackup/last_result/backup.last"
HB_STATE = "/volume1/@appdata/HyperBackup/config/task_state.conf"


def mdstat(text):
    arrays = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(md\d+)\s*:\s*(\w+)\s+(raid\d+)\s+(.*)$", line)
        if not m:
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        cnt = re.search(r"\[(\d+)/(\d+)\]\s+\[([U_]+)\]", nxt)
        total, active, mapstr = (int(cnt.group(1)), int(cnt.group(2)), cnt.group(3)) if cnt else (0, 0, "")
        members = re.findall(r"(\w+)\[\d+\](\(F\))?", m.group(4))
        failed = [d for d, f in members if f]
        system = m.group(1) in ("md0", "md1")          # Synology system partitions: only a few of the 16 slots populated is normal
        degraded = bool(failed) or (not system and "_" in mapstr) or (system and active < len(members))
        arrays.append({"name": m.group(1), "state": m.group(2), "level": m.group(3), "members": [d for d, _ in members],
                       "slots": total, "active": active, "map": mapstr, "failed": failed,
                       "system_partition": system, "degraded": degraded,
                       "no_redundancy": m.group(3) == "raid0" or (m.group(3) == "raid1" and len(members) == 1)})
    return arrays


def parse_ini(text):
    """Minimal ini parser: [section] + key=value (outer quotes stripped). Only task_* sections; never touches secrets like linkkey / unikey."""
    out, cur = {}, None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"^\[(task_\d+)\]$", line)
        if m:
            cur = out.setdefault(m.group(1), {})
        elif line.startswith("["):
            cur = None
        elif cur is not None and "=" in line:
            k, v = line.split("=", 1)
            cur[k] = v.strip().strip('"')
    return out


def hyper_backup(conf_text, last_text, state_text, now):
    names, last, state = parse_ini(conf_text), parse_ini(last_text), parse_ini(state_text)
    tasks = []
    for tid in sorted(names, key=lambda t: int(t.split("_")[1])):
        r = last.get(tid, {})
        ok_ts = int(r["last_backup_success_time"]) if r.get("last_backup_success_time", "").isdigit() else None
        tasks.append({"id": tid, "name": names[tid].get("name", ""), "result": r.get("result"),
                      "error_code": int(r["error_code"]) if r.get("error_code", "").lstrip("-").isdigit() else None,
                      "error": r.get("error", ""), "last_success_ts": ok_ts,
                      "age_days": round((now - ok_ts) / 86400.0, 1) if ok_ts else None,
                      "state": state.get(tid, {}).get("state")})
    return tasks


def hyper_backup_status():
    def rd(p):
        with open(p, encoding="utf-8") as fh:
            return fh.read()
    return hyper_backup(rd(HB_CONF), rd(HB_LAST), rd(HB_STATE), time.time())


def volumes():
    out = []
    p = subprocess.run(["df", "-P", "-k"], capture_output=True, text=True, timeout=20).stdout
    seen = set()
    for line in p.splitlines()[1:]:
        f = line.split()
        if len(f) >= 6 and re.match(r"^/volume\d+$", f[5]) and f[5] not in seen:
            seen.add(f[5])
            size, used = int(f[1]) * 1024, int(f[2]) * 1024
            out.append({"mount": f[5], "device": f[0], "size_tb": round(size / 1e12, 2),
                        "used_tb": round(used / 1e12, 2), "used_pct": round(100.0 * used / size, 1) if size else None})
    return out


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def main():
    with open("/proc/mdstat") as fh:
        raid = mdstat(fh.read())
    with open("/proc/loadavg") as fh:
        load = [float(x) for x in fh.read().split()[:3]]
    mem = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            k, v = line.split(":", 1)
            if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                mem[k] = int(v.split()[0]) // 1024
    with open("/proc/uptime") as fh:
        up_days = round(float(fh.read().split()[0]) / 86400, 1)
    try:
        hb, hb_err = hyper_backup_status(), None
    except (OSError, ValueError, KeyError) as e:
        hb, hb_err = [], type(e).__name__ + ": " + str(e)[:120]
    return {"host": socket.gethostname(), "hyper_backup": hb, "hyper_backup_error": hb_err, "raid": raid, "volumes": volumes(), "load": load, "mem_mb": mem,
            "uptime_days": up_days, "postgres_5433_listening": port_open(5433), "cpus": os.cpu_count()}


if __name__ == "__main__":
    try:
        res = main()
    except Exception as e:  # noqa: BLE001
        res = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print(json.dumps(res, ensure_ascii=False))
