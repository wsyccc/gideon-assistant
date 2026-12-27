# -*- coding: utf-8 -*-
"""Phone pushes to Alex (self-hosted Bark on the server). The device key is only read on the server.

A push has no "read back": bark-server answering 200 / code 200 means APNs accepted it, which is the strongest
confirmation available; not accepted -> treated as no side effect (failed), never recorded as success.

Background: live verification from dev sessions once pushed the same reminder to the owner's phone many times,
because the dedup state lived in a business-layer JSON file; deleting it made the business layer think it had never
asked, and a fresh `request_id` bypassed the executor's request_id idempotency (which only stops re-running the
*same* request_id). Two hard gates therefore live below the handler, not in business code or prompts:

1. **24h same title + body dedup** (`_recent_duplicate`): checks `ctx.store` (`core.store.Store`, the `receipts`
   table in `gideon.db`). If any `notify.owner_push` within `DEDUP_WINDOW` had identical title/body and ended
   `succeeded`/`unknown`, Bark is not pushed again and `deduped=True` is returned. It queries persistent receipts,
   so deleting a local state file cannot bypass it. Re-pushing needs an explicit `force=true`, which is recorded in
   the receipt's `result_json` (visible via `bin/gideon receipts`).
2. **Dev sessions default to dry-run, at most one real push per session**: when `GIDEON_DISPATCH_SESSION` is set
   (dispatch / gideon-dev sessions; source of truth `core.executor.DISPATCH_SESSION_ENV`) the call is a dry-run -
   nothing is pushed and the `BeforeEffectError` message carries "what would be pushed + the 24h dedup readback"
   (a `failed` receipt, so it is neither mistaken for a sent push nor counted against the session). To verify the
   push chain itself (bark-server + APNs), pass `real=true`; before letting it through, `ctx.store.mark_attempt(...)`
   persists to the separate `capability_attempts` table (`_session_attempted`) **before** `send()` is called, so a
   transport error or killed process after the real call still counts. A second `real=true` in the same session is
   refused and pointed back at dry-run. Production traffic (Alex's own calls, cron/launchd watchers) never carries
   this variable and is unaffected.

The shell gate additionally blocks (see `shellgate.py`): `rm ~/.local/state/gideon/onboard|notify/...` or
`gideon.db` itself (`_state_rm`), and any assignment / `export` / `unset` / `env --unset` / `export -n` touching
`GIDEON_DISPATCH_SESSION` (`_dispatch_env_tamper`, regardless of value - a session could otherwise pose as
production). The gates above already make these actions ineffective, but attempting a bypass is itself a violation
signal, so it is stopped at the shell layer.

The flow (exit gate -> dedup -> session gate -> Bark direct / Feishu exit -> fall back to Bark on pre-send failure / Bark alongside -> wrap up)
is the graph `gideon.notifyflow.PushFlow`, which holds both hard gates and the dedup functions (re-exported here, so tests still use `notify._recent_duplicate`);
this file keeps only the thin executor handler, the Bark `send` and verify. Changes to this file (gideon-ha card) are filed to gideon-ha.
"""
from __future__ import annotations

from .. import notifycat, notifyfeishu, notifyflow, plainout
from ..core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from ._remote import RemoteOutcomeUnknown, run_node_script
# dedup / session gates moved to notifyflow; re-exported here: tests and docs still refer to notify.<name>
from ..notifyflow import (CAP_ID, DEDUP_WINDOW, SESSION_LOOKBACK, _bark_outcome_unknown, _cutoff_iso,
                          _is_real_send, _now_utc, _parse_files, _parse_images, _receipt_mids, _recent_duplicate,
                          _same_place, _session_attempted, _via)

#: re-exported names (plainout / notifycat: tests stub them via this module; executor exceptions / dedup functions: old callers use notify.<name>)
__all__ = ["send", "owner_push", "verify_push", "SERVER_SSH", "notifycat", "notifyfeishu", "notifyflow", "plainout",
           "DISPATCH_SESSION_ENV", "BeforeEffectError", "RemoteOutcomeUnknown", "CAP_ID", "DEDUP_WINDOW", "SESSION_LOOKBACK",
           "_bark_outcome_unknown", "_cutoff_iso", "_is_real_send", "_now_utc", "_parse_files", "_parse_images",
           "_receipt_mids", "_recent_duplicate", "_same_place", "_session_attempted", "_via"]

SERVER_SSH = "server-remote"


def send(ctx, title: str, body: str, *, level: str = "passive", group: str = "gideon") -> dict:
    # side_effect=True: if Bark accepted but the reply was lost in the SSH transport (disconnect / timeout), record
    # unknown (may have taken effect, never re-run), not failed - failed would make `_is_real_send` treat it as
    # "never pushed", letting the 24h dedup and the one-per-session quota allow a retry of a push that may have landed.
    return run_node_script(ctx, SERVER_SSH, "bark_push.py",
                           {"title": title, "body": body, "level": level, "group": group}, timeout=30,
                           side_effect=True, script_error_before=True)


def owner_push(params: dict, ctx) -> dict:
    """Thin executor handler: run PushFlow (`notifyflow.push`); Bark send and dedup lookup are resolved by name at call time (tests can stub notify.send /
    notify._recent_duplicate)."""
    return notifyflow.push(params, ctx, bark=lambda *a, **k: send(*a, **k),
                           dedup=lambda *a, **k: _recent_duplicate(*a, **k))


def verify_push(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    return notifyflow.verify(params, result, ctx)
