# -*- coding: utf-8 -*-
"""Pricing research: identify the model (image + text, model) -> multi-source search (SearXNG, code) -> the model reads prices in the results into comparables ->
**code verification** (URL must be one the search returned; the price number must appear in that result's title / snippet; source category judged by domain, never trusting the model;
currency converted to CAD at today's rate) -> pricing.suggest computes the suggested price. Entries failing verification are dropped and counted; never invents prices. All three model tiers fail -> use only code-built queries;
empty identification -> research fails (state unchanged).
The model prompts below are Chinese by design (same prompts as the production model chain)."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from ..agents.runner import AgentTask, run_agent
from ..connectors import web as W
from . import fx as FX
from . import pricing as P
from . import scrub as S
from .store import Store

MAX_QUERIES = 6
MAX_RESULTS_TO_MODEL = 40
DOMAIN_SOURCE = (("facebook.com", "facebook"), ("kijiji.ca", "kijiji"), ("craigslist.org", "craigslist"), ("ebay.", "ebay_sold"))
_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")


class ResearchError(Exception):
    pass


def classify(url: str, sold_claim: bool, official_claim: bool, text: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for dom, src in DOMAIN_SOURCE:
        if dom in host:
            if src == "ebay_sold":      # eBay counts as sold only if the snippet actually says Sold
                return "ebay_sold" if sold_claim and re.search(r"\bsold\b", text, re.I) else "other"
            return src
    return "official" if official_claim else "other"


def price_in_text(price: float, text: str) -> bool:
    for m in _NUM.findall(text or ""):
        try:
            if abs(float(m.replace(",", "")) - price) < 0.01:
                return True
        except ValueError:
            pass
    return False


def build_queries(ident: dict, item: dict) -> list[str]:
    """Code-built queries: model-provided model terms × fixed channel suffixes."""
    base = " ".join(str(ident.get(k, "")).strip() for k in ("brand", "model") if ident.get(k)).strip() or item["name"]
    qs = [f"{base} used price Riverton facebook marketplace", f"{base} kijiji", f"{base} craigslist riverton",
          f"{base} ebay sold listings", f"{base} price official site new"]
    extra = [str(q).strip() for q in (ident.get("queries") or []) if str(q).strip()]
    return list(dict.fromkeys(qs + extra))[:MAX_QUERIES]


def identify(item: dict, images: list[str], *, runner=run_agent) -> dict:
    prompt = (
        "你在帮忙给一件家里的闲置物品定价做前期识别。看附图(若有)和下面的文字,判断它是什么。\n"
        f"物品说明(Alex 原话):{item['name']}\n成色:{item.get('condition') or '未说明'}\n备注:{item.get('notes') or '无'}\n"
        '只输出一个 JSON 对象:{"brand": 品牌, "model": 型号(不确定就写最可能的并把 confidence 设低), "category": '
        '"Marketplace 类别英文名", "confidence": 0到1, "queries": ["额外搜索词(英文,最多2条)"], "evidence": "你凭图/字看到了什么"}。'
        "看不清就如实写低 confidence,⛔ 不要编型号。")
    res = runner(AgentTask(name="idle-identify", prompt=S.hide_deal_pickup(prompt, ""), expect="json", required_keys=("model", "category"),
                           images=tuple(images), timeout_sec=300, claude_model="sonnet", priority="background"))
    if not res.ok or not isinstance(res.data, dict):
        raise ResearchError("model identification failed: " + res.summary())
    return res.data


def gather(queries: list[str], search=W.web_search) -> tuple[dict, list[str]]:
    """-> ({url: {title, content}}, failure notes). A single failed query doesn't sink the whole run; the caller judges total failure."""
    pool: dict[str, dict] = {}
    errs: list[str] = []
    for query in queries:
        q = S.hide_deal_pickup(query, " ").strip()
        if not q:
            continue
        try:
            for r in search(q).get("results", []):
                pool.setdefault(r["url"], {"title": r.get("title", ""), "content": r.get("content", "")})
        except W.SearchError as e:
            errs.append(f"{q[:40]}:{e}")
    return pool, errs


def extract(ident: dict, pool: dict, *, runner=run_agent) -> list[dict]:
    rows = [f"[{i}] {u}\n    标题:{v['title']}\n    摘要:{v['content'][:300]}" for i, (u, v) in
            enumerate(list(pool.items())[:MAX_RESULTS_TO_MODEL])]
    prompt = (
        f"目标物品:{ident.get('brand', '')} {ident.get('model', '')}。下面是搜索结果。只挑出**同款或几乎同款**、"
        "且标题或摘要里**明确写了价格**的条目,读出价格。\n" + "\n".join(rows) +
        '\n只输出 JSON:{"comps":[{"url":"必须是上面列出的URL原样","price":数字,"currency":"CAD|USD|CNY","sold":是否已成交,'
        '"official":是否品牌官网/正规零售商的新品现价,"same_model":是否确认同款}]}。没有就给空数组。⛔ 价格必须是文字里写的数,别估算。')
    res = runner(AgentTask(name="idle-comps", prompt=prompt, expect="json", required_keys=("comps",), timeout_sec=300,
                           claude_model="sonnet", priority="background"))
    if not res.ok or not isinstance(res.data, dict) or not isinstance(res.data.get("comps"), list):
        raise ResearchError("reading comparables failed: " + res.summary())
    return [c for c in res.data["comps"] if isinstance(c, dict)]


