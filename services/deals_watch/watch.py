# -*- coding: utf-8 -*-
"""Deals watch (gideon-deals): periodically read-only scrape the public RSS / Atom sites registered in config/deals.toml ->
dedupe by entry id, push only new items -> keyword filter -> executor notify.owner_push (category deals, Elsa DM to the owner).

- Read-only: GET only, no cookies, only the host of the registered URL (https); each response <= MAX_BYTES; DOCTYPE / ENTITY rejected.
- Rate limit: each site throttled by interval_min (hard floor MIN_INTERVAL_MIN), GAP_SECONDS between sites; cron enters every 30 min.
- Only new content: a site's first run only builds a baseline; a failed push is not marked seen and is retried next round with a
  new request_id (at most MAX_TRIES times); unknown is marked seen and never re-pushed.
- Site redesign / unreachable: ALERT_AFTER consecutive rounds without entries -> category deals.ops (system bot, owner only), once per site per day.
- Heat mode (kind = "discourse_heat"): Discourse boards are not pushed per new topic; only topics whose new posts / participants in
  the last N hours cross a threshold (each round snapshots post / participant counts and compares with the window start), each topic
  once; thresholds live in config/deals.toml.
- Filtering is keyword based (code). The push body is assembled by code so it already passes notify.owner_push's plain-language
  exit gate (`plain_body`: three sections + one "细节" (details) line per topic with a clickable link); the gate passes it through and never
  hands it to a model rewrite (a rewrite drops links). Design doc: docs/design/deals.md.
- Per-topic digest (docs/design/deals-digest.md): before pushing a heated topic, read it (topic.py: OP + latest 25 replies) -> the
  injected agent writes what / how / risk / discussion; digest.py verifies quotes verbatim in code. If reading fails, the model is not
  called and the push says so. run(agent=None) = no digest; the production entry main() always wires make_agent (local-first
  Qwen -> Codex -> Claude, each tier verified).
- Knowledge Planet (kind = "zsxq", docs/design/deals-zsxq.md): zsxq.py reads one page of topics with a login token (secret store,
  memory only); the rest follows the new-topic flow. AUTH_ALERT_AFTER consecutive refusals: expired login -> remind the owner via
  Elsa (once per token; after delivery that token is not used for 24 h); signature required -> deals.ops; expiring soon (response
  header X-Expire-In) -> one reminder via Elsa remind_days ahead.
- Hotmail (kind = "hotmail", docs/design/deals-hotmail.md): hotmail.py exchanges the refresh token from the secret store (memory only)
  for a login, reads the newest inbox messages over IMAP read-only, dedupes by Message-ID. Not authorized = skip this round (no
  alert); AUTH_ALERT_AFTER consecutive refusals by Microsoft -> remind the owner via Elsa to re-authorize (once per grant). A match on
  senders (address / domain) or keywords pushes. notify = false = new mail is only stored locally
  (<state dir>/deals/<source id>.mails.json), not pushed (marketing inbox). judge = true = new mail is stored, queued, and each round
  judged one by one by a model (mailjudge.py, local-first, quotes verified in code); only worthwhile ones are pushed and offers go to
  the deals knowledge-base inbox (run_mail_judge, docs/design/deals-mail-judge.md).
"""
from __future__ import annotations

import fcntl
import hashlib
import html
import http.client
import json
import os
import re
import sqlite3
import sys
import time
import tomllib
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from contextlib import closing
from xml.parsers import expat
from datetime import datetime
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))   # sibling topic.py / digest.py (found even when tests load this module by file path)

from gideon import plainout   # plain-language criteria the push body must already satisfy (single source of truth there)
import digest as DG           # per-topic digest: prompt / code checks / rendering
import topic as TP            # forum topic reader (OP + latest 25 replies)
import zsxq as ZS             # Knowledge Planet, read-only
import hotmail as HM          # Hotmail inbox, read-only
import mailjudge as MJ        # per-message model judgement for Hotmail

TZ = ZoneInfo("America/Vancouver")
CONFIG = ROOT / "config" / "deals.toml"
MIN_INTERVAL_MIN = 15          # hard floor between two scrapes of any site (smaller config values are raised to this)
GAP_SECONDS = 3                # seconds between sites within one round
MAX_BYTES = 2_000_000          # per-response cap
TIMEOUT_S = 20
SEEN_CAP = 1000                # seen ids kept per site
HEATED_CAP = 50_000            # topic ids already pushed in heat mode (a few per day: decades; evicted ones could be re-pushed)
KB_PENDING_CAP = 200           # heated topics not yet delivered to the deals KB inbox, kept for the next round
TRIES_CAP = 1000               # heat-mode failure counts for topics not in the pending queue (only failed-then-dropped ones; rare)
# Max items per push; extra ones are summarised as "另有 N 条" ("N more") and go to pending for the next round. Body = three sections + "细节"
# lines; total lines must stay within the plain-language gate's limit (otherwise the gate hands it to a model rewrite and links are
# lost): DETAIL_SLOTS is derived from the gate; with more topics than lines, PER_LINE topics share a line, still at most 10 per push
# (not 5: with 6-10 qualifying topics per round the queue would only grow).
DETAIL_SLOTS = max(1, plainout.MAX_LINES - len(plainout.HEADS))
PER_LINE = 2
MAX_PER_PUSH = min(10, DETAIL_SLOTS * PER_LINE)
PENDING_CAP = 5 * MAX_PER_PUSH # heat-mode pending queue cap: the tail beyond it is dropped (marked pushed)
# With digests: one topic per line (each is a few hundred chars; Feishu's text fallback keeps only the first 4000 chars), at most
# DETAIL_SLOTS topics per push; the rest stay in heat.pending for the next round. Also caps model calls per round.
DIGEST_PER_PUSH = DETAIL_SLOTS
TEXT_MAX = 3600                # cap on heat push title + body: when Feishu rejects card / rich text the plain-text fallback keeps 4000 chars (lark_render); margin left
MAX_TRIES = 3                  # rounds a failed batch is retried before giving up (marked seen, logged)
DIGEST_ARCHIVE = "digests.jsonl"   # per-topic digests archived under <deals state dir>/ for the KB (only real rounds write it)
ALERT_AFTER = 3                # consecutive failed rounds before alerting (occasional site jitter stays quiet)
AUTH_ALERT_AFTER = 2           # consecutive refusals (expired login / bad signature) before reminding (2 rounds ~ 4 hours)
CATEGORY, OPS_CATEGORY = "deals", "deals.ops"
KINDS = ("feed", "discourse_heat", "zsxq", "hotmail")
REMIND_DAYS = (0, 14)          # Knowledge Planet: days before login expiry to remind (0 = only when it actually expires)
HEAT_KEYS = {"window_hours": (1, 48), "min_new_posts": (1, 10_000), "min_new_participants": (1, 10_000)}
# Discourse RSS description = OP body + <p><small>4 个帖子 - 3 位参与者</small></p> (English "4 posts - 3 participants"; post count
# includes the OP) + <p><a href="<topic link>">阅读完整话题</a></p> ("read full topic"). The body can contain the same text (quoting another topic,
# pasted <small>), so only accept: a <p> that is entirely the stats, immediately followed only by the link paragraph whose href is
# this item's <link>, anchored at the end of the description. Anything else = unparseable (redesign -> consecutive-failure alert);
# never fall back to numbers in the body (that would mis-push and suppress the alert). The only unrecognisable case left is a template
# that drops the stats while the body's last paragraph happens to be exactly <p><small>stats</small></p> - structurally identical.
# Inside tags use [^<>]*: with [^>]* a run of unclosed "<p" scans to the same > from every start (quadratic);
# href is extracted separately with HREF_RE (folding it into one regex backtracks).
COUNTS_RE = re.compile(r"<p\b[^<>]*>\s*<small\b[^<>]*>\s*(\d[\d,]*)\s*(?:个帖子|posts?)\s*[-–]\s*(\d[\d,]*)\s*"
                       r"(?:位参与者|participants?)\s*</small>\s*</p>\s*<p\b[^<>]*>\s*<a\b([^<>]*)>[^<>]*</a>\s*</p>\s*\Z", re.I)
HREF_RE = re.compile(r'(?<![\w:-])href\s*=\s*"([^"]*)"', re.I)   # not \bhref: data-href / xlink:href would match too
MATCHES = ("all", "keywords")


class ConfigError(ValueError):
    pass


class FeedError(Exception):
    """Unreachable / not RSS or Atom / no entries. kind: http / format / empty."""

    def __init__(self, msg: str, kind: str):
        super().__init__(msg)
        self.kind = kind


# ---------------------------------------------------------------- config

def load_config(path: Path = CONFIG) -> dict:
    """-> {"defaults":..., "filter": {"keywords": [...], "exclude": [...]}, "sources": [...]}; invalid entries raise ConfigError."""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    dfl = raw.get("defaults") or {}
    flt = raw.get("filter") or {}
    out, ids = [], set()
    for s in raw.get("source") or []:
        sid = str(s.get("id") or "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", sid) or sid in ids:
            raise ConfigError(f"invalid or duplicate source id: {sid!r}")
        ids.add(sid)
        kind = s.get("kind", "feed")
        if kind not in KINDS:
            raise ConfigError(f"{sid}: kind must be one of {KINDS}")
        star = _zsxq_cfg(sid, s) if kind == "zsxq" else None
        mail = _hotmail_cfg(sid, s) if kind == "hotmail" else None
        if mail and not HM.store_id_ok(sid):            # stored mail files are named by source id: reject ids that cannot fit at config time
            raise ConfigError(f"{sid}: source id too long for a kind=hotmail mail-store file name")
        url = star["url"] if star else mail["url"] if mail else str(s.get("url") or "")
        if not mail and (urlparse(url).scheme != "https" or not urlparse(url).hostname):
            raise ConfigError(f"{sid}: url must be https: {url!r}")
        heat = _heat_cfg(sid, url, s) if kind == "discourse_heat" else None
        match = s.get("match", "all" if heat or star or mail else "keywords")   # the Planet is a curated paid group and this inbox only gets deals: push all by default
        if heat and match != "all":                      # heat mode does not filter by words (only marks ⭐); keywords here would look like filtering
            raise ConfigError(f"{sid}: kind=discourse_heat only supports match=all (keywords only mark ⭐ and sort first)")
        if match not in MATCHES:
            raise ConfigError(f"{sid}: match must be one of {MATCHES}")
        kws = [str(k) for k in s.get("keywords") or []]
        if match == "keywords" and not (kws or flt.get("keywords") or (mail or {}).get("senders")):
            raise ConfigError(f"{sid}: match=keywords but neither this source nor [filter] has keywords (would never push)")
        notify = s.get("notify", True)                  # false = read and store locally / send to KB, never push (marketing inbox)
        if not isinstance(notify, bool):
            raise ConfigError(f"{sid}: notify must be true / false: {notify!r}")
        if not notify and kind != "hotmail":            # only mail has a store-only destination (local mail store); elsewhere it would silently drop content
            raise ConfigError(f"{sid}: notify = false is only supported for kind=hotmail (other sources have no local store; items would be read and dropped)")
        if kind != "hotmail" and ("judge" in s or "skip_senders" in s):   # only mail has stored messages to judge (avoid a config that looks like judging)
            raise ConfigError(f"{sid}: judge / skip_senders are only supported for kind=hotmail")
        ent = {"id": sid, "title": str(s.get("title") or sid), "kind": kind, "url": url, "match": match,
               "keywords": kws, "enabled": bool(s.get("enabled", True)), "notify": notify,
               "interval_min": max(MIN_INTERVAL_MIN, int(s.get("interval_min") or dfl.get("interval_min") or 60))}
        if heat:
            ent.update(heat)
        if star:
            ent.update(star)
        if mail:
            ent.update(mail)
        out.append(ent)
    return {"user_agent": str(dfl.get("user_agent") or "Gideon-deals/0.1"),
            "filter": {"keywords": [str(k) for k in flt.get("keywords") or []],
                       "exclude": [str(k) for k in flt.get("exclude") or []]},
            "sources": out}


def _heat_cfg(sid: str, url: str, s: dict) -> dict:
    """Heat-mode config: extra_urls (same-host https, e.g. site-wide hot.rss / top.rss), categories (only these board names), [heat] thresholds."""
    host = urlparse(url).hostname
    extra = [str(u) for u in s.get("extra_urls") or []]
    for u in extra:
        if urlparse(u).scheme != "https" or urlparse(u).hostname != host:
            raise ConfigError(f"{sid}: extra_urls must be https on the same host as url: {u!r}")
    cats = [str(c) for c in s.get("categories") or []]
    if extra and not cats:
        raise ConfigError(f"{sid}: extra_urls (site-wide feeds) require categories, otherwise other boards get pushed too")
    h = s.get("heat") or {}
    out = {}
    for k, (lo, hi) in HEAT_KEYS.items():
        v = h.get(k)
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            raise ConfigError(f"{sid}: heat.{k} must be an integer in {lo}..{hi}: {v!r}")
        out[k] = v
    return {"extra_urls": extra, "categories": cats, "heat": out}


def _zsxq_cfg(sid: str, s: dict) -> dict:
    """Knowledge Planet config: group_id (code builds the URL; no hand-written url), secret (token name in the secret store), remind_days (days before expiry to remind)."""
    gid = str(s.get("group_id") or "")
    if not ZS.GROUP_RE.fullmatch(gid):
        raise ConfigError(f"{sid}: kind=zsxq needs group_id (digits only): {gid!r}")
    if s.get("url"):
        raise ConfigError(f"{sid}: kind=zsxq derives its URL from group_id; do not set url")
    secret = str(s.get("secret") or ZS.SECRET)
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,60}", secret):
        raise ConfigError(f"{sid}: invalid secret name: {secret!r}")
    days = s.get("remind_days", 2)
    lo, hi = REMIND_DAYS
    if not isinstance(days, int) or isinstance(days, bool) or not lo <= days <= hi:
        raise ConfigError(f"{sid}: remind_days must be an integer in {lo}..{hi}: {days!r}")
    return {"url": ZS.topics_url(gid), "group_id": gid, "secret": secret, "remind_days": days}


def _hotmail_cfg(sid: str, s: dict) -> dict:
    """Hotmail config: user (mail address), secret (refresh-token name in the secret store), client_id (defaults to Thunderbird's
    public id), senders (full addresses, or "domain / @domain" incl. subdomains; a match on these or keywords pushes). The server is
    fixed in code; no url."""
    user = str(s.get("user") or "")
    if not HM.USER_RE.fullmatch(user):
        raise ConfigError(f"{sid}: kind=hotmail needs user (mail address): {user!r}")
    if s.get("url"):
        raise ConfigError(f"{sid}: kind=hotmail has its server fixed in code; do not set url")
    secret = str(s.get("secret") or HM.TOKEN_NAME)
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,60}", secret):
        raise ConfigError(f"{sid}: invalid secret name: {secret!r}")
    cid = str(s.get("client_id") or HM.CLIENT_ID)
    if not HM.CLIENT_RE.fullmatch(cid):
        raise ConfigError(f"{sid}: client_id must be a lowercase GUID: {cid!r}")
    lists = {}
    for key in ("senders", "skip_senders"):
        lists[key] = [str(x).strip().lower() for x in s.get(key) or []]
        bad = [x for x in lists[key] if not HM.SENDER_RE.fullmatch(x)]
        if bad:
            raise ConfigError(f"{sid}: {key} accepts only full mail addresses or domains: {bad[0]!r}")
    judge = s.get("judge", False)                       # true = every new message is judged by a model; only worthwhile ones are pushed (mailjudge)
    if not isinstance(judge, bool):
        raise ConfigError(f"{sid}: judge must be true / false: {judge!r}")
    return {"url": f"imaps://{HM.HOST}:{HM.PORT}/INBOX", "user": user, "secret": secret, "client_id": cid, **lists,
            "judge": judge}


