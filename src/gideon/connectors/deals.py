# -*- coding: utf-8 -*-
"""deals.search: read-only deals knowledge-base lookup (design docs/design/deals-kb.md).

Catalog first (no node = locate nodes in the index from the question; node = that node / category) -> node summary ->
entries; offer = drill into one entry (detailed steps, field sources, references). Only statuses re-judged at read time are
returned: valid ones go to offers; expired / possibly broken / superseded ones go to inactive. The result carries `answer`
(code-built reply that passes the plain-language checks and the deals exit gate) and `rules` (what the exit gate checks).
DB unreachable / bad params = failed.

If the KB did not answer (no valid entry / valid entries don't mention the question's words) or the question asks "how to
do it now", and the owner is asking -> start a background live search (`deals.live.start`: dedup per question, query every
source in the deals source table, code DMs the owner when done). The result then carries `live`, and `answer` says it is
searching / has searched and names unconnected sources. The result also carries `sources` (source-table summary) and
`qtype` (question type). Whether the live search starts never affects this lookup's result.

Portal comparison: a question like "which cashback portal is highest for walmart.ca" (`portals.wanted`) skips the offer KB and
live search; each registered portal's page for that merchant is read (country by domain); the result carries `portal` (code
ranking) and `qtype = portal`; `answer` is built by `portals.render` and checked by `portals.problem`. Live reads only for
entry points where the owner asks directly; others use sufficiently fresh cached readings; an unreachable DB still allows
live reads (the cache is incidental).

BeforeEffectError texts are relayed to the owner by Elsa, so they stay Chinese by design; stderr logs are English.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone

from ..core.executor import BeforeEffectError
from ..deals import buy as B
from ..deals import catalog as C
from ..deals import gate as G
from ..deals import jargon as J
from ..deals import kb as K
from ..deals import live as L
from ..deals import manswer as MA
from ..deals import methods as M
from ..deals import owncard as OC
from ..deals import portalread as PR
from ..deals import portals as P
from ..deals import sources as S
from ..dev import backlogdb as BD
from ..timeutil import home_tz


def _live(query: str, res: dict, ctx, now, spawn, store) -> dict | None:
    """Start / recognise a live search; errors only warn and the reply says it did not start (never fail the lookup)."""
    actor, principal = str(getattr(ctx, "actor", "") or ""), str(getattr(ctx, "principal", "") or "")
    try:   # ctx.origin = the message the owner asked (attached by the Feishu bot): the result is posted back in that thread
        return L.start(query, res, actor=actor, principal=principal, now=now or datetime.now(timezone.utc), spawn=spawn, store=store,
                       reply_to=getattr(ctx, "origin", None))
    except Exception as e:  # live search is incidental: a broken state dir / lock must not break the lookup
        print(f"deals.search: live search failed to start ({type(e).__name__}: {str(e)[:120]})", file=sys.stderr)
        return L.error_view()


def _jargon(query: str) -> dict | None:
    """Slang meaning question -> (code-built answer + exit rules); not slang / table unreadable -> None (query the KB as
    usual, never fail). Unknown words are queued locally (no network: Elsa must be fast); the extraction pipeline resolves
    them each run."""
    try:
        res = J.answer(query)
    except (OSError, ValueError) as e:
        print(f"deals.search: slang table unreadable ({type(e).__name__}), treating as a normal deals question", file=sys.stderr)
        return None
    if res is not None:
        res["rules"] = J.RULES
    return res


def _portal_reg() -> P.Registry | None:
    """Portal registry; unreadable -> warn only (must not break offer-KB lookups) and query the KB as usual."""
    try:
        return P.load()
    except P.PortalError as e:
        print(f"deals.search: portal registry unreadable ({e})", file=sys.stderr)
        return None


def _portal(query: str, reg: P.Registry, ctx, kb: K.KB | None, now, fetch) -> dict:
    """Portal comparison branch: live reads / fresh cached readings -> code ranking -> code answer (checked by portals.problem)."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    actor, principal = str(getattr(ctx, "actor", "") or ""), str(getattr(ctx, "principal", "") or "")
    cache = PR.Cache(kb.pg, kb.schema) if kb is not None and getattr(kb, "pg", None) is not None else None
    cmp_ = P.compare(query, reg, now=now, fetch=fetch, cache=cache, live=P.live_ok(actor, principal))
    cmp_["answer"] = P.render(cmp_)                       # exit check / fallback answer use this copy (unchanged even if slimming trims text)
    res = {"qtype": "portal", "portal": cmp_, "today": now.astimezone(home_tz()).date().isoformat()}
    res["answer"] = G.render(res)
    res["rules"] = P.RULES
    from ..gateway.slim import TOOL_LIMIT
    return P.fit(res, TOOL_LIMIT - K.TOOL_WRAP_MARGIN)    # over the tool limit: trim condition text first (never drop the answer)


