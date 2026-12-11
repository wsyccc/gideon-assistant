# -*- coding: utf-8 -*-
"""ha.climate_set / ha.cover_set: thermostat setpoint (18-26) and living-room curtain open / close, used by Grok in the car via the public MCP endpoint.
Entities and services are hard-coded in `node/ha_set.py` (scope pinned); this only validates params, dry-runs in dev sessions and classifies results.
Dev sessions (`GIDEON_DISPATCH_SESSION`) default to dry-run (no home devices touched); only `real=true` calls for real, at most `DEV_REAL_LIMIT` times per session.
Refused by the script (thermostat off) = failure before the side effect; timeout / disconnect = unclear outcome, no retry."""
from __future__ import annotations

import os

from ..core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from . import ha
from ._remote import RemoteOutcomeUnknown, run_node_script
from .sayroom import SESSION_LOOKBACK

DEV_REAL_LIMIT = 4
TEMP_MIN, TEMP_MAX = 18, 26


def _guard(params: dict, ctx, cap_id: str, what: str) -> None:
    sid = os.environ.get(DISPATCH_SESSION_ENV)
    if not sid:
        return
    if not params.get("real"):
        raise BeforeEffectError(f"dry-run (dev sessions don't touch home devices by default): would {what}. For a real test add real=true (at most {DEV_REAL_LIMIT} per session).")
    store = getattr(ctx, "store", None)
    if store is not None:
        from .notify import _cutoff_iso
        if store.count_attempts(cap_id, sid, since_iso=_cutoff_iso(ctx, SESSION_LOOKBACK)) >= DEV_REAL_LIMIT:
            raise BeforeEffectError(f"this dev session already made {DEV_REAL_LIMIT} real calls; no more allowed.")
        store.mark_attempt(cap_id, sid)


def _run(ctx, payload: dict) -> dict:
    r = run_node_script(ctx, ha.HA_SSH, "ha_set.py", payload, timeout=60, side_effect=True)
    call = r.get("call")
    if call in ("refused", "rejected"):
        raise BeforeEffectError(f"{r.get('reason', call)}")
    if call == "unknown" or "call" not in r:
        raise RemoteOutcomeUnknown(f"call outcome unclear (may have applied), no retry: {r}")
    return r


def climate_set(params: dict, ctx) -> dict:
    t = params.get("temp_c")
    if isinstance(t, bool) or not isinstance(t, int) or not TEMP_MIN <= t <= TEMP_MAX:
        raise BeforeEffectError(f"temp_c must be an integer {TEMP_MIN}-{TEMP_MAX}")
    _guard(params, ctx, "ha.climate_set", f"set the thermostat to {t}°C")
    r = _run(ctx, {"op": "climate", "temp_c": t})
    return {"ok": bool(r.get("applied")), "temp_c": t, "mode": r.get("mode"), "readback": r.get("readback")}


def cover_set(params: dict, ctx) -> dict:
    a = params.get("action")
    if a not in ("open", "close"):
        raise BeforeEffectError("action must be open / close")
    _guard(params, ctx, "ha.cover_set", f"living-room curtain {a}")
    r = _run(ctx, {"op": "cover", "action": a})
    return {"ok": bool(r.get("applied")), "action": a, "state": r.get("state")}


def verify_set(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    return bool(result.get("ok")), {k: result.get(k) for k in ("readback", "state", "mode") if result.get(k) is not None}
