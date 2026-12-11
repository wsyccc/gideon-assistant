# -*- coding: utf-8 -*-
"""idle.register / idle.list: register idle items via Elsa chat (design: docs/design/idle-listing.md).
Registration = write the NAS DB + convert to CAD at today's FX rate (no rate -> registration refused, failing before side effects); research and drafting are picked up by the idle-run scheduled job, never run synchronously in chat.
Exceptions after the DB write (incl. read-back mismatch UnknownWrite) are not turned into BeforeEffectError: the executor records unknown and never reruns."""
from __future__ import annotations

from ..core.executor import BeforeEffectError
from ..idle import cli as C
from ..idle import fx as FX
from ..idle import media as M
from ..idle.store import IdleError, UnknownWrite, default_store


def _store(ctx):
    st = getattr(ctx, "idle_store", None) or default_store()
    if st is None:
        raise BeforeEffectError("could not connect to the NAS gideon DB")
    return st


def _num(v, what: str):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        raise BeforeEffectError(f"{what} is not a number: {v!r}") from None


def register(params: dict, ctx) -> dict:
    name = str(params.get("name", "")).strip()
    if not name:
        raise BeforeEffectError("item name is empty")
    store = _store(ctx)
    price, floor = _num(params.get("price"), "price"), _num(params.get("floor_cad"), "floor price")
    try:
        it = C.register(store, name=name, folder=str(params.get("folder", "") or ""), price=price,
                        currency=str(params.get("currency", "") or "CAD"), condition=str(params.get("condition", "") or ""),
                        floor_cad=floor, notes=str(params.get("notes", "") or ""))
    except UnknownWrite:
        raise
    except (FX.FxError, M.MediaError, IdleError) as e:
        raise BeforeEffectError(str(e)) from None
    return {"id": it["id"], "name": it["name"], "orig_cad": it["orig_cad"], "fx": it["fx"], "status": it["status"],
            "note": "registered; research and the listing draft are handled by the scheduled job, and a Feishu card goes to the owner for review once drafted"}


def verify_register(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    row = _store(ctx).get(result.get("id", ""))
    ok = bool(row) and row["name"] == str(params.get("name", "")).strip()
    return ok, {"readback_status": row["status"] if row else None}


def list_items(params: dict, ctx) -> dict:
    rows = _store(ctx).list(str(params.get("status", "") or ""))
    return {"items": [{"id": r["id"], "name": r["name"], "status": r["status"],
                       "price_cad": (r.get("draft") or {}).get("price_cad")} for r in rows]}


def floor_check(params: dict, ctx) -> dict:
    """Muse asks "does this offer meet the floor price": answer only yes / no (`satisfied`), never the floor number. No floor set / item not found -> no (conservative, escalate to owner)."""
    row = _store(ctx).get(str(params.get("item_id", "")))
    if not row:
        return {"satisfied": False}
    floor = row.get("floor_cad")
    if floor is None:
        floor = (row.get("draft") or {}).get("floor_cad")
    try:
        return {"satisfied": floor is not None and float(params["offer_cad"]) >= float(floor)}
    except (TypeError, ValueError):
        return {"satisfied": False}


def scrub_text(params: dict, ctx) -> dict:
    """Scrub check for outbound messages: address / phone / email / "I'm at home" (decided in code, same as the listing privacy gate); hit -> clean=False + categories, caller rewrites or escalates to owner."""
    from ..idle import scrub
    text = str(params.get("text", ""))
    hits = scrub.check(text)
    if (scrub.DEAL_PICKUP in hits and getattr(ctx, "principal", "") == "mcp:muse"
            and all(params.get(k) for k in ("ask_id", "item_id", "buyer", "buyer_thread"))):
        from ..idle import buyers

        store = _store(ctx)
        asks = buyers.Asks.of(store)
        a = asks.get(params["ask_id"])
        if (a and a["item_id"] == params["item_id"] and a["buyer"] == params["buyer"]
                and buyers.meetup_thread(a) == params["buyer_thread"]
                and (a.get("relay") or {}).get("state") in ("sent", "done")
                and a["id"] == asks.latest_meetup(a["item_id"])):
            it = store.get(a["item_id"])
            if it and (address := buyers.approved_deal_pickup(it, a)):
                hits = scrub.check(text, approved_pickup=address)
    return {"clean": not hits, "categories": hits}