def _method_cat() -> M.MethodCatalog | None:
    try:
        return M.load()
    except M.MethodCatalogError as e:                    # broken method catalog only warns (must not break offer-KB lookups)
        print(f"deals.search: method catalog unreadable ({e})", file=sys.stderr)
        return None


def _wants_methods(query: str, node: str, method: str, mcat: M.MethodCatalog | None, orig: str = "") -> bool:
    """Query the method KB when: method = M<n>; node is a method-catalog node / topic; or the question is a method question
    (strong; weak = method word + channel name, yielding to the offer KB when the offer catalog locates it). query = the question with implications added (for locating), orig = the original question (for judging whether it asks about an offer:
    an implied "航空报销" ⛔ doesn't count as a method topic word, else a sign-up bonus question would be grabbed by the method KB)."""
    if method:
        return True
    if mcat is None:
        return False
    if node:
        return bool(mcat.resolve(node))
    how = mcat.match(query)
    if not how:
        return False
    try:
        cat = C.load()
    except C.CatalogError:
        return True
    if how == "weak":
        return not cat.route(query)
    # An offer question (offer word + located by the offer catalog) without an obvious method-topic keyword -> yield to
    # the offer KB (otherwise one unrelated method in a node would hide existing offers)
    o = orig or query
    if C.hits(o, cat.gate_keywords) and cat.route(o) and not mcat.keyword_hit(o):
        return False
    return True


def _methods(query: str, node: str, method: str, mcat: M.MethodCatalog, ctx, kb, mkb, now, spawn, store, *,
             route_q: str = "") -> dict | None:
    """Method-KB branch -> result; None when the located node has no methods and the offer catalog locates the question (query the offer KB instead).
    route_q = the question with implications added (`live.expand`), only for locating in the method catalog; question type / live search use the original."""
    try:
        mkb = mkb or getattr(ctx, "deals_mkb", None) or (M.MethodKB(kb.pg, kb.schema, mcat) if kb is not None else M.default_mkb())
    except M.MethodCatalogError as e:
        raise BeforeEffectError(f"方法目录读不了:{e}") from None
    if mkb is None:
        raise BeforeEffectError("没连上群晖 gideon 库(撸毛方法库在那里)")
    try:
        res = mkb.search(node=node, query=route_q or query, method=method, now=now)
    except K.KBError as e:
        raise BeforeEffectError(str(e)) from None
    except BD.SqlError as e:
        # Method table missing (migration 0028 not applied): question lookups fall through to the offer KB (otherwise a
        # question matching both would fail entirely); other DB errors are reported honestly (never disguised as "not recorded")
        missing = "does not exist" in str(e) or "不存在" in str(e)
        print(f"deals.search: method KB lookup failed ({type(e).__name__}: {str(e)[:120]})", file=sys.stderr)
        if method or node or not missing:
            raise BeforeEffectError("撸毛方法库没查成(表还没建或库出错)") from None
        return None
    except (BD.Unreachable, BD.UnknownOutcome) as e:
        raise BeforeEffectError(f"撸毛方法库没查成:{type(e).__name__}") from None
    if not method and not node and not res["methods"] and not res["methods_inactive"]:
        try:
            if C.load().route(query):
                return None
        except C.CatalogError:
            pass
    if query:
        res["qtype"] = S.qtype(query)
        valid = [v for v in res["methods"] if isinstance(v, dict)]
        if not method and (not valid or res["qtype"] == "method"):
            # Live search as usual: no valid method / a "how to now" question; live reads offers / inactive keys, so pass the method view
            live = _live(query, {**res, "offers": valid, "inactive": res["methods_inactive"]}, ctx, now, spawn, store)
            if live is not None:
                res["live"] = live
    sources = _sources()
    if sources is not None:
        res["sources"] = sources
    res["rules"] = G.RULES
    from ..gateway.slim import TOOL_LIMIT
    M.fit(res, TOOL_LIMIT - K.TOOL_WRAP_MARGIN - 2500)    # slim first, then build the answer (answer <= ~2500 chars; the gateway must not truncate answer / detail away)
    res["answer"] = MA.render(res)
    return res


