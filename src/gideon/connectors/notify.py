# -*- coding: utf-8 -*-
"""Phone pushes to Alex (self-hosted Bark on the server). The device key is only read on the server.

A push has no "read back": bark-server answering 200 / code 200 means APNs accepted it, which is the strongest
confirmation available; not accepted -> treated as no side effect (failed), never recorded as success.

Background: live verification from dev sessions once pushed the same onboarding reminder to Alex's phone ~10 times,
because the dedup state lived in a business-layer JSON file; deleting it made the business layer think it had never
asked, and a fresh `request_id` bypassed the executor's request_id idempotency (which only stops re-running the
*same* request_id). Two hard gates therefore live in this handler, not in business code or prompts:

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
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from ..core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from .. import notifycat, notifyfeishu, plainout
from ._remote import RemoteOutcomeUnknown, run_node_script

SERVER_SSH = "server-remote"

#: Identical content (title + body) is really pushed at most once per window; after it, it counts as new.
DEDUP_WINDOW = timedelta(hours=24)
#: How far back `_session_attempted` looks. Dispatch sessions usually last minutes to hours, but relay resumes /
#: rate-limit backoff can stretch them across days (48h could expire in rare cases and allow a second real push).
#: `capability_attempts` has one tiny row per real attempt, so 30 days costs nothing.
SESSION_LOOKBACK = timedelta(days=30)
CAP_ID = "notify.owner_push"


def send(ctx, title: str, body: str, *, level: str = "passive", group: str = "gideon") -> dict:
    # side_effect=True: if Bark accepted but the reply was lost in the SSH transport (disconnect / timeout), record
    # unknown (may have taken effect, never re-run), not failed - failed would make `_is_real_send` treat it as
    # "never pushed", letting the 24h dedup and the one-per-session quota allow a retry of a push that may have landed.
    return run_node_script(ctx, SERVER_SSH, "bark_push.py",
                           {"title": title, "body": body, "level": level, "group": group}, timeout=30,
                           side_effect=True)


def _now_utc(ctx) -> datetime:
    now_fn = getattr(ctx, "now", None)
    n = now_fn() if callable(now_fn) else datetime.now(timezone.utc)
    return (n if n.tzinfo else n.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _cutoff_iso(ctx, window: timedelta) -> str:
    return (_now_utc(ctx) - window).isoformat(timespec="seconds")


def _is_real_send(r) -> bool:
    """Whether this receipt is a real Bark call (`send()` was invoked, not a dedup short-circuit). A `deduped=True`
    receipt is also `succeeded` (no side effect, "already handled", see `verify_push`) but produced no new push, so
    its timestamp must not extend the 24h window - otherwise repeated asks would keep pushing the window forward and
    the content would never be re-sent. `running` counts too: a process killed after Bark accepted but before
    `store.finish()` leaves the receipt `running` (only `Executor.recover_stale` later turns it `unknown`); missing
    it would let a new request_id push again."""
    return r.status in ("succeeded", "unknown", "running") \
        and not (isinstance(r.result, dict) and r.result.get("deduped"))


def _recent_duplicate(ctx, title: str, body: str, to: str = ""):
    """Whether the same content was really pushed (succeeded/unknown/running) within `DEDUP_WINDOW` - queries
    `ctx.store` (persistent receipts), never a local JSON; only real sends count (`_is_real_send`).
    The receipt of **this call itself** (`ctx.request_id`) must be excluded: `Executor.execute` inserts a `running`
    receipt via `store.begin()` before calling the handler, and since `running` counts as sent, every fresh call
    would otherwise dedup against itself and never send. Test `Ctx` objects without store / request_id skip this."""
    store = getattr(ctx, "store", None)
    if store is None:
        return None
    self_rid = getattr(ctx, "request_id", None)
    cutoff = _cutoff_iso(ctx, DEDUP_WINDOW)
    for r in store.recent_for_capability(CAP_ID, since_iso=cutoff):
        if r.request_id == self_rid:
            continue
        if _is_real_send(r) and r.params.get("title") == title and (r.params.get("body") or "") == body \
                and (r.params.get("to") or "") == to:
            return r
    return None


def _session_attempted(ctx, sid: str) -> bool:
    """Whether this dispatch session (same `GIDEON_DISPATCH_SESSION` value) already attempted a real push - via
    `core.store.Store.count_attempts` (the separate `capability_attempts` table, written by `mark_attempt` **before**
    `send()`). Counting the `dispatch_session` field in `owner_push` results is not enough: if `send()` raises
    (transport error, killed process) the handler never returns, `finish()` clears `result_json`, and the attempt
    would silently not count."""
    store = getattr(ctx, "store", None)
    if store is None:
        return False
    cutoff = _cutoff_iso(ctx, SESSION_LOOKBACK)
    return store.count_attempts(CAP_ID, sid, since_iso=cutoff) >= 1


def owner_push(params: dict, ctx) -> dict:
    title, body = params["title"], params.get("body") or ""
    level = params.get("level") or "passive"
    cat = None
    if params.get("category"):
        # Tier and destination live in config/notify.toml; the category decides Bark level / group thread, never the caller.
        try:
            table = notifycat.load()
            cat = notifycat.get(params["category"])
        except notifycat.NotifyConfigError as e:
            raise BeforeEffectError(str(e)) from e
        level = cat.bark_level
    # Every push body passes the plain-language output gate; Elsa categories are family content and also block "not an issue / not a failure" phrasing.
    body = plainout.gate(body, title=title, family=bool(cat and cat.bot == "elsa"))
    force = bool(params.get("force"))
    want_real = bool(params.get("real"))
    sid = os.environ.get(DISPATCH_SESSION_ENV)
    to = params.get("to") or ""
    dup = _recent_duplicate(ctx, title, body, to)

    if sid and not want_real:
        dedup_note = f"same content already pushed within 24h (receipt {dup.request_id})" if dup else "no identical content within 24h"
        raise BeforeEffectError(
            "dry-run (dev sessions do not really push Bark; live verification must not disturb Alex): would push - "
            f"title={title!r} body={body!r} level={level!r}; dedup readback: {dedup_note}. "
            "To verify the push chain itself pass real=true (allowed once per dispatch session; a second one is "
            "refused and pointed back at this dry-run)."
        )
    if sid and want_real and _session_attempted(ctx, sid):
        raise BeforeEffectError(
            "This dev session already did one real Bark push (limit 1 per session) - refused. "
            "Keep verifying with the default dry-run (without real=true) to see what would be pushed."
        )
    if dup and not force:
        return {"ok": True, "deduped": True, "dedup_of": dup.request_id,
                "note": "same title+body already pushed within 24h, not re-pushed (to re-push: force=true, recorded)"}

    if sid and want_real:
        store = getattr(ctx, "store", None)
        if store is not None:
            store.mark_attempt(CAP_ID, sid)   # persisted before the real send(); counts as used whatever happens next
    if cat and table.mode_for(cat) == "feishu":
        out = _push_feishu(params, ctx, cat, table, title, body, level)
        if force:
            out = {**out, "force": True}
        return {**out, "dispatch_session": sid} if (sid and want_real) else out
    r = send(ctx, title, body, level=level, group=(cat.expert if cat else "gideon"))
    if not r.get("ok"):
        if _bark_outcome_unknown(r):
            # The `except Exception` branch of `node/bark_push.py::_post` (timeout / disconnect / DNS ...): no HTTP
            # response from bark-server, so we cannot know whether it was received (same reasoning as
            # `side_effect=True` in `send()`, but the uncertainty is in the remote script's own HTTP call, which
            # `run_node_script` cannot see). `HTTPError` and "200 with wrong code" both carry `status` (bark-server
            # did answer); only the no-response branch lacks it - that distinguishes "rejected" from "unknown".
            raise RemoteOutcomeUnknown(f"Bark request got no response, outcome unknown (may have been accepted): {r}")
        raise BeforeEffectError(f"Bark did not accept: {r}")
    if cat:
        r = {**r, "category": cat.id, "tier": cat.tier, "expert": cat.expert}
    if force:
        r = {**r, "force": True}
    if sid and want_real:
        r = {**r, "dispatch_session": sid}
    return r


def _bark_outcome_unknown(r: dict) -> bool:
    """Which non-accepted Bark results are really "unknown". Definite failure is only: 200 with a wrong code
    (bark-server says it did not take it) or 4xx (except 408). No response (timeout / disconnect), 5xx, other
    2xx/3xx codes and 408 are unknown (may have been accepted)."""
    st = r.get("status")
    if not isinstance(st, int):
        return True
    return not (st == 200 or (400 <= st < 500 and st != 408))


def _parse_images(raw) -> list:
    """images param = JSON `[[path, caption], ...]` (local paths); unparsable -> refuse, never silently drop images."""
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return [(str(p), str(c)) for p, c in v]
    except (ValueError, TypeError):
        raise BeforeEffectError("images param is not JSON [[path, caption], ...]") from None


def _parse_files(raw) -> list:
    """evidence_files param = JSON `[path, ...]` (local paths); unparsable -> refuse, never silently drop evidence."""
    if not raw:
        return []
    try:
        v = json.loads(raw)
    except ValueError:
        v = None
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise BeforeEffectError("evidence_files param is not JSON [path, ...]")
    return v


def _push_feishu(params: dict, ctx, cat, table, title: str, body: str, level: str) -> dict:
    """The mode=feishu outlet: DM / group thread / Sam + structured context; urgent categories are flagged urgent, also_bark ones also go to Bark."""
    from ..config import registry
    images = _parse_images(params.get("images"))
    files = _parse_files(params.get("evidence_files"))
    mail = notifyfeishu.parse_mail(params.get("mail"))
    klasso = notifyfeishu.parse_klasso(params.get("klasso"))
    only = [a for a in (params.get("to") or "").split(",") if a]
    rid = getattr(ctx, "request_id", None) or f"push-{cat.id}-{abs(hash((title, body)))}"
    try:
        res = notifyfeishu.deliver(cat, table, title=title, body=body, rid=rid, reg=registry(),
                                   service=params.get("service") or "", evidence=params.get("evidence") or "",
                                   images=images, only=only, mail=mail, klasso=klasso, evidence_files=files)
    except notifyfeishu.NotifyBefore as e:
        if cat.bark_fallback:          # nothing was sent: fall back to plain-text Bark (no images), no duplicate
            r = send(ctx, title, body, level=level, group=cat.expert)
            if not r.get("ok"):
                if _bark_outcome_unknown(r):   # as for direct Bark: no answer from bark-server itself = may have been accepted
                    raise RemoteOutcomeUnknown(f"Feishu send failed ({e}); Bark fallback got no response, outcome unknown (may have been accepted): {r}") from None
                raise BeforeEffectError(f"Feishu send failed ({e}); Bark fallback was not accepted either: {r}") from None
            return {**r, "channel": "bark-fallback", "feishu_error": str(e)[:200],
                    "category": cat.id, "tier": cat.tier, "expert": cat.expert}
        raise BeforeEffectError(str(e)) from None
    except notifyfeishu.NotifyUnknown as e:
        raise RemoteOutcomeUnknown(f"{e}; already delivered {e.deliveries}, do not re-run") from None
    out = {"ok": True, "channel": "feishu", "bot": cat.bot, "category": cat.id, "tier": cat.tier, "expert": cat.expert,
           **res.as_dict()}
    if cat.also_bark:
        try:
            br = send(ctx, title, body, level=level, group=cat.expert)
            out["bark_ok"] = bool(br.get("ok"))
        except (BeforeEffectError, RemoteOutcomeUnknown, OSError) as e:   # Feishu delivered; a failed parallel Bark push is only recorded, not a failure (a re-run would duplicate Feishu)
            out["bark_ok"] = False
            out["bark_error"] = type(e).__name__
    return out


def verify_push(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    if result.get("channel") == "feishu":
        ds = result.get("deliveries") or []
        ok = bool(result.get("ok")) and bool(ds) and all(d.get("message_id") for d in ds)
        # dedicated group: read back by id must confirm it is in that group; unreadable / elsewhere = unconfirmed (unknown, never re-run)
        ok = ok and all(d.get("readback") == "ok" for d in ds if d.get("via") == "chat")
        # long bodies are split: each part must read back in the first message's thread; a missing / unreadable part = unconfirmed (unknown, never re-run)
        ok = ok and all(d.get("parts_readback") and len(d["parts_readback"]) == len(d["parts"])
                        and all(rb == "ok" for rb in d["parts_readback"]) for d in ds if d.get("parts"))
        return ok, {"message_ids": [d.get("message_id") for d in ds], "urgent": result.get("urgent", ""),
                    "readback": [d["readback"] for d in ds if "readback" in d], "deduped": False,
                    **({"parts": [{"parts": d["parts"], "readback": d.get("parts_readback") or []} for d in ds if d.get("parts")]}
                       if any(d.get("parts") for d in ds) else {})}
    return bool(result.get("ok")), {"server_ack": result.get("code"), "deduped": bool(result.get("deduped"))}
