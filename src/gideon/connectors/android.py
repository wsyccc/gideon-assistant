# -*- coding: utf-8 -*-
"""Read-only gideon-android capabilities: the current state of the check-in service (on server,
~/services/android-checkin).

State files + cron (gate / usbwatch) are the execution authority (docs/design/android-automation-design.md);
this module only observes: ⛔ no scheduling, no triggering, no phone connection. "ok in the log" is not
"approved in the app"; the two are reported separately.
"""
from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

from ..core.executor import BeforeEffectError
from ._remote import NODE_DIR

STATE_BASE = "~/services/android-checkin"        # server-local state dir (logs / *_last_share / power_watch)
APPS_DIR = Path(__file__).resolve().parents[3] / "services/android_checkin/auto_checkin/autocheckin/apps"
EXPECTED_CRON = ("android-checkin-gate", "android-checkin-usbwatch")   # crontab line suffix `# gideon:<tag>`


def adb_packages(ctx, *, serial: str | None = None) -> set[str]:
    """Package names installed on the phone (direct local Wi-Fi ADB, no SSH -- runs on the check-in host, which is the
    phone's adb host; the `adb` path follows the check-in convention: env `ADB` first, else `adb` on PATH).
    Used by the expert capability catalog to decide "configured"; ⛔ not a capability, only called by
    `catalog_collect.collect_android`. serial=None -> the first `adb devices` entry in state device (there is only one
    permanently connected check-in phone)."""
    adb = os.environ.get("ADB") or "adb"
    if serial is None:
        rc, out, err = ctx.run([adb, "devices"], timeout=15)
        if rc != 0:
            raise BeforeEffectError(f"adb devices failed (rc={rc}): {err.strip()[:200]}")
        serial = next((ln.split()[0] for ln in out.splitlines()[1:] if ln.strip() and ln.split()[-1] == "device"),
                      None)
        if serial is None:
            raise BeforeEffectError("adb devices shows no connected phone in state device")
    rc, out, err = ctx.run([adb, "-s", serial, "shell", "pm", "list", "packages"], timeout=30)
    if rc != 0:
        raise BeforeEffectError(f"adb pm list packages failed (rc={rc}): {err.strip()[:200]}")
    return {ln.split(":", 1)[1].strip() for ln in out.splitlines() if ln.startswith("package:")}


def checkin_status(params: dict, ctx) -> dict:
    """Read the server-local state dir and crontab (check-in runs on server; ⛔ no ssh to the old host)."""
    payload = {"base": STATE_BASE, "apps_dir": str(APPS_DIR)}
    if params.get("app"):
        payload["app"] = params["app"]
    src = (NODE_DIR / "android_status.py").read_text(encoding="utf-8")
    arg = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()
    rc, out, err = ctx.run([sys.executable, "-", arg], input=src, timeout=45)
    if rc != 0 or not out.strip():
        raise BeforeEffectError(f"android_status local run failed (rc={rc}): {err.strip()[:200]}")
    data = json.loads(out.strip().splitlines()[-1])
    if "error" in data:
        raise BeforeEffectError(f"android_status:{data['error']}")
    tags = {j["tag"] for j in data.get("cron", [])}
    data["missing_cron_tags"] = [x for x in EXPECTED_CRON if x not in tags]
    data["caveat"] = ("log outcomes come from the check-in service's own notify markers; in-app review approval and "
                      "point crediting are not verified")
    return data
