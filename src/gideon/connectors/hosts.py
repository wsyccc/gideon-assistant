# -*- coding: utf-8 -*-
"""gideon-hosts capabilities: TCP port reachability probes (no login, nothing executed), plus the router channel write."""
from __future__ import annotations

import importlib.util
import json
import socket
import time
from pathlib import Path

from ..core.executor import BeforeEffectError


def tcp_probe(ip: str, port: int, timeout: float = 1.5) -> tuple[bool, float | None, str]:
    t0 = time.monotonic()
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True, round((time.monotonic() - t0) * 1000, 1), ""
    except OSError as e:
        return False, None, type(e).__name__


def reachability(params: dict, ctx, probe=tcp_probe) -> dict:
    # machines without a fixed address / probe ports (the travel MacBook) are skipped
    machines = [m for m in ctx.registry.machines
                if m.probe_ports and (not params.get("machine") or m.id == params["machine"])]
    out = []
    for m in machines:
        ports = []
        for port in m.probe_ports:
            ok, ms, err = probe(m.ip, port)
            ports.append({"port": port, "open": ok, "ms": ms, "error": err})
        up = any(p["open"] for p in ports)
        out.append({"machine": m.id, "ip": m.ip, "registered_status": m.status, "reachable": up, "ports": ports})
    return {"machines": out,
            "summary": {"reachable": [x["machine"] for x in out if x["reachable"]],
                        "unreachable": [x["machine"] for x in out if not x["reachable"]]}}


# ---------------- hosts.wifi_set_channel: change the main router's 2.4G channel ----------------
# services/wifi_channel/watch.py guarantees the literal command matches the exact-string allowlist of /jffs/gideon/wifi-gate.sh on the router.
# After writing, only read back, never retry: ssh rc!=0 doesn't mean it failed (restart_wireless drops ssh), so the handler doesn't judge by rc; verify reads back all three.

def _watch():
    path = Path(__file__).resolve().parents[3] / "services" / "wifi_channel" / "watch.py"
    spec = importlib.util.spec_from_file_location("gideon_wifi_channel_watch", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wifi_env(w):
    return json.loads((w.HERE / "config.json").read_text()), w.make_runner(w.load_ssh())


def wifi_set_channel(params: dict, ctx, env=None) -> dict:
    w = _watch()
    try:
        cfg, run = env or _wifi_env(w)
    except (OSError, ValueError, KeyError) as e:
        raise BeforeEffectError(f"wifi ssh config unreadable: {e}")
    target = int(params["channel"])
    if target not in cfg["candidates"]:
        raise BeforeEffectError(f"channel {target} not among candidates {cfg['candidates']}")
    rc = w.apply_channel(run, cfg, target)
    return {"channel": target, "ssh_rc": rc}


def verify_wifi_set_channel(params: dict, result: dict, ctx, env=None, sleep=time.sleep) -> tuple[bool, dict]:
    w = _watch()
    cfg, run = env or _wifi_env(w)
    ok, snap = w.readback(run, cfg, int(params["channel"]), sleep=sleep)
    return ok, {"readback": w.fmt_hosts(snap), "hosts": snap}
