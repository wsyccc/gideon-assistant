# -*- coding: utf-8 -*-
"""Switch for "the companion project dev-harness is no longer there".

Gideon must not depend on dev-harness at run time. The few places that still touch it (the pool's host slot, the swscan upgrade
handoff, pool ledger directories inside its checkout) ask this module, so its absence can be simulated
(`GIDEON_SIM_DEV_HARNESS_GONE=1`) and its retirement date is one configuration value (`config/swscan.toml [handoff] retire_after`).
This module only decides; it never deletes, writes or stops anything.
"""
from __future__ import annotations

import os
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Mapping

SIM_ENV = "GIDEON_SIM_DEV_HARNESS_GONE"
PIN_ENV = "GIDEON_DEV_HARNESS_DORMANT"
# Path fragments that identify the dev-harness code / state directories
DEV_HARNESS_PATH_MARKERS = ("dev_harness",)
_TRUE = ("1", "true", "yes", "on")


def simulated(env: Mapping[str, str] | None = None) -> bool:
    """Drill switch: `GIDEON_SIM_DEV_HARNESS_GONE` is 1 / true / yes / on."""
    m = os.environ if env is None else env
    return str(m.get(SIM_ENV) or "").strip().lower() in _TRUE


def is_dev_harness_path(path: str | os.PathLike[str]) -> bool:
    """The path lies inside the dev-harness checkout (`~/dev_harness/...`)."""
    p = str(path or "").replace("\\", "/")
    return any(m in p for m in DEV_HARNESS_PATH_MARKERS)


def path_gone(path: str | os.PathLike[str], env: Mapping[str, str] | None = None) -> bool:
    """Does a dev-harness path count as missing? Drill on = always missing; otherwise look at the disk. Any other path: always False."""
    if not str(path or "").strip() or not is_dev_harness_path(path):
        return False
    return simulated(env) or not Path(str(path)).expanduser().exists()


def scrub_env(env: Mapping[str, str]) -> dict[str, str]:
    """Child-process env for a drill: drop pool keys (`MODEL_ACCOUNTS_*`) that point into the dev-harness checkout, inherited ones included."""
    return {k: v for k, v in env.items() if not (k.startswith("MODEL_ACCOUNTS_") and is_dev_harness_path(v))}


def retired(retire_after: str = "", *, now: float | None = None, env: Mapping[str, str] | None = None) -> bool:
    """dev-harness is retired: the drill switch is on, or today (UTC) >= `retire_after` (`YYYY-MM-DD`; missing or malformed = not retired, never guessed)."""
    if simulated(env):
        return True
    raw = str(retire_after or "").strip()
    if not raw:
        return False
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return False
    t = time.time() if now is None else now
    return datetime.fromtimestamp(t, tz=timezone.utc).date() >= day


# Marker paths are registered only in config/swscan.toml [devharness] marker_files; there is no default in code, so tests never
# read the host's real file. Unreadable or malformed = awake.
def _marker_says_dormant(path: str) -> bool:
    import json
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("dormant") is True


def dormant_reason(cfg: Mapping | None = None, *, now: float | None = None,
                   env: Mapping[str, str] | None = None, real: bool = False) -> str:
    """Is dev-harness dormant? -> the reason ("" = awake). Any one of these counts:

    1. the drill switch, or `[handoff] retire_after` has passed (= `retired`);
    2. `config/swscan.toml [devharness] dormant = true` (manual switch, takes effect on every machine once pushed);
    3. dev-harness's own marker `deploy/dormancy.json` says `dormant: true` (paths registered in `[devharness] marker_files`).
    A missing handoff entry is not proof: machines without dev-harness never had it, and node / pm2 would wrongly look unowned.
    Pin it by hand or in tests: `GIDEON_DEV_HARNESS_DORMANT=on` (always dormant) / `off` (do not read the local marker file; the rest still counts).
    `real=True` ignores the drill switch. Every path that really upgrades something (node / pm2 / brew plan and apply) must pass it:
    a drill simulates "gone" while dev-harness is alive, and must never release a real upgrade under it.
    Once dormant, swscan stops calling the handoff entry, and Gideon upgrades node / pm2 itself."""
    cfg = cfg or {}
    hc, ac = cfg.get("handoff", {}) or {}, cfg.get("devharness", {}) or {}
    pin = str((os.environ if env is None else env).get(PIN_ENV) or "").strip().lower()
    if pin in _TRUE:
        return f"pinned by {PIN_ENV}={pin}"
    if simulated(env) and not real:
        return "drill switch GIDEON_SIM_DEV_HARNESS_GONE"
    if retired(hc.get("retire_after", ""), now=now, env={} if real else env):
        return f"retire_after={hc.get('retire_after')} has passed"
    if ac.get("dormant") is True:
        return "config/swscan.toml [devharness] dormant = true"
    if pin in ("off", "0", "false"):   # only stops reading the local marker file; date, drill and config still count
        return ""
    for p in ac.get("marker_files") or ():
        if _marker_says_dormant(p):
            return f"dev-harness dormancy marker {p}"
    return ""


def is_dormant(cfg: Mapping | None = None, **kw) -> bool:
    return bool(dormant_reason(cfg, **kw))
