# -*- coding: utf-8 -*-
"""deals.track / deals.untrack / deals.tracks: scheduled tracking of the "cheapest path" (design docs/design/deals-buy-track.md).

- track (write): create a subscription (item + country + spec + budget + channels + frequency + end date); an active one for
  the same item + country + spec only gets its frequency / end date updated. Incomplete params (no country / spec'd product
  without spec) = fail before effect (BeforeEffectError, nothing changed). verify reads back active with matching fields.
- untrack (write): cancel one by id (T3) or item word; no match / several matches = fail before effect (listing ids to pick).
  verify reads back cancelled.
- tracks (read): list active + those cancelled / expired within 7 days.
All three return `answer` (code-built plain-language reply) and `ids` (the exit gate checks the reply mentions them).
Subscriptions live only on the server (`runs_on`). BeforeEffectError texts are relayed to the owner by Elsa, so they are
Chinese by design.
"""
from __future__ import annotations

from datetime import datetime, timezone

from ..core.executor import BeforeEffectError
from ..deals import buy as B
from ..deals import buytrack as T

# Country words accepted in params (Chinese by design).
COUNTRY_WORDS = {"CA": ("ca", "canada", "加拿大"), "US": ("us", "usa", "美国"), "CN": ("cn", "china", "中国")}


def _now(ctx) -> datetime:
    return ctx.now() if callable(getattr(ctx, "now", None)) else datetime.now(timezone.utc)


def _owner(ctx) -> None:
    """Subscriptions belong to the owner (pushes go only to them): nobody else may create / cancel / list them."""
    actor = str(getattr(ctx, "actor", "") or "")
    if actor != B.L.OWNER:
        raise BeforeEffectError("「最便宜路径」追踪只给 Alex 用(推送只发他),这次没改")


def _store(ctx) -> T.Store:
    return getattr(ctx, "buy_track_store", None) or T.Store()


def _cfg() -> B.Config:
    try:
        return B.load()
    except B.BuyError as e:
        raise BeforeEffectError(f"cannot read the buy registry: {e}") from None


def _country(v: str) -> str:
    v = (v or "").strip().lower()
    for c, words in COUNTRY_WORDS.items():
        if v in words:
            return c
    return ""


def ask_of(params: dict, cfg: B.Config) -> B.Ask:
    item = " ".join(B.PRIVATE_RE.sub(" ", str(params.get("item") or "")).split())[:B.ITEM_MAX]   # emails / numbers must not leak out with price queries
    if not item:
        raise BeforeEffectError("要说盯什么商品(item)")
    p = B.product_of(item, cfg)
    spec_raw = str(params.get("spec") or "").strip()
    spec = B._spec(spec_raw, p) or B._spec(item, p)
    if p.spec_re is None:
        spec = spec or spec_raw[:40]
    elif spec_raw and not spec:                       # spec'd product with an unrecognised spec ("any"): reject - merchant prices are filtered by it and nothing would match
        raise BeforeEffectError(f"{p.spec_label}认不出:{spec_raw[:20]}(要像 {p.spec_examples})")
    if spec and p.spec_re is not None:
        item = " ".join(p.spec_re.sub(" ", item).split()) or item
    budget = B._budget(f"预算 {params.get('budget')}", cfg) if params.get("budget") else "不限"
    chans = tuple(x.strip() for x in str(params.get("channels") or "").replace("、", ",").split(",") if x.strip()) or ("不限",)
    return B.Ask(item, p.id, _country(str(params.get("country") or "")), spec, budget or str(params.get("budget"))[:40], chans, True)


def track(params: dict, ctx) -> dict:
    _owner(ctx)
    cfg = _cfg()
    ask = ask_of(params, cfg)
    try:
        sub, created = T.add(_store(ctx), ask, every=str(params.get("every") or "daily"), until=str(params.get("until") or ""),
                             now=_now(ctx), rid=str(getattr(ctx, "request_id", "") or ""), actor=str(getattr(ctx, "actor", "") or ""), cfg=cfg)
    except T.TrackError as e:
        raise BeforeEffectError(str(e)) from None
    return {"id": sub["id"], "ids": [sub["id"]], "created": created, "sub": _view(sub), "answer": T.answer_added(sub, created)}


def verify_track(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    d = _store(ctx).load()
    s = T.find(d, str((result or {}).get("id") or ""))
    want = B.key_of(ask_of(params, _cfg()))
    try:
        until = T._until(str(params.get("until") or ""))
    except T.TrackError:
        until = None
    a = ask_of(params, _cfg())
    ok = (s is not None and s.get("status") == "active" and s.get("key") == want and s.get("every") == str(params.get("every") or "daily")
          and s.get("until") == until                 # the end date must read back too
          and (s.get("ask") or {}).get("budget") == a.budget and tuple((s.get("ask") or {}).get("channels") or ()) == a.channels)
    return ok, {"id": (s or {}).get("id"), "status": (s or {}).get("status"), "key": (s or {}).get("key"), "want": want,
                "until": (s or {}).get("until")}


def untrack(params: dict, ctx) -> dict:
    _owner(ctx)
    sid, item = str(params.get("id") or "").strip(), str(params.get("item") or "").strip()
    if not sid and not item:
        raise BeforeEffectError("要说取消哪个:id(如 T3)或 item(商品名)")
    try:
        subs = T.cancel(_store(ctx), sid=sid, item=item, now=_now(ctx), rid=str(getattr(ctx, "request_id", "") or ""))
    except T.TrackError as e:
        raise BeforeEffectError(str(e)) from None
    s = subs[0]
    return {"id": s["id"], "ids": [s["id"]], "sub": _view(s), "answer": T.answer_cancelled(s)}


def verify_untrack(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    d = _store(ctx).load()
    s = T.find(d, str((result or {}).get("id") or ""))
    sid = str(params.get("id") or "").upper()
    ok = (s is not None and s.get("status") == "cancelled" and (not sid or s.get("id") == sid)
          and s.get("cancel_rid") == str(getattr(ctx, "request_id", "") or s.get("cancel_rid")))    # cancelled by this request
    return ok, {"id": (s or {}).get("id"), "status": (s or {}).get("status"), "cancel_rid": (s or {}).get("cancel_rid")}


def tracks(params: dict, ctx) -> dict:
    _owner(ctx)
    try:
        d = _store(ctx).load()
    except T.TrackError as e:
        raise BeforeEffectError(str(e)) from None
    subs = T.listing(d, _now(ctx))
    return {"subs": [_view(s) for s in subs], "ids": [s["id"] for s in subs if s.get("status") == "active"],
            "answer": T.answer_list(subs, _now(ctx))}


def _view(s: dict) -> dict:
    return {k: s.get(k) for k in ("id", "label", "every", "until", "status", "next_due", "last", "created_at", "cancelled_at", "last_note")}
