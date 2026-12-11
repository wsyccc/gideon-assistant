#!/usr/bin/env python3
"""Idempotently add Claude active-session cards to the HA Mushroom dashboard."""

import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


path = Path(sys.argv[1] if len(sys.argv) > 1 else "/homeassistant/.storage/lovelace.mushroom_dashboard")
document = json.loads(path.read_text(encoding="utf-8"))


def descendants(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from descendants(child)
    elif isinstance(value, list):
        for child in value:
            yield from descendants(child)


def entities(value):
    return {
        item.get("entity")
        for item in descendants(value)
        if isinstance(item.get("entity"), str)
    }


all_entities = entities(document)
desired = {
    "sensor.claude_active_sessions",
    "sensor.claude_all_active_sessions",
}

if desired <= all_entities:
    print("active-session cards already present")
    raise SystemExit(0)

target = None
for item in descendants(document):
    if item.get("type") != "vertical-stack" or not isinstance(item.get("cards"), list):
        continue
    found = entities(item)
    if {
        "sensor.claude_5_hour_usage",
        "sensor.claude_weekly_usage",
        "sensor.claude_all_5_hour_usage",
        "sensor.claude_all_weekly_usage",
    } <= found:
        target = item
        break

if target is None:
    raise SystemExit("Claude Mushroom card stack not found")


# Card labels/templates below are shown to the family on the HA dashboard (Chinese by design).
def session_card(entity, primary, active_color):
    return {
        "type": "custom:mushroom-template-card",
        "entity": entity,
        "primary": primary,
        "secondary": "{% set count = states('" + entity + "') %}\n"
                     "{% if count in ['unknown', 'unavailable', 'none', ''] %}\n"
                     "  暂无数据\n"
                     "{% else %}\n"
                     "  当前活动 {{ count | int(0) }} 个\n"
                     "{% endif %}",
        "icon": "mdi:console-network-outline",
        "icon_color": "{% set count = states('" + entity + "') | int(0) %}\n"
                      "{% if count > 0 %}\n  " + active_color + "\n"
                      "{% else %}\n  grey\n{% endif %}",
        "fill_container": True,
        "tap_action": {"action": "more-info"},
    }


row = {
    "type": "horizontal-stack",
    "cards": [
        session_card("sensor.claude_active_sessions", "Claude · 活动 Session", "green"),
        session_card("sensor.claude_all_active_sessions", "Claude All · 活动 Session", "blue"),
    ],
}

# Place the session row immediately after the two quota rows.
target["cards"].insert(2, row)

stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
backup = path.with_name(path.name + ".bak_sessions_" + stamp)
shutil.copy2(path, backup)

fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
try:
    os.fchmod(fd, path.stat().st_mode & 0o777)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
finally:
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass

print(f"added active-session cards; backup={backup}")
