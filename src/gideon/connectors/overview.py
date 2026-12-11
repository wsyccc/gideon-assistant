# -*- coding: utf-8 -*-
"""gideon-hosts aggregate read-only capability: the whole home at a glance. Parts are independent -- an unreadable part is only marked unreadable, the rest still returns.
The attention lines are relayed to the family, so they stay Chinese (user-facing by design)."""
from __future__ import annotations

from . import android, ha, hosts, nas, netsec, ubuntu


def _try(name: str, fn, params: dict, ctx) -> tuple[str, dict | None, str]:
    try:
        return name, fn(params, ctx), ""
    except Exception as e:  # noqa: BLE001 -- one failing part must not sink the rest, but is reported honestly
        return name, None, f"{type(e).__name__}: {e}"[:200]


def home_overview(params: dict, ctx) -> dict:
    parts = [_try("hosts", hosts.reachability, {}, ctx), _try("nas", nas.health, {}, ctx),
             _try("ubuntu4", ubuntu.containers, {}, ctx), _try("android", android.checkin_status, {}, ctx),
             _try("presence", ha.presence, {}, ctx),
             _try("indoor_temperature", ha.indoor_temperatures, {}, ctx), _try("netsec", netsec.status, {}, ctx)]
    out: dict = {"sections": {}, "unreadable": {}, "attention": []}
    for name, data, err in parts:
        if err:
            out["unreadable"][name] = err
            out["attention"].append(f"⚠ {name} 读不到:{err[:80]}")
            continue
        out["sections"][name] = data
    h = out["sections"].get("hosts")
    if h:
        down = [m for m in h["summary"]["unreachable"]
                if next((x for x in h["machines"] if x["machine"] == m), {}).get("registered_status") == "active"]
        out["attention"] += [f"⚠ {m} 连不上" for m in down]
    for sec in ("nas", "ubuntu4", "netsec"):
        d = out["sections"].get(sec)
        if d:
            out["attention"] += d.get("findings", [])
    a = out["sections"].get("android")
    if a:
        out["attention"] += [f"⚠ 打卡 cron 缺 {x}" for x in a.get("missing_cron_tags", [])]
        pw = a.get("phone_power") or {}
        if pw and (not pw.get("powered") or pw.get("low")):
            out["attention"].append(f"⚠ 打卡手机供电异常:{pw}")
    out["ok"] = not any(x.startswith("⚠") for x in out["attention"])
    return out