def verify_comps(raw: list[dict], pool: dict, fetch=FX._http) -> tuple[list[dict], int, dict]:
    """Code verification -> (accepted comps, dropped count, FX rate used)."""
    rates: dict[str, dict] = {}
    out, dropped = [], 0
    for c in raw:
        try:
            url, price, cur = str(c["url"]), float(c["price"]), str(c.get("currency", "CAD")).upper()
        except (KeyError, TypeError, ValueError):
            dropped += 1
            continue
        ent = pool.get(url)
        text = f"{ent['title']} {ent['content']}" if ent else ""
        if not ent or not price > 0 or not price_in_text(price, text) or c.get("same_model") is False:
            dropped += 1
            continue
        if cur not in ("CAD", "USD", "CNY"):
            dropped += 1
            continue
        try:
            if cur not in rates:
                rates[cur] = FX.rate(cur, "CAD", fetch)
        except FX.FxError:
            dropped += 1
            continue
        src = classify(url, bool(c.get("sold")), bool(c.get("official")), text)
        out.append({"url": url, "title": ent["title"][:120], "source": src, "sold": src == "ebay_sold",
                    "price": price, "currency": cur, "price_cad": round(price * rates[cur]["rate"], 2)})
    return out, dropped, rates


def refresh_market(item: dict, *, runner=run_agent, search=W.web_search, fetch=FX._http,
                   now=lambda: datetime.now(timezone.utc)) -> dict:
    """"Current market price" for keepalive price-drop suggestions: reuse the model and queries identified before listing (no new image recognition), search again -> read prices ->
    code verification -> pricing.suggest. -> {suggestion, comps, at}; total search failure / price-reading failure raises ResearchError (caller keeps the old research)."""
    old = item.get("research") or {}
    ident = old.get("identified") or {}
    if not ident.get("model") and not ident.get("brand"):
        raise ResearchError("no pre-listing model identification; cannot re-research")
    pool, errs = gather(old.get("queries") or build_queries(ident, item), search)
    if not pool:
        raise ResearchError("all searches failed / no results: " + "; ".join(errs)[:300])
    comps, dropped, _rates = verify_comps(extract(ident, pool, runner=runner), pool, fetch)
    if not comps:          # nothing verified: not a "current market price"; caller keeps the pre-listing research
        raise ResearchError(f"re-research found no verifiable comparables (dropped {dropped})")
    # Pure market price: no floor applied (it would inflate the suggested price); keepalive.suggest_price handles the floor separately
    sug = P.suggest(comps, orig_cad=item.get("orig_cad"), condition=item.get("condition", ""), floor_cad=None)
    return {"suggestion": sug, "comps": comps, "at": now().isoformat(timespec="seconds")}


def run(store: Store, item_id: str, images: list[str], *, runner=run_agent, search=W.web_search, fetch=FX._http,
        now=lambda: datetime.now(timezone.utc)) -> dict:
    item = store.get(item_id)
    if not item:
        raise ResearchError(f"no such item {item_id}")
    research = investigate(item, images, runner=runner, search=search, fetch=fetch, now=now)
    store.transition(item_id, "researched", expect=("registered", "researched", "drafted", "revising"), research=research)
    return research


def investigate(item: dict, images: list[str], *, runner=run_agent, search=W.web_search, fetch=FX._http,
                now=lambda: datetime.now(timezone.utc)) -> dict:
    """Identify -> search -> read prices -> code verification -> pricing.suggest; computes only, writes nothing (also used by one-message selling when no price was given)."""
    ident = identify(item, images, runner=runner)
    queries = build_queries(ident, item)
    pool, errs = gather(queries, search)
    if not pool:
        raise ResearchError("all searches failed / no results: " + "; ".join(errs)[:300])
    comps, dropped, rates = verify_comps(extract(ident, pool, runner=runner), pool, fetch)
    sug = P.suggest(comps, orig_cad=item.get("orig_cad"), condition=item.get("condition", ""), floor_cad=item.get("floor_cad"))
    return {"identified": ident, "queries": queries, "search_errors": errs, "comps": comps, "dropped": dropped,
            "fx": rates, "suggestion": sug, "at": now().isoformat(timespec="seconds"), "n_results": len(pool)}
