#!/usr/bin/env python3
"""MI 6 power monitor: log every sample, Bark alert on state transitions (alert texts are Chinese by design)."""

import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

APPDIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APPDIR))
from autocheckin import notify  # noqa: E402

ADB = os.environ.get("ADB") or "adb"
STATE = Path(os.environ.get("AUTOCHECKIN_STATE") or (Path(os.environ.get("AUTOCHECKIN_HOME") or APPDIR) / "state")) / "power_watch.json"


def parse_battery(output):
    """Read external power and battery level from dumpsys battery; refuse to judge on incomplete fields."""
    fields = dict(re.findall(r"^[ \t]*([^:\n]+):[ \t]*([^\n]+)$", output, re.M))
    sources = ("AC powered", "USB powered", "Wireless powered", "Dock powered")
    if any(fields.get(key) not in ("true", "false") for key in sources):
        raise ValueError("incomplete power fields")
    try:
        level = int(fields["level"])
    except (KeyError, ValueError) as exc:
        raise ValueError("invalid battery level field") from exc
    if not 0 <= level <= 100:
        raise ValueError("battery level out of range")
    return any(fields[key] == "true" for key in sources), level


def transition(previous, powered, level):
    """Return the new state and notifications to send; low battery uses 30/40% hysteresis."""
    old_powered = previous.get("powered")
    old_low = previous.get("low", False)
    low = level <= 30 if not old_low else level < 40
    events = []
    if not powered and old_powered is not False:
        events.append(("⚠️ MI 6 充电已断开", f"打卡手机仍在线，但未检测到外接电源；电量 {level}%。请检查充电器、线和接口。"))
    elif powered and old_powered is False:
        events.append(("✅ MI 6 充电已恢复", f"打卡手机已重新接入电源，当前电量 {level}%。"))
    if low and not old_low:
        events.append(("⚠️ MI 6 电量低", f"打卡手机电量已降至 {level}%，请尽快检查供电。"))
    return {"powered": powered, "low": low, "level": level}, events


def main():
    result = subprocess.run([ADB, "shell", "dumpsys", "battery"], capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "adb dumpsys battery failed")
    powered, level = parse_battery(result.stdout)
    try:
        previous = json.loads(STATE.read_text())
    except (FileNotFoundError, ValueError):
        previous = {}
    new, events = transition(previous, powered, level)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"{stamp} battery={level}% external_power={powered}")
    for title, body in events:
        response = notify.push(title, body, group="打卡", level="timeSensitive")
        print(f"bark: {title}: {response}")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(new, ensure_ascii=False) + "\n")
    os.replace(temp, STATE)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"power_watch error: {exc}", file=sys.stderr)
        sys.exit(1)
