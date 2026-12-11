# -*- coding: utf-8 -*-
"""gideon-nas read-only health check via `ssh nas` (ai_agent, no root), reading only /proc and df.
The findings lines are relayed to the family by the bot, so they stay Chinese (user-facing by design)."""
from __future__ import annotations

from ._remote import run_node_script

NAS_SSH = "nas"
VOLUME_WARN_PCT = 85
HB_STALE_DAYS = 8   # the longest current task period is about a week (photo backup); no success for over 8 days = stale


def installed_packages(ctx) -> str:
    """Installed DSM packages (raw `synopkg list` text), used by the expert capability catalog to judge "configured";
    ⛔ not a capability (not in capabilities.toml), only called by the dev-time collector `catalog_collect.collect_nas`."""
    return run_node_script(ctx, NAS_SSH, "nas_packages.py", {}, timeout=60)["raw"]


def health(params: dict, ctx) -> dict:
    d = run_node_script(ctx, NAS_SSH, "nas_health.py", {}, timeout=60)
    findings = []
    for a in d.get("raid", []):
        if a["degraded"]:
            findings.append(f"⚠ {a['name']}({a['level']})降级:{a['map']} 失败盘 {a['failed']}")
        elif a["no_redundancy"] and not a["system_partition"]:
            findings.append(f"注意 {a['name']} 是 {a['level']}、{len(a['members'])} 块盘,没有冗余:任一盘坏数据全丢,靠备份兜底")
    for v in d.get("volumes", []):
        if v["used_pct"] is not None and v["used_pct"] >= VOLUME_WARN_PCT:
            findings.append(f"⚠ {v['mount']} 已用 {v['used_pct']}%")
    if d.get("hyper_backup_error"):
        findings.append(f"⚠ Hyper Backup 状态读不到:{d['hyper_backup_error']}")
    for t in d.get("hyper_backup", []):
        label = t.get("name") or t["id"]
        if t.get("result") != "done" or t.get("error_code") not in (0, None):
            findings.append(f"⚠ Hyper Backup「{label}」上次结果 {t.get('result')} 错误码 {t.get('error_code')} {t.get('error', '')}".rstrip())
        elif t.get("age_days") is None or t["age_days"] > HB_STALE_DAYS:
            findings.append(f"⚠ Hyper Backup「{label}」已 {t.get('age_days')} 天没有成功备份")
    if not d.get("postgres_5433_listening"):
        findings.append("⚠ PostgreSQL 5433 没在监听")
    d["findings"] = findings
    d["ok"] = not any(f.startswith("⚠") for f in findings)
    return d
