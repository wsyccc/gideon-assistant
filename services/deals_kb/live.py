# -*- coding: utf-8 -*-
"""Deals live search - background job (design: docs/design/deals-live.md, deals-answer.md).

When deals.search cannot answer from the KB / the question is "how to do it now" -> `gideon.deals.live.start` records a running job and starts this script via setsid:
  run --job <job id> [--real]     query each source in the deals source table -> filter / rank -> (with a model: read threads + synthesize) -> build the DM -> exit gate ->
                                  push via executor notify.owner_push (category deals, owner only) -> record the result
  run --query "<question>" [--real]  operator / live test: bypass Elsa, create a record on the spot and run (as above)
  peek --query "<question>" [--model] search only; print the DM body and exit-gate verdict; no push, no record (--model also reads threads + synthesizes)
Sources = config/deals_sources.toml (`sources.Table.plan`: "how to" questions query live sources first, then the KB; others the reverse); connected ones are queried by searcher:
  - kb: what the KB lookup found (kb in the record, no new DB query) as background;
  - forum: forum topic tag RSS `/tag/<word>.rss` (at most MAX_TAGS, GAP_S seconds apart; 404 = no such tag); plus one on-site full-text search;
  - zsxq: paid community on-site full-text search (2–4 words extracted from the question, covering all history); falls back to locally cached posts (the watcher caches each page it reads);
  - web: web search (same backend as web.search), keeping results whose title / snippet mentions a search term.
  - methods / hotmail / wechat / rfd (local sources passed in via `real_extra`; missing ones are recorded as skipped): method library located by the question;
    deals mailbox reads locally stored mail within 30 days; WeChat groups / RFD read NAS deals_raw within 45 days (WeChat uses only the pseudonymised meta.chat, no links -> coverage only); RFD also reads one page of the hot-deals feed.
  Unconnected sources (Xiaohongshu) are recorded as pending and named in the DM.
Filter: title + opening sentences must mention the most specific search term; forum threads older than MAX_AGE_DAYS dropped; one entry per link.
Rank: official merchant site -> community -> forum thread -> other web pages; at most MAX_LEADS.
Synthesis (answer.synthesize): only with a model (agent) are threads read (at most READ_MAX forum threads: OP + newest 25 posts) and the model writes "most workable now + steps + success / failure DPs",
used only after code checks; no model / rejected / timeout -> degraded version (conclusion says no method yet + reason + source coverage + leads). The run model = `make_agent`
(runner tries Codex -> Claude, each result must pass answer.check; leaves enough time before the job deadline to push).
Without --real in dev / dispatch sessions = dry-run (executor does not push, returns failed; the record has push=failed so the next question searches again).
Exit codes: 0 finished (including nothing found / all sources down, all explained in the DM); 1 bad record / arguments. Log: ~/.local/state/gideon/deals/live.log.
Source status notes ("why" / "note"), fallback source names and DM text are family-facing and Chinese by design.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, TypedDict, cast
from urllib.parse import quote, urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "services" / "deals_watch"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import answer as A  # answer format / model-output validation / exit gate
import flow as F  # KB first → judge validity → live search if not enough → summarize; four-tier model fallback; results go into the method library
import watch as W  # read-only fetch / safe parsing / plain-language push body style (source of truth there)
import zsxq as ZS  # paid community local post cache
from gideon import plainout
from gideon.adapters import flowgraph as FG
from gideon.deals import catalog as C
from gideon.deals import kb as K
from gideon.deals import live as L
from gideon.deals import sources as S

FORUM_HOST = "www.uscardforum.com"
FORUM_FEED = "https://" + FORUM_HOST + "/"
TAG_URL = "https://" + FORUM_HOST + "/tag/{}.rss"
#: Forum on-site full-text search (Discourse): read-only, once per job (after the tag RSS: it has returned Cloudflare challenge pages,
#: and hitting it first may get the tags challenged too). Blocked = tags only; the DM says "全文搜被挡" (full-text search blocked)
FORUM_SEARCH_URL = "https://" + FORUM_HOST + "/search.json?q={}"
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,120}")
FORUM_TOPIC_RE = re.compile(r"/t/[^/]+/(\d+)(?:/\d+)?/?\Z")
ZSXQ_GAP_S = 3                 # delay between community search requests (paid account, search slowly like a human)
TAG_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,30}")
MAX_TAGS = 3
GAP_S = 3                      # delay between forum requests (several site-wide RSS requests in a row trigger a temporary challenge, deals-digest.md)
READ_MAX = 3                   # max threads read with a model (OP + newest 25 posts); at most MAX_TAGS + READ_MAX forum requests per job
MAX_AGE_DAYS = 400             # forum threads older than this are dropped (yearly benefits: last year's method is still a useful reference)
KB_KEEP_MAX = 3                      # KB not enough, searching live: max lead slots for entries the KB judged doable
MAX_FORUM, MAX_ZSXQ, MAX_WEB, MAX_LEADS = 5, 5, 3, 8     # 5 community posts: on-site search covers all history, guides are mostly there
RECENT_DAYS = 90             # concept-group ranking: posts within this many days get a bonus (recent DPs first)
MATCH_CHARS = 400            # filter / rank only look at the title + this many opening chars (a passing mention deep in a long post is not relevant)
STAR_STALE_S = 86400         # community cache not updated for this long (watcher runs every 2h) = watcher stopped; the DM says "N 天没更新" (not updated for N days)
QUERY_SHOW = 30
#: model time-limit constants live in flow.py (shared by the four-tier chain); re-exported here for old callers / tests
MODEL_MARGIN_S, MODEL_TRY_MIN_S, MODEL_LATER_S = F.MODEL_MARGIN_S, F.MODEL_TRY_MIN_S, F.MODEL_LATER_S
MODEL_TIER_TRIES, MODEL_ATTEMPT_MAX_S = F.MODEL_TIER_TRIES, F.MODEL_ATTEMPT_MAX_S
CATEGORY = "deals"
SERVICE = "deals-live"
#: Searchers the background job knows (every connected searcher in the source table must be here; a test locks both sides)
SEARCHERS = ("kb", "forum", "zsxq", "web", "methods", "hotmail", "wechat", "rfd")
MAIL_DAYS = 30                 # only locally stored deals mail within this many days (marketing mail expires fast)
RAW_DAYS = 45                  # only WeChat group / RFD raw text (NAS deals_raw) within this many days
RAW_MAX = 40
SENSITIVE_RE = re.compile(r"(?i)verification code|one[- ]time (?:code|password)|security code|password|your order|order (?:#|number|confirmation)|"
                          r"receipt|invoice|statement|验证码|订单号|你的订单|账单|密码|登录提醒|sign[- ]in")
MAX_OTHER = 3                  # max leads from method library / deals mailbox / groups / RFD in the DM
STATS_RE = re.compile(r"\s*\d[\d,]*\s*(?:个帖子|posts?)\s*[-–]\s*\d[\d,]*\s*(?:位参与者|participants?)\s*(?:阅读完整话题|Read full topic)?\s*$", re.I)
READ_MORE_RE = re.compile(r"\s*(?:阅读完整话题|Read full topic)\s*$", re.I)
TAG_STRIP_RE = re.compile(r"<[^>]*>")
#: Quote-block markers in tag RSS OP HTML (Discourse quote = <aside class="quote"><blockquote>; unrendered [quote]). Present = after stripping tags
#: quoted text cannot be separated from the OP's words, so this OP opening ⛔ counts as the OP's quote (no DP quotes); absent = all OP's own words
#: (link previews <aside class="onebox"> do not count: only blockquote, elements whose class contains quote, and [quote)
QUOTE_MARK_RE = re.compile(r"<\s*blockquote\b|<[^>]*\bclass\s*=\s*[\"'][^\"']*\bquote\b|\[quote\b", re.I)
MD_QUOTE_RE = re.compile(r"(?m)^\s*>")       # a decoded line starting with ">" = markdown quote ([quote] / > hidden in entities count too)


#: Link preview blocks (Discourse onebox, auto-generated title / snippet from another site, ⛔ OP's words): removed entirely from snippets
ONEBOX_RE = re.compile(r"<aside\b[^>]*\bclass\s*=\s*[\"'][^\"']*\bonebox\b[^>]*>.*?</aside>", re.I | re.S)


def _quoted(raw: str) -> bool:
    """Does the OP HTML contain a quote block / leftover link preview? Checked on raw and HTML-entity-decoded text (err on the side of yes; a false positive only means this OP opening cannot be a DP quote)."""
    dec = html.unescape(raw or "")
    return bool(QUOTE_MARK_RE.search(raw or "") or QUOTE_MARK_RE.search(dec) or MD_QUOTE_RE.search(TAG_STRIP_RE.sub("\n", dec))
                or re.search(r"\bonebox\b", dec, re.I))


#: Fallback when the source table is unreadable (only the three originally connected sources; logged loudly, ⛔ silently used as the table). Names are user-facing (Chinese).
FALLBACK_TABLE = {"source": [
    {"id": "kb-offer", "name": "撸毛知识库", "how": "deals.search", "fits": ["list"], "freshness": "每天", "kind": "kb",
     "status": "connected", "searcher": "kb"},
    {"id": "uscardforum", "name": "美卡论坛", "how": "标签 RSS", "fits": ["method"], "freshness": "实时", "kind": "live",
     "status": "connected", "searcher": "forum"},
    {"id": "web", "name": "网上搜索", "how": "web.search", "fits": ["method"], "freshness": "实时", "kind": "live",
     "status": "connected", "searcher": "web"}]}


def _log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} deals-live: {msg}", flush=True)


# ---------------------------------------------------------------- sources

def _plain(raw: str) -> str:
    t = html.unescape(TAG_STRIP_RE.sub(" ", raw or ""))
    t = " ".join(t.split())
    return READ_MORE_RE.sub("", STATS_RE.sub("", t)).strip()


def _when(pub: str) -> datetime | None:
    try:
        d = parsedate_to_datetime(pub) if pub else None
    except (TypeError, ValueError, IndexError):
        return None
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(v) -> datetime | None:
    """Community create_time "2026-11-20T10:00:00.000+0800" -> datetime; unrecognised -> None."""
    try:
        d = datetime.fromisoformat(str(v)) if v else None
    except ValueError:
        return None
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def tag_items(data: bytes) -> list[dict]:
    """Tag RSS -> [{title, link, published, category, excerpt, op_own, source}]. Safe parsing (rejects DOCTYPE / ENTITY) uses deals-watch's;
    only https thread links on this site are accepted (⛔ other hosts / schemes). Not RSS -> FeedError. op_own = no quote block in the OP HTML (QUOTE_MARK_RE),
    so the excerpt is all the OP's own words (DP quotes allowed even without reading the full thread)."""
    root = W._root(data)
    ch = W._child(root, "channel")
    if W._local(root.tag) != "rss" or ch is None:
        raise W.FeedError("not RSS", "format")
    out = []
    for e in ch:
        if W._local(e.tag) != "item":
            continue
        title = " ".join(W._text(W._child(e, "title")).split())
        link = W._text(W._child(e, "link"))
        u = _parse(link)
        if not title or u is None or u.scheme != "https" or u.hostname != FORUM_HOST or not u.path.startswith("/t/"):
            continue
        desc = W._child(e, "description")
        raw = ONEBOX_RE.sub(" ", (desc.text if desc is not None else "") or "")
        out.append({"title": title, "link": link, "published": _when(W._text(W._child(e, "pubDate"))),
                    "category": W._text(W._child(e, "category")), "excerpt": _plain(raw),
                    "op_own": not _quoted(raw), "source": "forum"})
    return out


