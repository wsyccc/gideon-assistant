# -*- coding: utf-8 -*-
"""ha.echo_announce: the office Echo (alexa_media) speaks one English line via announce.

Entity, service and type are hard-coded in `node/ha_announce.py` (scope pinned); this only validates params, dry-runs in dev sessions and classifies results.
- Echo offline (unavailable / unreadable) -> failed, error starting with `OFFLINE_TAG` (callers then note in the push that the Echo was offline and
  nothing played, ⛔ no fallback speaker). HA explicitly rejects -> failed; timeout / disconnect -> unknown, ⛔ no replay.
- Read-back: service 2xx and no new alexa_media ERRORs in the HA log after the call (the Echo can't report played / volume; don't use them).
Dev sessions (`GIDEON_DISPATCH_SESSION`) default to dry-run (silent); only `real=true` plays, at most `DEV_REAL_LIMIT` times per session."""
from __future__ import annotations

from ..core.executor import BeforeEffectError
from . import ha
from ._remote import RemoteOutcomeUnknown, run_node_script
from .haset import _guard

CAP_ID = "ha.echo_announce"
OFFLINE_TAG = "echo-offline"
MAX_CHARS = 200
REMOTE_TIMEOUT = 120   # must exceed the node script's step timeouts (ha_announce.STEP_BUDGET) + ssh overhead, so a played announcement isn't cut to unknown


def check_text(text: str) -> str:
    t = (text or "").strip()
    if not t:
        raise BeforeEffectError("text is empty")
    if len(t) > MAX_CHARS:
        raise BeforeEffectError(f"text exceeds {MAX_CHARS} chars")
    if not all(32 <= ord(c) < 127 for c in t):
        raise BeforeEffectError("text accepts English only (printable ASCII): Alexa doesn't speak Mandarin; Chinese returns 200 but stays silent")
    return t


def echo_announce(params: dict, ctx) -> dict:
    text = check_text(params.get("text") or "")
    _guard(params, ctx, CAP_ID, f"announce {text!r} on the office Echo")
    r = run_node_script(ctx, ha.HA_SSH, "ha_announce.py", {"message": text}, timeout=REMOTE_TIMEOUT, side_effect=True)
    call = r.get("call")
    if call == "offline":
        raise BeforeEffectError(f"{OFFLINE_TAG}: Echo offline (state={r.get('state')}), nothing played")
    if call == "rejected":
        raise BeforeEffectError(f"HA rejected the announcement: {r.get('detail')}")
    if call != "ok":
        raise RemoteOutcomeUnknown(f"announcement outcome unclear (may have played), not replaying: {r}")
    return {"ok": r.get("log") != "alexa_error", "call": call, "log": r.get("log"),
            "new_errors": r.get("new_errors"), "state": r.get("state"), "text": text}


def verify_announce(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    return bool(result.get("ok")), {k: result.get(k) for k in ("call", "log", "new_errors", "state")}