def _buy_cfg() -> B.Config | None:
    """Buy registry; unreadable -> warn only (must not break offer-KB lookups) and treat as a normal deals question."""
    try:
        return B.load()
    except B.BuyError as e:
        print(f"deals.search: buy registry unreadable ({e})", file=sys.stderr)
        return None


def _buy(query: str, ctx, now, *, spawn, store: L.Store | None, cfg: B.Config) -> dict:
    """Buy branch: missing conditions -> code-built question; complete -> start the background job (same item + country + spec delivered within 6 hours returns the previous conclusion)."""
    actor, principal = str(getattr(ctx, "actor", "") or ""), str(getattr(ctx, "principal", "") or "")
    try:
        tbl = S.load()
    except S.SourceError as e:
        print(f"deals.search: deals source table unreadable ({e})", file=sys.stderr)
        tbl = None
    # pass the full sentence, as recognition used it (truncation could cut off the item and make the whole query throw)
    res = B.search(query, actor=actor, principal=principal, now=(now or datetime.now(timezone.utc)), spawn=spawn, store=store,
                   cfg=cfg, table=tbl)
    res["today"] = (now or datetime.now(timezone.utc)).astimezone(home_tz()).date().isoformat()
    return res


def search(params: dict, ctx, *, kb: K.KB | None = None, now=None, spawn=None, store: L.Store | None = None,
           fetch=None, mkb: M.MethodKB | None = None, buy_store: L.Store | None = None, buy_spawn=None) -> dict:
    node = str(params.get("node", "") or "").strip()
    raw_q = str(params.get("query", "") or "").strip()
    query = L.cut(raw_q)                                  # cut at a safe boundary (not [:200], which could leave half a number that live search wouldn't detect)
    offer = str(params.get("offer", "") or "").strip()
    method = str(params.get("method", "") or "").strip()
    if now is None and callable(getattr(ctx, "now", None)):
        now = ctx.now()                                   # executor clock (tests inject a fake)
    if raw_q and not node and not offer and not method:
        jr = _jargon(raw_q)
        if jr is not None:                                # slang meaning question: answer from the slang table, no KB lookup, no live search
            return jr
        reg = _portal_reg()
        if reg is None and P.ASK_RE.search(raw_q):        # explicit portal question but broken registry: say so honestly (never fall through to the offer KB and start a live search)
            raise BeforeEffectError("返利网登记表读不了,这次比不了价")
        # recognise on the uncut question (the portal phrase may be past char 200); comparison never leaves the host, so no scrub / cut needed
        if reg is not None and P.wanted(raw_q, reg):      # portal comparison: live reads even if the DB is unreachable
            query = raw_q[:500]
            try:
                kb = kb or getattr(ctx, "deals_kb", None) or K.default_kb()
            except Exception as e:  # broken DB config / catalog: the cache is incidental and must not break comparison
                print(f"deals.search: comparing without cache (DB unreachable: {type(e).__name__})", file=sys.stderr)
                kb = None
            return _portal(query, reg, ctx, kb, now, fetch)
        ti = B.track_intent(raw_q)
        if ti is not None:                                # create / cancel / list tracking: the lookup can't do it, so name the right tool
            return B.track_hint(ti)
        bcfg = _buy_cfg()
        if bcfg is not None and B.wanted(raw_q, bcfg):   # "want to buy X" cheapest path: ask for missing conditions, otherwise start the background job
            return _buy(raw_q, ctx, now, spawn=buy_spawn if buy_spawn is not None else spawn, store=buy_store, cfg=bcfg)
    if query and not offer and not method and OC.asks(query):
        return _owncard(query, ctx, kb, now, spawn, store)
    if not offer:
        mcat = _method_cat()
        # the method KB is located with the implication-expanded question (e.g. "<Biz Plat slang> Southwest" -> add "航空报销" so the card airline-credit category is recognized; the offer KB / live search use the original)
        mq = L.expand(query) if query and not node and not method else query
        if _wants_methods(mq, node, method, mcat, orig=query):
            if mcat is None:
                raise BeforeEffectError("方法目录读不了,这次查不了方法库")
            kb0 = kb or getattr(ctx, "deals_kb", None)
            res = _methods(query, node, method, mcat, ctx, kb0, mkb, now, spawn, store, route_q=mq)
            if res is not None:
                return res
    kb = kb or getattr(ctx, "deals_kb", None) or K.default_kb()
    if kb is None:
        raise BeforeEffectError("没连上群晖 gideon 库(撸毛知识库在那里)")
    try:
        res = kb.search(node=node, query=query, offer=offer, now=now)
    except K.KBError as e:
        raise BeforeEffectError(str(e)) from None
    except (BD.Unreachable, BD.SqlError, BD.UnknownOutcome) as e:      # read-only: unreachable / errors both mean not checked
        raise BeforeEffectError(f"撸毛知识库没查成:{type(e).__name__}") from None
    if query:
        res["qtype"] = S.qtype(query)                         # question type: method = how to do it now -> live sources first
    live = _live(query, res, ctx, now, spawn, store)          # drill-down / no question / KB answered: live.wanted declines
    if live is not None:
        res["live"] = live
    sources = _sources()
    if sources is not None:
        res["sources"] = sources                              # deals source table (Elsa reads it before answering; unconnected sources must be named)
    res["answer"] = G.render(res)
    res["rules"] = G.RULES
    from ..gateway.slim import TOOL_LIMIT
    return K.fit_pages(res, TOOL_LIMIT)       # fall back to the code summary if the model summary doesn't fit (never squeeze out offers / answer)


