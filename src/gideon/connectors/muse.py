# -*- coding: utf-8 -*-
"""muse.owner_confirm / idle.record_sale: the two write capabilities Muse (the Marketplace agent) uses through the public MCP entry.
owner_confirm = create a confirmation request (NAS gideon.idle_ask) + send the owner a Lark card with "同意 / 不同意" (approve / decline) buttons; never decides anything itself;
  identical replays return the same request; amounts below the floor are declined by code (owner can override). The scheduled idle-run relays decisions to Muse via muse.chat.
record_sale = Muse reports a sale -> create a "mark as sold" confirmation request for the owner (never changes state directly); only owner approval moves listed -> sold (idle/buyers.py).
In dev sessions (`GIDEON_DISPATCH_SESSION`) owner_confirm defaults to dry-run (doesn't disturb the owner); `real=true` sends for real.
The card summary text is owner-facing (Chinese by design)."""
from __future__ import annotations

import os

from ..core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from ..idle.store import Conflict, IdleError, UnknownWrite
from ._remote import RemoteOutcomeUnknown
from .idle import _store


def _send(card_: dict, key: str) -> str:
    from .. import notifycat, notifyfeishu as NF
    from ..config import registry
    table = notifycat.load()
    cat = table.categories["idle"]
    bot = table.bots[cat.bot]
    t = NF.targets_for(cat, bot, registry(), only=("alex",))[0]
    return NF.default_fs_for(bot).send_card(t.receive_id, card_, key=key, id_type=t.id_type).get("message_id") or ""


def _amount(v) -> float | None:
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        raise BeforeEffectError("amount is not a number") from None


def _ask(params: dict, ctx, *, kind: str, summary: str, amount) -> dict:
    """Create the confirmation request (NAS gideon.idle_ask) + send the Lark card with buttons. Identical replay -> same request; card not resent once sent.
    Amount below floor -> the request is "declined by code" (the card tells the owner, who can change it to approve); the return value never contains the floor."""
    from ..idle import buyers as B
    store = _store(ctx)
    row = store.get(str(params.get("item_id", "")))
    if not row:
        raise BeforeEffectError("no such idle item")
    if not summary:
        raise BeforeEffectError("summary is empty")
    if os.environ.get(DISPATCH_SESSION_ENV) and not params.get("real"):
        raise BeforeEffectError("dry-run (dev sessions don't send Lark cards by default, to avoid disturbing the owner): pass real=true to test for real.")
    try:
        a, _new = B.ask(store, row, kind=kind, summary=summary, buyer=str(params.get("buyer", "") or ""),
                        amount=amount, pickup=str(params.get("pickup", "") or ""),
                        buyer_thread=str(params.get("buyer_thread", "") or ""))
    except UnknownWrite:
        raise
    except (Conflict, IdleError) as e:
        raise BeforeEffectError(str(e)) from None
    # -- the request is already in the DB: later exceptions are unknown (idle-run resends the card when card_mid is empty) --
    mid = a.get("card_mid") or ""
    if not mid:
        mid = _send(B.ask_card(row, a), B.card_key(a))
        if not mid:
            raise RemoteOutcomeUnknown("card send returned no message_id; outcome unknown; the scheduled job will resend under the same key")
        a = B.Asks.of(store).update(a, card_mid=mid)
    return {"ok": True, "queued": True, "ask_id": a["id"], "message_id": mid,
            "decision": "declined" if a["status"] == "declined" else "pending"}


def owner_confirm(params: dict, ctx) -> dict:
    kind = str(params.get("kind", "") or "other").strip()
    return _ask(params, ctx, kind=kind, summary=str(params.get("summary", "")).strip(),
                amount=_amount(params.get("amount_cad")))


def verify_owner(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    from ..idle import buyers as B
    a = B.Asks.of(_store(ctx)).get(str(result.get("ask_id", "")))
    ok = bool(a) and bool(result.get("message_id")) and a["card_mid"] == result.get("message_id")
    return ok, {"message_id": result.get("message_id"), "ask_status": a["status"] if a else None}


def record_sale(params: dict, ctx) -> dict:
    """Muse reports a sale => state is not changed directly: create a "mark as sold" confirmation request for the owner (marking sold asks the owner first);
    only owner approval records the sale (listed -> sold; buyer / price / time / pickup into draft.sale), then Muse is told to mark it sold and a sale card is pushed."""
    try:
        price = float(params["price_cad"])
    except (KeyError, TypeError, ValueError):
        raise BeforeEffectError("price_cad is not a number") from None
    if not 0 <= price <= 1_000_000:
        raise BeforeEffectError("price_cad out of range")
    buyer = str(params.get("buyer", "") or "").strip()
    summary = f"Muse 报成交 C${price:g}" + (f",买家 {buyer}" if buyer else "") + ",要标已售"
    return _ask(params, ctx, kind="mark_sold", summary=summary, amount=price)


def verify_sale(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    return verify_owner(params, result, ctx)