def forum(words: list[str], merch: list[str], *, fetch, sleep=time.sleep, log=_log) -> tuple[list[dict], dict]:
    """Forum: read tag RSS for tag-like English words among the search terms, one by one; the merchant-name tag (chase) is too broad and only read when fewer than 2 specific words exist.
    -> (items, source status {status: ok / failed / skipped, tags, why})."""
    spec = [w for w in words if TAG_RE.fullmatch(w) and w not in merch]
    tags = (spec + ([w for w in merch if TAG_RE.fullmatch(w)] if len(spec) < 2 else []))[:MAX_TAGS]
    if not tags:
        return [], {"status": "skipped", "why": "问句里没有能当论坛标签的英文词"}
    items, read, missing, errs = [], [], [], []
    for i, t in enumerate(tags):
        if i:
            sleep(GAP_S)
        try:
            got = tag_items(fetch(TAG_URL.format(t)))
        except W.FeedError as e:
            if re.search(r"(?<!\d)404(?!\d)", str(e)):
                missing.append(t)                       # forum has no such tag: not a search failure
                continue
            errs.append(f"{t}:{str(e)[:80]}")
            log(f"forum tag {t} not read: {e}")
            continue
        read.append(t)
        items += got
    if errs and not read:
        # None read: some tags 404, some failed -> also a failed search (⛔ report "nothing found" and cache it for 6 hours)
        return [], {"status": "failed", "tags": tags, "missing": missing, "why": ";".join(errs)}
    return items, {"status": "ok", "tags": read, "missing": missing, **({"why": ";".join(errs)} if errs else {})}


def search_items(data: bytes) -> list[dict]:
    """Discourse /search.json -> [{title, link, published, category, excerpt, op_own, source}]: one entry per thread (excerpt of the first matching post),
    link built as an on-site https URL from topic id + slug (falls back to topic if the slug looks wrong). Not JSON / challenge page -> FeedError.
    op_own = False: the excerpt is a fragment of any post, ⛔ treat as the OP's quote."""
    try:
        d = json.loads(data)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise W.FeedError("full-text search did not return JSON (challenge page?)", "format") from None
    if not isinstance(d, dict) or not isinstance(d.get("posts"), list) or not isinstance(d.get("grouped_search_result"), dict):
        # Error object ({"errors": …}) / redesign: ⛔ cache as "searched, no results" for 6 hours
        raise W.FeedError("full-text search did not return search results (error or redesign)", "format")
    topics = {t["id"]: t for t in d.get("topics") or [] if isinstance(t, dict) and isinstance(t.get("id"), int)
              and not isinstance(t.get("id"), bool)}
    out, seen = [], set()
    for p in d.get("posts") or []:
        tid = p.get("topic_id") if isinstance(p, dict) else None
        t = topics.get(tid) if isinstance(tid, int) else None
        if t is None or tid in seen:
            continue
        seen.add(tid)
        slug = str(t.get("slug") or "")
        title = " ".join(ZS.clean(t.get("title")).split())     # lone surrogates / control chars: UTF-8 encoding would raise when writing the record
        if not title:
            continue
        n = p.get("post_number")
        hit_at = _iso(str(p.get("created_at") or "").replace("Z", "+00:00"))
        out.append({"title": title, "link": f"https://{FORUM_HOST}/t/{slug if SLUG_RE.fullmatch(slug) else 'topic'}/{tid}",
                    "published": _iso(str(t.get("created_at") or "").replace("Z", "+00:00")), "category": "",
                    "excerpt": _plain(ZS.clean(p.get("blurb"))), "op_own": False, "source": "forum",
                    # Which post matched and when: ⛔ new replies in old threads filtered out by the 400-day post-date rule; without the full thread the prompt states which post the fragment is from
                    "blurb_post": n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None, "active": hit_at})
    if d["posts"] and not seen:            # hits but none match a topic = redesign, ⛔ treat as "searched, no results"
        raise W.FeedError("full-text search hits do not match any topic (redesign?)", "format")
    return out


def forum_full(q: str, *, fetch, log=_log) -> tuple[list[dict], dict]:
    """One forum full-text search (q = `live.forum_query`). -> (items, {status: ok / failed / skipped, query, why})."""
    if not q:
        return [], {"status": "skipped"}
    try:
        return search_items(fetch(FORUM_SEARCH_URL.format(quote(q, safe="")))), {"status": "ok", "query": q}
    except Exception as e:  # challenge page / 403 / redesign: only the full-text search failed, tags still used
        log(f"forum full-text search failed: {type(e).__name__}: {str(e)[:120]}")
        return [], {"status": "failed", "query": q, "why": f"{type(e).__name__}: {str(e)[:120]}"}


def _with_full(st: dict, full: dict) -> dict:
    """Merge the tag-path status (after `_forum_result`) with the full-text search: full-text ok -> counts as queried; failed -> tags read still count, noted "全文搜被挡" (full-text search blocked)
    (tags are the designed fallback, ⛔ a permanently blocked full-text search making every run incomplete); tags also failed / no tags -> not queried."""
    fs = full.get("status")
    if fs == "skipped":
        return st
    if fs == "ok":
        if st.get("status") == "ok":
            return {**st, "note": (st.get("note") or "") + ",全文搜", "full": full}
        return {"status": "ok", "note": "全文搜", "full": full, **({"why": "标签没读成"} if st.get("status") == "failed" else {})}
    if st.get("status") == "ok" and st.get("tags"):
        return {**st, "note": (st.get("note") or "") + ",全文搜被挡", "full": full}
    # All tags 404 (none read) + full-text blocked = nothing was actually queried, ⛔ recorded as queried and cached for 6 hours
    return {"status": "failed", "why": "全文搜被挡、没有标签" if st.get("status") in ("skipped", "ok") else "这次没读成",
            "detail": str(full.get("why") or st.get("detail") or "")[:200], "full": full}


def web(q: str, *, search, log=_log) -> tuple[list[dict], dict]:
    """One web search (quota is tight: gideon 6/min, 60/h, ⛔ retry). q = `live.web_query` (English words / Chinese catalog words from the question that may leave the host;
    emails / links / long numbers / family names removed); empty = no search. -> (items, source status)."""
    if not q:
        return [], {"status": "skipped", "why": "没有能出门的检索词"}
    try:
        r = search(q)
    except Exception as e:  # rate limit / backend down / undecidable: record as not searched, ⛔ retry, ⛔ treat as no results
        log(f"web search failed: {type(e).__name__}: {str(e)[:160]}")
        return [], {"status": "failed", "why": f"{type(e).__name__}: {str(e)[:120]}", "query": q}
    out = []
    for x in (r or {}).get("results") or []:
        if not isinstance(x, dict):
            continue
        link = str(x.get("url") or "").strip()
        u = _parse(link)
        if u is None or u.scheme not in ("http", "https") or not u.hostname:
            continue
        out.append({"title": " ".join(str(x.get("title") or "").split()), "link": link, "published": None, "category": "",
                    "excerpt": _plain(str(x.get("content") or "")), "source": "web"})
    return out, {"status": "ok", "query": q}


def _star_item(t: dict) -> dict | None:
    """Community item (local cache / on-site search, shape of `zsxq.item`) -> lead item; non-https link -> None."""
    link = str(t.get("link") or "")
    u = _parse(link)
    if u is None or u.scheme != "https" or not u.hostname:
        return None
    text = str(t.get("text") or "")
    return {"title": " ".join(str(t.get("title") or "").split()) or "(只有图片 / 附件)", "link": link,
            "published": _iso(t.get("published")), "category": "", "excerpt": text, "text": text,
            "author": " ".join(str(t.get("author") or "").split()), "source": "zsxq"}


#: Community API rejections where trying the next word is pointless (expired credentials / membership / signature / secret store unavailable): ⛔ keep hammering
STAR_STOP_KINDS = ("auth", "member", "sign", "secret")


