"""State and scheduling: last_share / phase-2 due-time calculation (two window types)."""
import datetime as dt
import json
import random
from pathlib import Path

from .adb import BASE, STATE

APPS_DIR = BASE / "autocheckin" / "apps"
#: Device-specific coordinates of the share-target app (recorded per phone, not shipped with the repo).
SHARE_TARGET_FILE = APPS_DIR / "_share_target.json"
TIME_FMT = "%Y-%m-%d %H:%M:%S"


def load_config(app: str) -> dict:
    """Load an app config; its coords are merged over the optional shared share-target coords (app wins)."""
    cfg = json.loads((APPS_DIR / f"{app}.json").read_text())
    shared = json.loads(SHARE_TARGET_FILE.read_text()) if SHARE_TARGET_FILE.exists() else {"coords": {}}
    merged = dict(shared["coords"])
    merged.update(cfg.get("coords", {}))
    cfg["coords"] = merged
    return cfg


def list_apps() -> "list[str]":
    return sorted(p.stem for p in APPS_DIR.glob("*.json") if not p.stem.startswith("_"))


def last_share_path(app: str) -> Path:
    return STATE / f"{app}_last_share.txt"


def due_path(app: str) -> Path:
    return STATE / f"{app}_phase2_due.txt"


def mark_shared(app: str, now: "dt.datetime|None" = None) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    now = now or dt.datetime.now()
    last_share_path(app).write_text(now.strftime(TIME_FMT))


def share_epoch(app: str) -> "int|None":
    p = last_share_path(app)
    if not p.exists():
        return None
    try:
        return int(dt.datetime.strptime(p.read_text().strip(), TIME_FMT).timestamp())
    except ValueError:
        return None


def compute_due(cfg: dict, share_ts: int) -> int:
    """Compute the phase-2 due epoch (local time) from config.
    next_day_window: a random moment in [start_hour, end_hour) on the day **after** the share
                     (e.g. Wukong: posted Tue -> Wed 03:00-06:00)
    delay_after_share: random [min, max] seconds after the share
    """
    rule = cfg["phase2_due"]
    if rule["type"] == "next_day_window":
        d = dt.datetime.fromtimestamp(share_ts)
        base = (d + dt.timedelta(days=1)).replace(
            hour=rule["start_hour"], minute=0, second=0, microsecond=0)
        span = (rule["end_hour"] - rule["start_hour"]) * 3600
        return int(base.timestamp()) + random.randint(0, max(0, span - 1))
    if rule["type"] == "delay_after_share":
        return share_ts + random.randint(rule["min_seconds"], rule["max_seconds"])
    raise ValueError(f"unknown phase2_due type: {rule['type']}")


def phase1_delay(cfg: dict) -> int:
    """Random pre-delay in seconds after phase 1 fires (spreads posts across the window, not on the hour).
    The scheduler fires at window start -> the wrapper sleeps this amount -> the real run starts."""
    return random.randint(0, int(cfg.get("phase1_window_seconds", 0)))


def schedule_phase2(app: str) -> int:
    """Called after phase 1 succeeds: compute and write the schedule file, return the due epoch."""
    ts = share_epoch(app)
    if ts is None:
        raise RuntimeError(f"{app} has no last_share record; cannot schedule")
    due = compute_due(load_config(app), ts)
    STATE.mkdir(parents=True, exist_ok=True)
    due_path(app).write_text(str(due))
    return due
