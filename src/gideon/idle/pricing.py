# -*- coding: utf-8 -*-
"""Pricing: all code (median / percentiles / rounding / capping); the model only extracts prices from search results (research.py double-checks them).
comp = {url, source, price_cad, sold(bool), title}; source ∈ SOURCES.
Basis / warning strings below appear on the owner's draft card (Chinese by design)."""
from __future__ import annotations

import statistics

SOURCES = ("facebook", "kijiji", "craigslist", "ebay_sold", "official", "other")
LISTING = ("facebook", "kijiji", "craigslist", "other")
COND_FACTOR = {"new": 1.0, "like new": 0.95, "good": 0.85, "fair": 0.7, "parts": 0.5}
LISTING_DISCOUNT = 0.9          # asking price -> expected sale price
OFFICIAL_USED = 0.6             # with only a retail price: used starting point = retail × condition factor × 0.6
FLOOR_RATIO = 0.85              # when the owner gives no floor: floor = list price × 0.85
MIN_COMPS = 2


def _round_price(v: float) -> int:
    step = 5 if v >= 50 else 1
    return max(1, int(round(v / step) * step))


def _quant(vs: list[float], q: float) -> float:
    s = sorted(vs)
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def suggest(comps: list[dict], *, orig_cad: float | None, condition: str, floor_cad: float | None) -> dict:
    """-> {ok, basis, list_cad, low_cad, high_cad, floor_cad, warnings[], n_sold, n_listing}. Insufficient data -> ok=False; never invents a price."""
    sold = [c["price_cad"] for c in comps if c.get("source") == "ebay_sold" or c.get("sold")]
    listing = [c["price_cad"] for c in comps if c.get("source") in LISTING and not c.get("sold")]
    official = [c["price_cad"] for c in comps if c.get("source") == "official"]
    cf = COND_FACTOR.get((condition or "").strip().lower(), 0.85)
    warn: list[str] = []
    if len(sold) >= MIN_COMPS:
        pool, mid, basis = sold, statistics.median(sold), f"{len(sold)} 条已成交价中位数"
    elif len(listing) >= MIN_COMPS:
        pool, mid = listing, statistics.median(listing) * LISTING_DISCOUNT
        basis = f"{len(listing)} 条在售标价中位数 × {LISTING_DISCOUNT}(标价→成交)"
        if sold:
            warn.append("已成交价不足 2 条,只作参考")
    elif official:
        o = statistics.median(official)
        pool, mid, basis = [o], o * cf * OFFICIAL_USED, f"仅官网现价 {o:.0f} × 成色 {cf} × {OFFICIAL_USED}"
        warn.append("没有足够的二手可比价,按官网价折算,可信度低,请 Alex 自己看")
    else:
        return {"ok": False, "basis": "可比价不足(已成交 / 在售各 < 2 条,也没有官网价)", "warnings": ["数据不够,⛔ 不给建议价"],
                "n_sold": len(sold), "n_listing": len(listing)}
    lo = _quant(pool, 0.25) if len(pool) > 1 else mid * 0.9
    hi = _quant(pool, 0.75) if len(pool) > 1 else mid * 1.1
    cap = orig_cad if orig_cad else None
    if official:
        oc = statistics.median(official) * 0.9
        cap = min(cap, oc) if cap else oc
    if cap and mid > cap:
        warn.append(f"算出 {mid:.0f} 高于原价 / 官网价上限 {cap:.0f},已封顶")
        mid = cap
    lst = _round_price(mid)
    lo_c, hi_c = _round_price(min(lo, mid)), _round_price(max(hi, mid))
    if cap:
        hi_c = min(hi_c, _round_price(cap))
    flo = floor_cad if floor_cad is not None else lst * FLOOR_RATIO
    if floor_cad is not None and floor_cad > lst:
        warn.append(f"Alex 的底价 {floor_cad:.0f} 高于调研标价 {lst},标价已抬到底价 ×1.1")
        lst = _round_price(floor_cad * 1.1)
        hi_c = max(hi_c, lst)
    return {"ok": True, "basis": basis, "list_cad": lst, "low_cad": lo_c, "high_cad": hi_c, "floor_cad": _round_price(flo),
            "warnings": warn, "n_sold": len(sold), "n_listing": len(listing)}