def star_live(words: list[str], *, search, load, now: datetime, sleep=time.sleep, log=_log) -> tuple[list[dict], dict]:
    """Paid community on-site full-text search: search the words extracted from the question (`live.star_words`, 2–4) one by one, ZSXQ_GAP_S apart, one entry per post.
    search(word) -> community items / raises zsxq.ApiError; None = no on-site search this time (local cache only, `star`). No word searched -> fall back to the local cache,
    noted "实时搜没连上" (live search didn't connect) and counted as incomplete (⛔ treat a local-only search as complete)."""
    if search is None or not words:
        return star(load, now)
    items, seen, ok, errs = [], set(), [], []
    for i, w in enumerate(words):
        if i:
            sleep(ZSXQ_GAP_S)
        try:
            got = search(w)
        except ZS.ApiError as e:
            errs.append(w + ":" + e.kind)
            log("community on-site search \"" + w + "\" failed (" + e.kind + "): " + str(e)[:80])
            if e.kind in STAR_STOP_KINDS:
                break
            continue
        except Exception as e:  # config / parsing bug: this word failed, keep searching the others
            errs.append(w + ":" + type(e).__name__)
            log("community on-site search \"" + w + "\" raised " + type(e).__name__ + ": " + str(e)[:80])
            continue
        ok.append(w)
        for t in got or []:
            it = _star_item(t) if isinstance(t, dict) else None
            if it is not None and _canon(it["link"]) not in seen:
                seen.add(_canon(it["link"]))
                items.append(it)
    if not ok:
        local, lst = star(load, now)
        detail = ";".join(errs)[:200]
        if lst.get("status") == "ok":
            return local, {"status": "ok", "note": "实时搜没连上,只查了" + str(lst.get("note") or "本地存帖"), "why": "实时搜没连上",
                           "detail": detail}
        return [], {"status": "failed", "why": "这次没连上", "detail": detail}
    st = {"status": "ok", "note": "全部帖子实时搜:" + "、".join(ok), "words": ok}
    if errs:
        st.update(why="有的词没搜成", detail=";".join(errs)[:200])
    return items, st


def star(load, now: datetime) -> tuple[list[dict], dict]:
    """Paid community local cache (stored by the scheduled watcher, `zsxq.cache_put`): load() -> {"topics": […]} / None (nothing yet) / raises CacheError (corrupt).
    ⛔ connect to the community for live search here (paid account, risk control). -> (items, source status)."""
    try:
        d = load()
    except ZS.CacheError as e:
        return [], {"status": "failed", "why": "本地存帖读不了", "detail": str(e)[:80]}
    items = [it for it in (_star_item(t) for t in (d or {}).get("topics") or [] if isinstance(t, dict)) if it is not None]
    if not items:
        # Record failed (incomplete): with no cache yet, ⛔ cache "nothing found" for 6 hours; once the cache exists the same question must be searchable again
        return [], {"status": "failed", "why": "本地还没存星球的帖"}
    since = min((it["published"] for it in items if it["published"]), default=None)
    note = f"本地存的 {len(items)} 帖" + (f",{A._day(since, now)}以来" if since else "")
    try:
        age = now.timestamp() - float((d or {}).get("updated"))
    except (TypeError, ValueError):
        age = None
    if age is not None and age > STAR_STALE_S:     # watcher stopped (credentials expired / rejected): still query, but say how many days old
        note = f"本地存的 {len(items)} 帖,{int(age // 86400)} 天没更新"
    return items, {"status": "ok", "note": note}


def hotmail(load, now: datetime) -> tuple[list[dict], dict]:
    """Deals mailbox local mail store (deals-watch stores every 30 min, `hotmail.store_put`): mail within MAIL_DAYS -> items.
    Mail from family members (the owner's own work mail / forwards) is not marketing and is dropped. load() -> mail dict / None (nothing yet) / raises StoreError."""
    import hotmail as HM
    try:
        d = load()
    except HM.StoreError:
        return [], {"status": "failed", "why": "本地存信读不了"}
    if not d or not d.get("mails"):
        return [], {"status": "failed", "why": "本地还没存信"}
    fam = [n.lower() for n in L._family() if len(n) >= 2]
    items = []
    for m in d["mails"]:
        try:
            pub = datetime.fromtimestamp(float(m.get("sent_at") or m.get("stored_at")), timezone.utc)
        except (TypeError, ValueError):
            pub = None
        if pub is not None and now - pub > timedelta(days=MAIL_DAYS):
            continue
        frm = " ".join(str(m.get("from") or "").split())
        if any(f in frm.lower() for f in fam):
            continue
        if SENSITIVE_RE.search(f"{m.get('title') or ''} {str(m.get('text') or '')[:600]}"):
            continue                                        # verification code / order / account mail ⛔ used as marketing material
        link = str(m.get("link") or "")
        text = str(m.get("text") or m.get("excerpt") or "")
        items.append({"title": " ".join(str(m.get("title") or "").split()), "link": link if link.startswith("https://") else "",
                      "published": pub, "category": frm[:40], "excerpt": text[:MATCH_CHARS * 2], "text": text, "author": frm,
                      "source": "hotmail"})
    return items, {"status": "ok", "note": f"本地存信 {len(items)} 封({MAIL_DAYS} 天内)"}


def raw_items(raw, kind: str, now: datetime, *, fetch=None, feed_url: str = "") -> tuple[list[dict], dict]:
    """Raw text in NAS deals_raw: wechat = the 3 groups read from the iPad backup (only pseudonymised meta.chat, one item per message, no links);
    rfd = RFD hot threads collected by the extraction pipeline + one live page of the Hot Deals feed (on-site search is behind a challenge page). raw = RawStore / None (DB not connected)."""
    if raw is None and (kind == "wechat" or not feed_url):
        return [], {"status": "failed", "why": "这次没连上库"}
    since = now - timedelta(days=RAW_DAYS)
    items, seen = [], set()
    if kind == "wechat":
        from gideon.deals import extract as X
        for row in raw.recent("wechat:", since, RAW_MAX):
            chat = (row.get("meta") or {}).get("chat")
            if not isinstance(chat, dict):
                continue
            try:
                ms = X.chat_materials(chat)
            except X.ExtractError:
                continue
            for mm in ms:
                at = _iso(mm.get("at"))
                if at is not None and at < since:          # old quoted messages inside a chunk (original time) are not recent
                    continue
                items.append({"title": str(mm.get("label") or "群聊")[:80], "link": "", "published": at,
                              "category": str(chat.get("group") or ""), "excerpt": str(mm.get("text") or "")[:MATCH_CHARS * 2],
                              "text": str(mm.get("text") or ""), "source": "wechat"})
        return items, {"status": "ok", "note": f"{RAW_DAYS} 天内 {len(items)} 条群消息"}
    try:
        rows = raw.recent("rfd-", since, RAW_MAX) if raw is not None else []
    except Exception as e:  # DB down / query error: still read the hot-deals feed
        rows, raw = [], None
        _log(f"RFD collected threads not read: {type(e).__name__}")
    for row in rows:
        e = (row.get("meta") or {}).get("entry") or {}
        link = str(row.get("url") or "")
        seen.add(_canon(link))
        items.append({"title": str(row.get("title") or e.get("title") or ""), "link": link, "published": _iso(row.get("posted_at")),
                      "category": "RFD", "excerpt": str(e.get("text") or "")[:MATCH_CHARS * 2], "text": str(e.get("text") or ""),
                      "source": "rfd"})
    note = f"收录的 {len(items)} 帖" if raw is not None else "库没连上,只读了热帖"
    why = ""
    if fetch is not None and feed_url:
        try:
            import ingest as IG
            for e in IG.feed_entries(fetch(feed_url)):
                if _canon(e["link"]) in seen:
                    continue
                items.append({"title": e["title"], "link": e["link"], "published": _iso(e.get("published")), "category": "RFD",
                              "excerpt": e["text"][:MATCH_CHARS * 2], "text": e["text"], "source": "rfd"})
            note += " + 热帖最新一页"
        except Exception as e:  # feed unreadable only fails this half; with why = incomplete (⛔ cache an empty result as complete)
            why = f"热帖最新一页没读成:{type(e).__name__}"
            if raw is None:
                return [], {"status": "failed", "why": "这次没读成", "detail": why}
    return items, {"status": "ok", "note": note, **({"why": why} if why else {})}


def method_items(mkb, query: str, now: datetime) -> tuple[list[dict], dict]:
    """Deals method library: locate the question in the method catalog -> usable methods as leads (link = first https source)."""
    if mkb is None:
        return [], {"status": "failed", "why": "这次没连上库"}
    r = mkb.search(query=L.expand(query), now=now)        # expand with associations, then locate (merchant + airline → the flight-reimbursement kind)
    items = []
    for v in r.get("methods") or []:
        link = next((str(s.get("url")) for s in v.get("sources") or [] if str(s.get("url") or "").startswith("https://")), "")
        text = f"{v.get('title', '')}:{v.get('content', '')} {v.get('reward', '')} 条件:{v.get('conditions', '')} 风险:{v.get('risks', '')}"
        items.append({"title": f"〔{v['ref']}〕{v.get('title', '')}", "link": link, "published": _iso(v.get("status_day")),
                      "category": "方法库", "excerpt": text[:MATCH_CHARS * 2], "text": text, "source": "methods"})
    # ⛔ keep "能用": it goes into the source coverage of Elsa's answer; without a number the exit gate rejects it as advice to act
    return items, {"status": "ok", "note": f"{len(items)} 条对口的玩法" if items else "没有对口的玩法"}


def kb_result(kb) -> dict:
    """The "撸毛知识库" (deals KB) entry of the source table: what the KB lookup found (kb in the record)."""
    if not isinstance(kb, dict):
        return {"status": "skipped", "why": "这次没带知识库结果"}
    v, x = int(kb.get("valid_n") or 0), int(kb.get("inactive_n") or 0)
    # no deadline written ⛔ does not count as "valid"; old records without active_n stay as before
    a, u = (int(kb.get("active_n") or 0), int(kb.get("unverified_n") or 0)) if "active_n" in kb else (v, 0)
    up = int(kb.get("upcoming_n") or 0)
    note = "没收录" if not v and not x else "、".join(t for t in (f"{a} 条有效" if a else "", f"{u} 条没写截止日期" if u else "",
                                                                 f"{up} 条还没到开始日" if up else "",
                                                                 f"{x} 条已失效" if x else "") if t)
    return {"status": "ok", "note": note}


