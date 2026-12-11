# -*- coding: utf-8 -*-
"""gideon-ubuntu read-only capability: Ubuntu4 container status (alex@10.0.1.4, docker group, only runs docker ps)."""
from __future__ import annotations

from ._remote import run_node_script

UBUNTU4_SSH = "alex@10.0.1.4"
#: Resident services that must be reported when not running (source: the Ubuntu4 role in config/machines.toml).
#: findings below are relayed to the family by the bot, so they stay Chinese (user-facing by design).
EXPECTED_RUNNING = ("nginx_proxy", "mongodb", "redis", "watchtower")


def containers(params: dict, ctx) -> dict:
    d = run_node_script(ctx, UBUNTU4_SSH, "docker_status.py", {}, timeout=60)
    by = {c["name"]: c for c in d.get("containers", [])}
    findings = []
    for name in EXPECTED_RUNNING:
        c = by.get(name)
        if c is None:
            findings.append(f"⚠ 常驻容器 {name} 不存在")
        elif c["state"] != "running":
            findings.append(f"⚠ 常驻容器 {name} 状态 {c['state']}({c['status']})")
    for c in d.get("containers", []):
        if c["unhealthy"] or c["restarting"]:
            findings.append(f"⚠ {c['name']} {c['status']}")
        elif c["state"] == "exited" and c["name"] not in EXPECTED_RUNNING:
            findings.append(f"注意 遗留的已停止容器 {c['name']}({c['status']}),确认无用后可清理")
    d["findings"] = findings
    d["ok"] = not any(f.startswith("⚠") for f in findings)
    return d
