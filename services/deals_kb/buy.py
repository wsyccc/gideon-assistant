# -*- coding: utf-8 -*-
"""Deals expert - "I want to buy X" -> cheapest-path background job + scheduled tracking (design: docs/design/deals-buy*.md).

  run --job <job id> [--real]       started by Elsa (`gideon.deals.buy.start`): query each source -> model proposes a plan (local first) -> code checks / prices ->
                                    DM the owner (category deals) -> record result -> adopted web material written to deals_raw (source buy-web)
  run --query "<question>" [--real]   operator / live test: bypass Elsa, create a record on the spot and run (question must be complete)
  peek --query "<question>" [--model] query only; print the DM body and exit check; no push, no record (--model calls the model)
  track-due [--real] [--force T3]   scheduled (server, hourly): recompute due subscriptions; push only on first run / cheaper / new method; --force = treat as due
Sources: every source in the source table (config/deals_sources.toml) + cashback portal comparison + merchant prices + gift-card and card-offer registry; a failed source is only recorded as not queried.
Without --real in dev / dispatch sessions = dry-run (executor does not push, returns failed). Log: ~/.local/state/gideon/deals/buy.log.
Status notes, model material and DM text are Chinese by design (family-facing / Chinese prompt).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "services" / "deals_watch"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import live as LV  # live-search fetchers (forum tags / local community posts / web / deals mailbox / NAS raw text) and real fetch / search
import watch as W
from gideon.deals import buy as B
from gideon.deals import buyplan as BP
from gideon.deals import buytrack as T
from gideon.deals import live as L
from gideon.deals import portals as P
from gideon.deals import sources as S

CATEGORY = "deals"
SERVICE = "deals-buy"
TRACK_SERVICE = "deals-buy-track"
PER_SOURCE = {"kb": 8, "methods": 5, "forum": 3, "zsxq": 3, "wechat": 3, "hotmail": 3, "rfd": 3, "web": 6, "prices": 6}
MODEL_MARGIN_S = 120          # time kept between the model returning and the push
MODEL_TRY_MIN_S = 60
MODEL_LATER_S = 150           # time each earlier tier leaves for every later tier
MODEL_RESERVE_TIERS = 2       # reserve for at most this many later tiers (near month end the chain has 4; the last is a spare, do not starve local Qwen for it)
MODEL_TIER_TRIES = 2
MODEL_ATTEMPT_MAX_S = 300
PROMPT_MAX_BYTES = 120_000    # the Claude tier passes the prompt as a single command-line argument
WEB_QUERIES = 2


def _log(msg: str) -> None:
    p = B.log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {msg}\n")


# ---------------------------------------------------------------- material

def words_of(ask: B.Ask, cfg: B.Config) -> dict:
    """Search terms: full item name, item aliases (English as whole words), model numbers; gift-card / card-offer words."""
    p = cfg.product(ask.product)
    toks = [t for t in re.split(r"[\s/,,]+", ask.item.lower()) if t]
    aliases = list(p.aliases) or toks[:1]
    tags = [a for a in aliases if LV.TAG_RE.fullmatch(a)] or [t for t in toks if LV.TAG_RE.fullmatch(t) and not t.isdigit()]
    return {"item": ask.item, "aliases": aliases, "tokens": toks, "tags": tags[:2] + ["gift-card"]}     # forum tags: "pro" / "max" are too broad


def _word_in(a: str, t: str) -> bool:
    """English aliases match whole words, Chinese ones substrings."""
    if re.fullmatch(r"[a-z0-9 .+-]+", a):
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])", t))
    return a in t


def relevant(text: str, w: dict) -> bool:
    """Material mentions this item: the full item name (any whitespace), or an alias + every number of the model (asking iPhone 17 ⛔ accepts iPhone 16 posts)."""
    t = " ".join((text or "").lower().split())
    item = " ".join(w["item"].lower().split())
    if item and item in t:
        return True
    nums = [x for x in w["tokens"] if x.isdigit()]
    return any(_word_in(a, t) for a in w["aliases"]) and all(re.search(r"(?<!\d)" + n + r"(?!\d)", t) for n in nums)


ACCESSORY_RE = re.compile(r"(?i)\b(?:case|cover|protector|charger|cable|adapter|skin|mount|stand|holder|glass|band|strap|wallet|sleeve|"
                          r"dock|stylus|film|lens)\b|保护壳|手机壳|贴膜|充电器|数据线")
CFG_ALIASES: dict = {}                                  # item id -> aliases (filled from the registry during gather)
TIER_WORDS = {"pro", "max", "plus", "mini", "ultra", "air", "e", "se", "lite", "fe"}


def same_model(name: str, ask: B.Ask) -> bool:
    """Merchant title is exactly the asked model (⛔ 17 Pro when asking 17 Pro Max, ⛔ cases / screen protectors): every word of the item name appears as a whole word,
    no extra tier words (Pro / Max / Plus / mini…) and no accessory words."""
    toks = [x for x in re.split(r"[^a-z0-9]+", ask.item.lower()) if x]
    have = [x for x in re.split(r"[^a-z0-9]+", name.lower()) if x]
    if not toks or ACCESSORY_RE.search(name) or not all(x in have for x in toks):
        return False
    latin = [a for a in (CFG_ALIASES.get(ask.product) or ()) if re.fullmatch(r"[a-z0-9 ]+", a)]
    if latin and not any(all(w in have for w in a.split()) for a in latin):
        return False
    return not ((set(have) & TIER_WORDS) - set(toks))


MONTHLY_RE = re.compile(r"(?i)monthly|financing|per month|/mo\b|\b(?:rogers|bell|telus|freedom|fido|koodo|virgin)\b")
GIFT_RE = re.compile(r"(?i)gift\s*cards?|礼品卡|礼卡|\bgc\b|pc optimum|zift|one4all|anycard|ultimate")


class Mats:
    def __init__(self):
        self.items: list[BP.Material] = []

    def add(self, source: str, title: str, text: str, url: str, when: str = "", kind: str = "lead", data: dict | None = None) -> BP.Material:
        m = BP.Material(len(self.items) + 1, source, " ".join((title or "").split())[:120], (text or "").strip(), url or "", when or "",
                        kind, dict(data or {}))
        self.items.append(m)
        return m


def g_prices(ask: B.Ask, cfg: B.Config, mats: Mats, *, fetch, now: datetime) -> dict:
    srcs = [s for s in cfg.price_sources if s.get("country") == ask.country]
    on = [s for s in srcs if s.get("status") == "connected"]
    if not on:
        return {"status": "pending", "why": "这国还没接商家价"}
    got, errs = 0, []
    for s in on:
        q = " ".join(x for x in (ask.item, ask.spec) if x)
        try:
            raw = fetch(str(s["url"]).format(q=quote(q)))
            d = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except Exception as e:  # unreadable / not JSON: only this source counts as not queried
            errs.append(f"{s['name']}:{type(e).__name__}")
            continue
        rows = []
        for p in (d.get("products") or []) if isinstance(d, dict) else []:
            name = str(p.get("name") or "")
            low = name.lower()
            if not same_model(name, ask) or (ask.spec and ask.spec.lower().replace(" ", "") not in low.replace(" ", "")):
                continue
            sale, reg = BP.number(p.get("salePrice")), BP.number(p.get("regularPrice"))
            end_ms = p.get("saleEndDate")
            if isinstance(end_ms, (int, float)) and end_ms > 0 and end_ms / 1000 < now.timestamp():
                sale = reg                                  # sale ended: use the regular price (⛔ report an expired sale as current)
            if not sale:
                continue
            monthly = bool(MONTHLY_RE.search(name))          # carrier financing (e.g. "Rogers … Monthly Financing" $53 is a monthly payment)
            cond = "运营商分期,价格是月供" if monthly else "开箱" if "open box" in low else "翻新" if "refurbished" in low else "新机"
            if p.get("isMarketplace"):
                cond += "(第三方卖家)"
            rows.append((monthly, cond != "新机", sale, name, reg, cond, str(p.get("productUrl") or ""), p.get("saleEndDate")))
        rows.sort()
        for monthly, _, sale, name, reg, cond, url, end in rows[:PER_SOURCE["prices"]]:
            text = (f"{s['name']} · {name}:原价 ${reg or sale:,.2f},现价 ${sale:,.2f}({cond})"
                    + (f",特价到 {datetime.fromtimestamp(int(end) / 1000, timezone.utc):%Y-%m-%d}" if isinstance(end, (int, float)) and end > 0 else ""))
            merchant = "Best Buy 加拿大站" if s.get("id") == "bestbuy-ca" else s["name"]
            # monthly prices are leads only (⛔ treat as a one-off price in the fallback path / ranking)
            mats.add("prices", name, text, str(s.get("product_base") or "") + url, now.isoformat(), "lead" if monthly else "price",
                     {"merchant": merchant, "domain": "bestbuy.ca" if s.get("id") == "bestbuy-ca" else "", "amount": sale,
                      "regular": reg, "name": name, "cond": cond, "monthly": monthly})
            got += 1
    if errs and not got:
        return {"status": "failed", "why": "这次没读成", "detail": ";".join(errs)[:200]}
    return {"status": "ok", "note": f"{got} 个在卖" if got else "没找到在卖的这款"}


def g_portals(ask: B.Ask, cfg: B.Config, mats: Mats, *, reg, now: datetime, fetch_portal=None, cache=None) -> dict:
    domains = list(cfg.product(ask.product).merchants.get(ask.country) or ())
    if not domains:
        return {"status": "pending", "why": "这国没有登记的候选商家"}
    n, read = 0, 0
    for dom in domains:                                 # one merchant at a time (compare only honours the first two domains in a question)
        cmp_ = P.compare(dom, reg, now=now, fetch=fetch_portal, cache=cache, live=True)
        for t in cmp_.get("targets") or []:
            rows = [r for r in t.get("rows") or [] if r.get("state") in ("ok", "none") and not r.get("aggregate")]
            read += bool(rows)
            for r in rows:
                if r.get("state") != "ok" or not r.get("pct"):
                    continue
                pays = "现金" if r.get("pays") == "cash" else f"积分({r.get('points')},{r.get('valuation')})"
                gen = None if r.get("upto") else r.get("pct")
                text = (f"{r['name']}:{t['name']}({t['domain']})" + (f"通用返 {gen:g}%" if gen is not None else "没写通用费率")
                        + (f",最高 {r['pct']:g}%(只限 {'、'.join(r.get('cats_top') or [])} 等品类)" if r.get("upto") or (gen is not None and r["pct"] != gen) else "")
                        + pays + (f";原文:{r.get('rate')}" if r.get("rate") else "") + (f";不返:{r['excluded'][:200]}" if r.get("excluded") else ""))
                if r.get("new_user"):
                    text += ";只给新用户"
                # general = the base rate when it is not an "up to X%" (⛔ use the lowest category tier as the general rate)
                mats.add("portals", f"{r['name']} · {t['name']}", text, r.get("url") or "", r.get("fetched_at") or now.isoformat(), "rate",
                         {"portal": r["name"], "domain": t["domain"], "merchant": t["name"], "pct": r["pct"],
                          "general": None if r.get("upto") else r["pct"], "upto": bool(r.get("upto")), "new_user": bool(r.get("new_user")),
                          "pays": r.get("pays"), "excluded": r.get("excluded") or ""})
                n += 1
    if not read:
        return {"status": "failed", "why": "门户这次都没读成"}
    return {"status": "ok", "note": f"{read} 家商家读到 {n} 个费率"}


def g_registry(ask: B.Ask, cfg: B.Config, mats: Mats, *, now: datetime) -> dict:
    n = 0
    stale = timedelta(days=cfg.stale_days)
    for r in cfg.tax_rates:
        if r.get("country") == ask.country and r.get("region") == cfg.tax.get("home_region"):
            mats.add("registry", f"{r['label']}", f"税率 {float(r['rate']) * 100:g}%:{r['label']}", str(r["source"]), str(r.get("checked") or ""),
                     "registry")
            n += 1
    for g in cfg.giftcards:
        if g.get("country") != ask.country:
            continue
        old = _old(g.get("checked"), now, stale)
        text = (f"{g['name']}:{g.get('use', '')}。在哪买:{g.get('bought_at', '')}。风险:{g.get('risks', '')}"
                + (f"。确认能换:{'、'.join(g['swap'])}" if g.get("swap") else "")
                + (f"。已知可换列表里没看到:{'、'.join(g['not_seen'])}(不等于一定不能换)" if g.get("not_seen") else "")
                + ("(登记的时间久了,待复核)" if old else ""))
        mats.add("registry", g["name"], text, g["sources"][0], str(g.get("checked") or ""), "registry", {"giftcard": g["id"]})
        n += 1
    for c in cfg.card_offers:
        if c.get("country") != ask.country:
            continue
        mats.add("registry", c["name"], f"{c['name']}:我读不到(要登录)。去哪看:{c['where']}。{c.get('note', '')}", c["sources"][0],
                 str(c.get("checked") or ""), "registry", {"card_offer": c["id"]})
        n += 1
    return {"status": "ok", "note": f"{n} 条"}


def _old(checked, now: datetime, stale: timedelta) -> bool:
    try:
        return now - datetime.fromisoformat(str(checked)).replace(tzinfo=timezone.utc) > stale
    except ValueError:
        return True


def _first_http(sources) -> str:
    return next((str(s.get("url")) for s in sources or [] if str(s.get("url") or "").startswith("https://")), "")


def g_kb(ask: B.Ask, cfg: B.Config, mats: Mats, *, kb, now: datetime) -> dict:
    if kb is None:
        return {"status": "failed", "why": "这次没连上库"}
    w = words_of(ask, cfg)
    nodes = list(cfg.product(ask.product).kb_nodes) + ["card-bonus"]
    seen, n = set(), 0
    for node in nodes:
        r = kb.search(node=node, query=ask.item if node != "card-bonus" else "", now=now)
        for v in r.get("offers") or []:
            if v["ref"] in seen or (v.get("regions") and ask.country not in v["regions"]) or v.get("not_started"):
                continue                                    # not started yet ⛔ counted in today's net price
            blob = f"{v.get('title', '')} {v.get('reward', '')} {v.get('conditions', '')}"
            if node != "card-bonus" and not (relevant(blob, w) or GIFT_RE.search(blob) or node.startswith("cashback")):
                continue
            seen.add(v["ref"])
            text = (f"〔{v['ref']}〕{v.get('title', '')}:{v.get('reward', '')}。条件:{v.get('conditions', '') or '没写'}。"
                    f"{v.get('status_note', '')}")
            mats.add("kb-offer", f"{v['ref']} {v.get('title', '')}", text, _first_http(v.get("sources")), str(v.get("seen_day") or ""), "lead",
                     {"offer": v["ref"]})
            n += 1
            if n >= PER_SOURCE["kb"]:
                break
    return {"status": "ok", "note": f"{n} 条有效的相关条目" if n else "没有相关的有效条目"}


def g_methods(ask: B.Ask, cfg: B.Config, mats: Mats, *, mkb, now: datetime) -> dict:
    if mkb is None:
        return {"status": "failed", "why": "这次没连上库"}
    n = 0
    for node in ("gift-card", "ms"):
        r = mkb.search(node=node, query="", now=now)
        k = 0
        for v in r.get("methods") or []:
            if v.get("regions") and ask.country not in v["regions"]:
                continue
            k += 1
            if k > 3:                                       # at most 3 per topic (otherwise gift cards fill up and MS is never queried)
                break
            text = (f"〔{v['ref']}〕{v.get('title', '')}:{v.get('content', '')} 效果:{v.get('reward', '')} 条件:{v.get('conditions', '')}"
                    f" 风险:{v.get('risks', '') or '没记'}。{v.get('status_reason', '')}")
            mats.add("kb-method", f"{v['ref']} {v.get('title', '')}", text, _first_http(v.get("sources")), str(v.get("status_day") or ""))
            n += 1
    return {"status": "ok", "note": f"{n} 个能用的玩法" if n else "没有能用的相关玩法"}


#: Private sources (mailbox / paid community / group chat): strip email / link / phone / numbers from title and body before the model (answer._private; the cloud tier's scrub_for_cloud
#: only covers credential formats). Links never enter the prompt (material_block only gives title and body).
PRIVATE_SOURCES = ("hotmail", "zsxq-meika101", "wechat")
#: Standalone long numbers such as verification codes / order ids (numbers with $ or a decimal point are prices and stay)
CODE_RE = re.compile(r"(?<![\d$.,])\d{5,}(?![\d.,])")


def _scrub_private(s: str) -> str:
    return CODE_RE.sub("<号码>", LV.A._private(s))


def _add_leads(items: list[dict], source: str, w: dict, mats: Mats, cap: int, *, gift: bool = True) -> int:
    n = 0
    for it in items:
        blob = f"{it.get('title', '')}\n{it.get('text') or it.get('excerpt') or ''}"
        if not (relevant(blob, w) or (gift and GIFT_RE.search(blob))):
            continue
        when = it.get("published")
        title, text = it.get("title") or "", (it.get("text") or it.get("excerpt") or "")[:BP.MATERIAL_ONE_MAX]
        if source in PRIVATE_SOURCES or source.startswith("zsxq"):
            title, text = _scrub_private(title), _scrub_private(text)
        title, text = BP.CITE_RE.sub(r"[\1]", title), BP.CITE_RE.sub(r"[\1]", text)
        mats.add(source, title, text, it.get("link") or "", when.isoformat() if isinstance(when, datetime) else str(when or ""))
        n += 1
        if n >= cap:
            break
    return n


def gather(ask: B.Ask, cfg: B.Config, tbl: S.Table, *, kb, mkb, reg, fetch, search, load_star, mails, raw, now: datetime,
           fetch_portal=None, portal_cache=None, feed_url: str = "", sleep=time.sleep, log=_log) -> tuple[list[BP.Material], dict]:
    """Query each source -> (material, {source id: result}). Core material (merchant price / cashback / registry / KB) first (the prompt is filled in order)."""
    mats, res = Mats(), {}
    w = words_of(ask, cfg)
    CFG_ALIASES.update({pr.id: pr.aliases for pr in cfg.products})

    def run(sid: str, fn):
        try:
            res[sid] = fn()
        except Exception as e:  # a bug in one source ⛔ takes down the others
            log(f"source {sid} raised while querying {type(e).__name__}: {str(e)[:160]}")
            res[sid] = {"status": "failed", "why": "这次没查成", "detail": type(e).__name__}

    run("prices", lambda: g_prices(ask, cfg, mats, fetch=fetch, now=now))
    run("portals", lambda: g_portals(ask, cfg, mats, reg=reg, now=now, fetch_portal=fetch_portal, cache=portal_cache))
    run("registry", lambda: g_registry(ask, cfg, mats, now=now))
    for s in tbl.sources:
        if not s.connected:
            res[s.id] = {"status": "pending", "why": s.why}
            continue
        if s.searcher == "kb":
            run(s.id, lambda: g_kb(ask, cfg, mats, kb=kb, now=now))
        elif s.searcher == "methods":
            run(s.id, lambda: g_methods(ask, cfg, mats, mkb=mkb, now=now))
        elif s.searcher == "forum":
            def forum():
                items, st = LV.forum(w["tags"], [], fetch=fetch, sleep=sleep, log=log)
                st = LV._forum_result(st)
                if st.get("status") == "ok":
                    st["note"] = f"{st.get('note', '')},{_add_leads(items, s.id, w, mats, PER_SOURCE['forum'])} 帖相关"
                return st
            run(s.id, forum)
        elif s.searcher == "zsxq":
            def star():
                items, st = LV.star(lambda: load_star(s.id), now)
                if st.get("status") == "ok":
                    st["note"] = f"{st.get('note', '')},{_add_leads(items, s.id, w, mats, PER_SOURCE['zsxq'])} 帖相关"
                return st
            run(s.id, star)
        elif s.searcher == "hotmail":
            def mail():
                items, st = LV.hotmail(mails, now)
                if st.get("status") == "ok":
                    st["note"] = f"{st.get('note', '')},{_add_leads(items, s.id, w, mats, PER_SOURCE['hotmail'], gift=False)} 封相关"
                return st
            run(s.id, mail)
        elif s.searcher in ("wechat", "rfd"):
            def rawsrc(kind=s.searcher, sid=s.id):
                items, st = LV.raw_items(raw, kind, now, fetch=fetch, feed_url=feed_url)
                if st.get("status") == "ok":
                    st["note"] = f"{st.get('note', '')},{_add_leads(items, sid, w, mats, PER_SOURCE[kind])} 条相关"
                return st
            run(s.id, rawsrc)
        elif s.searcher == "web":
            def web():
                qs = [f"{ask.item} {ask.spec} {cfg.country_names[ask.country]} price deal".strip(),
                      f"{ask.item} gift card discount {('Canada' if ask.country == 'CA' else 'USA' if ask.country == 'US' else 'China')}"][:WEB_QUERIES]
                n, sts = 0, []
                for q in qs:
                    items, st = LV.web(L._scrub(q), search=search, log=log)
                    sts.append(st)
                    n += _add_leads(items, s.id, w, mats, PER_SOURCE["web"] - n)
                ok = [x for x in sts if x.get("status") == "ok"]
                if not ok:
                    return LV._web_result(sts[-1]) if sts else {"status": "skipped", "why": "没有检索词"}
                return {"status": "ok", "note": f"{len(ok)} 次搜索,{n} 条相关" + (",有一次没连上" if len(ok) < len(sts) else "")}
            run(s.id, web)
        else:
            res[s.id] = {"status": "failed", "why": "查法还没写"}
    return mats.items, res


# ---------------------------------------------------------------- model (local first)

# Retry note appended to the Chinese prompt.
def _retry_note(text: str, why: str) -> str:
    at = text.rfind("\n只输出一个 JSON 对象")
    note = f"\n上一次交回的不合格:{why}。改好再交。\n"
    return text[:at] + note + text[at:] if at >= 0 else text + note


def make_agent(deadline: datetime, *, run_agent_fn=None, clock=lambda: datetime.now(timezone.utc), log=_log):
    """-> agent(prompt, check) -> (validated data | None, info). Tries runner.CHAIN tier by tier in active_chain order (local Qwen first; design decision: local whenever possible),
    each result must pass check (`buyplan.check`); the rejection reason is written into the prompt and the same tier retries (MODEL_TIER_TRIES), then escalates; a tier with no result escalates immediately.
    Deadline: until deadline, each earlier tier leaves MODEL_LATER_S for every later tier. Cloud-tier prompts go through scrub_for_cloud; tools=none (code fetches and numbers the material)."""
    def agent(prompt: str, check):
        nonlocal run_agent_fn
        from gideon.agents.high import scrub_for_cloud
        from gideon.agents.runner import CHAIN, AgentTask, active_chain
        if run_agent_fn is None:
            from gideon.agents.runner import run_agent as run_agent_fn
        notes, text0 = [], prompt
        chain = active_chain(CHAIN)                 # current order (agy included; near month end claude before agy)
        for i, name in enumerate(chain):
            text = text0 if name == "qwen" else scrub_for_cloud(text0)
            for k in range(MODEL_TIER_TRIES):
                left = int((deadline - clock()).total_seconds() - MODEL_LATER_S * min(len(chain) - 1 - i, MODEL_RESERVE_TIERS))
                if left < MODEL_TRY_MIN_S:
                    notes.append(f"{name}: only {max(left, 0)}s left, not called")
                    break
                if name == "claude" and len(text.encode()) > PROMPT_MAX_BYTES:
                    notes.append(f"{name}: prompt too long, not called")
                    break
                task = AgentTask(name="deals-buy", prompt=text, expect="json", required_keys=BP.KEYS, tools="none",
                                 timeout_sec=min(left, MODEL_ATTEMPT_MAX_S), priority="background", tier="review", max_claude_attempts=2)
                r = run_agent_fn(task, chain=(name,))
                st = r.attempts[-1].status if r.attempts else ""
                if r.ok:
                    why = check(r.data)
                    if not why:
                        return r.data, f"{name}" + (f" (attempt {k + 1})" if k else "")
                elif st == "invalid_output":
                    why = f"要一个 JSON 对象,键:{'、'.join(BP.KEYS)}"
                else:
                    notes.append(f"{name}:{r.summary()}"[:160])
                    break
                notes.append(f"{name}: rejected ({why})"[:200])
                text = _retry_note(text, why if name == "qwen" else scrub_for_cloud(why))
        log(f"model synthesis failed: {';'.join(notes)}")
        return None, "模型没交回合格的叠加方案"
    return agent


# ---------------------------------------------------------------- one pricing run (shared by jobs / tracking)

def tax_of(ask: B.Ask, cfg: B.Config) -> dict:
    if ask.country == "CA":
        r = next((x for x in cfg.tax_rates if x.get("country") == "CA" and x.get("region") == cfg.tax.get("home_region")), None)
        if r:
            return {"rate": float(r["rate"]), "label": f"按 {r['label']} 算税"}
    note = cfg.tax.get(f"note_{ask.country}") or "没算税"
    return {"rate": 0.0, "label": note}


def vals_of(reg) -> dict:
    return {k: {"name": p.name, "cents": p.cents} for k, p in reg.points.items()}


def plan_for(ask: B.Ask, cfg: B.Config, deps: dict, *, now: datetime, deadline: datetime, log=_log) -> tuple[dict, list, dict, S.Table]:
    """Query -> model -> check -> price -> (plan, material, per-source results, source table)."""
    tbl = LV.table()
    reg = deps["reg"]
    mats, res = gather(ask, cfg, tbl, kb=deps.get("kb"), mkb=deps.get("mkb"), reg=reg, fetch=deps["fetch"], search=deps["search"],
                       load_star=deps["load_star"], mails=deps["mails"], raw=deps.get("raw"), now=now,
                       fetch_portal=deps.get("fetch_portal"), portal_cache=deps.get("portal_cache"), feed_url=str(deps.get("feed_url") or ""),
                       sleep=deps.get("sleep", time.sleep), log=log)
    tax, vals = tax_of(ask, cfg), vals_of(reg)
    agent = deps.get("agent")
    data, why = None, "这次没调模型"
    if agent is not None and mats:
        from gideon.deals import jargon as J
        try:
            jb = J.block("\n".join(m.blob() for m in mats))
        except (OSError, ValueError):
            jb = ""
        pr = BP.prompt(B.label(ask, cfg), cfg.country_names[ask.country], mats, vals, tax, now, jargon=jb, wallet=cfg.wallet,
                       budget=ask.budget, channels=ask.channels)
        data, why = agent(pr, lambda d: BP.check(d, mats, vals, ask.country))
    if data is not None:
        plan = BP.make_plan(data, mats, country=ask.country, tax_rate=tax["rate"], vals=vals)
    else:
        plan = BP.fallback_plan(mats, country=ask.country, tax_rate=tax["rate"], vals=vals, why=why, channels=ask.channels)
    plan["tax"] = tax
    return plan, mats, res, tbl


def compose(ask: B.Ask, cfg: B.Config, plan: dict, mats: list, res: dict, tbl: S.Table, *, now: datetime, track: str = "") -> tuple[str, str | None]:
    """-> (DM body, exit-check problem | None)."""
    extra = {str(x["id"]): str(x["name"]) for x in cfg.extra_sources}
    p = cfg.product(ask.product)
    track_line = (f"追踪用:商品 {ask.item};国家 {cfg.country_names[ask.country]};{p.spec_label or '规格'} {ask.spec or '不限'};"
                  f"预算 {ask.budget or '不限'};渠道 {'、'.join(ask.channels) or '不限'}。想每天 / 每周盯着回「每天帮我盯」,"
                  f"不要了随时说「取消 {ask.item} 那个追踪」")
    defaults = [x for x, v in (("预算", ask.budget), ("渠道", "、".join(ask.channels))) if v == "不限"]
    note = (f"{'、'.join(defaults)}按不限算" if defaults else "") + ("" if cfg.wallet else ("、" if defaults else "") + "不知道你手上有哪些卡,按「如果你有」写")
    offers = [o for o in cfg.card_offers if o.get("country") == ask.country]
    text = BP.render(label=B.label(ask, cfg), item=ask.item, country=ask.country, plan=plan, mats=mats, table=tbl, results=res,
                     extra_names=extra, tax=plan.get("tax") or {}, vals=vals_of(P.load()), now=now, card_offers=offers,
                     track_line=track_line, note=note, track=track)
    return text, BP.problem(text, plan, mats, tbl, res, extra)


# ---------------------------------------------------------------- write back to KB (adopted public web material -> deals_raw, stored by the extraction pipeline)

#: Only write back "web search" material (other sources have their own ingestion path); merchant price pages are not methods (they were once written back by mistake)
WRITEBACK_SOURCES = ("web",)


def write_back(raw, plan: dict, mats: list, *, now: datetime, job: str, log=_log) -> int:
    """Web material cited as a stacking method (not the price layer) in the adopted path -> deals_raw (source buy-web); the extraction pipeline checks provenance and stores offers."""
    if raw is None:
        return 0
    used = {n for p in plan.get("paths") or [] for r in p["rows"] if r["kind"] != "base" for n in r["ref"]}
    n = 0
    for m in mats:
        if m.n not in used or m.source not in WRITEBACK_SOURCES or not m.url.startswith("https://"):
            continue
        key = "buy:" + hashlib.sha256(m.url.encode()).hexdigest()[:24]
        try:
            _, new = raw.add(source_id="buy-web", kind="web", item_key=key, url=m.url, title=m.title, body=m.text,
                             meta={"entry": {"title": m.title, "text": m.text, "author": ""}, "via": "deals-buy", "job": job},
                             posted_at=None, fetched_at=now)
            n += int(bool(new))
        except Exception as e:  # write-back is incidental: on failure only log, ⛔ affect the DM
            log(f"write-back of {m.url[:80]} failed: {type(e).__name__}: {str(e)[:120]}")
    return n


# ---------------------------------------------------------------- job

def run_job(store: L.Store, job: str, deps: dict, *, push, clock=lambda: datetime.now(timezone.utc), log=_log) -> int:
    now = clock()
    rec = L.claim(store, job, now, os.getpid())
    if rec is None:
        log(f"{job}: cannot claim (missing / not running / already claimed), not running")
        return 1
    cfg = B.load()
    ask = B.ask_from(rec["ask"])
    deadline = L._ts(rec["claimed_at"]) + timedelta(seconds=L.RUNNING_MAX_S - MODEL_MARGIN_S)
    deps = {**deps, "agent": deps.get("agent_factory", lambda d: None)(deadline)}
    try:
        plan, mats, res, tbl = plan_for(ask, cfg, deps, now=now, deadline=deadline, log=log)
        text, why = compose(ask, cfg, plan, mats, res, tbl, now=clock())
        if why and not plan.get("degraded"):
            log(f"{job}: synthesized version failed the exit check ({why}), sending the fallback path")
            tax = plan.get("tax") or tax_of(ask, cfg)
            plan = BP.fallback_plan(mats, country=ask.country, tax_rate=tax["rate"], vals=vals_of(deps["reg"]), why="整理版没过核对",
                                    channels=ask.channels)
            plan["tax"] = tax
            text, why = compose(ask, cfg, plan, mats, res, tbl, now=clock())
    except Exception as e:  # unexpected error: DM as not queried (⛔ stay stuck in running)
        log(f"{job}: error while querying {type(e).__name__}: {str(e)[:200]}")
        plan, res, why = {"paths": [], "degraded": True, "why": "这次没查成"}, {}, None
        text = (f"结论:「{B.label(ask, cfg)}」这次没查成\n发生了什么:查的时候出了错,我没给半截结果\n"
                "要你做什么:过十几分钟再问我一次")
        mats = []
    summ = BP.summary(plan)
    up = L.begin_push(store, job, os.getpid(), clock(), {"plan": summ, "results": res, "exit_problem": why or ""})
    if up is None:
        log(f"{job}: pre-push check failed (timeout / not claimed by me), not pushing")
        return 1
    try:
        st = push(f"撸毛:{B.label(ask, cfg)} 最便宜路径", text, f"deals-buy-{job}", evidence=f"deals-buy:{job}")
    except Exception as e:  # push raised = outcome unknown, ⛔ push again
        log(f"{job}: push raised {type(e).__name__}, recorded as unknown")
        st = "unknown"
    with store.lock():
        r = store.load(job) or up
        r.update(status="done" if summ.get("best") and not why else "failed", push=st, finished_at=clock().isoformat())
        store.save(r)
    if st in ("succeeded", "unknown"):
        n = write_back(deps.get("raw"), plan, mats, now=clock(), job=job, log=log)
        if n:
            log(f"{job}: wrote {n} web materials to deals_raw (extraction pipeline will ingest)")
    log(f"{job}: push {st}; cheapest {summ.get('best')}")
    return 0


# ---------------------------------------------------------------- scheduled tracking

def track_due(tstore: T.Store, deps: dict, *, push, clock=lambda: datetime.now(timezone.utc), force: str = "", log=_log) -> dict:
    """Recompute due subscriptions and push by the rules. Previous run not finished (lock not acquired) -> skip this run."""
    cfg = B.load()
    out = {"ran": [], "pushed": [], "skipped": [], "expired": [], "stale": []}
    lk_path = tstore.path.with_name("buy-track-run.lock")
    lk_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lk_path, "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("tracking: previous run still in progress, skipping")
            out["skipped"].append("locked")
            return out
        now = clock()
        out["stale"] = T.stale_pending(tstore, now)
        for s in T.expire(tstore, now):
            out["expired"].append(s["id"])
            try:
                push(f"撸毛追踪〔{s['id']}〕到期", f"结论:追踪〔{s['id']}〕「{s['label']}」到 {s['until']} 到期,不再盯了\n"
                     "发生了什么:到了你设的到期日\n要你做什么:还想盯就跟我说「每天帮我盯」", f"deals-track-{s['id']}-expired",
                     evidence=f"deals-track:{s['id']}")
            except Exception as e:  # expiry notice is incidental
                log(f"tracking {s['id']} expiry notice not pushed: {type(e).__name__}")
        d = tstore.load()
        subs = T.due(d, now)
        if force:
            f = T.find(d, force)
            subs = [f] if f is not None and f.get("status") == "active" else []
        for s in subs[:int(cfg.track.get("per_run") or 2)]:
            ask = B.ask_from(s["ask"])
            start = clock()
            deadline = start + timedelta(seconds=int(cfg.track.get("sub_deadline_s") or 600) - MODEL_MARGIN_S)
            d2 = {**deps, "agent": deps.get("agent_factory", lambda x: None)(deadline)}
            try:
                plan, mats, res, tbl = plan_for(ask, cfg, d2, now=start, deadline=deadline, log=log)
                summ = BP.summary(plan)
            except Exception as e:  # one subscription failing does not block the others
                log(f"tracking {s['id']} error while querying {type(e).__name__}: {str(e)[:160]}")
                T.finish_run(tstore, s["id"], now=clock(), summ=None, pushed="none", note=f"查的时候出错 {type(e).__name__}", track_cfg=cfg.track)
                continue
            out["ran"].append(s["id"])
            go, why = T.should_push(s, summ, cfg.track)
            if not go:
                T.finish_run(tstore, s["id"], now=clock(), summ=summ, pushed="none", note=why, track_cfg=cfg.track)
                log(f"tracking {s['id']}: {why}, not pushing")
                continue
            text, bad = compose(ask, cfg, plan, mats, res, tbl, now=clock(), track=s["id"])
            if bad:                                     # check failed: switch to fallback and re-check; if still failing skip this run (retry in 1h), ⛔ push a body without sources
                log(f"tracking {s['id']}: body exit check {bad}, using the fallback path")
                tax = plan.get("tax") or tax_of(ask, cfg)
                fb = BP.fallback_plan(mats, country=ask.country, tax_rate=tax["rate"], vals=vals_of(deps["reg"]), why="整理版没过核对",
                                      channels=ask.channels)
                fb["tax"] = tax
                plan, summ = fb, BP.summary(fb)              # pushing the fallback: summary / push decision follow it (⛔ title says price drop while body is the fallback)
                go, why = T.should_push(s, summ, cfg.track)
                text, bad = compose(ask, cfg, fb, mats, res, tbl, now=clock(), track=s["id"])
                if bad or not go:
                    T.finish_run(tstore, s["id"], now=clock(), summ=summ if not bad else None, pushed="none",
                                 note=f"正文核不过:{bad}" if bad else why, track_cfg=cfg.track)
                    log(f"tracking {s['id']}: {'fallback also failed (' + bad + ')' if bad else why}, not pushing this run")
                    continue
            rid = f"deals-track-{s['id']}-{int(s.get('runs') or 0) + 1}"
            if T.begin_push(tstore, s["id"], rid, clock(), summ) is None:
                log(f"tracking {s['id']}: cancelled before push, not pushing")
                continue
            try:
                st = push(f"撸毛追踪〔{s['id']}〕{s['label']}:{why}", text, rid, evidence=f"deals-track:{s['id']}")
            except Exception as e:  # push raised = outcome unknown, ⛔ push again
                log(f"tracking {s['id']}: push raised {type(e).__name__}, recorded as unknown")
                st = "unknown"
            T.finish_run(tstore, s["id"], now=clock(), summ=summ, pushed=st, note=f"{why},推送 {st}", track_cfg=cfg.track)
            if st in ("succeeded", "unknown"):
                out["pushed"].append(s["id"])
                write_back(deps.get("raw"), plan, mats, now=clock(), job=rid, log=log)
            log(f"tracking {s['id']}: {why}, push {st}")
    return out


# ---------------------------------------------------------------- real dependencies

def _real_fetch_json(url: str) -> bytes:
    return W.fetch_real(url, W.load_config()["user_agent"])


def real_deps(*, model: bool) -> dict:
    from gideon.deals import kb as K
    from gideon.deals import portalread as PR
    ex = LV.real_extra(log=_log)
    try:
        kb = K.default_kb()
    except Exception as e:  # DB config broken: KB / method library / NAS raw text recorded as not queried
        _log("DB not connected: " + type(e).__name__)
        kb = None
    deps = {"kb": kb, "mkb": ex.get("mkb"), "raw": ex.get("raw"), "reg": P.load(), "fetch": _real_fetch_json, "search": LV._real_search,
            "load_star": LV._real_star, "mails": ex["load_mails"], "feed_url": ex.get("feed_url") or "",
            "portal_cache": PR.Cache(kb.pg, kb.schema) if kb is not None else None}
    if model:
        deps["agent_factory"] = lambda deadline: make_agent(deadline)
    return deps


def real_push(real: bool, service: str):
    def push(title: str, body: str, rid: str, *, evidence: str = "") -> str:
        from gideon import notifyclient
        return notifyclient.push(title, body, CATEGORY, rid, service=service, evidence=evidence, to=L.OWNER, real=real)
    return push


def main(argv: list[str] | None = None, *, deps: dict | None = None, push=None, store: L.Store | None = None,
         tstore: T.Store | None = None, clock=lambda: datetime.now(timezone.utc), out=print) -> int:
    ap = argparse.ArgumentParser(prog="buy", description="Deals expert - cheapest path (background job / scheduled tracking / operations)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--job")
    g.add_argument("--query")
    r.add_argument("--real", action="store_true")
    pk = sub.add_parser("peek")
    pk.add_argument("--query", required=True)
    pk.add_argument("--model", action="store_true")
    td = sub.add_parser("track-due")
    td.add_argument("--real", action="store_true")
    td.add_argument("--force", default="")
    a = ap.parse_args(argv)
    store = store or L.Store(B.state_root())
    if a.cmd == "track-due":
        return _track_cli(a, deps, push, tstore, clock, out)
    deps = deps if deps is not None else real_deps(model=(a.cmd == "run" or a.model))
    if a.cmd == "peek":
        cfg = B.load()
        ask = B.parse(a.query, cfg)
        if ask is None or [k for k, _ in B.missing(B.settle(ask), cfg) if k in ("country", "spec")]:
            out("question is incomplete (needs item + country + spec where applicable)")
            return 1
        ask = B.settle(ask)
        now = clock()
        dl = now + timedelta(seconds=L.RUNNING_MAX_S - MODEL_MARGIN_S)
        d2 = {**deps, "agent": deps.get("agent_factory", lambda x: None)(dl) if a.model else None}
        plan, mats, res, tbl = plan_for(ask, cfg, d2, now=now, deadline=dl)
        text, why = compose(ask, cfg, plan, mats, res, tbl, now=clock())
        out(text)
        out(f"\n---- exit check: {why or 'pass'}; {len(mats)} materials; per source: {json.dumps(res, ensure_ascii=False)[:1500]}")
        return 0
    push = push or real_push(a.real, SERVICE)
    if a.query:
        cfg = B.load()
        ask = B.parse(a.query, cfg)
        if ask is None or [k for k, _ in B.missing(B.settle(ask), cfg) if k in ("country", "spec")]:
            out("question is incomplete (needs item + country + spec where applicable)")
            return 1
        rec = B.new_record(B.settle(ask), actor=L.OWNER, now=clock(), mode="cli")
        with store.lock():
            if store.load(rec["job"]) is not None:          # same question run twice in the same second: ⛔ overwrite another record / claim
                out(f"job {rec['job']} already exists, retry in a second")
                return 1
            store.save(rec)
        job = rec["job"]
    else:
        job = a.job
    return run_job(store, job, deps, push=push, clock=clock)


def _track_cli(a, deps, push, tstore, clock, out) -> int:
    tstore = tstore or T.Store()
    try:
        tstore.load()
    except T.TrackError as e:
        out(f"tracking records corrupt, not running: {e}")
        try:
            from gideon import notifyclient
            notifyclient.push("撸毛追踪记录坏了", f"结论:撸毛「最便宜路径」追踪记录读不了,这轮没跑\n发生了什么:{e}\n要你做什么:不用做,我会修",
                              "deals.ops", f"deals-track-broken-{datetime.now(timezone.utc):%Y%m%d}", service=TRACK_SERVICE, real=a.real)
        except Exception:  # the alert is incidental; failing to push it does not block this run
            pass
        return 1
    deps = deps if deps is not None else real_deps(model=True)
    r = track_due(tstore, deps, push=push or real_push(a.real, TRACK_SERVICE), clock=clock, force=a.force)
    out(json.dumps(r, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