def _forum_result(st: dict) -> dict:
    """forum() status -> the one used in records / DMs (raw error goes to detail; the DM only gets plain language)."""
    out = dict(st)
    if st.get("status") == "ok":
        out["note"] = (f"{'、'.join(st.get('tags') or [])} 标签" if st.get("tags") else "没有对得上的标签") + (
            ",有的标签没读成" if st.get("why") else "")
    elif st.get("status") == "failed":
        out.update(detail=str(st.get("why") or "")[:200], why="这次没读成")
    return out


def _web_result(st: dict) -> dict:
    """⛔ write "这次没连上" ("didn't connect this time") as "没搜成" ("search failed"): Elsa's exit gate treats "没搜成" as the whole live search failing (a forum hit with only the web search down
    would get the code-built answer rejected)."""
    out = dict(st)
    if st.get("status") == "failed":
        out.update(detail=str(st.get("why") or "")[:200], why="这次没连上")
    return out


FALLBACK_SOURCE_IDS = frozenset(s["id"] for s in FALLBACK_TABLE["source"])


def table() -> S.Table:
    """Source table; unreadable -> the three fallbacks (logged loudly, ⛔ silent; a job run on the fallback table ⛔ recorded as complete, `is_fallback`)."""
    try:
        return S.load()
    except S.SourceError as e:
        _log(f"⚠ deals source table unreadable ({e}), using only the fallback KB / forum / web search this time")
        return S.parse(FALLBACK_TABLE)


def is_fallback(tbl: S.Table) -> bool:
    return {s.id for s in tbl.sources} == FALLBACK_SOURCE_IDS


def model_question(query: str) -> str:
    """Question for the model (Codex / Claude are cloud): strip emails / links / long numbers (same as the web-search `live._scrub`, including grouped SIN "123 456 789" /
    card / phone numbers), replace family names with "家人" (family member)
    (otherwise the raw question went into the prompt, bypassing the outbound scrub)."""
    t = L._scrub(query)
    for name in sorted(L._family(), key=len, reverse=True):
        if name.isascii():
            t = re.sub(r"(?i)(?<![A-Za-z0-9])" + re.escape(name) + r"(?:'s)?(?![A-Za-z0-9])", "家人", t)
        else:
            t = t.replace(name, "家人")
    return " ".join(t.split())


def _tag_words(words: list[str], gs: list[dict]) -> list[str]:
    """Forum tag candidates: English spellings of specific names first (southwest), then search terms (Chinese questions used to leave only the merchant tag amex)."""
    out = [g["en"][0].lower() for g in gs if g.get("kind") == "name" and g.get("en") and TAG_RE.fullmatch(g["en"][0].lower())]
    return out + [w for w in words if w not in out]


def gather(rec: dict, tbl: S.Table, *, fetch, search, load_star, now: datetime, sleep=time.sleep,
           log=_log, extra: dict | None = None, search_star=None) -> tuple[list[dict], dict]:
    """Query each source in the source table (order of `Table.plan(question type)`) -> (picked items, {source id: result}). One failed source does not affect others;
    unconnected ones are recorded as pending (named in the DM); connected sources without a searcher are recorded as failed (⛔ silently treated as queried).
    extra: method library mkb / deals mailbox load_mails / NAS raw text raw / RFD feed_url; a missing one is recorded as skipped (not incomplete).
    search_star(source id, word) = paid-community on-site full-text search; None = local cache only. If the record has groups (concept groups from the question) ->
    community searched by `live.star_words`, forum full-text searched once after tags, relevance judged by concept groups (`live.relevant`)."""
    words, merch = list(rec.get("terms") or []), list(rec.get("merchants") or [])
    gs = [g for g in rec.get("groups") or [] if isinstance(g, dict)]
    results, items = {}, []
    extra = extra or {}

    def skipped() -> tuple[list, dict]:
        return [], {"status": "skipped", "why": "这次没带这个来源"}
    for s in tbl.plan(str(rec.get("qtype") or "list")):
        if not s.connected:
            results[s.id] = {"status": "pending", "why": s.why}
            continue
        try:
            if s.searcher == "kb":
                got, st = [], kb_result(rec.get("kb"))
            elif s.searcher == "forum":
                got, st = forum(_tag_words(words, gs), merch, fetch=fetch, sleep=sleep, log=log)
                st = _forum_result(st)
                fq = L.forum_query(gs) if gs else ""
                if fq:
                    if st.get("status") != "skipped":
                        sleep(GAP_S)
                    more, full = forum_full(fq, fetch=fetch, log=log)
                    got, st = got + more, _with_full(st, full)
            elif s.searcher == "zsxq":
                sid = s.id
                got, st = star_live(L.star_words(gs) if gs else [], now=now, sleep=sleep, log=log,
                                    search=(lambda w: search_star(sid, w)) if search_star is not None else None,
                                    load=lambda: load_star(sid))
            elif s.searcher == "web":
                got, st = web(str(rec.get("web") or ""), search=search, log=log)
                st = _web_result(st)
            elif s.searcher == "methods":
                got, st = method_items(extra["mkb"], str(rec.get("query") or ""), now) if "mkb" in extra else skipped()
            elif s.searcher == "hotmail":
                got, st = hotmail(extra["load_mails"], now) if "load_mails" in extra else skipped()
            elif s.searcher in ("wechat", "rfd"):
                got, st = (raw_items(extra["raw"], s.searcher, now, fetch=fetch, feed_url=str(extra.get("feed_url") or ""))
                           if "raw" in extra else skipped())
            else:
                got, st = [], {"status": "failed", "why": "查法还没写"}
        except Exception as e:  # a bug in one source ⛔ takes down the others
            log(f"source {s.id} raised while querying {type(e).__name__}: {str(e)[:120]}")
            got, st = [], {"status": "failed", "why": "这次没查成", "detail": type(e).__name__}
        results[s.id] = st
        items += got
    return pick(items, words, merch, now, gs), results


def read_threads(leads: list[dict], *, fetch, sleep=time.sleep, log=_log) -> dict[int, dict]:
    """Read only with a model: first READ_MAX forum threads, OP + newest 25 posts (watch.read_topic, same read-only path) -> {ref: thread};
    an unreadable thread only counts as not read (the prompt says "没读到全帖和回复", i.e. full thread and replies not read). Wait GAP_S before each read (tag RSS was just read)."""
    out, n = {}, 0
    for i, it in enumerate(leads, 1):
        if it.get("source") != "forum" or n >= READ_MAX:
            continue
        n += 1
        sleep(GAP_S)
        try:
            out[i] = W.read_topic(it.get("link") or "", FORUM_FEED, fetch)
        except Exception as e:  # challenge page / redesign / unparsable: this thread not read, keep reading others
            log(f"thread not read 〔{i}〕{type(e).__name__}: {str(e)[:120]}")
    return out


# ---------------------------------------------------------------- filter / rank

def _parse(link: str):
    """urlparse; malformed URL (e.g. "http://[::1" raises ValueError) -> None: a bad link drops only that item (⛔ abort the whole job)."""
    try:
        u = urlparse(link)
        u.hostname, u.port            # a non-numeric port also raises here
        return u
    except ValueError:
        return None


def _canon(link: str) -> str:
    """For dedup: lowercase host; path case and query string kept (some sites use them to distinguish threads); only fragment and trailing / removed."""
    u = _parse(link)
    if u is None:
        return link
    m = FORUM_TOPIC_RE.match(u.path) if (u.hostname or "").lower() == FORUM_HOST else None
    if m:                     # same forum topic: tag RSS /t/topic/<id> and full-text /t/<slug>/<id> count as one
        return f"{FORUM_HOST}/t/{m.group(1)}"
    return f"{(u.hostname or '').lower()}{u.path.rstrip('/')}" + (f"?{u.query}" if u.query else "")


OFFICIAL_TLDS = ("com", "ca")    # domain suffixes of North American merchant sites (chase.com / rogers.com / td.ca …)


def official(link: str, merch: list[str]) -> bool:
    """Official merchant site (chase -> chase.com / www.chase.com / chase.ca): the domain is exactly "merchant.com / .ca" (spaces removed).
    chase.example.org or arbitrary suffixes like chase.xyz ⛔ count. Only used to rank first and label "官网" (official site), ⛔ as verified."""
    u = _parse(link)
    labels = ((u.hostname if u else "") or "").lower().split(".")
    return (len(labels) >= 2 and labels[-1] in OFFICIAL_TLDS
            and any(m.replace(" ", "") and labels[-2] == m.replace(" ", "") for m in merch))


def _blob(it: dict) -> str:
    """Text used by filter / rank: title + first MATCH_CHARS chars; community posts use the full text (on-site search matches the full text, and guides often have key points later)."""
    body = str(it.get("text") or it.get("excerpt") or "") if it.get("source") == "zsxq" else str(it.get("excerpt") or "")[:MATCH_CHARS]
    return f"{it['title']} {body}"