# ---------------------------------------------------------------- fetch / parse

def fetch_real(url: str, ua: str) -> bytes:
    """Read-only GET without cookies; rejects redirects to another host / non-https and responses over MAX_BYTES."""
    host = urlparse(url).hostname

    class _Same(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            u = urlparse(newurl)
            if u.scheme != "https" or u.hostname != host:
                raise FeedError(f"redirect to {u.scheme}://{u.hostname} rejected", "http")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(_Same)
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/rss+xml, application/atom+xml, */*"})
    try:
        with opener.open(req, timeout=TIMEOUT_S) as r:
            data = r.read(MAX_BYTES + 1)
    except FeedError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as e:   # HTTP 403 / timeout / DNS / dropped stream all mean "unreachable this round"
        raise FeedError(f"fetch failed: {type(e).__name__}: {str(e)[:120]}", "http") from None
    if len(data) > MAX_BYTES:
        raise FeedError(f"response exceeds {MAX_BYTES} bytes", "http")
    return data


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name: str):
    return next((c for c in el if _local(c.tag) == name), None)


def _text(el) -> str:
    return html.unescape((el.text or "").strip()) if el is not None else ""


def _no_dtd(data: bytes) -> None:
    """Pre-scan with expat (it detects the encoding from the XML declaration / BOM, UTF-16 included): reject DOCTYPE / entity
    declarations (HTML challenge pages, entity-expansion attacks). Searching a UTF-8 decode for strings is bypassable via UTF-16."""
    def deny(*_a):
        raise FeedError("response has DOCTYPE / ENTITY (likely an HTML challenge page); not parsed", "format")
    p = expat.ParserCreate()
    p.StartDoctypeDeclHandler = deny
    p.EntityDeclHandler = deny
    p.Parse(data, True)


def _counts(desc: str, link: str) -> tuple[int | None, int | None]:
    """Discourse stats at the end of description -> (posts, participants); if the tail is not "stats + read-more link to this topic
    (link)" -> (None, None) (stats inside the body do not count; without a topic link it cannot be recognised)."""
    m = COUNTS_RE.search(desc)
    href = HREF_RE.search(m.group(3)) if m else None
    if not link or href is None or html.unescape(href.group(1)).strip() != link:
        return None, None
    return int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))


def _root(data: bytes):
    """Bytes -> XML root: expat rejects DOCTYPE / ENTITY first, then parse; invalid -> FeedError(format)."""
    try:
        _no_dtd(data)
        return ET.fromstring(data)
    except (expat.ExpatError, ET.ParseError, LookupError, ValueError) as e:
        # unknown encodings raise LookupError; unsupported multibyte encodings and UnicodeError surface as ValueError.
        raise FeedError(f"not valid XML: {e}", "format") from None


def parse_feed(data: bytes) -> list[dict]:
    """RSS 2.0 / Atom -> [{"id","title","link","categories","published"}] (feed order kept, usually newest first).
    Not RSS / Atom -> FeedError(format); no valid entry at all -> FeedError(empty) (a site-redesign signal)."""
    root = _root(data)
    kind = _local(root.tag)
    if kind == "rss":
        ch = _child(root, "channel")
        entries = [c for c in (ch if ch is not None else []) if _local(c.tag) == "item"]
    elif kind == "feed":
        entries = [c for c in root if _local(c.tag) == "entry"]
    else:
        raise FeedError(f"root element is <{kind}>, not RSS / Atom", "format")
    out = []
    for e in entries:
        title = re.sub(r"\s+", " ", _text(_child(e, "title")))
        link = _text(_child(e, "link"))
        if not link:                                     # Atom: <link rel="alternate" href=.../> (ignore other rels such as enclosure)
            link = next(((c.get("href") or "").strip() for c in e if _local(c.tag) == "link"
                         and c.get("rel", "alternate") == "alternate" and c.get("href")), "")
        guid = _text(_child(e, "guid")) or _text(_child(e, "id")) or link
        cats = []
        for c in e:
            if _local(c.tag) == "category":
                v = _text(c) or (c.get("label") or c.get("term") or "").strip()
                if v:
                    cats.append(html.unescape(v))
        pub = _text(_child(e, "pubDate")) or _text(_child(e, "published")) or _text(_child(e, "updated"))
        desc = _child(e, "description")                  # not _text: another unescape would turn a literal &lt;small&gt; in the body into a real tag
        posts, parts = _counts((desc.text or "") if desc is not None else "", link)
        if title and guid:
            out.append({"id": guid, "title": title, "link": link, "categories": cats, "published": pub,
                        "posts": posts, "participants": parts,
                        "pinned": _text(_child(e, "topicPinned")).lower() == "yes"})
    if not out:
        raise FeedError("feed has no entry with a title and id (site may have been redesigned)", "empty")
    return out


# ---------------------------------------------------------------- filter

def kw_hits(text: str, keywords) -> list[str]:
    """Matched keywords (in keywords order, deduped). ASCII words match whole-word, case-insensitive (Bell does not hit Barbell); CJK words match as substrings."""
    hits = []
    for k in keywords:
        k = k.strip()
        if not k or k in hits:
            continue
        if k.isascii():
            ok = re.search(rf"(?<![A-Za-z0-9]){re.escape(k)}(?![A-Za-z0-9])", text, re.I) is not None
        else:
            ok = k.lower() in text.lower()
        if ok:
            hits.append(k)
    return hits


def select(items: list[dict], source: dict, flt: dict) -> list[tuple[dict, list[str]]]:
    """New entries to push -> [(entry, hits)]; entries with hits first, the rest in original order. exclude hits are never pushed;
    match=keywords pushes only hits (global or per-source words; for mail also registered senders). Planet / mail words are also
    searched in the body (text)."""
    words = list(dict.fromkeys(flt.get("keywords", []) + source.get("keywords", [])))
    picked = []
    for it in items:
        text = " ".join([it["title"], *it["categories"], str(it.get("text") or "")])
        if kw_hits(text, flt.get("exclude", [])):
            continue
        hits = kw_hits(text, words) + HM.sender_hits(it.get("from_addr") or "", source.get("senders") or [])
        if source["match"] == "all" or hits:
            picked.append((it, hits))
    return sorted(picked, key=lambda p: not p[1])


# ---------------------------------------------------------------- topic reading + digest

def read_topic(link: str, feed_url: str, fetch) -> dict:
    """Topic link -> thread (OP + latest 25 replies, topic.from_root). Same read-only path as the feed: same-host https GET, no
    cookies, <= MAX_BYTES, expat rejects DOCTYPE / ENTITY. Unreadable -> TP.TopicError(link / http / format / empty)."""
    url = TP.topic_rss(link, feed_url)
    if not url:
        raise TP.TopicError("not a topic link on this forum", "link")
    try:
        return TP.from_root(_root(fetch(url)), url)
    except FeedError as e:
        raise TP.TopicError(f"{e}", e.kind) from None


def make_digest(agent, fetch, *, log=print, archive: Path | None = None, sleep=time.sleep):
    """-> digest(src, item) -> summary dict (result of digest.summarize). Reads the topic first: unreadable -> {"ok": False, "why":
    not read}; never summarise from the title / RSS excerpt alone (the OP and replies must be read). agent: see digest.summarize;
    archive = jsonl copy of digests. GAP_SECONDS between topic reads (back-to-back hits trigger a Cloudflare challenge)."""
    calls = [0]
    # "why" strings below are rendered into the family-facing push (Chinese by design).

    def run(src: dict, item: dict) -> dict:
        if calls[0]:
            sleep(GAP_SECONDS)
        calls[0] += 1
        try:
            th = read_topic(item.get("link") or "", src["url"], fetch)
        except TP.TopicError as e:
            log(f"[{src['id']}] 「{item['title'][:30]}」topic read failed ({e.kind}): {e}")
            return {"ok": False, "why": "没读到帖子(主楼和回复都没读到)"}
        except Exception as e:                           # forum content is wild: unexpected bad data only means this topic was not read; never abort the whole push
            log(f"[{src['id']}] 「{item['title'][:30]}」topic read error: {type(e).__name__}: {str(e)[:120]}")
            return {"ok": False, "why": "没读到帖子(主楼和回复都没读到)"}
        d = DG.summarize(th, agent, log=lambda m: log(f"[{src['id']}] 「{item['title'][:30]}」{m}"))
        log(f"[{src['id']}] 「{item['title'][:30]}」read OP + {len(th['posts'])} replies, "
            + (f"digest done ({d.get('by') or '?'})" if d["ok"] else f"no digest: {d['why']}"))
        if d["ok"] and archive is not None:
            DG.archive(archive, {"at": time.time(), "source": src["id"], "id": item["id"], "title": item["title"],
                                 "link": item.get("link") or "", "thread_note": th["note"], "digest": d})
        return d
    return run


# ---------------------------------------------------------------- digest model
# Local-first runner.CHAIN (Qwen on the local box -> Codex -> Claude); each tier is called separately and its output must pass
# digest.check; on failure the reason is fed back to the same tier once, then the next tier is tried. Measured on a 25-reply topic:
# local ~250 s, Codex ~60 s, both usable. Time budget: at most DIGEST_POST_S per topic and DIGEST_ROUND_S for all topics in a round
# (cron enters every 30 min under watch.lock; overruns make the next round log "previous round still running"); DIGEST_RESERVE_S is
# kept for later tiers, and if less than DIGEST_MIN_S is left for the local tier it goes straight to cloud. tools=none (cloud tiers
# have no web access yet).
DIGEST_TASK = "deals-digest"
DIGEST_TIER_TRIES = 2                                     # calls per tier (the 2nd carries the rejection reason)
DIGEST_POST_S = 12 * 60
DIGEST_ROUND_S = 25 * 60
DIGEST_ATTEMPT_S = {"qwen": 420, "codex": 300, "agy": 300, "claude": 300}   # max wait per call
DIGEST_MIN_S = {"qwen": 180, "codex": 90, "agy": 90, "claude": 90}       # skip the tier if less than this is left
DIGEST_RESERVE_S = {"qwen": 0, "codex": 150, "agy": 120, "claude": 120}   # time reserved for this tier (earlier tiers may not eat it)
DIGEST_RESERVE_TIERS = 2                                  # reserve for at most this many later tiers (4 tiers near month end: the last is a spare, do not squeeze local)
DIGEST_PROMPT_MAX_BYTES = 110_000                         # `claude -p` single-argument limit (as in deals_kb/answer.py); topic text is capped by topic.TOTAL_MAX


def make_agent(*, run_agent_fn=None, log=print, clock=time.monotonic):
    """-> agent(prompt, check) -> (checked data | None, note), used by digest.summarize (via make_digest). Calls
    gideon.agents.runner tier by tier: `run_agent_fn(task, chain=(tier,))` (local-first, see above); the local tier gets the raw text
    (it never leaves the home machines), cloud tiers get scrub_for_cloud(text) first. A tier with no result (unavailable / rate
    limited / timeout / crashed) -> next tier; output that is not JSON with MODEL_KEYS or is rejected by check -> retry the same tier
    with the reason. One log line per call (tier, attempt, seconds, result) shows up in cron's watch.log.
    Mail judgement (mailjudge.judge) uses the same agent with its own keys / task / label and post_s per message; the round budget is
    shared (agent.left() = seconds left this round; the judge queue stops on it and never counts "no time" as a failed judgement)."""
    round_end = clock() + DIGEST_ROUND_S

    def agent(text: str, check, *, keys=DG.MODEL_KEYS, task: str = DIGEST_TASK, label: str = "digest",
              post_s: int = DIGEST_POST_S):
        from gideon.agents.high import scrub_for_cloud
        from gideon.agents import runner as R
        fn = run_agent_fn or R.run_agent
        end = min(round_end, clock() + post_s)
        notes = []
        chain = R.active_chain(R.CHAIN)            # current order (agy included; near month end claude before agy)
        for i, name in enumerate(chain):
            later = sum(DIGEST_RESERVE_S.get(n, 0) for n in chain[i + 1:i + 1 + DIGEST_RESERVE_TIERS])
            for k in range(DIGEST_TIER_TRIES):
                left = int(end - clock() - later)
                if left < DIGEST_MIN_S.get(name, 90):
                    notes.append(f"{name}: only {max(left, 0)}s left, not called")
                    break
                body = text if name == "qwen" else scrub_for_cloud(text)
                if name == "claude" and len(body.encode()) > DIGEST_PROMPT_MAX_BYTES:
                    notes.append(f"{name}: prompt is {len(body.encode())} bytes, over the command-line single-argument limit, not called")
                    break
                t0 = clock()
                # timeout is per account of this tier: on timeout the runner returns at once (no account switch); only rate-limit /
                # auth failures (which return fast) switch accounts, so the worst case is one extra account's time
                task_ = R.AgentTask(name=task, prompt=body, expect="json", required_keys=tuple(keys), tools="none",
                                    timeout_sec=min(left, DIGEST_ATTEMPT_S.get(name, 300)), priority="background",
                                    tier="default", max_claude_attempts=2)
                res = fn(task_, chain=(name,))
                secs = int(clock() - t0)
                st = res.attempts[-1].status if res.attempts else ""
                if res.ok:
                    data = DG.tidy(res.data)
                    why = check(data)
                    if not why:
                        log(f"  {label}: {name} attempt {k + 1} {secs}s, passed code checks")
                        return data, f"{name} {secs}s" + (f" (attempt {k + 1})" if k else "") \
                            + (f"; before: {'; '.join(notes)}" if notes else "")
                elif st == "invalid_output" or (st == "failed" and name == "claude" and k + 1 < DIGEST_TIER_TRIES):
                    # the Claude tier also reports "exited normally without valid JSON" as failed (format error vs crash is
                    # indistinguishable): retry once with the format requirement; other tiers' failed means really crashed
                    why = f"要一个 JSON 对象,键:{'、'.join(keys)}"   # fed back into the Chinese model prompt
                else:                                    # tier unavailable / rate limited / timed out / crashed: retrying it won't help, next tier
                    notes.append(f"{name}: {res.summary()}"[:160])
                    log(f"  {label}: {name} attempt {k + 1} {secs}s, no result ({st or '?'})")
                    break
                notes.append(f"{name}: rejected ({why})"[:160])
                log(f"  {label}: {name} attempt {k + 1} {secs}s, failed code checks: {str(why)[:80]}")
                text = DG.retry_note(text, why)
        return None, "; ".join(notes) or "no model tier available"
    agent.left = lambda: round_end - clock()
    return agent


# ---------------------------------------------------------------- push body
# notify.owner_push runs every body through the plain-language gate (plainout): anything not in the three-section form, too many
# lines, or with technical identifiers such as links inside the sections -> model rewrite, which tends to turn links into "帖子 #548204" (post #548204).
# So code assembles a body that already passes and the gate lets it through without a model: the three sections are plain prose, and
# each topic gets one detail line "细节:• ⭐ 【board】[title](link)(delta)" (detail lines may carry links; [text](https://...) is
# clickable in Feishu cards). Titles are user-written: markdown characters become full-width (so a title cannot forge links / tags),
# words the gate blocks (family-facing phrases, internal-process words) become "…". Written as \u escapes: full-width characters
# tend to be normalised back to ASCII on edit / copy and the table would silently break (locked by a test). Backslash would escape
# the following ]; CJK quotes become straight quotes: the gate's draft detector (plainout.drafts) treats ">=30 chars in quotes plus
# 拟 / 发送 (draft / send) on the same line" as a draft awaiting confirmation and rewrites the to-do section.
MD_SAFE = str.maketrans({"[": "\uff3b", "]": "\uff3d", "(": "\uff08", ")": "\uff09", "<": "\uff1c", ">": "\uff1e",
                         "`": "'", "*": "\uff0a", "_": "\uff3f", "~": "\uff5e", "\\": "\uff3c",
                         "\u300c": '"', "\u300d": '"', "\u201c": '"', "\u201d": '"', "\u300e": '"', "\u300f": '"'})
URL_RE = re.compile(r"https?://[^\s]+\Z", re.I)
GATE_WORDS = (plainout.INTERNAL_RE, plainout.FAMILY_BAN_RE)   # patterns the gate blocks anywhere in the body (detail lines included)


def _say(text: str) -> str:
    """Forum text -> one line safe for the push body: collapsed to one line, markdown marks / CJK quotes replaced, gate-blocked words -> "…"."""
    t = " ".join(str(text or "").split()).translate(MD_SAFE)
    for rx in GATE_WORDS:
        t = rx.sub("…", t)
    return t


def _pct(ch: str) -> str:
    return "".join(f"%{b:02X}" for b in ch.encode("utf-8"))


ESC_RE = re.compile(r"%[0-9A-Fa-f]{2}")
SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
AUTH_RE = re.compile(r"(https?://[^/?#]*)(.*)\Z", re.I | re.S)


def _url(link: str, base: str = "") -> str:
    """Topic link -> markdown link target. Relative links (valid in Atom, e.g. /t/42) are resolved against the feed URL; anything that
    is not http(s) afterwards gets no link (Feishu accepts only http / https). After the host: non-ASCII (incl. CJK quotes), brackets
    and angle brackets are percent-encoded (they would cut the markdown link or look like a quote to the draft detector); if the path
    happens to contain an English word the gate blocks (qwen / codex / reviewer in a slug), the first character of the match that is
    not already part of a %XX escape is percent-encoded (same URL), so the body still passes the gate and keeps its links."""
    u = (link or "").strip()
    if u and base and not SCHEME_RE.match(u):
        u = urljoin(base, u)
    if not URL_RE.match(u):
        return ""
    m = AUTH_RE.match(u)
    head, rest = m.group(1), "".join(_pct(c) if ord(c) > 127 or c in "()<>" else c for c in m.group(2))
    for _ in range(20):                                  # encode one char at a time until clean (each pass breaks one match)
        hit = next((h for rx in GATE_WORDS for h in rx.finditer(rest)), None)
        if hit is None:
            break
        esc = {k for e in ESC_RE.finditer(rest) for k in range(e.start(), e.end())}
        k = next((k for k in range(hit.start(), hit.end()) if k not in esc), None)
        if k is None:
            break
        rest = rest[:k] + _pct(rest[k]) + rest[k + 1:]
    return head + rest


def post_line(it: dict, hits: list[str], tail: str = "", base: str = "") -> str:
    """One topic segment (after "细节:"): ⭐(hits) 【board】[title](link) + tail (delta etc.). Says so when there is no usable link.
    base = this site's feed URL (to resolve relative links)."""
    cat = f"【{_say(it['categories'][0])}】" if it.get("categories") else ""
    star = f"⭐({'、'.join(_say(h) for h in hits)}) " if hits else ""
    name, u = _say(it.get("title")) or "(没有标题)", _url(it.get("link") or "", base)
    return f"• {star}{cat}" + (f"[{name}]({u}){tail}" if u else f"{name}{tail}({_say(it.get('nolink')) or '没有原帖链接'})")


def _head(text: str) -> str:
    """The "结论" (conclusion) section: the title derived from the source display name. Path-like "RFD/HotDeals" gets spaces, remaining technical
    identifiers are removed (plainout.scrub), <= 80 chars (so the source name cannot push the whole body into a model rewrite)."""
    t = re.sub(r"\s*/\s*", " / ", _say(text))
    if plainout.JARGON_RE.search(t):
        t = plainout.scrub(t)
    t = t.strip() or "撸毛:有新帖"
    return t if len(t) <= 80 else t[:79] + "…"


def plain_body(head: str, what: str, posts: list[str], todo: str = "不用你做") -> str:
    """Three plain-language sections + detail lines. More topics than DETAIL_SLOTS -> several per line (total lines <= the gate limit)."""
    k = max(1, -(-len(posts) // DETAIL_SLOTS))
    lines = ["  ".join(posts[i:i + k]) for i in range(0, len(posts), k)]
    return "\n".join([f"结论:{_head(head)}", f"发生了什么:{what}", f"要你做什么:{todo}",
                      *(f"细节:{ln}" for ln in lines)])


def plain_problem(body: str) -> str | None:
    """Whether this body passes the push exit gate unchanged (category deals is the Elsa bot = family criteria): the gate checks for
    drafts first, then plain language. Failing = the gate rewrites / calls a model and links may be lost; callers log it."""
    if plainout.drafts(body):
        return "a segment would be taken by the exit gate as a draft awaiting confirmation"
    return plainout.problem(body, family=True)


def _warn_plain(src: dict, body: str, log) -> None:
    """Titles / hits are already cleaned of gate words; if it still fails (e.g. a gate-blocked English word in a link) push anyway but log it."""
    bad = plain_problem(body)
    if bad:
        log(f"[{src['id']}] ⚠ push body fails the plain-language criteria ({bad}): the exit gate will hand it to a model rewrite and links may be lost")


# Push title / body text below is family-facing and stays Chinese by design.
def render(source: dict, picks: list[tuple[dict, list[str]]], *, maybe_gap: bool = False) -> tuple[str, str]:
    title = f"撸毛 · {source['title']}:{len(picks)} 条新的"
    shown = picks[:MAX_PER_PUSH]                         # the rest go to pending for the next round (run_source); only the first MAX_PER_PUSH are listed
    mail = source.get("kind") == "hotmail"
    what = f"{len(shown)} 封新邮件,【】里是发件人,点标题看邮件的网页版" if mail else f"{len(shown)} 条新帖,点下面的标题看原帖"
    if len(picks) > MAX_PER_PUSH:
        what += f";另有 {len(picks) - MAX_PER_PUSH} 条,下一轮接着推"
    if any(it.get("excerpt") or it.get("author") for it, _h in shown):
        what += ",标题后面是开头几句" if mail else ",标题后面是发帖人和开头几句"
    if maybe_gap:
        what += (f"(两次查看之间来了超过 {HM.LATEST} 封,中间可能有漏的)" if mail
                 else "(两次扒取之间新帖超过论坛列表的长度,中间可能有漏的)")
    base = source.get("url") or ""
    return title, plain_body(title, what, [post_line(it, hits, _tail(it), base=base) for it, hits in shown])


def _pend_item(it: dict) -> dict:
    """Strip the full text from pending entries (Planet text is only for keyword filtering; a retry needs title / link / excerpt; keeps the state file small)."""
    return {k: v for k, v in it.items() if k != "text"}


def _tail(it: dict) -> str:
    """Planet topics have no title (title = first body line): append (author): opening sentences, since the first line alone is often unclear. Other sources lack these fields -> empty."""
    who = f"({_say(it['author'])})" if isinstance(it.get("author"), str) and it["author"].strip() else ""
    ex = f":{_say(it['excerpt'])}" if isinstance(it.get("excerpt"), str) and it["excerpt"].strip() else ""
    return who + _sent(it.get("sent_at")) + ex


def _sent(ts) -> str:
    """Mail send time (family time zone). Two messages with the same subject and excerpt thus differ in body - the push service dedupes
    identical content within 24 h and would swallow the second one. Missing / absurd -> empty."""
    try:
        d = datetime.fromtimestamp(float(ts), TZ) if ts is not None and not isinstance(ts, bool) else None
    except (TypeError, ValueError, OverflowError, OSError):
        d = None
    return f"({d.month}-{d.day} {d:%H:%M})" if d else ""


# ---------------------------------------------------------------- state

def default_state_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "deals" / "state.json"


class StateError(Exception):
    """State file exists but is unreadable / corrupt: never treat as a first run (that would swallow new and pending items into a baseline)."""


def load_state(path: Path) -> dict:
    """Missing file -> {} (real first run); present but unreadable / not a JSON object -> StateError."""
    if not path.exists():
        return {}
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise StateError(f"state file {path} unreadable: {type(e).__name__}: {e}") from None
    if not isinstance(d, dict):
        raise StateError(f"state file {path} is not a JSON object")
    return d


def save_state(path: Path, st: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(st, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


def state_for_run(path: Path, *, real: bool, dev: bool) -> Path:
    """In a dev / dispatch session without --real it is a dry run (the executor does not really push and returns failed): run on a
    scratch copy of the real state and never write the real state - otherwise dry-run failures would count toward retries and
    unpushed items would be given up and marked seen."""
    if real or not dev:
        return path
    scratch = path.with_name("state.dry-run.json")
    save_state(scratch, load_state(path))
    return scratch


# ---------------------------------------------------------------- one round

def _push_receipt_status(rid: str, *, store_id: str) -> str | None:
    from gideon.notifyclient import CAP_ID
    from gideon.core.store import default_path

    # rw lets SQLite recover a crash journal but will not recreate a missing database file.
    uri = default_path().resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
        if db.execute("select id from deals_watch_store where slot = 1").fetchone() != (store_id,):
            raise ValueError("executor receipt database was replaced")
        row = db.execute("select capability, status from receipts where request_id = ?", (rid,)).fetchone()
    if row is None:
        return None
    capability, status = row
    return status if capability == CAP_ID else "unknown"


def _prepare_receipt_store(path: Path) -> str | None:
    """Bind the receipt-database id before a new batch starts. Keep old batches if the database is missing or was rebuilt."""
    from gideon.core.store import Store, default_path

    try:
        sources = load_state(path)
    except StateError:
        return ""   # run() handles state errors
    store_key = "_receipt_store"
    pending = any(
        isinstance(batch, dict) and batch.get("preparing") is not True
        for st in sources.values() if isinstance(st, dict)
        for batch in (st.get("inflight"), (st.get("heat") or {}).get("inflight"), st.get("jinflight"))
    )
    try:
        if pending:
            store_id = sources.get(store_key)
            if not isinstance(store_id, str):
                raise ValueError("in-flight batch lacks a receipt-database id")
            _push_receipt_status("", store_id=store_id)
            return store_id
        with closing(Store(default_path()).db) as db:
            db.execute("create table if not exists deals_watch_store (slot integer primary key, id text not null)")
            db.execute("insert or ignore into deals_watch_store values (1, ?)", (uuid.uuid4().hex,))
            store_id, = db.execute("select id from deals_watch_store where slot = 1").fetchone()
    except (sqlite3.Error, OSError, ValueError) as e:
        print(f"receipt database unavailable ({type(e).__name__}); pushes paused this round")
        return None
    if sources.get(store_key) != store_id:
        sources[store_key] = store_id
        save_state(path, sources)
    return store_id


def _recovery_status(src: dict, batch, receipt_status, log) -> str | None:
    """None = receipts checked and the executor never got it. On read failure keep the batch and check again next round."""
    status = "unknown"
    if isinstance(batch, dict) and batch.get("rid") and receipt_status is not None:
        try:
            status = receipt_status(batch["rid"])
        except (sqlite3.Error, OSError, ValueError) as e:
            log(f"[{src['id']}] executor receipt unreadable ({type(e).__name__}); keeping the push batch")
            return "unavailable"
    if status not in (None, "failed", "succeeded"):
        status = "unknown"   # running may already have been sent
    log(f"[{src['id']}] recovering last round's push: {status or 'not received by executor'}")
    return status


def _batch(src: dict, items: list[dict], mode: str = "") -> dict:
    # each attempt gets its own id, so real rounds and dry runs on a copy of the real state never collide.
    return {"rid": f"deals-{src['id']}-{mode}{uuid.uuid4().hex}", "items": items}


def _post_result(src: dict, shown: list[dict], status: str | None, pending: list[dict], log) -> list[str]:
    """Record settled items. Unsubmitted ones keep their try count; failed counts per item."""
    if status in ("succeeded", "unknown", "running"):
        return [p["item"]["id"] for p in shown]
    if status is None:
        pending[:0] = shown
        return []
    done = []
    for p in shown:
        tries = p["tries"] + 1
        if tries >= MAX_TRIES:
            log(f"[{src['id']}] 「{p['item']['title'][:30]}」failed {tries} pushes, giving up")
            done.append(p["item"]["id"])
        else:
            pending.append({**p, "tries": tries})
    return done


def _remember_posts(st: dict, seen_key: str, cap: int, done: list[str]) -> None:
    done_ids = set(done)
    st[seen_key] = (done + [i for i in st.get(seen_key, []) if i not in done_ids])[:cap]


def _posts_recover(src: dict, st: dict, seen_key: str, cap: int, receipt_status, log) -> str | None:
    """Settle the in-flight batch and return the receipt result. None if there is no batch or it was never submitted."""
    batch = st.get("inflight")
    if not batch:
        return None
    # not yet submitted during digesting; preparing is cleared on disk right before the real push.
    preparing = isinstance(batch, dict) and batch.get("preparing") is True
    status = None if preparing else _recovery_status(src, batch, receipt_status, log)
    if status == "unavailable":
        return status
    if isinstance(batch, dict):
        shown = batch["items"]
        ids = {p["item"]["id"] for p in shown}
    else:   # legacy format has ids only; receipts cannot be checked.
        ids = set(map(str, batch))
    pending = [p for p in st.get("pending") or [] if isinstance(p, dict)
               and isinstance(p.get("item"), dict) and p["item"].get("id") not in ids]
    done = _post_result(src, shown, status, pending, log) if isinstance(batch, dict) else list(dict.fromkeys(map(str, batch)))
    _remember_posts(st, seen_key, cap, done)
    _set_or_drop(st, "pending", pending)
    st.pop("inflight")
    return status


def _fetch_failed(src: dict, st: dict, e: FeedError, *, day: str, alert, log) -> int:
    """Main feed unreachable / unparseable: count consecutive failures, alert after ALERT_AFTER rounds (once per site per day). -> 1"""
    st["fails"] = int(st.get("fails", 0)) + 1
    log(f"[{src['id']}] fetch / parse failed (round {st['fails']} in a row, {e.kind}): {e}")
    if st["fails"] >= ALERT_AFTER and st.get("alerted") != day:
        # Alert text below is sent to the owner via Feishu (Chinese by design).
        what = ("可能改版了(解析不出条目)" if e.kind in ("format", "empty")
                else "取不到登录凭证(秘密表)" if e.kind == "secret"
                else "登录被拒(邮箱设置或登录用的应用要改)" if e.kind in ("login", "client") else "连续打不开")
        res = alert(f"撸毛来源「{src['title']}」{what}",
                    f"已连续 {st['fails']} 轮失败:{str(e)[:160]}\n地址:{src['url']}\n要改 config/deals.toml 或解析器(gideon-deals)。",
                    f"deals-alert-{src['id']}-{day}-{st['fails']}")
        log(f"[{src['id']}] alert push: {res}")
        if res in ("succeeded", "unknown"):
            st["alerted"] = day
    return 1


# ---------------------------------------------------------------- Knowledge Planet (docs/design/deals-zsxq.md)

class _Skip(Exception):
    """Skip this round (token already judged dead, secret store still holds the same one, recheck not due): not a failure, no alert."""


# reminders via Elsa (state key -> name in request_id); at most once per token, the key stores the reminded token's sha
REMIND_RID = {"dead_told": "token-dead", "member_told": "member", "expiring_told": "token-expiring"}
REFUSED = ("auth", "member", "sign")


def _remind_send(src: dict, st: dict, r: dict, *, push, save, log) -> str:
    """Push one reminder r = {"key", "sha", "rid", "title", "body"}: persist it as remind_inflight before pushing, record by result after."""
    st["remind_inflight"] = r
    save()
    res = push(r["title"], r["body"], r["rid"])
    st.pop("remind_inflight", None)
    log(f"[{src['id']}] reminder 「{r['title'][:30]}」 (via Elsa): {res}")
    if res in ("succeeded", "unknown"):
        st[r["key"]] = r["sha"]
    return res


def _remind(src: dict, st: dict, key: str, sha: str, title: str, body: str, *, push, save, log) -> str:
    """Remind once via Elsa (failed -> remind again next round). request_id changes every time (the executor replays old results
    for a reused id) and carries a random part: a dev-session dry run uses a copy of the real state with the same counter and must
    not collide with the real id and replay the dry run's failed."""
    n = st["pushes"] = int(st.get("pushes", 0)) + 1
    rid = f"deals-{src['id']}-{REMIND_RID[key]}-{sha[:8]}-{n}-{os.urandom(3).hex()}"
    return _remind_send(src, st, {"key": key, "sha": sha, "rid": rid, "title": title, "body": body},
                        push=push, save=save, log=log)


def _zsxq_recover(src: dict, st: dict, *, push, save, log) -> None:
    """Last round persisted a reminder but exited before recording the result (it may or may not have been pushed): push again with
    the **same request_id and content** - if the executor got it, it only replays that result (no resend); if not, it really pushes
    (never assume delivery, or the owner would never get it)."""
    r = st.pop("remind_inflight", None)
    if not (isinstance(r, dict) and r.get("key") in REMIND_RID
            and all(isinstance(r.get(k), str) and r[k] for k in ("sha", "rid", "title", "body"))):
        return
    log(f"[{src['id']}] last round's reminder result was not recorded (process exited); re-pushing with the same request_id (executor replays, no resend)")
    _remind_send(src, st, {k: r[k] for k in ("key", "sha", "rid", "title", "body")}, push=push, save=save, log=log)


def _refused(st: dict, kind: str, sha: str) -> int:
    """Consecutive rounds of the same refusal kind for the same token (a new token / kind restarts at 1; old failures never count against a new token)."""
    r = st.get("refused") if isinstance(st.get("refused"), dict) else {}
    try:
        n = int(r.get("n") or 0) + 1 if (r.get("kind"), r.get("sha")) == (kind, sha) else 1
    except (TypeError, ValueError, OverflowError):
        n = 1
    st["refused"] = {"kind": kind, "sha": sha, "n": n}
    return n


def _zsxq_items(src: dict, st: dict, client, *, now: float, push, save, log) -> list[dict]:
    """Read one Planet page -> entries; records token lifetime, writes back a rotated token only after parsing succeeds, reminds once
    via Elsa when expiry is near. Failure -> ZS.ApiError; dead token not due for recheck -> _Skip."""
    if client is None:
        raise ZS.ApiError("no Planet client this round (caller did not provide one)", "secret")
    sha = client.sha()
    wait = ZS.skip_dead(st, sha, now)
    if wait is not None:
        raise _Skip(f"login token judged dead and the secret store still holds it; retrying in ~{wait / 3600:.0f} h (no repeated hits on the Planet)")
    reply = client.get(src["url"])
    rot = client.rotate(reply) if ZS.accepted(reply.body) else ""   # API accepted it: write back the new token even if the topic structure is unrecognised
    items = ZS.parse(reply.body, src["group_id"], reply.sha)
    st.pop("refused", None)
    for k in ("dead_told", "member_told"):               # this token works again: remind again if it later dies
        if st.get(k) == reply.sha:
            st.pop(k)
    ZS.note_ok(st, reply.sha, now, reply.expire_in)
    if reply.expire_in is not None:
        # the reminder is sent once; later logs say "already raised" (unknown outcome included, ⛔ do not say delivered) so the tail of the log does not read as never sent
        told = "; expiry reminder for this token already raised, not sending again (see the reminder line for delivery)" if st.get("expiring_told") == reply.sha else ""
        log(f"[{src['id']}] read {len(items)} items; login token has {reply.expire_in / ZS.DAY_S:.1f} days left"
            f" (expires ~{ZS.day(now + reply.expire_in, TZ)}{told})")
    if rot == "ok":
        log(f"[{src['id']}] Planet returned a new login token; written back to the secret store (read-back matches)")
        return items                                     # rotated: no expiry reminder for the old one
    if rot:
        log(f"[{src['id']}] ⚠ Planet returned a new login token but it was not written back ({rot}); using the old one this round")
    left = ZS.expiring(st, reply.sha, now, src["remind_days"])
    if left is not None:
        title, body = ZS.expiring_msg(src["title"], left, ZS.life(st).get(reply.sha, {}), secret=src["secret"], tz=TZ)
        _remind(src, st, "expiring_told", reply.sha, title, body, push=push, save=save, log=log)
    return items


def _zsxq_failed(src: dict, st: dict, e: ZS.ApiError, *, day: str, now: float, push, alert, save, log) -> int:
    """Planet read failed this round. Act only after AUTH_ALERT_AFTER consecutive refusals (same kind, same token):
    auth (expired login) -> tell the owner via Elsa how to replace it (once per token); once delivered the token is judged dead and
    the Planet is not contacted for DEAD_RECHECK_S; member (membership / trial ended, not a member) -> tell once via Elsa, do not ask
    for a new token, keep reading every round (resumes right after renewal); sign -> deals.ops (needs a code change, once a day).
    Others (unreachable / redesign / secret unavailable) go through _fetch_failed (ALERT_AFTER rounds). -> 1"""
    if e.kind not in REFUSED or not e.sha:
        st.pop("refused", None)
        return _fetch_failed(src, st, FeedError(str(e), e.kind), day=day, alert=alert, log=log)
    st["fails"] = 0                                      # got a response (just refused): breaks the unreachable streak so two failures separated by a refusal don't count as consecutive
    n = _refused(st, e.kind, e.sha)
    log(f"[{src['id']}] Planet refused this read (same token, round {n} in a row): {e}")
    if n < AUTH_ALERT_AFTER:
        return 1
    if e.kind == "sign":
        if st.get("alerted") != day:
            title, body = ZS.sign_msg(src["title"], str(e)[:80], rounds=n, url=src["url"])
            res = alert(title, body, f"deals-alert-{src['id']}-sign-{day}-{n}")
            log(f"[{src['id']}] alert push: {res}")
            if res in ("succeeded", "unknown"):
                st["alerted"] = day
        return 1
    key = "member_told" if e.kind == "member" else "dead_told"
    if e.kind == "auth":
        ZS.note_dead(st, e.sha, now, str(e), skip=False)
    if st.get(key) == e.sha:
        log(f"[{src['id']}] already reminded the owner about this token; not again")
    elif e.kind == "member":
        title, body = ZS.member_msg(src["title"], str(e), rounds=n)
        _remind(src, st, key, e.sha, title, body, push=push, save=save, log=log)
    else:
        title, body = ZS.dead_msg(src["title"], str(e), ZS.life(st).get(e.sha, {}), rounds=n, secret=src["secret"], tz=TZ)
        _remind(src, st, key, e.sha, title, body, push=push, save=save, log=log)
    if e.kind == "auth" and st.get(key) == e.sha:        # only after delivery is the token judged dead; on failed keep reading and remind again if still refused
        ZS.note_dead(st, e.sha, now, str(e), skip=True)
        log(f"[{src['id']}] not contacting the Planet with this token for ~{ZS.DEAD_RECHECK_S // 3600} h (a new token in the secret store resumes reading at once)")
    return 1


# ---------------------------------------------------------------- Hotmail (docs/design/deals-hotmail.md)

def _hotmail_recover(src: dict, st: dict, client, *, push, save, log) -> None:
    """Last round persisted an "authorization expired" reminder but did not record the result: re-push with the same request_id
    (_zsxq_recover) only if the secret store still holds that grant; if it changed (owner re-authorized), drop it rather than nag
    about the old grant; if the secret store is unreadable this round, keep it for the next round."""
    r = st.get("remind_inflight")
    if not isinstance(r, dict):
        st.pop("remind_inflight", None)
        return
    try:
        cur = client.sha() if client is not None else None
    except HM.MailError:
        cur = None
    if cur is None:
        return
    if r.get("sha") != cur:
        st.pop("remind_inflight")
        log(f"[{src['id']}] unrecorded expiry reminder belongs to an old grant; secret store has changed, not re-pushing")
        return
    _zsxq_recover(src, st, push=push, save=save, log=log)


def _hotmail_items(src: dict, st: dict, client, *, now: float, log) -> list[dict]:
    """Read the newest inbox messages -> entries (full message only for unseen / not-pending ones; first baseline reads no bodies);
    a rotated refresh token from Microsoft is written back to the secret store when due. Not authorized yet -> _Skip (not a failure,
    no alert, waits for the owner to authorize); other failures -> HM.MailError."""
    if client is None:
        raise HM.MailError("no mail client this round (caller did not provide one)", "secret")
    try:
        client.sha()                                     # read the secret store first: no contact with Microsoft before authorization
    except HM.MailError as e:
        if e.kind == "unauthorized":
            raise _Skip(f"{e}; authorize with: {HM.AUTH_CMD}") from None
        raise
    known = set(st.get("seen") or []) | {p["item"].get("id") for p in st.get("pending") or []
                                         if isinstance(p, dict) and isinstance(p.get("item"), dict)}
    floor = st.get("floor") if isinstance(st.get("floor"), dict) else None
    items = client.latest(known, bodies="seen" in st, floor=floor)
    st.pop("refused", None)
    st.pop("dead_told", None)                            # readable again (old grant recovered / new grant): remind again if it later fails
    v, top = client.uidvalidity, client.top
    if v is not None and (floor is None or floor.get("v") != v):
        st["floor"] = {"v": v, "uid": top or 0}          # messages present at baseline (UID <= this) are never looked at, so deleting newer ones can't resurface old mail as new
        if floor is not None and "seen" in st:           # UIDVALIDITY changed = server renumbered UIDs: new floor = current max UID, no push this round
            raise _Skip(f"inbox UIDVALIDITY changed ({floor.get('v')} -> {v}); rebuilding the baseline from the current inbox, no push this round")  # (never treat old mail as new)
    for it in items:                                     # web-link host contains a gate-blocked word -> drop the link (else the whole body goes to a model rewrite)
        host = urlparse(it.get("link") or "").hostname or ""
        if host and any(rx.search(host) for rx in GATE_WORDS):
            it["link"] = ""
    rot, st["rt"] = client.rotate(st.get("rt"), now)
    if rot == "ok":
        log(f"[{src['id']}] Microsoft returned a new refresh token; written back to the secret store (read-back matches)")
    elif rot:
        log(f"[{src['id']}] ⚠ Microsoft returned a new refresh token but it was not written back ({rot}); keeping the old one")
    log(f"[{src['id']}] inbox: {len(items)} newest messages from the last {HM.SINCE_DAYS} days")
    return items


def _hotmail_failed(src: dict, st: dict, e: HM.MailError, *, day: str, push, alert, save, log) -> int:
    """Inbox read failed this round. Microsoft refused the refresh token (same grant) AUTH_ALERT_AFTER rounds in a row -> remind the
    owner via Elsa to re-authorize (once per grant; failed -> remind again next round if still refused); others (unreachable / IMAP
    login refused / app rejected / secret unavailable) go through _fetch_failed (deals.ops after ALERT_AFTER rounds). -> 1"""
    if e.kind != "auth" or not e.sha:
        st.pop("refused", None)
        return _fetch_failed(src, st, FeedError(str(e), e.kind), day=day, alert=alert, log=log)
    st["fails"] = 0                                      # Microsoft answered (just refused): breaks the unreachable streak
    n = _refused(st, "auth", e.sha)
    log(f"[{src['id']}] Microsoft refused this grant (round {n} in a row): {e}")
    if n < AUTH_ALERT_AFTER:
        return 1
    if st.get("dead_told") == e.sha:
        log(f"[{src['id']}] already reminded the owner about this grant; not again")
        return 1
    title, body = HM.dead_msg(src["title"], str(e), rounds=n, user=src["user"])
    _remind(src, st, "dead_told", e.sha, title, body, push=push, save=save, log=log)
    return 1


def _created_ts(pub: str) -> float | None:
    try:
        return parsedate_to_datetime(pub).timestamp() if pub else None
    except (TypeError, ValueError, IndexError):
        return None


def heat_delta(topic: dict, now: float, window_h: int) -> tuple[int, int]:
    """New (posts, participants) in the last window_h hours. Baseline = estimate at the window start: linear interpolation between the
    last snapshot before the start and the first one after it (using the pre-start snapshot directly would count growth outside the
    window, e.g. a topic that dropped out of the feed for hours and came back). No snapshot before the start: topic created inside the
    window -> baseline (created, 1 post, 1 person) (counting from zero is exact); otherwise -> earliest snapshot in the window (only the
    growth observed in the window; conservative, never cumulative totals as a delta)."""
    snaps = topic["snaps"]
    cur, cutoff = snaps[-1], now - window_h * 3600
    before = [s for s in snaps if s[0] <= cutoff]
    after = next(s for s in snaps if s[0] > cutoff or s is cur)
    created = topic.get("created")
    if before and after[0] > before[-1][0]:
        b = before[-1]
        f = (cutoff - b[0]) / (after[0] - b[0])
        base = [cutoff, round(b[1] + (after[1] - b[1]) * f), round(b[2] + (after[2] - b[2]) * f)]
    elif before:
        base = before[-1]
    elif created is not None and created >= cutoff:
        base = [created, 1, 1]
    else:
        base = after
    return cur[1] - base[1], cur[2] - base[2]


def _heat_when(at: float, now: float | None) -> str:   # returns push text (Chinese by design)
    """Pending topic not judged hot again this round (cooled / left the feed) -> state when it was judged, rather than presenting an old delta as "last N hours"."""
    if now is None or at == now:
        return ""
    try:
        when = datetime.fromtimestamp(at, TZ).strftime("%m-%d %H:%M") if at else "早前"
    except (OverflowError, OSError, ValueError):         # absurd timestamp from bad state: must not crash the round
        when = "早前"
    return when + " 判升温时"


def render_heat(source: dict, rows: list[tuple[dict, list[str]]], *, later: list[dict] = (), now: float | None = None) -> tuple[str, str]:
    """rows = [(pending entry {"item","dp","du","at","w"}, hits)] (<= MAX_PER_PUSH); later = entries that did not fit and go to heat.pending."""
    more = len(later)
    total = len(rows) + more
    late = sum(1 for p in [*(r[0] for r in rows), *later] if _heat_when(p["at"], now))
    if late and late == total:                           # all are catch-up pushes (judged hot earlier, not this round): title must not say "heating up now"
        title = f"撸毛 · {source['title']}:补推 {late} 帖之前升温的"
    else:
        title = f"撸毛 · {source['title']}:{total} 帖正在升温" + (f"(含补推 {late} 帖)" if late else "")
    lines = []
    for p, hits in rows:
        it = p["item"]
        total_posts = f",共 {it['posts']} 帖" if isinstance(it.get("posts"), int) else ""
        lines.append(post_line(it, hits, f"({_heat_when(p['at'], now)}近 {p['w']} 小时 +{p['dp']} 帖 / "
                                         f"+{p['du']} 人{total_posts})" + _digest_seg(p.get("digest")),
                               base=source.get("url") or ""))
    old = sum(1 for p, _h in rows if _heat_when(p["at"], now))    # catch-up topics listed in this push (not the title's count, which includes ones that didn't fit)
    if old == len(rows):
        what = f"这 {len(rows)} 帖之前判过升温,这次补推(判的时刻写在每帖后面)"      # must not say "recently"
    elif old:
        what = f"{len(rows) - old} 帖最近回复 / 参与的人变多了,另 {old} 帖是之前判过升温的补推(判的时刻写在那帖后面)"
    else:     # crossing only the participant threshold also counts as heating: don't just say "more replies"
        what = f"{len(rows)} 帖最近回复 / 参与的人变多了"
    what += ",点下面的标题看原帖"
    if any((p.get("digest") or {}).get("ok") for p, _h in rows):
        what += ",每帖后面写了是什么、怎么做、风险(按读到的主楼和回复写,读了几楼写在那帖末尾)"
    if more:
        what += f";另有 {more} 帖,下一轮接着推"
    return title, plain_body(title, what, lines)


def _digest_seg(d: dict | None) -> str:
    """One topic's digest segment (digest.line); if the segment alone fails the exit gate (draft-like quotes, blocked phrasing) it is
    replaced by "no digest", so one digest cannot push the whole body into a model rewrite and lose the other topics' links."""
    seg = DG.line(d, _say)
    if seg and plain_problem(plain_body("撸毛", "有帖子升温", ["• x" + seg])):
        seg = DG.line({"ok": False, "why": "总结里有推送不让出现的写法"}, _say)
    return seg


def _heat_item(it: dict) -> dict:
    """Normalise a topic into what heat.pending stores (id / title / link / categories / posts / participants, enough for render_heat);
    wrongly typed fields are nulled (bad state must not crash the round)."""
    cats = it.get("categories")
    num = {k: it.get(k) if isinstance(it.get(k), int) and not isinstance(it.get(k), bool) else None
           for k in ("posts", "participants")}
    return {"id": str(it["id"]), "title": str(it["title"]), "link": str(it.get("link") or ""),
            "categories": [str(c) for c in cats] if isinstance(cats, list) else [], **num}


def _heat_pending(raw, heated: set[str]) -> list[dict]:
    """Read heat.pending: [{"item": {...}, "dp", "du", "at", "w", "tries"}] (stored order = push order);
    broken / already pushed / duplicate entries are dropped."""
    out, ids = [], set()
    for p in raw if isinstance(raw, list) else []:
        it = p.get("item") if isinstance(p, dict) else None
        if not isinstance(it, dict) or not it.get("id") or not it.get("title"):
            continue
        tid = str(it["id"])
        if tid in heated or tid in ids:
            continue
        try:
            nums = {k: int(p.get(k) or 0) for k in ("dp", "du", "w", "tries")}
            at = float(p.get("at") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        ids.add(tid)
        ent = {"item": _heat_item(it), **nums, "at": at if 0 <= at < 1e11 else 0.0}
        d = DG.load(p.get("digest"))                     # digest made before a failed push is stored; a retry does not call the model again
        if d is not None and d["ok"]:
            ent["digest"] = d
        out.append(ent)
    return out


def _heat_tries(raw) -> dict[str, int]:
    """heat.tries: failure counts of topics not in the pending queue (legacy state / pending topics temporarily dropped). If the topic
    heats up again counting continues from here instead of resetting (else a topic could fail more than MAX_TRIES times); these do not
    expire with snapshots (snapshots expire while pinned / excluded), only the oldest are evicted at TRIES_CAP."""
    out = {}
    for k, v in (raw.items() if isinstance(raw, dict) else []):
        try:
            out[str(k)] = int(v)
        except (TypeError, ValueError, OverflowError):
            continue
    return out


def _heat_recheck(src: dict, pending: list[dict], items: list[dict], flt: dict, tries: dict[str, int], log) -> list[dict]:
    """Re-check pending topics against this round's feed + current config before pushing (they hold the content from back then):
    in this round's feed -> use this round's title / link / board / post count; any copy pinned, or no copy's board in categories ->
    drop; not in the feed -> check stored boards against current categories. Exclude words: if in the feed, check every copy this
    round (any board, same rule as fresh topics); otherwise the stored title. Merely lacking a reply count this round does not drop it.
    Failure counts of dropped topics are kept in tries."""
    cats = set(src.get("categories") or [])
    copies: dict[str, list[dict]] = {}
    for it in items:
        copies.setdefault(it["id"], []).append(it)
    out = []
    for p in pending:
        cs = copies.get(p["item"]["id"]) or []
        good = [c for c in cs if not cats or cats & set(c["categories"])]
        if any(c["pinned"] for c in cs):
            why = "pinned this round"
        elif cs and not good:
            why = "not in a watched board this round"
        else:
            texts = ([" ".join([c["title"], *c["categories"]]) for c in cs] if cs
                     else [" ".join([p["item"]["title"], *p["item"]["categories"]])])
            if good:                                     # title / board from the first copy (main feed first); post count from a copy that has one
                first = _heat_item(good[0])
                p["item"].update(title=first["title"], link=first["link"] or p["item"]["link"], categories=first["categories"])
                c = next((c for c in good if c["posts"] is not None), None)
                if c is not None:
                    p["item"].update(posts=c["posts"], participants=c["participants"])
            why = ("not in a watched board (categories changed)" if cats and not cats & set(p["item"]["categories"])
                   else "matches an exclude word" if any(kw_hits(t, flt.get("exclude", [])) for t in texts) else "")
        if why:
            log(f"[{src['id']}] pending topic 「{p['item']['title'][:30]}」 {why}; dropped")
            if p["tries"]:
                tries[p["item"]["id"]] = p["tries"]
            continue
        out.append(p)
    return out


def _heat_hits(p: dict, words) -> list[str]:
    return kw_hits(" ".join([p["item"]["title"], *p["item"]["categories"]]), words)


def _trim_heat_pending(src: dict, pending: list[dict], log) -> list[str]:
    """Keep the first PENDING_CAP topics; return ids of the dropped tail."""
    if len(pending) <= PENDING_CAP:
        return []
    over = pending[PENDING_CAP:]
    del pending[PENDING_CAP:]
    log(f"[{src['id']}] pending queue over {PENDING_CAP} topics; dropping {len(over)} (marked pushed): "
        + "、".join(p["item"]["title"][:20] for p in over[:5]))
    return [p["item"]["id"] for p in over]


def _heat_push(src: dict, h: dict, pending: list[dict], fresh: list[dict], flt: dict, *,
               now: float, push, log, save, digest=None) -> int:
    """Pending topics (first in, first out, stored order) + this round's fresh heated topics (keyword hits first, then by new posts)
    -> push the first MAX_PER_PUSH; those that don't fit (tries unchanged) and failed ones (tries +1, given up and marked pushed at
    MAX_TRIES) go to heat.pending with content. -> 0 / 1 (push failed).
    Selection does not prioritise keyword hits: with 10 ⭐ topics every round, non-hit pending topics would starve; within one push ⭐
    still sorts first. digest(src, item) -> summary (make_digest): read + summarise the topics to push (at most DIGEST_PER_PUSH), stored
    with pending; None = no digest. Digesting happens before inflight is persisted: if killed midway, state is untouched and the next
    round redoes it."""
    words = list(dict.fromkeys(flt.get("keywords", []) + src.get("keywords", [])))
    queue = pending + sorted(fresh, key=lambda p: (not _heat_hits(p, words), -p["dp"]))
    if not queue:
        h.pop("pending", None)
        return 0
    cap = DIGEST_PER_PUSH if digest is not None or any(p.get("digest") for p in queue) else MAX_PER_PUSH
    shown, keep = queue[:cap], queue[cap:]
    if gone := _trim_heat_pending(src, keep, log):
        _remember_posts(h, "heated", HEATED_CAP, gone)
    batch = _batch(src, shown, "heat-")
    if digest is not None:
        h["inflight"] = {**batch, "preparing": True}     # if interrupted while digesting, this batch recovers as unsubmitted; the backlog stays capped separately
        _set_or_drop(h, "pending", keep)
        save()
        for p in shown:
            if not (p.get("digest") or {}).get("ok"):
                p["digest"] = digest(src, p["item"])
    shortened = False
    while True:
        rows = sorted(((p, _heat_hits(p, words)) for p in shown), key=lambda r: (not r[1], -r[0]["dp"]))
        title, body = render_heat(src, rows, later=keep[:PENDING_CAP], now=now)
        if len(title) + len(body) <= TEXT_MAX:
            break
        one = shown[0]
        if len(shown) > 1:
            keep.insert(0, shown.pop())                  # too long: Feishu's text fallback keeps 4000 chars and cut topics would be marked pushed -> move the last one to next round
        elif (one.get("digest") or {}).get("ok"):
            one["digest"] = {"ok": False, "why": "总结太长,推送放不下"}   # a single topic still too long: drop the digest, keep the link
        elif not shortened and len(one["item"]["title"]) > 60:   # still too long (huge title): shorten the title once, keep the link
            shortened = True                                     # (only once: re-checking > 60 each pass would loop forever on the 61-char result while holding the lock)
            shown[0] = {**one, "item": {**one["item"], "title": one["item"]["title"][:60] + "…"}}
        else:
            log(f"[{src['id']}] ⚠ a single topic link alone exceeds the push length limit; pushing anyway (plain-text fallback may truncate)")
            break
    if gone := _trim_heat_pending(src, keep, log):
        _remember_posts(h, "heated", HEATED_CAP, gone)
    _warn_plain(src, body, log)
    h["inflight"] = batch
    h["pending"] = list(keep)                            # same write persists the not-listed topics with their tries in pending
    save()
    res = push(title, body, batch["rid"])
    h.pop("inflight", None)
    log(f"[{src['id']}] heat push {len(shown)} topics ({len(keep)} more next round): {res} -- {title}")
    done = _post_result(src, shown, res, keep, log)
    done.extend(_trim_heat_pending(src, keep, log))
    _remember_posts(h, "heated", HEATED_CAP, done)
    _set_or_drop(h, "pending", keep)
    return int(res not in ("succeeded", "unknown", "running"))


def _extra_items(src: dict, fetch, log) -> list[dict]:
    """Site-wide hot / top: failures do not count as a site failure (the board feed covers most cases); log only."""
    out = []
    for u in src.get("extra_urls") or []:
        try:
            out += parse_feed(fetch(u))
        except FeedError as e:
            log(f"[{src['id']}] extra feed {u} not fetched this round ({e.kind}): {e}")
    return out


def _cap_tries(tries: dict[str, int]) -> dict[str, int]:
    return dict(list(tries.items())[-TRIES_CAP:])


def _set_or_drop(h: dict, key: str, val) -> None:
    if val:
        h[key] = val
    else:
        h.pop(key, None)


def _kb_deliver(src: dict, h: dict, items: list[dict], inbox, log) -> None:
    """Deliver last round's undelivered topics (heat.kb_pending) plus this batch of fresh heated topics to the deals KB inbox; failures
    are kept for next round - pushing still marks them heated, so re-heating cannot be relied on for redelivery. At most
    KB_PENDING_CAP kept (a long-broken inbox only loses the oldest). inbox=None (dry run) does nothing."""
    if inbox is None:
        return
    todo = [p for p in h.get("kb_pending") or [] if isinstance(p, dict) and p.get("id") and p.get("link")]
    todo += [it for it in items if it["id"] not in {p["id"] for p in todo}]
    if not todo:
        return
    try:
        inbox(src, todo)
        h.pop("kb_pending", None)
    except Exception as e:  # inbox unwritable (disk full / permissions) only delays ingestion; never blocks the push
        h["kb_pending"] = todo[-KB_PENDING_CAP:]
        log(f"[{src['id']}] heated topics not delivered to the KB inbox (retrying {len(h['kb_pending'])} next round): {type(e).__name__}: {str(e)[:120]}")


def run_heat(src: dict, st: dict, flt: dict, *, now: float, fetch, push, alert, log=print, save=lambda: None,
             digest=None, inbox=None, receipt_status=None) -> int:
    """Heat mode (for the main card forum only the 玩卡 (card play) board, not pushed per new topic; only topics with many recent replies, each once).
    Each topic in the main feed (board RSS) + extra_urls (site-wide hot / top, filtered by categories) gets a (time, posts,
    participants) snapshot; heat_delta crossing any [heat] threshold = heating, pushed once if never pushed; pushed ones are kept in
    heated (never pushed again). Other topics only get snapshots. Heated topics whose push failed / did not fit (beyond
    MAX_PER_PUSH) go to heat.pending with content (per-topic counter): retried next round regardless of heat, feed presence or forum
    reachability; given up after MAX_TRIES failures.
    inbox(src, items) = deliver newly heated topics to the deals KB inbox (the extraction pipeline reads them for offers); delivery
    failures are only logged and never delay the push."""
    day = datetime.fromtimestamp(now, TZ).date().isoformat()
    st["last_fetch"] = now
    for k in ("seen", "pending", "inflight"):            # legacy new-topic state: unused in heat mode (switching back to feed mode = new baseline)
        st.pop(k, None)
    h = st.setdefault("heat", {})
    cfg = src["heat"]
    recovered = _posts_recover(src, h, "heated", HEATED_CAP, receipt_status, log)
    if recovered == "unavailable":
        return 1
    h["heated"] = [str(i) for i in h.get("heated") or []][:HEATED_CAP]
    heated_set = set(h["heated"])
    pending = _heat_pending(h.get("pending"), heated_set)
    _set_or_drop(h, "pending", pending)
    tries = {k: v for k, v in _heat_tries(h.get("tries")).items() if k not in heated_set}
    if h.get("kb_pending"):
        _kb_deliver(src, h, [], inbox, log)              # deliver leftovers first (not only after the main feed succeeds, or a broken feed would hold them forever)
    items: list[dict] = []
    fetch_rc = 0
    first = "topics" not in h
    try:
        items = parse_feed(fetch(src["url"]))
        cats = set(src.get("categories") or [])
        if not any(it["posts"] is not None and (not cats or cats & set(it["categories"])) for it in items):
            # a changed reply-count format / renamed board (no category matches) leaves nothing to judge: count it as a redesign failure
            raise FeedError("board feed has no topic with a post count in a watched category"
                            " (did the 'N 个帖子 - M 位参与者' format or the board name change?)", "format")
    except FeedError as e:
        fetch_rc = _fetch_failed(src, st, e, day=day, alert=alert, log=log)
        if not pending or first:
            return fetch_rc
    else:
        st["fails"] = 0
    items += _extra_items(src, fetch, log)
    if pending and not first:
        pending = _heat_recheck(src, pending, items, flt, tries, log)
        if recovered == "failed" and (gone := _trim_heat_pending(src, pending, log)):
            _remember_posts(h, "heated", HEATED_CAP, gone)
            heated_set.update(gone)
    if fetch_rc:                                        # main feed down: re-check against copies read so far and still push pending
        _set_or_drop(h, "pending", pending)
        _set_or_drop(h, "tries", _cap_tries(tries))
        return fetch_rc | _heat_push(src, h, pending, [], flt, now=now, push=push, log=log, save=save, digest=digest)
    pinned = {it["id"] for it in items if it["pinned"]}  # pinned in any feed copy -> ignore (pinned in the main feed but unmarked in hot)
    texts: dict[str, list[str]] = {}                     # title + board of every copy of a topic: an exclude hit in any copy counts
    for it in items:
        texts.setdefault(it["id"], []).append(" ".join([it["title"], *it["categories"]]))
    obs: dict[str, dict] = {}
    for it in items:
        if it["posts"] is None or it["id"] in pinned or it["id"] in obs:
            continue
        if cats and not cats & set(it["categories"]):
            continue
        obs[it["id"]] = it
    topics = h.setdefault("topics", {})
    keep_from = now - 2 * cfg["window_hours"] * 3600
    for tid, it in obs.items():
        t = topics.setdefault(tid, {"snaps": []})
        t.update(title=it["title"], link=it["link"], created=_created_ts(it["published"]))
        t["snaps"] = [s for s in t["snaps"] if s[0] >= keep_from] + [[now, it["posts"], it["participants"]]]
    for tid in [k for k, t in topics.items() if not t.get("snaps") or t["snaps"][-1][0] < keep_from]:
        del topics[tid]                                  # topics unseen for two windows: snapshots no longer useful
    if first:
        log(f"[{src['id']}] heat mode first run: snapshotting reply counts of {len(obs)} topics, no push")
        return 0
    pend_by = {p["item"]["id"]: p for p in pending}
    fresh = []
    for tid, it in obs.items():
        dp, du = heat_delta(topics[tid], now, cfg["window_hours"])
        hot = dp >= cfg["min_new_posts"] or du >= cfg["min_new_participants"]
        excluded = any(kw_hits(t, flt.get("exclude", [])) for t in texts[tid])
        p = pend_by.get(tid)
        if p is not None:                                # pending topic still in the feed and hot: use this round's delta
            if hot:
                p.update(dp=dp, du=du, at=now, w=cfg["window_hours"])
            why = "pending retry"
        else:
            why = ("already pushed" if tid in heated_set else "excluded" if excluded else "heating") if hot else "skip"
        if dp > 0 or hot:
            log(f"[{src['id']}] {why} +{dp} posts / +{du} people (total {it['posts']} posts {it['participants']} people) {it['title'][:40]}")
        if why == "heating":
            fresh.append({"item": _heat_item(it), "dp": dp, "du": du, "at": now, "w": cfg["window_hours"],
                          "tries": tries.pop(tid, 0)})
    _set_or_drop(h, "tries", _cap_tries(tries))
    _kb_deliver(src, h, [f["item"] for f in fresh], inbox, log)
    if not pending and not fresh:
        log(f"[{src['id']}] checked {len(obs)} topics, none newly heating")
    return _heat_push(src, h, pending, fresh, flt, now=now, push=push, log=log, save=save, digest=digest)


def run_source(src: dict, st: dict, flt: dict, *, now: float, fetch, push, alert, log=print, save=lambda: None,
               digest=None, zsxq=None, mail=None, cache=None, inbox=None, receipt_status=None) -> int:
    """Run one site, mutating st (this site's state) in place. -> 0 ok / 1 this site had a failure this round.
    fetch(url)->bytes; push(title, body, rid)->status; alert(title, body, rid)->status; save() persists st (inflight before pushing).
    digest(src, item) -> per-topic digest (make_digest; heat mode only - new-topic sources have no topic reader yet).
    zsxq = Knowledge Planet client (zsxq.Client; kind=zsxq sources read through it, not fetch, since a login token is needed).
    mail = mail client (hotmail.Client; used for kind=hotmail).
    cache(src, items) = store this Planet page / this round's new mail locally (the live deals search looks there); failures are only
    logged and never delay the push. notify = false (mail only) = store new items, don't push, mark seen."""
    if src.get("kind") == "discourse_heat":
        return run_heat(src, st, flt, now=now, fetch=fetch, push=push, alert=alert, log=log, save=save, digest=digest,
                        inbox=inbox, receipt_status=receipt_status)
    day = datetime.fromtimestamp(now, TZ).date().isoformat()
    st["last_fetch"] = now
    if _posts_recover(src, st, "seen", SEEN_CAP, receipt_status, log) == "unavailable":
        return 1
    if src.get("kind") == "zsxq":
        _zsxq_recover(src, st, push=push, save=save, log=log)
    elif src.get("kind") == "hotmail":
        _hotmail_recover(src, st, mail, push=push, save=save, log=log)
    try:
        if src.get("kind") == "zsxq":
            items = _zsxq_items(src, st, zsxq, now=now, push=push, save=save, log=log)
        elif src.get("kind") == "hotmail":
            items = _hotmail_items(src, st, mail, now=now, log=log)
        else:
            items = parse_feed(fetch(src["url"]))
    except _Skip as e:
        log(f"[{src['id']}] skipping this round: {e}")
        return 0
    except ZS.ApiError as e:
        return _zsxq_failed(src, st, e, day=day, now=now, push=push, alert=alert, save=save, log=log)
    except HM.MailError as e:
        return _hotmail_failed(src, st, e, day=day, push=push, alert=alert, save=save, log=log)
    except FeedError as e:
        return _fetch_failed(src, st, e, day=day, alert=alert, log=log)
    st["fails"] = 0
    if src.get("kind") == "zsxq" and cache is not None:
        try:
            cache(src, items)
        except Exception as e:                           # the local copy only serves live search: if broken / unwritable, never delay the push
            log(f"[{src['id']}] ⚠ Planet topics not stored locally ({type(e).__name__}); live search misses this page")
    ids = [it["id"] for it in items]
    if "seen" not in st:
        st["seen"] = ids[:SEEN_CAP]
        log(f"[{src['id']}] first run: baseline of {len(ids)} items, no push")
        return 0
    seen = list(st["seen"])
    seen_set = set(seen)
    # items whose push failed earlier, awaiting retry (stored with content so they survive leaving the feed; counted per item)
    pending = [p for p in st.get("pending") or [] if isinstance(p, dict)
               and isinstance(p.get("item"), dict) and p["item"].get("id") not in seen_set]
    pend_ids = {p["item"]["id"] for p in pending}
    new = [it for it in items if it["id"] not in seen_set and it["id"] not in pend_ids]
    if src.get("kind") == "hotmail":                     # mail: a gap is only possible if older unread mail remains in the window and everything seen is new (incl. a first-round empty inbox)
        maybe_gap = bool(getattr(mail, "more", False)) and bool(items) and len(new) == len(items)
    else:
        maybe_gap = bool(seen) and bool(items) and len(new) == len(items)   # an empty Planet page is not "all new"
    if maybe_gap:
        log(f"[{src['id']}] all {len(items)} items this round are new with no overlap; items may have been missed (lower interval_min)")
    if src.get("kind") == "hotmail" and cache is not None:
        _store_mail(src, st, new, cache, log)            # store new mail locally (pushed or not; failures keep content for next round)
    fresh = select(new, src, flt)
    pick_ids = {it["id"] for it, _ in fresh}
    done = {it["id"] for it in new if it["id"] not in pick_ids}         # no hit / excluded: mark seen directly
    tries = {p["item"]["id"]: int(p.get("tries", 0)) for p in pending}
    picks = sorted([(p["item"], list(p.get("hits") or [])) for p in pending] + fresh, key=lambda p: not p[1])
    rc = 0
    st.pop("pending", None)
    if src.get("judge"):                                 # model judgement: new mail only enters the judge queue; run_mail_judge pushes the worthwhile ones
        done |= {it["id"] for it, _ in picks}            # (never forward marketing mail as-is); pending items from before the config change are not pushed as-is
        n = _judge_enqueue(src, st, [it for it, _ in fresh], log)
        log(f"[{src['id']}] {len(new)} new, {n} queued for judgement (only model-approved ones are pushed)"
            + (f"; {len(pending)} unpushed from before the config change will not be pushed as-is" if pending else ""))
    elif not src.get("notify", True):                    # store only, no push (marketing inbox):
        done |= {it["id"] for it, _ in picks}            # new and previously pending items are all marked seen, never pushed via Elsa (unstored ones sit in store_pending)
        log(f"[{src['id']}] {len(new)} new, stored without pushing (notify = false)"
            + (f"; {len(pending)} unpushed from before the config change are dropped too" if pending else ""))
    elif picks:
        title, body = render(src, picks, maybe_gap=maybe_gap)
        _warn_plain(src, body, log)
        shown, later = picks[:MAX_PER_PUSH], picks[MAX_PER_PUSH:]   # those that don't fit go to pending for next round, not marked seen
        keep_pending = [{"item": _pend_item(it), "hits": hits, "tries": tries.get(it["id"], 0)} for it, hits in later]
        entries = [{"item": _pend_item(it), "hits": hits, "tries": tries.get(it["id"], 0)} for it, hits in shown]
        batch = st["inflight"] = _batch(src, entries)
        _set_or_drop(st, "pending", list(keep_pending))
        save()
        # mail is already deduped by Message-ID: two pushes with the same title and body are really two messages (same minute, subject
        # and excerpt), so the push service's 24 h same-content dedupe must not swallow the second; other sources unchanged
        res = push(title, body, batch["rid"], **({"force": True} if src.get("kind") == "hotmail" else {}))
        st.pop("inflight", None)
        log(f"[{src['id']}] pushed {len(shown)} items ({len(later)} more next round): {res} -- {title}")
        done.update(_post_result(src, entries, res, keep_pending, log))
        rc = int(res not in ("succeeded", "unknown", "running"))
        if keep_pending:
            st["pending"] = keep_pending
    else:
        log(f"[{src['id']}] {len(new)} new, 0 matched")
    done |= seen_set
    keep = [i for i in ids if i in done]                                   # newest first: processed items in this round's feed
    extra = sorted(done - set(ids) - seen_set)                             # retry items that left the feed and were settled this round
    kept = set(keep) | set(extra)
    st["seen"] = (keep + extra + [i for i in seen if i not in kept])[:SEEN_CAP]
    return rc


STORE_BACKLOG_CAP = 40         # max unstored new messages kept in state with content (body cut to hotmail.STORE_TEXT_MAX) for the next round


def _store_copy(it: dict) -> dict:
    """One message -> the fields stored locally (body truncated: on failure the content stays in the state file)."""
    out = {k: it.get(k) for k in ("id", "title", "categories", "from_addr", "published", "sent_at", "link", "excerpt",
                                  "has_body") if k in it}
    out["text"] = HM.compact(it.get("text"))[:HM.STORE_TEXT_MAX]   # clean before truncating (so placeholders / tracking links don't crowd out the terms)
    return out


def _store_mail(src: dict, st: dict, new: list[dict], cache, log) -> None:
    """Store this round's new mail + earlier unstored ones (st["store_pending"]) locally; clear on success, otherwise keep content
    for the next round (at most STORE_BACKLOG_CAP, newest first). Rescanning the inbox is not enough: mail that leaves the newest 30 is
    lost for good and pushed mail is already marked seen. The local store is only a copy: any error is logged, never delays the push."""
    todo = [_store_copy(it) for it in new]
    ids = {t["id"] for t in todo}
    todo += [t for t in st.get("store_pending") or [] if isinstance(t, dict) and isinstance(t.get("id"), str)
             and t["id"] not in ids]
    if not todo:
        st.pop("store_pending", None)
        return
    try:
        cache(src, todo)
    except Exception as e:
        st["store_pending"] = todo[:STORE_BACKLOG_CAP]
        log(f"[{src['id']}] ⚠ {len(todo)} new messages not stored locally ({type(e).__name__}: {str(e)[:80]}), "
            f"keeping content for next round ({len(st['store_pending'])} messages)")
        return
    st.pop("store_pending", None)


# ---------------------------------------------------------------- per-message model judgement for the mailbox
# New mail is stored locally and queued in st["jq"] (Message-IDs only); each round the body is taken from the store (0600) and judged
# by a model (mailjudge.judge, local-first, quotes verified in code); the result is written back on that stored message
# (hotmail.store_mark). Worthwhile ones go to st["jpush"] for pushing, offers to st["jkb"] for the KB inbox. Bodies / judgements live
# only in the mail store and KB inbox (both 0600), never in state.json. Design doc: deals-mail-judge.md.
JUDGE_PER_ROUND = 8            # max messages judged per round (1-3 min each locally; the round budget lives in make_agent, shared with digests)
JUDGE_MIN_LEFT_S = 240         # stop starting new judgements when fewer seconds remain (left for next round, not a failure)
JUDGE_TRIES = 3                # give up on a message after this many failed judgements (not pushed; not sent to the KB)
JQ_CAP = 60                    # judge-queue cap (usually < 10 between rounds; on overflow drop the oldest, still in the store)
JKB_CAP = 100                  # max messages kept for KB delivery retries
MAIL_PER_PUSH = 3              # max messages per push (each carries what / how / deadline / caveats / quotes: long)
MAIL_PUSH_DAY_MAX = 6          # max messages pushed per day (family time zone; a lax model cannot flood; the rest only go to the KB, logged)


def _judge_enqueue(src: dict, st: dict, items: list[dict], log) -> int:
    """Queue this round's selected new mail for judgement (newest first, deduped); skip_senders matches are not judged (store only). -> count queued."""
    ids = [it["id"] for it in items if not HM.sender_hits(it.get("from_addr") or "", src.get("skip_senders") or [])]
    old = [i for i in st.get("jq") or [] if isinstance(i, str) and i not in set(ids)]
    q = ids + old
    if len(q) > JQ_CAP:
        log(f"[{src['id']}] ⚠ judge queue over {JQ_CAP}; dropping the oldest {len(q) - JQ_CAP} (still in the mail store)")
    st["jq"] = q[:JQ_CAP]
    return len(ids)


def _kb_link(src: dict, m: dict) -> str:
    """KB source reference: "email:<source id>:<Message-ID digest>" (same style as WeChat / Planet). Not the web link: it carries
    recipient-specific parameters and KB sources reach Q&A answers and cloud extraction."""
    return f"email:{src['id']}:{hashlib.sha256(m['id'].encode()).hexdigest()[:16]}"


def _kb_mail(src: dict, m: dict) -> dict:
    """Stored message -> KB inbox entry. Body = what the judge saw (`MJ.kb_text`: cleaned, redacted, links replaced by a placeholder -
    so enrichment never follows unsubscribe / tracking links, where a single GET unsubscribes)."""
    return {"id": m["id"], "title": MJ.scrub(m.get("title") or ""), "link": _kb_link(src, m),
            # sender: without a display name the store holds the address, redacted the same way; the address itself is not included
            "mail": {"from": MJ.scrub(m.get("from") or ""), "sent_at": m.get("sent_at"), "text": MJ.kb_text(m)}}


def _today(clock) -> str:
    return datetime.fromtimestamp(clock(), TZ).date().isoformat()


def _day_used(st: dict, day: str) -> int:
    j = st.get("jday") if isinstance(st.get("jday"), dict) else {}
    return int(j.get("n") or 0) if j.get("day") == day else 0


def _jpush_result(src: dict, st: dict, store: Path, batch, *, day: str, status: str | None, log) -> None:
    """Mail bodies and judgements stay in the private mail store. Batches only record each id and failure count."""
    entries = batch["items"] if isinstance(batch, dict) else [{"id": i} for i in batch if isinstance(i, str)]
    ids = {p["id"] for p in entries}
    pending = [p for p in st.get("jpush") or [] if isinstance(p, dict) and p.get("id") not in ids]
    if status in ("succeeded", "unknown", "running"):
        st["jday"] = {"day": day, "n": _day_used(st, day) + len(ids)}
        _mark_pushed(src, store, sorted(ids), "unknown" if status == "running" else status, log)
    else:
        gave_up, retry = [], []
        for p in entries:
            tries = int(p.get("tries") or 0) + (status is not None)
            if tries >= MAX_TRIES:
                gave_up.append(p["id"])
            else:
                retry.append({**p, "tries": tries})
        if gave_up:
            log(f"[{src['id']}] {len(gave_up)} messages failed {MAX_TRIES} pushes, giving up")
            _mark_pushed(src, store, gave_up, "gave-up", log)
        pending = retry + pending
    _set_or_drop(st, "jpush", pending)
    st.pop("jinflight")


def _judge_queue(src: dict, st: dict, mails: dict, *, agent, store: Path, log, save, clock=time.time) -> int:
    """Judge queued messages one by one (newest first): write the result back to the stored message, then update the queue; worthwhile
    ones go to jpush (when notify = true), offers to jkb. Messages already judged (result stored but state not persisted before exit)
    -> requeue into jpush / jkb from the recorded result instead of skipping. -> 0 / 1 (mail store not writable)."""
    sid, rc, n = src["id"], 0, 0
    waiting = {t.get("id") for t in st.get("store_pending") or [] if isinstance(t, dict)}
    left = getattr(agent, "left", None)
    q = [i for i in st.get("jq") or [] if isinstance(i, str)]
    keep: list[str] = []
    for k, mid in enumerate(q):
        m = mails.get(mid)
        if m is None:                                    # not yet stored (stored next round): keep; rolled out of / rebuilt store: cannot be judged
            if mid in waiting:
                keep.append(mid)
            else:
                log(f"[{sid}] a queued message is no longer in the mail store (rolled out or rebuilt); not judging")
            continue
        old = MJ.load(m.get("judge"))
        if old is not None and (old["ok"] or old.get("final")):
            if not m.get("pushed"):                      # judged but queue state not saved: continue push / delivery from the recorded result (no re-push)
                _judged(src, st, m, old, log, _today(clock))
            st["jq"] = keep + q[k + 1:]
            continue
        if n >= JUDGE_PER_ROUND or (left is not None and left() < JUDGE_MIN_LEFT_S):
            keep += [i for i in q[k:] if i in mails or i in waiting]   # out of time this round: keep for next round, not counted as a try
            log(f"[{sid}] judged {n} this round, {len(q) - k} left for next round")
            break
        res = MJ.judge(m, agent, log=lambda x: log(f"[{sid}] 「{m.get('title', '')[:30]}」{x}"), clock=clock)
        n += 0 if res.get("final") and not res["ok"] else 1
        tries = int(m.get("judge_tries") or 0) + (0 if res["ok"] or res.get("final") else 1)
        final = res["ok"] or bool(res.get("final")) or tries >= JUDGE_TRIES
        if final and not res["ok"]:
            res = {**res, "final": True}
        mark = {"judge": res if final else None, "judge_tries": tries or None}
        try:
            HM.store_mark(store, src["user"], {mid: mark})
        except (HM.StoreError, OSError, ValueError) as e:  # result not recorded: keep it queued to rejudge next round, stop judging this round (no wasted model calls)
            log(f"[{sid}] ⚠ judgement not written to the mail store ({type(e).__name__}: {str(e)[:80]}); rejudging next round")
            keep += [i for i in q[k:] if i in mails or i in waiting]
            rc = 1
            break
        m.update({key: v for key, v in mark.items() if v is not None})
        if not final:
            keep.append(mid)
            log(f"[{sid}] 「{m.get('title', '')[:30]}」judgement attempt {tries} failed, retrying next round")
        else:
            _judged(src, st, m, res, log, _today(clock))
        st["jq"] = keep + q[k + 1:]                      # persist after each message: a kill never rejudges finished ones (results are in the store)
        save()
    st["jq"] = keep
    if not keep:
        st.pop("jq", None)
    return rc


def _judged(src: dict, st: dict, m: dict, res: dict, log, day: str) -> None:
    """One message judged: worthwhile (deadline not passed, rechecked in code) -> pending push (notify = true); offers -> pending KB
    delivery. Failed judgements / account-security mail / no body are never sent to the KB: unconfirmed offers must not reach the NAS
    or cloud extraction."""
    sid, t = src["id"], m.get("title", "")[:30]
    if not res["ok"]:
        log(f"[{sid}] 「{t}」judgement given up: {res['why']}")
        return
    gone = res["worth"] and MJ.expired(res, m.get("sent_at"), datetime.fromisoformat(day).date())
    worth = res["worth"] and src.get("notify", True) and not gone
    log(f"[{sid}] 「{t}」judged: {res['kind']}" + (", worth pushing" if worth else ", worth it but deadline passed, not pushed" if gone
                                                else ", worth it but notify = false, not pushed" if res["worth"] else ", not pushed")
        + f" ({res.get('by') or '?'})")
    if worth:
        st["jpush"] = [p for p in st.get("jpush") or [] if isinstance(p, dict) and p.get("id") != m["id"]] + \
            [{"id": m["id"], "tries": 0}]
    if res["kind"] == "offer":
        st["jkb"] = ([i for i in st.get("jkb") or [] if isinstance(i, str) and i != m["id"]] + [m["id"]])[-JKB_CAP:]


def _judge_kb(src: dict, st: dict, mails: dict, *, inbox, log) -> int:
    """Deliver pending KB items to the inbox (the extraction pipeline extracts offers; silent). Failures retry next round (max JKB_CAP). -> 0 / 1"""
    todo = [i for i in st.get("jkb") or [] if isinstance(i, str)]
    if not todo or inbox is None:
        return 0
    # recheck against the current stored judgement: mail rejudged (--requeue) as ads / account security must not be delivered on the old verdict
    items = [_kb_mail(src, mails[i]) for i in todo if i in mails
             and (lambda d: bool(d and d["ok"] and d["kind"] == "offer"))(MJ.load(mails[i].get("judge")))]
    try:
        if items:
            inbox(src, items)
    except Exception as e:                               # a broken inbox only affects ingestion, never the push; retry next round
        log(f"[{src['id']}] ⚠ {len(items)} messages not delivered to the deals KB inbox ({type(e).__name__}: {str(e)[:80]}); retrying next round")
        return 1
    st.pop("jkb", None)
    if items:
        log(f"[{src['id']}] delivered {len(items)} messages to the deals KB inbox")
    return 0


def render_mail(source: dict, rows: list[tuple[dict, dict]], *, later: int = 0, full: bool = True) -> tuple[str, str]:
    """Worthwhile messages (stored mail, judgement) -> push title / body (three sections + one detail line each; passes the plain-language gate as is). Text is family-facing Chinese."""
    title = f"撸毛 · {source['title']}:{len(rows)} 封值得看的优惠"
    what = (f"新邮件里模型读过全文、判断值得看的 {len(rows)} 封,【】里是发件人,点标题看邮件的网页版;其余的不推(是优惠的静默进知识库)")
    if later:
        what += f";另有 {later} 封,下一轮接着推"
    lines = []
    for m, d in rows:
        it = {"title": m.get("title") or "", "categories": [m.get("from") or "?"], "link": m.get("link") or "",
              "nolink": "没有网页版,到 Hotmail 收件箱看原信", "sent_at": m.get("sent_at")}
        lines.append(post_line(it, [], _sent(m.get("sent_at"))) + MJ.line(d, _say, full=full))
    return title, plain_body(title, what, lines, todo=MAIL_TODO)


MAIL_TODO = "想撸就照下面的步骤在截止前办;不想要不用管"


def _judge_push(src: dict, st: dict, mails: dict, *, push, store: Path, log, save, clock=time.time) -> int:
    """Pending worthwhile mail: at most MAIL_PER_PUSH per push and MAIL_PUSH_DAY_MAX per day (family-time-zone date at push time);
    expired deadlines are blocked in code before pushing; jinflight persisted before pushing; failed counts per message, given up at
    MAX_TRIES; unknown is never re-pushed. Body / judgement read back from the store (shape-checked). -> 0 / 1 (push failed)"""
    sid = src["id"]
    day = _today(clock)
    today = datetime.fromisoformat(day).date()
    rows, gone, late = [], [], []
    for p in [p for p in st.get("jpush") or [] if isinstance(p, dict) and isinstance(p.get("id"), str)]:
        m = mails.get(p["id"])
        d = MJ.load(m.get("judge")) if m else None
        if not (d and d["ok"] and d["worth"] and not m.get("pushed")):
            gone.append(p["id"])
        elif MJ.expired(d, m.get("sent_at"), today):     # deadline passed while waiting / retrying
            late.append(p["id"])
        else:
            rows.append((p, m, d))
    if gone:
        log(f"[{sid}] {len(gone)} pending messages missing from the store / judgement unreadable / already pushed; dropped")
    if late:
        log(f"[{sid}] {len(late)} pending messages past their deadline; dropped")
        _mark_pushed(src, store, late, "expired", log)
    if not rows:
        st.pop("jpush", None)
        return 0
    used = _day_used(st, day)
    room = MAIL_PUSH_DAY_MAX - used
    if room <= 0:
        log(f"[{sid}] already pushed {used} messages today (cap {MAIL_PUSH_DAY_MAX}); {len(rows)} worthwhile ones go to the KB only")
        _mark_pushed(src, store, [r[1]["id"] for r in rows], "skipped-day-cap", log)
        st.pop("jpush", None)
        return 0
    shown = rows[:min(MAIL_PER_PUSH, room)]              # the rest stay in jpush for next round (over today's cap they only go to the KB)
    full = True
    while True:                                          # too long: move the last message to next round; with one left drop quotes / unsure (never truncate yet mark pushed)
        title, body = render_mail(src, [(m, d) for _p, m, d in shown], later=len(rows) - len(shown), full=full)
        if len(title) + len(body) <= TEXT_MAX or (not full and len(shown) == 1):
            break
        if len(shown) > 1:
            shown = shown[:-1]
        else:
            full = False
    _warn_plain(src, body, log)
    batch = st["jinflight"] = _batch(src, [p for p, _m, _d in shown], "judged-")
    st["jpush"] = [p for p, _m, _d in rows]
    save()
    res = push(title, body, batch["rid"], force=True)   # identical content really arrived twice: don't let the 24 h dedupe swallow it
    log(f"[{sid}] pushed {len(shown)} worthwhile messages ({len(rows) - len(shown)} more next round): {res} -- {title}")
    _jpush_result(src, st, store, batch, day=day, status=res, log=log)
    return int(res not in ("succeeded", "unknown", "running"))


def _mark_pushed(src: dict, store: Path, ids: list[str], res: str, log) -> None:
    """Record the push result on those stored messages (so a later round / requeue never re-pushes); failures only log (already out of jpush)."""
    try:
        HM.store_mark(store, src["user"], {i: {"pushed": res} for i in ids})
    except (HM.StoreError, OSError, ValueError) as e:
        log(f"[{src['id']}] ⚠ push result not recorded in the mail store ({type(e).__name__}: {str(e)[:80]})")


def run_mail_judge(src: dict, st: dict, *, agent, store: Path, push, inbox, log=print, save=lambda: None,
                   clock=time.time, receipt_status=None) -> int:
    """One judgement round for a mail source (judge = true): settle last round's unrecorded push -> judge the queue -> deliver to the KB
    -> push worthwhile mail. store = this source's mail store (hotmail.store_file); unreadable store = no judging or pushing this
    round. clock = now (push caps, deadlines and "today" in prompts use the moment of use: judging may run past midnight).
    -> 0 ok / 1 failure."""
    sid = src["id"]
    try:
        d = HM.store_load(store)
    except HM.StoreError as e:
        log(f"[{sid}] ⚠ mail store unreadable ({e}); no judging or pushing this round")
        return 1
    mails = {m["id"]: m for m in d["mails"]} if d and d.get("user") == src["user"] else {}
    batch = st.get("jinflight")
    if batch:
        status = _recovery_status(src, batch, receipt_status, log)
        if status == "unavailable":
            return 1
        _jpush_result(src, st, store, batch, day=_today(clock), status=status, log=log)
    rc = _judge_queue(src, st, mails, agent=agent, store=store, log=log, save=save, clock=clock)
    rc |= _judge_kb(src, st, mails, inbox=inbox, log=log)
    if src.get("notify", True):
        rc |= _judge_push(src, st, mails, push=push, store=store, log=log, save=save, clock=clock)
    elif st.pop("jpush", None):
        log(f"[{sid}] notify = false: pending worthwhile mail will not be pushed (judgements stay in the mail store)")
    return rc


def run(cfg: dict, state_path: Path, *, now: float, fetch, push, alert, only: str | None = None,
        force: bool = False, sleep=time.sleep, log=print, agent=None, archive: Path | None = None, zsxq=None,
        mail=None, cache=None, inbox=None, mailbox: Path | None = None, receipt_status=None) -> int:
    """agent(prompt, check) -> (data | None, note): model call for per-topic digests (digest.summarize); None = no digests.
    zsxq(src) -> zsxq.Client for this Planet source (reads with a login token); None = Planet sources count as "token unavailable".
    inbox(src, items) -> deliver heated topics / judged mail offers to the deals KB inbox (see run_heat / run_mail_judge); None = no
    delivery (dry run / tests). mail(src) -> hotmail.Client for this mail source; None likewise. cache(src, items) -> store Planet
    topics locally (see run_source). mailbox = mail-store directory (hotmail.store_file): mail sources with judge = true take queued
    messages from here each round for the agent (run_mail_judge); None or no agent = no judging (a dry run never touches the real store)."""
    try:
        state = load_state(state_path)
    except StateError as e:                              # never overwrite as a first run; alert (once a day) for a human
        log(f"{e}; skipping this round, not overwriting")
        day = datetime.fromtimestamp(now, TZ).date().isoformat()
        # Alert text goes to the owner via Feishu (Chinese by design).
        alert("撸毛监看状态文件坏了", f"{str(e)[:200]}\n本轮不跑、不覆盖;修好或挪走后下一轮自动继续(挪走 = 各站重建基线)。",
              f"deals-alert-state-{day}-{int(now) // 3600}")      # id changes hourly: a failed alert can resend; the 24 h content dedupe blocks repeats after success
        return 1
    srcs = [s for s in cfg["sources"] if (s["id"] == only if only else s["enabled"])]
    if only and not srcs:
        log(f"no such source: {only}")
        return 2
    rc, ran = 0, 0
    for s in srcs:
        st = dict(state.get(s["id"]) or {})
        last = float(st.get("last_fetch") or 0)
        if not force and now - last < s["interval_min"] * 60:
            continue
        if ran:
            sleep(GAP_SECONDS)
        ran += 1

        def save(sid=s["id"], cur=st):
            state[sid] = cur
            save_state(state_path, state)
        get = (lambda u: fetch(u, cfg["user_agent"]))
        dg = make_digest(agent, get, log=log, archive=archive, sleep=sleep) if agent is not None else None
        cl = zsxq(s) if s["kind"] == "zsxq" and zsxq is not None else None
        ml = mail(s) if s["kind"] == "hotmail" and mail is not None else None
        rc |= run_source(s, st, cfg["filter"], now=now, fetch=get, push=push, alert=alert, log=log, save=save, digest=dg,
                         zsxq=cl, mail=ml, cache=cache, inbox=inbox, receipt_status=receipt_status)
        save()                                           # persist after each site: a later site's failure never loses earlier seen state
        if s["kind"] == "hotmail" and s.get("judge") and mailbox is not None and agent is not None:
            rc |= run_mail_judge(s, st, agent=agent, store=HM.store_file(mailbox, s["id"]), push=push, inbox=inbox,
                                 log=log, save=save, receipt_status=receipt_status)  # the queue holds mail stored in earlier rounds
            save()
    if not ran:
        log("no site due this round")
    return rc


def peek(cfg: dict, sid: str, *, fetch=fetch_real, log=print, zsxq=None, mail=None) -> int:
    """Fetch + parse + show filter results only; no state read / write, no push (for registering new sites). Planet: zsxq(src) ->
    Client, also shows days left on the login token (a rotated token is still written back by Client). Mail: mail(src) -> Client,
    reads the newest messages (bodies included, to show excerpts / web links)."""
    src = next((s for s in cfg["sources"] if s["id"] == sid), None)
    if src is None:
        log(f"no such source: {sid}")
        return 2
    if src["kind"] == "zsxq":
        return _peek_zsxq(src, cfg, zsxq(src) if zsxq is not None else None, log=log)
    if src["kind"] == "hotmail":
        return _peek_hotmail(src, cfg, mail(src) if mail is not None else None, log=log)
    try:
        items = parse_feed(fetch(src["url"], cfg["user_agent"]))
    except FeedError as e:
        log(f"failed ({e.kind}): {e}")
        return 1
    if src["kind"] == "discourse_heat":                  # heat mode needs two rounds of snapshots; here we only check reply-count parsing
        for u in src["extra_urls"]:
            try:
                items += parse_feed(fetch(u, cfg["user_agent"]))
            except FeedError as e:
                log(f"extra feed {u} failed ({e.kind}): {e}")
        cats = set(src["categories"])
        for it in items:
            if not cats or cats & set(it["categories"]):
                pin = "pin" if it["pinned"] else ""
                log(f"{it['posts']!s:>5} posts {it['participants']!s:>4} people {pin:3} {'/'.join(it['categories'])[:8]:8} "
                    f"{it['title'][:60]}  {it['link']}")
        log(f"{len(items)} items (incl. extra feeds); heat thresholds {src['heat']} (growth within the window; needs two rounds)")
        return 0
    picks = {it["id"]: hits for it, hits in select(items, src, cfg["filter"])}
    for it in items:
        mark = ("⭐" + ",".join(picks[it["id"]]) if picks.get(it["id"]) else "push") if it["id"] in picks else "  "
        log(f"{mark:8} {'/'.join(it['categories'])[:12]:12} {it['title'][:70]}  {it['link']}")
    log(f"{len(items)} items, would push {len(picks)} (match={src['match']})")
    return 0


def _peek_zsxq(src: dict, cfg: dict, client, *, log=print) -> int:
    if client is None:
        log("failed (secret): no Planet client")
        return 1
    try:
        reply = client.get(src["url"])
        items = ZS.parse(reply.body, src["group_id"], reply.sha)
    except ZS.ApiError as e:
        log(f"failed ({e.kind}): {e}")
        return 1
    picks = {it["id"]: hits for it, hits in select(items, src, cfg["filter"])}
    for it in items:
        mark = ("⭐" + ",".join(picks[it["id"]]) if picks.get(it["id"]) else "push") if it["id"] in picks else "  "
        log(f"{mark:8} {it['published'][:16]:16} {it['author'][:10]:10} c{it['comments']:>3} {it['title'][:50]}  {it['link']}")
        if it["excerpt"]:
            log(f"{'':8} {it['excerpt']}")
    left = (f"login token has {reply.expire_in / ZS.DAY_S:.1f} days left (expires ~{ZS.day(time.time() + reply.expire_in, TZ)})"
            if reply.expire_in is not None else "response carried no remaining time")
    rotated = client.rotate(reply)                       # a new token means the Planet already rotated: peek writes it back too (else the login may be lost)
    rot = f"; Planet returned a new token, written back to the secret store: {rotated}" if rotated else ""
    log(f"{len(items)} items, would push {len(picks)} (match={src['match']}); {left}{rot}")
    return 0


def _peek_hotmail(src: dict, cfg: dict, client, *, log=print) -> int:
    """Never writes back the refresh token (the old one still works; peek leaves the secret store alone)."""
    if client is None:
        log("failed (secret): no mail client")
        return 1
    try:
        items = client.latest((), bodies=True)
        sha = client.sha()
    except HM.MailError as e:
        log(f"failed ({e.kind}): {e}" + (f"; authorize with: {HM.AUTH_CMD}" if e.kind in ("unauthorized", "auth") else ""))
        return 1
    judge = bool(src.get("judge"))                      # model judgement: no model call here, just mark "judge" (only worthwhile ones are pushed)
    quiet = not src.get("notify", True) and not judge   # store only: nothing would be pushed (peek must not claim otherwise)
    picks = {} if quiet else {it["id"]: hits for it, hits in select(items, src, cfg["filter"])
                              if not (judge and HM.sender_hits(it.get("from_addr") or "", src.get("skip_senders") or []))}
    verb = "judge" if judge else "push"
    for it in items:
        mark = ("⭐" + ",".join(picks[it["id"]]) if picks.get(it["id"]) else verb) if it["id"] in picks else "store" if quiet or judge else "  "
        log(f"{mark:8} {it['published'][:25]:25} {it['categories'][0][:18]:18} {it['from_addr'][:30]:30} {it['title'][:50]}")
        log(f"{'':8} {it['excerpt'] or '(no body read)'}  {it['link'][:80] or '(no web link)'}")
    head = (f"would send {len(picks)} to model judgement (judge = true: only worthwhile ones are pushed" + ("" if src.get("notify", True) else ", notify = false: not pushed even if worthwhile")
            + f", at most {MAIL_PUSH_DAY_MAX} pushed per day)") if judge else f"would push {len(picks)} (" + (
        "notify = false: store only" if quiet else f"match={src['match']}, {len(src['senders'])} senders") + ")"
    log(f"{len(items)} messages, {head}; grant sha {sha[:8]}…")
    return 0


def read_cmd(cfg: dict, sid: str, link: str, *, fetch=fetch_real, log=print) -> int:
    """Read one topic (OP + latest 25 replies) and show the text the model would see; no state, no model, no push (for debugging topic reading / redesigns)."""
    src = next((s for s in cfg["sources"] if s["id"] == sid), None)
    if src is None:
        log(f"no such source: {sid}")
        return 2
    try:
        th = read_topic(link, src["url"], lambda u: fetch(u, cfg["user_agent"]))
    except TP.TopicError as e:
        log(f"topic read failed ({e.kind}): {e}")
        return 1
    log(DG.thread_text(th))
    log(f"-- OP {len(th['op'])} chars, {len(th['posts'])} replies" + (f"; {th['note']}" if th["note"] else ""))
    return 0


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Deals watch: read-only scrape of registered sites -> dedupe -> keywords -> Elsa push to the owner")
    ap.add_argument("--real", action="store_true", help="really send Feishu pushes even in a dev session (default: dry run)")
    ap.add_argument("--source", metavar="ID", help="run only this source (ignores enabled)")
    ap.add_argument("--force", action="store_true", help="ignore interval_min throttling and scrape now")
    ap.add_argument("--peek", action="store_true", help="with --source: scrape and show what would be pushed; no state, no push")
    ap.add_argument("--forget", metavar="N", type=int, help="with --source: drop the newest N from seen (for acceptance tests; treated as new next round)")
    ap.add_argument("--read", metavar="URL", help="with --source: read only this topic (OP + latest 25 replies) and show what the model would see; no state, no push")
    ap.add_argument("--judge", metavar="KEY", help="with --source (mail): judge this stored message (Message-ID or index, 1 = newest) now, "
                    "print the result and the body that would be pushed; no store / state writes, no push")
    ap.add_argument("--requeue", metavar="KEY", help="with --source (mail): clear this stored message's judgement / push result and put it at "
                    "the front of the judge queue (for acceptance tests; the next real round judges it and pushes if worthwhile)")
    a = ap.parse_args(argv)
    cfg = load_config()
    if a.peek:
        return peek(cfg, a.source or "", zsxq=_star_client, mail=_mail_client)
    if a.read:
        return read_cmd(cfg, a.source or "", a.read)
    if a.judge:
        return judge_cmd(cfg, a.source or "", a.judge, default_state_path().parent, agent=make_agent())
    path = default_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.parent / "watch.lock", "w") as lk:     # --forget also mutates state under the lock
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("previous round still running; skipping")
            return 0
        if a.forget:
            st = load_state(path)
            ent = st.get(a.source or "") or {}
            ent["seen"] = list(ent.get("seen", []))[a.forget:]
            st[a.source or ""] = ent
            save_state(path, st)
            print(f"dropped the newest {a.forget} from {a.source}'s seen list")
            return 0
        if a.requeue:
            return requeue_cmd(cfg, a.source or "", a.requeue, path)
        from gideon import notifyclient
        from gideon.core.executor import DISPATCH_SESSION_ENV
        run_path = state_for_run(path, real=a.real, dev=bool(os.environ.get(DISPATCH_SESSION_ENV)))
        store_id = _prepare_receipt_store(run_path)
        if store_id is None:
            return 1
        if run_path != path:
            print(f"dev-session dry run: using scratch state {run_path.name}, real state untouched")

        def push(title, body, rid, force=False):
            return notifyclient.push(title, body, CATEGORY, rid, force=force, service="deals-watch", to="alex", real=a.real)

        def alert(title, body, rid):
            return notifyclient.push(title, body, OPS_CATEGORY, rid, service="deals-watch", to="alex", real=a.real)
        formal = run_path == path                        # only rounds writing the real state store local copies / archive / deliver to the KB (never dry runs)
        # agent: model for per-topic digests (local-first) - without it pushes carry only titles and stats;
        # dev-session dry runs also get it (to preview digests), just without archiving
        return run(cfg, run_path, now=time.time(), fetch=fetch_real, push=push, alert=alert, only=a.source, force=a.force,
                   agent=make_agent(), archive=(path.parent / DIGEST_ARCHIVE) if formal else None,
                   zsxq=_star_client, mail=lambda s: _mail_client(s, write_back=formal),
                   cache=(lambda s, items: _local_store(path.parent, s, items)) if formal else None,
                   inbox=_kb_inbox if formal else None,
                   mailbox=path.parent if formal else None, receipt_status=partial(_push_receipt_status, store_id=store_id))


def _mail_pick(cfg: dict, sid: str, key: str, state_dir: Path) -> tuple[dict | None, dict | None, str]:
    """Find one stored message for ops commands: KEY = Message-ID or index (1 = newest). -> (source, message, reason if not found)."""
    src = next((s for s in cfg["sources"] if s["id"] == sid), None)
    if src is None or src["kind"] != "hotmail":
        return None, None, f"no such mail source: {sid}"
    try:
        d = HM.store_load(HM.store_file(state_dir, sid))
    except HM.StoreError as e:
        return src, None, f"mail store unreadable: {e}"
    mails = d["mails"] if d and d.get("user") == src["user"] else []
    if key.isdigit() and 1 <= int(key) <= len(mails):
        return src, mails[int(key) - 1], ""
    m = next((m for m in mails if m["id"] == key), None)
    return src, m, "" if m else f"no such message in the mail store: {key} ({len(mails)} total)"


def judge_cmd(cfg: dict, sid: str, key: str, state_dir: Path, *, agent, log=print) -> int:
    """--judge: judge this stored message now for a human (model + code checks as in production); never writes store / state, never pushes."""
    src, m, why = _mail_pick(cfg, sid, key, state_dir)
    if m is None:
        log(why)
        return 2
    log(f"judging: {m.get('title', '')[:60]} ({m.get('from', '')} {m.get('published', '')[:25]})")
    res = MJ.judge(m, agent, log=log)
    log(json.dumps(res, ensure_ascii=False, indent=1))
    if res["ok"]:
        title, body = render_mail(src, [(m, res)])
        log(f"worth pushing: {res['worth']} (notify = {src.get('notify', True)})\nbody that would be pushed:\n{title}\n{body}")
    return 0 if res["ok"] else 1


def requeue_cmd(cfg: dict, sid: str, key: str, state_path: Path, *, log=print) -> int:
    """--requeue (under watch.lock): first put this message at the front of the judge queue and persist, then clear its judgement / push
    result in the mail store; the next real round judges it. Order: state unreadable / unwritable -> nothing changed; clearing the
    store fails -> it is queued with its old result and the next round follows that (never "no result and not queued")."""
    src, m, why = _mail_pick(cfg, sid, key, state_path.parent)
    if m is None:
        log(why)
        return 2
    try:
        st = load_state(state_path)
    except StateError as e:
        log(f"state unreadable, nothing changed: {e}")
        return 1
    ent = st.get(sid) or {}
    ent["jq"] = [m["id"]] + [i for i in ent.get("jq") or [] if i != m["id"]]
    ent["jpush"] = [p for p in ent.get("jpush") or [] if isinstance(p, dict) and p.get("id") != m["id"]]
    ent["jkb"] = [i for i in ent.get("jkb") or [] if i != m["id"]]   # also withdraw from pending KB delivery: decided again after rejudging
    st[sid] = ent
    save_state(state_path, st)
    try:
        HM.store_mark(HM.store_file(state_path.parent, sid), src["user"],
                      {m["id"]: {"judge": None, "judge_tries": None, "pushed": None}})
    except (HM.StoreError, OSError) as e:
        log(f"queued, but the old result in the mail store was not cleared ({e}): next round follows the old result, no rejudge")
        return 1
    log(f"queued at the front of {sid}'s judge queue: {m.get('title', '')[:60]}; the next real round judges it (if urgent: --source {sid} --force --real)")
    return 0


def _kb_inbox(src: dict, items: list[dict]) -> None:
    """Deliver heated topics / judged mail offers to the deals KB inbox (<state dir>/deals/kb-inbox.jsonl, 0600, consumed by
    services/deals_kb/ingest.py); mail entries carry mail (sender / time / body). Only rounds writing the real state deliver (dev-session
    dry-run "heat" must not leak into real ingestion)."""
    from gideon.deals import raw as KR
    KR.inbox_put(KR.inbox_path(), src["id"], items, feed=src["url"], now=time.time())


def _local_store(state_dir: Path, src: dict, items: list[dict]) -> None:
    """Store what was read in a local copy (real rounds only): a Planet page -> _star_cache; this round's new mail ->
    <deals state dir>/<source id>.mails.json (hotmail.store_put, 0600; with notify = false this is new mail's only destination)."""
    if src.get("kind") == "zsxq":
        _star_cache(state_dir, src, items)
    elif src.get("kind") == "hotmail":
        HM.store_put(HM.store_file(state_dir, src["id"]), src["user"], items, time.time())


def _star_cache(state_dir: Path, src: dict, items: list[dict]) -> None:
    """Store this Planet page locally (<deals state dir>/<source id>.topics.json; the live deals search looks here instead of
    contacting the Planet). Real rounds only (a dev-branch dry run on another Planet would replace the real store wholesale)."""
    ZS.cache_put(ZS.cache_file(state_dir, src["id"]), src["group_id"], items, time.time())


def _mail_client(src: dict, *, write_back: bool = False):
    """Real client for a mail source: refresh token from the secret store (src["secret"]) into memory (server only); write_back = write
    a rotated token back to the secret store when due (with read-back) - only real rounds do this; dev dry runs / peek never touch the
    real secret store (the old token still works)."""
    return HM.Client(user=src["user"], secret=src["secret"], client_id=src["client_id"], write_back=write_back)


def _star_client(src: dict):
    """Real client for a Planet source: login token from the secret store (src["secret"]) into memory; rotated tokens are written back (with read-back)."""
    return ZS.Client(secret=src["secret"])


if __name__ == "__main__":
    sys.exit(main())
