# -*- coding: utf-8 -*-
"""Time zones: always IANA names (America/Vancouver), ⛔ never "the current fixed offset" -- dates across DST would be off by an hour."""
from __future__ import annotations

import os
from datetime import timezone
from zoneinfo import ZoneInfo

HOME_TZ = "America/Vancouver"       # family calendar, reminders and school all use this zone


def local_tz():
    """Local time zone: TZ env var -> /etc/localtime symlink -> home time zone."""
    name = (os.environ.get("TZ") or "").strip().lstrip(":")
    if not name:
        try:
            p = os.path.realpath("/etc/localtime")
        except OSError:
            p = ""
        if "/zoneinfo/" in p:
            name = p.split("/zoneinfo/", 1)[1]
    for n in (name, HOME_TZ):
        if n:
            try:
                return ZoneInfo(n)
            except Exception:  # noqa: BLE001
                continue
    return timezone.utc


def home_tz() -> ZoneInfo:
    return ZoneInfo(HOME_TZ)