def pick(items: list[dict], words: list[str], merch: list[str], now: datetime, gs: list[dict] | None = None) -> list[dict]:
    """Filter: with concept groups (gs, `live.groups`) -> relevance by `live.relevant` (mentions a specific name, or enough concepts; merchant name alone ⛔,
    otherwise unrelated RFD threads got DMed); without (old records) -> title + opening mentions a specific search term (other than merchant names;
    if all are merchant names, use them). Forum threads within MAX_AGE_DAYS; one per link.
    Rank: official merchant site (max 2, read the terms before applying) -> community posts (max MAX_ZSXQ) -> forum threads (more concept groups / specific words in title -> specific words in
    the first MATCH_CHARS chars -> more search terms -> newer, max MAX_FORUM; passing mentions deep in long posts do not count) -> other web pages (max MAX_WEB);
    MAX_LEADS in total, empty slots filled from forum -> web."""
    specific = [w for w in words if w not in merch] or list(words)
    best: dict[str, dict] = {}            # same thread (by _canon) keeps the higher score: tag RSS OP vs full-text reply hit
    for it in items:
        # a method-library entry counts as its own item by id (its source link is often the same forum thread; merging by link would push out
        # the live hit, the thread is not read and new "expired" replies never reach the summary)
        c = f"methods|{it['title']}" if it.get("source") == "methods" else _canon(it["link"])
        blob = _blob(it)
        # Most recent activity of the thread: post date, or the date of the post matched by full-text search (new replies in old threads)
        pub = max((d for d in (it.get("published"), it.get("active")) if d is not None), default=None)
        if gs:
            if not L.relevant(blob, gs):
                continue
            n, named = L.relevance(blob, gs)
            tn, tnamed = L.relevance(it["title"], gs)
            recent = pub is not None and now - pub <= timedelta(days=RECENT_DAYS)
            # score = concepts mentioned in full text + specific name mentioned + title matches (title counted again) + recency (owner wants DPs usable now)
            spec_n, tspec = n + int(named) + tn + int(tnamed) + int(recent), tn
        else:
            spec = C.hits(blob, specific)
            if not spec:
                continue
            spec_n, tspec = len(spec), len(C.hits(it["title"], specific))
        if it["source"] == "forum" and pub is not None and now - pub > timedelta(days=MAX_AGE_DAYS):
            continue
        cand = {**it, "tspec": tspec, "spec": spec_n, "hits": C.hits(blob, words), "official": official(it["link"], merch),
                "ended": K.says_ended(blob), "ymmv": K.says_ymmv(blob)}
        old = best.get(c)
        if old is None:
            best[c] = cand
        elif (cand["spec"], cand["tspec"]) > (old["spec"], old["tspec"]):
            best[c] = {**cand, **({"active": old["active"]} if old.get("active") and not cand.get("active") else {})}
    keep = list(best.values())
    lo = datetime.min.replace(tzinfo=timezone.utc)
    if gs:            # concept groups: higher score first, newer first on ties
        keep.sort(key=lambda it: (-it["spec"], -(it.get("published") or lo).timestamp()))
    else:
        keep.sort(key=lambda it: (-it["tspec"], -it["spec"], -len(it["hits"]), -(it.get("published") or lo).timestamp()))
    off = [it for it in keep if it["source"] == "web" and it["official"]][:2]
    zs = [it for it in keep if it["source"] == "zsxq"]
    fo = [it for it in keep if it["source"] == "forum"]
    we = [it for it in keep if it["source"] == "web" and not it["official"]]
    # Method library / deals mailbox / RFD: only items with an https link go into the DM (source rows must be clickable); group chats have no links, coverage only
    ot = [it for it in keep if it["source"] in ("methods", "hotmail", "rfd") and it.get("link")][:MAX_OTHER]
    out = (off + zs[:MAX_ZSXQ] + ot + fo[:MAX_FORUM] + we[:max(0, MAX_WEB - len(off))])[:MAX_LEADS]
    return out + [it for it in fo[MAX_FORUM:] + we if it not in out][:MAX_LEADS - len(out)]


# ---------------------------------------------------------------- DM body

def shown_terms(query: str, words: list[str], merch: list[str] = ()) -> str:
    """"你问的 X" ("the X you asked about") in the conclusion: search terms in the question's original casing (CSR, StubHub), merchant first; <= QUERY_SHOW chars."""
    def orig(w: str) -> str:
        m = re.search(r"(?<![A-Za-z0-9])" + re.escape(w) + r"(?![A-Za-z0-9])", query or "", re.I)
        return m.group(0) if m else w
    ws = [w for w in words if w in merch] + [w for w in words if w not in merch]
    ws = [w for w in ws if not plainout.JARGON_RE.search(f" {orig(w)} ")]     # codes like "ab12cd34ef" in the conclusion would be flagged as technical identifiers by the gate
    t = W._say(" ".join(orig(w) for w in ws))
    return t if len(t) <= QUERY_SHOW else t[:QUERY_SHOW - 1] + "…"


def renderable(leads: list[dict], now: datetime) -> list[dict]:
    """Keep only items that pass the plain-language push gate on their own (gate-blocked words in a domain would send the whole body to the model for rewriting and drop links;
    `W._url` only encodes the part after the hostname); failing ones first retry without the opening sentences (⛔ drop a whole item for one word in a snippet), then are dropped."""
    def ok(it: dict) -> bool:
        e = A.source_entry(1, it, now, excerpt=True)
        # Items whose link cannot render (spaces in the URL etc., `W._url` returns empty) are dropped too: a source row without a clickable link fails the exit gate
        return A.LINK_RE.search(e) is not None and W.plain_problem(f"结论:x\n发生了什么:x\n要你做什么:x\n细节:{e}") is None
    out = []
    for it in leads:
        if ok(it):
            out.append(it)
        elif ok({**it, "excerpt": ""}):
            out.append({**it, "excerpt": ""})
    return out


def _about(query: str, rec: dict) -> str:
    q = shown_terms(query, list(rec.get("terms") or []), list(rec.get("merchants") or []))
    return f"你问的 {q}" if q else "你问的这个"


def exit_gate(query: str, rec: dict, leads: list[dict], threads: dict, results: dict, tbl: S.Table, now: datetime):
    """-> gate(synthesis) -> None / exit-gate reason: assemble the synthesis into the DM and run answer.problem (same as compose's synthesized version). Passed to synthesize
    for every attempt (otherwise output passing answer.check but failing the exit gate degraded immediately without another model attempt)."""
    about, mat = _about(query, rec), A.material(leads, threads)

    def gate(d: dict) -> str | None:
        body = A.render(about=about, mat=mat, results=results, table=tbl, data=d, why="", now=now)
        return A.problem(body, table=tbl, results=results, leads_n=len(leads), analyzed=True)
    return gate


def compose(query: str, rec: dict, leads: list[dict], threads: dict, results: dict, tbl: S.Table, data: dict | None, why: str,
            now: datetime, complete: bool = True, log=_log) -> tuple[str, str, str | None, str]:
    """-> (title, body, exit-gate verdict, reason the synthesis was not used - empty = synthesized version sent). Synthesized version fails the exit gate -> fall back to degraded and re-check
    (⛔ push a synthesis with missing sections / sources)."""
    q = shown_terms(query, list(rec.get("terms") or []), list(rec.get("merchants") or []))
    about = _about(query, rec)
    mat = A.material(leads, threads)

    def head(tail: str) -> str:
        """Card title = summary of the content (Q&A card rule), so it shows what it is about."""
        return W._head(f"撸毛 · {q or '你问的'}:{tail}")

    def one(d, w):
        body = A.render(about=about, mat=mat, results=results, table=tbl, data=d, why=w, now=now, complete=complete)
        return body, A.problem(body, table=tbl, results=results, leads_n=len(leads), analyzed=d is not None)
    if data is not None:
        body, bad = one(data, "")
        if not bad:
            return head("现在最可行的做法"), body, None, ""
        log(f"synthesized version failed the exit check ({bad}), sending the degraded version")
        why = "整理没过出口核对"
    body, bad = one(None, why)
    # zero leads: when sources were not all searched ⛔ the title must not say "没搜到相关的" (nothing found); the body says the search failed
    return head(f"{len(leads)} 条线索,还没整理成做法" if leads else "实时搜没搜到相关的" if complete else "实时搜这次没搜全"), body, bad, why


# ---------------------------------------------------------------- one run

class AskState(TypedDict, total=False):
    """State of the ask graph = how far this question got (⛔ checkpoint: the record file is the only source of truth; claim → pushing → final state is the resume point)."""
    verdict: str            # conclusion of the previous node (routing looks only at it)
    leads: list             # leads handed to synthesis / the DM
    results: dict           # {source id: result}
    threads: dict           # {lead number: thread read}
    data: dict | None       # validated synthesis; None = not synthesized
    why: str                # reason not synthesized / synthesis tier
    info: dict              # path (kb / live), kb_n, judge
    kleads: list            # what the KB-first lookup found (offers + method library)
    mres: dict              # result of the method-library source
    keep: list              # KB entries judged doable that pass the gate as they are
    dropped: set            # ids the KB judged not doable (removed from the live method-library source)