def _owncard(query: str, ctx, kb: K.KB | None, now, spawn, store) -> dict:
    """Spend task / progress of one's own opened card: search the whole sign-up bonus category (⛔ not the hotel node located by merchant name), keep only this card's entries
    (`owncard.narrow`; other cards / promos are only counted); this card's verified entry is drilled down with the threshold / deadline wording; no validity-verified entry in the KB -> start a live search."""
    kb = kb or getattr(ctx, "deals_kb", None) or K.default_kb()
    if kb is None:
        raise BeforeEffectError("没连上群晖 gideon 库(撸毛知识库在那里)")
    try:
        cat = getattr(kb, "cat", None) or C.load()
    except C.CatalogError as e:
        raise BeforeEffectError(f"撸毛目录读不了:{e}") from None
    node = OC.CATEGORY if cat.category(OC.CATEGORY) is not None else ""
    try:
        res = kb.search(node=node, query=query, now=now, content=True)     # the full card name often appears only in the body text
        OC.narrow(res, query, cat)
        if res["offers"]:                                 # replace the first (verified sorted first) with its drill-down view: threshold / deadline wording, source
            d = kb.search(offer=res["offers"][0]["ref"], now=now).get("detail")
            if isinstance(d, dict) and d.get("status") == res["offers"][0].get("status"):
                res["offers"][0] = {**res["offers"][0], **d}
    except K.KBError as e:
        raise BeforeEffectError(str(e)) from None
    except (BD.Unreachable, BD.SqlError, BD.UnknownOutcome) as e:
        raise BeforeEffectError(f"撸毛知识库没查成:{type(e).__name__}") from None
    res["qtype"] = S.qtype(query)
    live = _live(query, res, ctx, now, spawn, store)      # live.wanted decides via owncard.need_live
    if live is not None:
        res["live"] = live
    sources = _sources()
    if sources is not None:
        res["sources"] = sources
    res["answer"] = G.render(res)
    res["rules"] = G.RULES
    from ..gateway.slim import TOOL_LIMIT
    return K.fit_pages(res, TOOL_LIMIT)


def _sources() -> list[dict] | None:
    """Source-table summary; unreadable table only warns (never fails the lookup)."""
    try:
        return S.load().brief()
    except S.SourceError as e:
        print(f"deals.search: deals source table unreadable ({e})", file=sys.stderr)
        return None
