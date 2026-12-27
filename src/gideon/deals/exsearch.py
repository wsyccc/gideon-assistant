# -*- coding: utf-8 -*-
"""Deals extraction · search by source (design: docs/design/deals-extract-search.md; registry config/deals_extsearch.toml).

When extraction lacks conditions / reward / deadline: from the material context the model gives "merchant + promo name + country" queries, **each naming a source** (queries: [{source, q}]);
this module checks queries by code (source registered, merchant name present, country word completed) -> searches each source by its registered `how` -> pre-filters results
(title / summary must mention the merchant; official only accepts the merchant's own domain), then the model judges one by one whether it is the same thing (see judged in extract.check_fills).
Why: an abbreviation alone ("SB") finds abbreviation dictionaries and a short brand name finds an unrelated shop with the same word; keyword search without a sameness judgement isn't enough.

No networking: search / page reading / site search pages are all injected by the caller (services/deals_kb/ingest.py); replay tests use archived real pages.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import quote_plus

from . import catalog as C
from . import exread as E

QUERY_MIN_CHARS, QUERY_MAX_CHARS, QUERY_MAX_WORDS = 3, 120, 12
#: country / region already written in the query (adding again would duplicate)
COUNTRY_RE = re.compile(r"(?i)\b(?:canada|canadian|usa|u\.s\.|us|united states|america)\b|加拿大|美国|加卡|美卡")
COUNTRY_WORD = {"US": "US", "CA": "Canada", "CN": "", "any": ""}
MERCHANT_TAILS = {"canada", "ca", "usa", "us", "inc", "ltd", "corp", "co", "the"}
RUN_RE = re.compile(r"[a-z0-9][a-z0-9 &'.\-]*[a-z0-9]|[㐀-鿿]{2,}")


def merchant_terms(m: str) -> set[str]:
    """Merchant name -> words for relevance matching: the whole string + with region / company suffix removed (⛔ never split into words: "american" would match American Airlines)."""
    m = " ".join((m or "").lower().split())
    words = [w for w in m.split() if w not in MERCHANT_TAILS]
    out = {t for t in (m, " ".join(words)) if t}
    # mixed Chinese / English merchant names ("TradeUP 老虎证券(美国版)", "Rove Miles / Japan Airlines Mileage Bank"): split by script into continuous English / Chinese runs, one word each
    # (split only by script and punctuation, ⛔ never into words: "american" would match American Airlines)
    for run in RUN_RE.findall(m):
        run = " ".join(w for w in run.split() if w not in MERCHANT_TAILS).strip()
        if len(run) >= (2 if not run.isascii() else 3):
            out.add(run)
    return out


def terms_of(offers: list[dict], aliases=lambda node: ()) -> list[str]:
    """Merchant nouns of these offers + catalog node aliases (a search result must mention one of them)."""
    merch = [str(o.get("merchant") or "").lower() for o in offers if o.get("merchant")]
    return sorted({t for m in merch for t in merchant_terms(m)} | {str(a).lower() for o in offers for a in aliases(o.get("node") or "")})


def country_word(src: E.Source, offers: list[dict]) -> str:
    """Country word to add to the query: first the offer's regions (a single country is used: a Canadian promo searched on a US site still carries Canada);
    only without regions, the source's country (none for Chinese sources, CN)."""
    if src.country == "CN":                          # Chinese source (WeChat official accounts): the query is Chinese, no English country word
        return ""
    rg = {r for o in offers for r in (o.get("regions") or []) if r in COUNTRY_WORD}
    if len(rg) == 1:
        return COUNTRY_WORD[next(iter(rg))]
    return COUNTRY_WORD.get(src.country, "") if not rg else ""


# ---------------------------------------------------------------- queries: from the model -> checked by code

GENERIC = {"bonus", "promo", "offer", "offers", "gift", "card", "cards", "points", "miles", "terms", "deal", "deals", "reward", "rewards",
           "status", "member", "membership", "elite", "global", "hotel", "hotels", "travel", "credit", "bank", "account", "sign", "welcome",
           "canada", "canadian", "united", "states", "transfer", "campaign", "program", "loyalty"}
WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9&'.-]{3,}")


def names_merchant(q: str, terms: list[str], offers: list[dict]) -> bool:
    """The query must name the merchant: any merchant noun (terms) in the query is enough. When merchant names are purely Chinese (丽笙 -> the query naturally says Radisson / Club Avolta),
    the query can't contain them: instead accept "an English non-generic word of >= 4 letters in the query that appears in these offers' title / content / merchant" (from the materials, not the model's memory);
    ⛔ an abbreviation alone doesn't count (two letters "SB", even if in the materials). No merchant noun = not checked."""
    if not terms:
        return True
    if C.hits(q, terms):
        return True
    if any(t.isascii() for t in terms):                 # merchant name is English: must be carried as is, ⛔ no relaxing
        return False
    ground = " ".join(f"{o.get('merchant') or ''} {o.get('title') or ''} {o.get('content') or ''}" for o in offers).lower()
    return any(w.lower() not in GENERIC and re.search(r"(?<![a-z0-9])" + re.escape(w.lower()) + r"(?![a-z0-9])", ground)
               for w in WORD_RE.findall(q))

def plan(queries, reg: E.Registry, offers: list[dict], terms: list[str], scrub=lambda s: s) -> tuple[list[dict], list[str]]:
    """The model's queries -> (executable [{source, q}], reasons for the dropped ones).
    Criteria: an object, source registered, q 3-120 chars and <= 12 words after removing emails / links / long numbers, carries the offer's merchant name (any of terms, official source too),
    country word completed (added by source / offer region if missing), (source, q) deduped, at most reg.max_queries. ⛔ One bad entry doesn't reject the whole reply (only that entry is dropped)."""
    out, dropped, seen = [], [], set()
    for x in queries if isinstance(queries, list) else []:
        if len(out) >= reg.max_queries:
            dropped.append("too many queries, the rest dropped")
            break
        if not isinstance(x, dict) or not isinstance(x.get("q"), str):
            dropped.append("query is not a {source, q} object")
            continue
        src = reg.source(str(x.get("source") or ""))
        if src is None:
            dropped.append(f"source {x.get('source')!r} is not registered")
            continue
        q = " ".join(scrub(x["q"]).split())
        if not QUERY_MIN_CHARS <= len(q) <= QUERY_MAX_CHARS or len(q.split()) > QUERY_MAX_WORDS:
            dropped.append(f"{src.id}: bad query length \"{q[:30]}\"")
            continue
        if not names_merchant(q, terms, offers):
            dropped.append(f"{src.id}: query lacks the merchant name \"{q[:30]}\"")
            continue
        cw = country_word(src, offers)
        if cw and not COUNTRY_RE.search(q):
            q = f"{q} {cw}"
        key = (src.id, q.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append({"source": src.id, "q": q})
    return out, dropped


# ---------------------------------------------------------------- execution: one query -> result pages

def _page(url: str, title: str, text: str, kind: str, source: str, now) -> dict:
    return {"url": url, "title": " ".join(str(title or "").split())[:200], "text": text, "kind": kind, "source": source,
            "fetched_at": now().isoformat()}


def official_host(url: str, offers: list[dict]) -> bool:
    """Is this URL the merchant's own official site (merchantname.com / .ca, same old rule as ingest)."""
    labels = E.host_of(url).split(".")
    merch = [str(o.get("merchant") or "").lower() for o in offers if o.get("merchant")]
    return len(labels) >= 2 and labels[-1] in ("com", "ca") and any(m and labels[-2] == m.replace(" ", "") for m in merch)


def _host_ok(src: E.Source, url: str, offers: list[dict]) -> bool:
    """Does this URL's domain count for this source: official = the merchant's own domain; others = registered hosts."""
    if src.how == "official":
        return bool(official_host(url, offers))
    return E.host_of(url) in src.hosts


def run_query(item: dict, reg: E.Registry, offers: list[dict], terms: list[str], *, search, fetch_search_page, read_page,
              reads_left: list[int], seen: set, now=lambda: datetime.now(timezone.utc), log=print) -> tuple[list[dict], dict]:
    """One checked query -> (pages / summaries, record {source, q, hits, kept, error}). reads_left = [pages that may still be read] (shared across queries).
    A search / read error only fails this one (error recorded, ⛔ not raised to lose other queries' results)."""
    src = reg.source(item["source"])
    rec = {"source": src.id, "q": item["q"], "hits": 0, "kept": 0, "error": ""}
    pages: list[dict] = []
    cands: list[tuple[str, str, str]] = []                 # (title, link, summary)
    try:
        if src.how == "site":
            html = fetch_search_page(src.search_url.format(q=quote_plus(item["q"])))
            cands = [(t, u, "") for t, u in E.result_links(html, src.search_url, src.hosts, reg.max_hits * 3)]
        else:
            host = src.hosts[0] if src.hosts else ""
            res = search((f"site:{host} " if src.how in ("web", "mp") else "") + item["q"])
            for r in (res or {}).get("results") or []:
                u = E.clean_url(str((r or {}).get("url") or "").strip())
                if u:
                    cands.append((str(r.get("title") or ""), u, str(r.get("content") or "")))
    except Exception as e:  # site search / web search failed: only this one fails
        rec["error"] = f"{type(e).__name__}: {str(e)[:100]}"
        log(f"source search failed {src.id} \"{item['q']}\": {rec['error']}")
        return pages, rec
    rec["hits"] = len(cands)
    for title, url, snippet in cands:
        if rec["kept"] >= reg.max_hits:
            break
        if not url.startswith("https://") or url in seen:
            continue
        host = E.host_of(url)
        if src.how == "official":
            if not official_host(url, offers):
                continue
        elif host not in src.hosts:
            continue
        if src.how != "official" and terms and not C.hits(f"{title} {snippet}", terms):
            continue                                       # title / summary doesn't mention the merchant: drop (e.g. an unrelated shop with a similar name)
        seen.add(url)
        rec["kept"] += 1
        if reads_left[0] > 0 and (src.how in ("site", "official", "mp") or reg.reader_for(url)):
            reads_left[0] -= 1
            try:
                p = read_page(url)
            except Exception as e:  # one page read error only loses that page, ⛔ keep what other queries / pages got
                p = None
                rec["error"] = rec["error"] or f"read page {type(e).__name__}: {str(e)[:80]}"
                log(f"source page read failed {src.id} {url[:80]}: {rec['error']}")
            if p and p.get("text"):
                final = str(p.get("url") or url)
                if not _host_ok(src, final, offers):          # cross-site redirect: the text is another site's page, ⛔ never attributed to this source (official especially)
                    log(f"source page read redirected outside the source, dropped: {url[:60]} → {final[:60]}")
                    continue
                pages.append({**p, "source": src.id})
                continue
        if snippet.strip():
            pages.append(_page(url, title, " ".join(snippet.split()), "search", src.id, now))
    log(f"source search {src.id} \"{item['q']}\": {rec['hits']} results, kept {rec['kept']}, {len(pages)} materials")
    return pages, rec


def run(planned: list[dict], reg: E.Registry, offers: list[dict], terms: list[str], *, search, fetch_search_page, read_page,
        now=lambda: datetime.now(timezone.utc), log=print) -> tuple[list[dict], list[dict]]:
    """Run the checked queries one by one -> (pages / summaries, one record per query). Total pages read <= reg.max_reads."""
    pages, recs, seen, reads_left = [], [], set(), [reg.max_reads]
    for item in planned:
        got, rec = run_query(item, reg, offers, terms, search=search, fetch_search_page=fetch_search_page, read_page=read_page,
                             reads_left=reads_left, seen=seen, now=now, log=log)
        pages += got
        recs.append(rec)
    return pages, recs


def source_table(reg: E.Registry) -> str:
    """Source table for the first-pass prompt: per line id, plain name, country, one sentence on how it is searched."""
    c = {"US": "美国", "CA": "加拿大", "CN": "中文", "any": "不限国家"}
    return "\n".join(f"- {s.id}:{s.name}({c[s.country]})· {s.note}" for s in reg.sources)