class AskFlow:
    """Deals Q&A graph (design: docs/design/deals-flow-graph.md):
    kb (KB first) → judge (thinking tier judges validity) → enough: kb_synth (summarize KB entries only) / not enough: gather (live search per source table) → read (threads) → synth (summarize).
    No model (judge_agent / agent is None, the peek default) = old path: live search directly, degraded version. A node does one step and puts its conclusion in verdict; routers are named static methods;
    no checkpointer (a question takes minutes; if it dies midway `live.decide` restarts it from the record). `rec` lives on the instance: `_fresh` edits it in place during judging (own-card question)."""

    def __init__(self, rec: dict, tbl: S.Table, *, fetch, search, load_star, now: datetime, sleep=time.sleep, log=_log,
                 extra: dict | None = None, search_star=None, agent=None, judge_agent=None):
        self.rec, self.tbl, self.now, self.sleep, self.log = rec, tbl, now, sleep, log
        self.fetch, self.search, self.load_star, self.search_star = fetch, search, load_star, search_star
        self.extra, self.agent, self.judge_agent = extra or {}, agent, judge_agent
        self.query = str(rec.get("query") or "")

    # ---------------- nodes
    def kb(self, s: AskState) -> AskState:
        """① KB first (`flow.kb_leads`: offers in the record + method library, including what earlier live searches saved). No validity-judging model → live search directly (old path)."""
        _fresh(self.rec, self.extra)
        info = {"path": "live", "kb_n": 0, "judge": None}
        base: AskState = {"info": info, "keep": [], "dropped": set()}
        if self.judge_agent is None:
            return {**base, "verdict": "no_model"}
        kleads, mres = F.kb_leads(self.rec, self.extra.get("mkb"), self.now, log=self.log)
        info["kb_n"] = len(kleads)
        return {**base, "verdict": "found" if kleads else "empty", "kleads": kleads, "mres": mres}

    def judge(self, s: AskState) -> AskState:
        """② The thinking tier judges each entry: still doable? (`flow.judge`, four-tier fallback); doable ones must also pass the exit gate as they are (putting in one without a clickable
        link gets the whole DM rejected); "enough" was judged over all yes entries: dropping any of them means not enough."""
        kleads = s["kleads"]
        v = F.judge(model_question(self.query), A.material(kleads, {}), self.judge_agent, self.now, log=self.log)
        info = {**s["info"], "judge": {k: v[k] for k in ("done", "enough", "yes", "why")}}
        self.log(f"{len(kleads)} KB entries, validity judged: {'enough' if v['enough'] else 'not enough'} (doable {v['yes']}; {v['why'][:80]})")
        yes = [kleads[n - 1] for n in v["yes"]]
        keep = renderable(yes, self.now)
        enough = v["enough"] and len(keep) == len(yes)
        _fresh(self.rec, self.extra)                     # upgraded to an own-card question while judging
        if self.rec.get("intent") == "owncard":
            # card-opening task for an own-card question: a KB with only no-deadline entries for this card = unverified, ⛔ answer from it alone and skip the live search
            enough = enough and any(x.get("source") == "kb" and x.get("kb_status") == "active" for x in keep)
        dropped = {kleads[e["n"] - 1]["kb_ref"] for e in v["items"] if e["valid"] == "no"}
        return {"verdict": "enough" if enough and keep else "short", "info": info, "keep": keep, "dropped": dropped}

    def kb_synth(self, s: AskState) -> AskState:
        """③ Doable KB entries are enough → summarize only those, ⛔ no live search (live sources in the source table are still listed as "库里的条目够答"); summary failed → normal live search."""
        keep = s["keep"]
        results = F.kb_results(self.tbl, self.rec, s.get("mres") or {}, kb_result)
        data, why = A.synthesize(model_question(self.query), A.material(keep, {}), self.rec.get("kb"), self.agent, self.now,
                                 gate=exit_gate(self.query, self.rec, keep, {}, results, self.tbl, self.now), log=self.log)
        if data is None:
            self.log(f"KB was enough but the summary failed ({why}), searching live as usual")
            return {"verdict": "unmade"}
        return {"verdict": "made", "leads": keep, "results": results, "threads": {}, "data": data, "why": why,
                "info": {**s["info"], "path": "kb"}}

    def gather(self, s: AskState) -> AskState:
        """④ Not enough / cannot tell → search all sources live per the source table; KB entries judged doable go first (at most KB_KEEP_MAX slots, ⛔ not all of them),
        the same M id is removed from the live method-library source (already in keep or judged not doable); live leads ⛔ are not deduped by a KB entry's link (a method's source link
        is often the same forum thread; removing the live hit means the thread is not read and new "expired" replies never reach the summary)."""
        leads, results = gather(self.rec, self.tbl, fetch=self.fetch, search=self.search, load_star=self.load_star, now=self.now,
                                sleep=self.sleep, log=self.log, extra=self.extra, search_star=self.search_star)
        leads = renderable(leads, self.now)
        keep, dropped = s.get("keep") or [], s.get("dropped") or set()
        if keep or dropped:
            refs = set(dropped) | {x["kb_ref"] for x in keep if x.get("source") == "methods"}
            rest = [x for x in leads if not (x.get("source") == "methods" and any(x["title"].startswith(f"〔{r}〕") for r in refs if r))]
            leads = (keep[:KB_KEEP_MAX] + rest)[:MAX_LEADS]
        return {"verdict": "gathered", "leads": leads, "results": results}

    def read(self, s: AskState) -> AskState:
        """Read threads only with a model (OP + newest 25 posts); reread intent and KB snapshot from the record before synthesis."""
        leads = s["leads"]
        threads = read_threads(leads, fetch=self.fetch, sleep=self.sleep, log=self.log) if self.agent is not None and leads else {}
        _fresh(self.rec, self.extra)
        return {"verdict": "read", "threads": threads}

    def synth(self, s: AskState) -> AskState:
        """⑤ The thinking tier summarizes "most feasible now" (`answer.synthesize`, exit gate checked each time); no model / failed → data None + reason (degraded version)."""
        leads, threads = s["leads"], s["threads"]
        data, why = A.synthesize(model_question(self.query), A.material(leads, threads), self.rec.get("kb"), self.agent, self.now,
                                 gate=exit_gate(self.query, self.rec, leads, threads, s["results"], self.tbl, self.now),
                                 log=self.log)
        return {"verdict": "synthesized", "data": data, "why": why}

    # ---------------- routing (one test per edge: tests/test_deals_graph.py)
    @staticmethod
    def after_kb(s: AskState) -> str:
        v = s.get("verdict")
        return v if v in ("no_model", "empty") else "found"

    @staticmethod
    def after_judge(s: AskState) -> str:
        return "enough" if s.get("verdict") == "enough" else "short"

    @staticmethod
    def after_kb_synth(s: AskState) -> str:
        return "made" if s.get("verdict") == "made" else "unmade"

    def build(self) -> Any:
        nodes = {n: getattr(self, n) for n in ("kb", "judge", "kb_synth", "gather", "read", "synth")}
        return FG.build(AskState, nodes, entry="kb", name=ASK_FLOW,
                        edges=[("gather", "read"), ("read", "synth"), ("synth", FG.END)],
                        branches={
                            "kb": (self.after_kb, {"no_model": "gather", "empty": "gather", "found": "judge"}),
                            "judge": (self.after_judge, {"enough": "kb_synth", "short": "gather"}),
                            "kb_synth": (self.after_kb_synth, {"made": FG.END, "unmade": "gather"}),
                        })


ASK_FLOW, JOB_FLOW = "deals-answer", "deals-live-job"
#: "not synthesized" reasons counted as temporary (model unavailable / rate-limited / timeout; search took too long to leave synthesis time): a how-to question is then recorded failed, retryable
RETRYABLE_WHY = (A.WHY_DOWN, A.WHY_LATE)


def answer_flow(rec: dict, tbl: S.Table, *, fetch, search, load_star, now: datetime, sleep=time.sleep, log=_log,
                extra: dict | None = None, search_star=None, agent=None, judge_agent=None):
    """Run the ask graph `AskFlow` once → (leads, source results, threads read, validated synthesis | None, reason not synthesized, flow info). peek uses it directly;
    run_job uses it in node `JobFlow.answer` (on error DMs that the search failed). Errors from nodes are raised to the caller as they are."""
    s = AskFlow(rec, tbl, fetch=fetch, search=search, load_star=load_star, now=now, sleep=sleep, log=log, extra=extra,
                search_star=search_star, agent=agent, judge_agent=judge_agent).build().invoke({})
    return s["leads"], s["results"], s.get("threads") or {}, s.get("data"), s.get("why", ""), s["info"]


def _fresh(rec: dict, extra: dict) -> None:
    """Before synthesis reread the intent and KB snapshot from the record (the same card may first start a job as a rewritten generic search; when the original own-card question arrives,
    `live.start` hands "what is being asked this time" to the running job); unreadable → keep what was claimed."""
    f = extra.get("fresh")
    try:
        r = f() if callable(f) else None
    except Exception:  # the reread is incidental: a broken state file keeps what was claimed
        r = None
    if isinstance(r, dict):
        for k in ("intent", "kb"):
            if r.get(k) is not None:
                rec[k] = r[k]


class JobState(TypedDict, total=False):
    """State of the background job graph (⛔ checkpoint: the record file claim → pushing → done / failed is the only source of truth; pushing is recorded before the push)."""
    verdict: str
    rc: int                 # exit code: 0 finished; 1 bad record / cannot claim / pre-push check failed
    leads: list
    results: dict
    threads: dict
    data: dict | None
    why: str
    info: dict
    complete: bool          # every connected source was fully searched
    done: bool              # record done (same question not searched again for 6 h) / False = record failed (searchable again after 10 min)
    title: str
    body: str
    unmade: str             # reason not synthesized; empty = the synthesized version was sent
    st: str                 # push result


