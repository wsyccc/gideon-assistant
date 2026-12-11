# -*- coding: utf-8 -*-
"""Runs on an Ubuntu host: read-only container status (docker ps -a). Never exec, restart or pull."""
from __future__ import annotations

import json
import socket
import subprocess


def main():
    p = subprocess.run(["docker", "ps", "-a", "--no-trunc", "--format", "{{json .}}"],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        return {"error": "docker ps failed: " + p.stderr.strip()[:200]}
    out = []
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        status = d.get("Status", "")
        out.append({"name": d.get("Names"), "image": d.get("Image"), "state": d.get("State"), "status": status,
                    "running_for": d.get("RunningFor"), "unhealthy": "(unhealthy)" in status,
                    "restarting": d.get("State") == "restarting"})
    return {"host": socket.gethostname(), "containers": sorted(out, key=lambda c: c["name"] or "")}


if __name__ == "__main__":
    try:
        res = main()
    except Exception as e:  # noqa: BLE001
        res = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print(json.dumps(res, ensure_ascii=False))
