# -*- coding: utf-8 -*-
"""Read-only status of the home network security monitor (services/home_network_monitor, runs on server every 5 min)."""
from __future__ import annotations

from ._remote import run_node_script

SERVER_SSH = "server-remote"
STALE_MIN = 15          # cron runs every 5 min; no fresh result for >15 min means the monitor has stopped


def status(params: dict, ctx) -> dict:
    d = run_node_script(ctx, SERVER_SSH, "netsec_status.py", {}, timeout=40)
    # Findings are shown to the owner as-is (Chinese by design, like the other connectors).
    findings = []
    if d.get("age_min") is None or d["age_min"] > STALE_MIN:
        findings.append(f"⚠ 网络巡检 {d.get('age_min')} 分钟没有新结果(应每 5 分钟一轮)")
    for a in d.get("alerts", []):
        findings.append(f"⚠ 网络巡检告警 [{a.get('level')}] {a.get('kind')}:{a.get('summary')}")
    for name, st in (d.get("services") or {}).items():
        if st != "active":
            findings.append(f"⚠ 防护服务 {name} 状态 {st}")
    if d.get("probes_total") and d.get("probes_pass") is not None and d["probes_pass"] < d["probes_total"]:
        findings.append(f"注意 服务检查 {d['probes_pass']}/{d['probes_total']} 通过")
    tri = d.get("triage") or {}
    if tri.get("queued", 0) >= 3:
        findings.append(f"⚠ 告警调查积压 {tri['queued']} 批(triage.py 可能没在跑)")
    d["findings"] = findings
    d["ok"] = not any(f.startswith("⚠") for f in findings)
    return d