class JobFlow:
    """Deals live-search background job graph: claim → answer (`AskFlow`, errors count as search failed) → tally (fully searched?) → compose
    (build + exit gate) → begin (re-check under lock, record pushing) → push (push, record final state) → [sediment into the method library] → report.
    No checkpointer: pushing is recorded before the push (exiting before recording = outcome unknown, `live.decide` says unsure, ⛔ immediately search and push again);
    the two external side effects, push and method-library write, each have their own node (push / sediment); the job record is saved by the node concerned; a process dying after push and before saving =
    the record stays pushing (also unsure, ⛔ rely on a node rerun)."""

    def __init__(self, store: L.Store, job: str, *, fetch, search, push, agent=None, load_star=None, tbl: S.Table | None = None,
                 extra: dict | None = None, clock=lambda: datetime.now(timezone.utc), sleep=time.sleep, log=_log,
                 search_star=None, judge_agent=None):
        self.store, self.job, self.push_fn, self.clock, self.sleep = store, job, push, clock, sleep
        self.fetch, self.search, self.load_star, self.search_star = fetch, search, load_star, search_star
        self.agent, self.judge_agent, self.tbl, self.extra = agent, judge_agent, tbl, extra
        self.log = lambda m: log(f"{job}: {m}")
        self.rec: dict = {}
        self.now = clock()

    # ---------------- nodes
    def claim(self, s: JobState) -> JobState:
        """Claim (under lock, only one process runs)."""
        rec = L.claim(self.store, self.job, self.now, os.getpid())
        if rec is None:
            self.log("record missing / not running / claimed by another process, not running")
            return {"verdict": "gone", "rc": 1}
        self.rec, self.tbl, self.load_star = rec, self.tbl or table(), self.load_star or _real_star
        return {"verdict": "claimed"}

    def answer(self, s: JobState) -> JobState:
        """Run the ask graph; an unexpected search error → treat all sources as failed and still DM that the search failed (Elsa promised a DM after searching)."""
        try:
            leads, results, threads, data, why, info = answer_flow(
                self.rec, self.tbl, fetch=self.fetch, search=self.search, load_star=self.load_star, now=self.now, sleep=self.sleep,
                log=self.log, extra={**(self.extra or {}), "fresh": lambda: self.store.load(self.job)},
                search_star=self.search_star, agent=self.agent, judge_agent=self.judge_agent)
        except FG.FlowError:          # the graph definition / routing is wrong: every job would hit it, ⛔ swallow it as "search failed"
            raise
        except Exception as e:  # a parse / filter bug ⛔ leaves the job stuck in running with no DM
            self.log(f"error while searching {type(e).__name__}: {str(e)[:160]}, DMing as search failed")
            return {"verdict": "crashed", "leads": [], "threads": {}, "data": None, "why": "模型整理还没接上", "info": {"path": "live"},
                    "results": {x.id: ({"status": "failed", "why": "这次没查成", "detail": type(e).__name__} if x.connected
                                       else {"status": "pending", "why": x.why}) for x in self.tbl.sources}}
        return {"verdict": "answered", "leads": leads, "results": results, "threads": threads, "data": data, "why": why, "info": info}

    def tally(self, s: JobState) -> JobState:
        """Found something / every connected source fully searched → done; nothing found but some connected source incomplete (a tag blocked, web search failed) → failed
        (searchable again after 10 min, ⛔ cache as "nothing found" for 6 hours). skipped (source cannot answer this kind of question / no local cache yet) is not incomplete;
        source table unreadable and only the three fallbacks queried ⛔ cache as complete."""
        live = [(x, s["results"].get(x.id) or {}) for x in self.tbl.sources if x.connected]
        complete = not any(r.get("status") == "failed" or (r.get("status") == "ok" and r.get("why")) for _x, r in live)
        live_ok = any(r.get("status") == "ok" for x, r in live if x.kind == "live")
        complete = complete and not is_fallback(self.tbl)
        return {"verdict": "tallied", "complete": complete, "done": bool(s["leads"]) or (complete and live_ok)}

    def compose(self, s: JobState) -> JobState:
        """Build the DM + exit gate. Send even if it fails (Elsa promised a DM after searching), but ⛔ record as searched and cache for 6 hours: record failed.
        A how-to question with a model that was not synthesized for a temporary reason (model unavailable / rate-limited / timeout, no synthesis time, only degraded leads sent) is also recorded failed:
        restartable after 10 min, ⛔ reuse the unsynthesized one for 6 hours. Synthesis rejected by validation / exit gate, likely the same next time, is still recorded done
        (⛔ search every 10 minutes and send the same degraded version)."""
        leads, done = s["leads"], s["done"]
        title, body, bad, unmade = compose(str(self.rec.get("query") or ""), self.rec, leads, s["threads"], s["results"], self.tbl,
                                           s.get("data"), s.get("why", ""), self.now, s["complete"], log=self.log)
        if bad:
            self.log(f"⚠ DM body failed the exit check ({bad}), sending anyway (the exit gate may hand it to a model for rewriting, links may be lost), recorded as incomplete")
            done = False
        elif done and leads and unmade.startswith(RETRYABLE_WHY) and self.rec.get("qtype") == "method":
            self.log(f"a how-to question, not synthesized this time ({unmade[:80]}), recorded as retryable (asking again after 10 min synthesizes anew)")
            done = False
        return {"verdict": "composed", "title": title, "body": body, "unmade": unmade, "done": done}

    def begin(self, s: JobState) -> JobState:
        """Before pushing re-check under lock (still claimed by me, not timed out) and record pushing + result summary; check failed → no push (another job may have started)."""
        leads, unmade, info = s["leads"], s["unmade"], s["info"]
        rec = L.begin_push(self.store, self.job, os.getpid(), self.clock(), {
            "sources": s["results"], "leads_n": len(leads), "push_rid": self.rid(), "analysis": bool(leads) and not unmade,
            "analysis_why": unmade if leads else "", "path": info.get("path", "live"), "kb_judge": info.get("judge"),
            "leads": [{"title": it["title"][:120], "link": it["link"], "source": it["source"]} for it in leads]})
        if rec is None:
            self.log("pre-push check: record no longer claimed by me / job timed out (another job may have started), not pushing")
            return {"verdict": "lost", "rc": 1}
        self.rec = rec
        return {"verdict": "pushing"}

    def push(self, s: JobState) -> JobState:
        """Push (to the thread / DM Alex last asked in) → save the final state before sedimenting (a process exit during the KB write ⛔ leaves it pushing, and the same question would be pushed again after the cooldown)."""
        rec, rid = self.rec, self.rid()
        rt = rec.get("reply_to")          # reread under lock by begin_push: the thread Alex last asked in; none = DM
        try:
            st = self.push_fn(s["title"], s["body"], rid, reply_to=rt) if rt else self.push_fn(s["title"], s["body"], rid)
        except Exception as e:  # push raised = unknown whether it went out: record unknown, ⛔ push again
            self.log(f"DM raised {type(e).__name__}: {str(e)[:120]}, recorded as outcome unknown")
            st = "unknown"
        if isinstance(st, tuple):          # (status, where it actually went: thread / dm): thread reply refused, fell back to DM; later answers ⛔ say it was posted in the thread
            st, rec["delivered_via"] = st
        rec.update(status="done" if s["done"] else "failed", push=st, finished_at=self.clock().isoformat())
        self.store.save(rec)
        return {"verdict": "pushed", "st": st}

    def sediment(self, s: JobState) -> JobState:
        """Put the synthesized live-search conclusion into the KB; written after the push, ⛔ delay the DM. The result only goes into the record, ⛔ no rewrite."""
        self.rec["sediment"] = F.sediment((self.extra or {}).get("mkb"), self.rec, s["data"],
                                          A.material(s["leads"], s["threads"]), self.now, log=self.log)
        self.store.save(self.rec)
        return {"verdict": "sedimented"}

    def report(self, s: JobState) -> JobState:
        leads, done, unmade, rec = s["leads"], s["done"], s["unmade"], self.rec
        self.log(f"{'KB was enough, ' if s['info'].get('path') == 'kb' else ''}"
                 f"{'found ' + str(len(leads)) + ' leads' if leads else ('none relevant' if done else 'search failed / incomplete')}"
                 f"{(', synthesized' if not unmade else ', not synthesized (' + unmade + ')') if leads else ''}, DM {s['st']}"
                 f"{'; ' + rec['sediment'] if rec.get('sediment') else ''}")
        return {"verdict": "reported", "rc": 0}

    def rid(self) -> str:
        return "deals-live-" + self.job

    # ---------------- routing
    @staticmethod
    def after_claim(s: JobState) -> str:
        return "claimed" if s.get("verdict") == "claimed" else "gone"

    @staticmethod
    def after_begin(s: JobState) -> str:
        return "pushing" if s.get("verdict") == "pushing" else "lost"

    @staticmethod
    def after_push(s: JobState) -> str:
        """Sediment only when the live path was synthesized and the DM confirmed delivered (dev sessions default to dry-run pushes returning failed, ⛔ a rehearsal writes into
        the real method library; unknown = the same question may be searched and pushed again after 30 min, do not treat the unconfirmed one as answered)."""
        ok = (s.get("data") is not None and not s.get("unmade") and (s.get("info") or {}).get("path") == "live"
              and s.get("st") == "succeeded")
        return "sediment" if ok else "skip"

    def build(self) -> Any:
        nodes = {n: getattr(self, n) for n in ("claim", "answer", "tally", "compose", "begin", "push", "sediment", "report")}
        return FG.build(JobState, nodes, entry="claim", name=JOB_FLOW,
                        edges=[("answer", "tally"), ("tally", "compose"), ("compose", "begin"), ("sediment", "report"),
                               ("report", FG.END)],
                        branches={
                            "claim": (self.after_claim, {"gone": FG.END, "claimed": "answer"}),
                            "begin": (self.after_begin, {"lost": FG.END, "pushing": "push"}),
                            "push": (self.after_push, {"sediment": "sediment", "skip": "report"}),
                        })


def graphs() -> tuple[Any, Any]:
    """The two compiled graphs (ask graph, job graph) (for doc reconciliation / tests; real runs go through answer_flow / run_job)."""
    ask = AskFlow({}, cast(S.Table, None), fetch=None, search=None, load_star=None, now=datetime.now(timezone.utc)).build()
    return ask, JobFlow(cast(L.Store, None), "x", fetch=None, search=None, push=None).build()


def run_job(store: L.Store, job: str, *, fetch, search, push, agent=None, load_star=None, tbl: S.Table | None = None, extra: dict | None = None,
            clock=lambda: datetime.now(timezone.utc), sleep=time.sleep, log=_log, search_star=None, judge_agent=None) -> int:
    """Run one running record (graph `JobFlow`): claim → ask graph (KB validity first → live search per source table if not enough → summarize) → build + exit gate →
    push → record → synthesized live results go into the method library. agent / judge_agent(prompt, check) → (data | None, info); None = no model (degraded version).
    → exit code (0 finished; 1 record missing / claimed by others / pre-push check failed). The ask graph is compiled once before claiming: a graph definition error (FlowError) ⛔ must not be raised after claiming,
    leaving the record stuck in running for half an hour."""
    graphs()
    final = JobFlow(store, job, fetch=fetch, search=search, push=push, agent=agent, load_star=load_star, tbl=tbl, extra=extra,
                    clock=clock, sleep=sleep, log=log, search_star=search_star, judge_agent=judge_agent).build().invoke({})
    if "rc" not in final:          # the graph ended without an exit code (a new edge bypassed report): ⛔ treat as finished
        raise RuntimeError(f"job graph of {job} ended without an exit code: {final.get('verdict')!r}")
    return final["rc"]


RETRY_AT = F.RETRY_AT
_with_retry_note = F.with_retry_note


def make_agent(deadline: datetime, *, run_agent_fn=None, clock=lambda: datetime.now(timezone.utc), log=_log):
    """agent(prompt, check) → (validated data | None, info) for the summarize step, passed to `answer.synthesize`: `flow.chain_agent` tries ANSWER_CHAIN tier by tier
    (local Qwen with thinking → Codex high → agy gemini high → Claude opus high). Each tier's answer must pass check (`answer.check` + exit gate); the rejection reason goes into the prompt and the same tier retries;
    MODEL_LATER_S is reserved before the deadline for each later tier."""
    return F.chain_agent("deals-answer", A.KEYS, deadline, run_agent_fn=run_agent_fn, clock=clock, log=log)


def make_judge(deadline: datetime, *, run_agent_fn=None, clock=lambda: datetime.now(timezone.utc), log=_log):
    """Agent for the validity-judging step (same four-tier chain, shorter limits: JUDGE_*)."""
    return F.chain_agent("deals-judge", F.JUDGE_KEYS, deadline, run_agent_fn=run_agent_fn, clock=clock, log=log,
                         later_s=F.JUDGE_LATER_S, try_min_s=F.JUDGE_TRY_MIN_S, attempt_max_s=F.JUDGE_ATTEMPT_MAX_S)


def _real_fetch(url: str) -> bytes:
    return W.fetch_real(url, W.load_config()["user_agent"])


def _real_search(q: str) -> dict:
    from gideon.connectors import web as WEB
    return WEB.web_search(q, purpose="gideon.deals-live")


def real_star_search():
    """-> search(source id, word) -> community items: build a `zsxq.Client` from the group id / secret name registered for this source in config/deals.toml
    (one per job, credentials only in memory), GET on-site search (`zsxq.search_url`, allow-listed path, signed headers) -> `zsxq.parse(search=True)`; if the API accepts and returns
    new credentials -> `Client.rotate` writes them back (same as the watcher). Source not registered / disabled -> zsxq.ApiError(secret; same for every word, ⛔ keep hammering)."""
    clients: dict = {}

    def search(source_id: str, word: str) -> list[dict]:
        cfg = next((x for x in W.load_config()["sources"] if x.get("id") == source_id), None)
        if cfg is None or cfg.get("kind") != "zsxq" or cfg.get("enabled") is False:
            raise ZS.ApiError("community source not registered or disabled", "secret")
        gid = str(cfg.get("group_id") or "")
        c = clients.get(source_id)
        if c is None:
            c = clients[source_id] = ZS.Client(secret=str(cfg.get("secret") or ZS.SECRET))
        reply = c.get(ZS.search_url(gid, word))
        if ZS.accepted(reply.body):          # once the API accepts, write back new credentials first: even if the post structure fails to parse, keep them (same as the watcher)
            rot = c.rotate(reply)
            if rot.startswith("failed"):     # community rotated credentials but the secret store write failed: log loudly (the watcher alerts the owner on the next rejection), search still used
                _log(f"⚠ community returned new credentials but writing them to the secret store failed ({rot}); next request may be rejected")
        return ZS.parse(reply.body, gid, reply.sha, search=True)
    return search


def _real_star(source_id: str) -> dict | None:
    """Community local cache: <state dir>/deals/<source id>.topics.json (written by deals-watch). The cached group id must match the group currently registered
    for this source in config/deals.toml (if a source id switches groups, ⛔ use the old group's posts before the new one is first read)."""
    d = ZS.cache_load(ZS.cache_file(L.state_root().parent, source_id))
    want = next((s.get("group_id") for s in W.load_config()["sources"] if s.get("id") == source_id), None)
    if d is not None and str(d.get("group_id") or "") != str(want or ""):
        raise ZS.CacheError("local cache is not for the currently registered group")
    return d


def _real_mails() -> dict | None:
    """Deals mailbox local mail store (first kind = hotmail source in deals.toml; store-only, no push). Not registered -> None (treated as nothing stored yet)."""
    import hotmail as HM
    sid = next((s.get("id") for s in W.load_config()["sources"] if s.get("kind") == "hotmail"), None)
    if not sid:
        return None
    return HM.store_load(HM.store_file(L.state_root().parent, sid))


def rfd_feed_url() -> str:
    """RFD hot-deals feed URL; watch config unreadable -> "" (only this half-source is lost, ⛔ abort the whole live search)."""
    try:
        return next((str(s.get("url") or "") for s in W.load_config()["sources"] if str(s.get("id") or "").startswith("rfd")), "")
    except Exception as e:  # config broken: log loudly, query the other sources
        _log(f"watch config unreadable, RFD hot deals skipped this time: {type(e).__name__}")
        return ""


def real_extra(log=_log) -> dict:
    """Local sources shared by live search / buy: method library, local deals mail, NAS raw text (WeChat groups / RFD), RFD hot-deals feed; if the DB is unreachable those are recorded as not queried."""
    from gideon.deals import methods as M
    from gideon.deals import raw as R
    out = {"load_mails": _real_mails, "feed_url": rfd_feed_url()}
    try:
        kb = K.default_kb()
    except Exception as e:  # DB config broken: method library / NAS raw text recorded as not queried
        log("DB not connected: " + type(e).__name__)
        kb = None
    out["raw"] = R.RawStore(kb.pg, kb.schema) if kb is not None else None
    try:
        out["mkb"] = M.MethodKB(kb.pg, kb.schema, M.load()) if kb is not None else None
    except M.MethodCatalogError as e:
        log(f"method catalog unreadable: {e}")
        out["mkb"] = None
    return out


def _real_push(real: bool):
    def push(title: str, body: str, rid: str, reply_to: dict | None = None):
        """→ status; with reply_to → (status, where it actually went: thread / dm)."""
        from gideon import notifyclient
        got: dict = {}
        st = notifyclient.push(title, body, CATEGORY, rid, service=SERVICE, to=L.OWNER, real=real, reply_to=reply_to, result=got)
        if not reply_to:
            return st
        # same-thread same-text 24h dedup hit (`notify._same_place` only accepts a previous one that really replied into this thread) = the result is in the thread; previous one unconfirmed (still running /
        # read-back mismatch) → record this one as unconfirmed too
        if got.get("deduped"):            # destination follows where the previous one actually went (a system-bot thread may hit Elsa's same-text DM)
            return ("succeeded" if got.get("dedup_status") == "succeeded" else "unknown"), (got.get("dedup_via") or "unknown")
        ds = [d for d in got.get("deliveries") or [] if isinstance(d, dict)]
        if any(d.get("via") == "thread" for d in ds):
            return st, "thread"
        # a delivery list without a thread reply = fell back to DM; no list (timeout unknown / not sent) = destination unknown, ⛔ say DM and make them wait for one never sent
        return st, ("dm" if ds else "unknown")
    return push


def main(argv: list[str] | None = None, *, store: L.Store | None = None, fetch=None, search=None, push=None, load_star=None,
         run_agent_fn=None, clock=lambda: datetime.now(timezone.utc), sleep=time.sleep, out=print, search_star=None) -> int:
    """run always uses the model (`make_agent`, until "start + RUNNING_MAX_S - MODEL_MARGIN_S"); peek does not call the model or read threads by default,
    `--model` reads threads + synthesizes (operator test of the synthesized version; still no push, no record). run_agent_fn / sleep injection = fake runner / no real waits in tests."""
    ap = argparse.ArgumentParser(prog="live", description="Deals live search (background job / operations)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a record (started by Elsa) or run a question on the spot")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--job")
    g.add_argument("--query")
    r.add_argument("--real", action="store_true", help="really DM even in a dev session (default dry-run)")
    p = sub.add_parser("peek", help="search only; print the DM body and exit-gate verdict; no push, no record")
    p.add_argument("--query", required=True)
    p.add_argument("--model", action="store_true", help="also judge KB validity first, read threads + synthesize with a model (four-tier fallback, takes minutes)")
    a = ap.parse_args(argv)
    st = store or L.Store()
    fetch, search, load_star = fetch or _real_fetch, search or _real_search, load_star or _real_star
    # Community on-site full-text search: wired into both run / peek entry points (⛔ local cache only); tests that inject store never touch the secret store / community
    search_star = search_star or (real_star_search() if store is None else None)
    extra = real_extra() if store is None else None       # tests (injected store) do not connect to the DB or read local mail
    t0 = clock()
    agent = make_agent(t0 + timedelta(seconds=L.RUNNING_MAX_S - MODEL_MARGIN_S), run_agent_fn=run_agent_fn, clock=clock)
    judge_agent = make_judge(t0 + timedelta(seconds=F.JUDGE_MAX_S), run_agent_fn=run_agent_fn, clock=clock)
    cat = C.load()
    rec = L.new_record(a.query, cat, actor=L.OWNER, now=t0) if a.query else None
    if a.query and rec is None:
        out("no searchable words in the question")
        return 1
    if a.cmd == "peek":
        now, tbl = clock(), table()
        leads, results, threads, data, why, info = answer_flow(
            rec, tbl, fetch=fetch, search=search, load_star=load_star, now=now, sleep=sleep, extra=extra, search_star=search_star,
            agent=agent if a.model else None, judge_agent=judge_agent if a.model else None)
        if not a.model:
            why = "peek 不调模型"
        made_by = why if data is not None else ""
        title, body, bad, why = compose(a.query, rec, leads, threads, results, tbl, data, why, now)
        out(f"path: {'KB was enough, no live search' if info.get('path') == 'kb' else 'live search'}; validity judge: {info.get('judge')}; synthesis tier: {made_by or 'none'}\n"
            f"question type: {rec['qtype']}; search terms: {' '.join(rec['terms'])}; web search: {rec['web']}; "
            f"community search: {', '.join(L.star_words(rec.get('groups') or []))}; forum full-text: {L.forum_query(rec.get('groups') or [])}\nsources: {results}\n"
            f"synthesis: {'pass' if a.model and leads and not why else (why or 'no leads')}\n"
            f"exit check: {bad or 'pass'}\n— {title}\n{body}")
        return 0
    job = a.job
    if rec is not None:
        rec["manual"] = True
        job = rec["job"]
        with st.lock():
            if st.load(job) is not None:          # same question run twice in the same second: ⛔ overwrite another record / clear the claim
                out(f"job {job} already exists, retry in a second")
                return 1
            st.save(rec)
    try:
        st.path(job)
    except ValueError as e:
        out(str(e))
        return 1
    return run_job(st, job, fetch=fetch, search=search, push=push or _real_push(a.real), agent=agent, load_star=load_star,
                   search_star=search_star, judge_agent=judge_agent,
                   clock=clock, sleep=sleep, extra=extra)


if __name__ == "__main__":
    sys.exit(main())
