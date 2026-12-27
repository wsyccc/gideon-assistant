# -*- coding: utf-8 -*-
"""Deals knowledge base - extraction pipeline entry point (design: docs/design/deals-extract.md).

  run [--max N]                 cron job deals-kb-ingest (server): collect new messages (hot forum threads / offers judged from the mailbox inbox + RFD feed) -> store in NAS deals_raw ->
                                up to N per run go to the model for offer extraction (Codex -> Claude, provenance checked by code) -> fill gaps by reading links / web search -> KB.put ->
                                finally rewrite model summaries of nodes whose entries changed (src/gideon/deals/nodepage.py, [node_page]),
                                then extract methods from raw messages into the method library (src/gideon/deals/mextract.py, deals_methods.toml [extract])
  collect                       collect only, no extraction (see what came in)
  extract --url <forum thread URL> [--write]   read one thread now and show the extraction; --write stores the raw text and ingests
  show <raw id>                 one raw message: text opening, status, extraction result, enrichment sources, offers stored

Silent ingestion: ⛔ push. Exit codes: 0 finished (entries not extracted are marked failed and retried next run); 1 DB unreachable / bad arguments. Log: <state dir>/deals/ingest.log.
"""
from __future__ import annotations

import argparse
import fcntl
import ipaddress
import json
import re
import socket
import sys
import time
import tomllib
import http.client
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "services" / "deals_watch"))

import digest as DG  # thread -> human-readable full text (same format)
import topic as TP  # Discourse post HTML -> text
import watch as W  # read-only fetch / safe parsing (source of truth there)
from gideon.deals import catalog as C
from gideon.deals import exread as ER
from gideon.deals import exsearch as ES
from gideon.deals import extract as X
from gideon.deals import jargon as J
from gideon.deals import kb as K
from gideon.deals import live as L
from gideon.deals import methods as MK
from gideon.deals import mextract as MX
from gideon.deals import nodepage as NP
from gideon.deals import raw as R
from gideon.dev import backlogdb as BD

CONFIG = ROOT / "config" / "deals_kb.toml"
GAP_S = 3                   # delay between forum requests (back-to-back requests trigger a Cloudflare challenge, deals-digest.md)
MAX_READ_TRIES = 3          # unreadable hot thread (challenge page / redesign) stays in the inbox for this many runs, then dropped and logged
MAX_PAGES = 3               # max web pages read during enrichment (links in the thread + official sites in search results)
#: WeChat articles only give the body to a desktop browser UA (js_content needs the full share parameters + desktop UA; missing ones give a 302 error page)
READER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
MAX_SNIPPETS = 3            # max search-result snippets used during enrichment
FEED_HOSTS = ("forums.redflagdeals.com",)
ATOM_NS = "{http://www.w3.org/2005/Atom}"
MAX_QUERY_WORDS = 10        # max words in the enrichment web query (truncated if the model gives more)
ROUND_MAX_S = 25 * 60       # max run time before wrapping up method extraction (cron runs every 30 min, leave a margin)
#: Region / company suffixes on merchant names: stripped for a second relevance match ("Michael Kors Canada" finds nothing, "michael kors" does)
MERCHANT_TAILS = {"canada", "ca", "usa", "us", "inc", "ltd", "corp", "co", "the"}


def merchant_terms(m: str) -> set[str]:
    """Merchant name -> relevance-match terms: full string + suffix-stripped version (⛔ split into words: "american" would match American Airlines)."""
    m = " ".join((m or "").lower().split())
    words = [w for w in m.split() if w not in MERCHANT_TAILS]
    return {t for t in (m, " ".join(words)) if t}
SEARCH_PURPOSE = "gideon.deals-extract"


def log_path() -> Path:
    from gideon.agents.base import state_dir
    return state_dir() / "deals" / "ingest.log"


def _log(line: str) -> None:
    try:
        log_path().parent.mkdir(parents=True, exist_ok=True)
        with log_path().open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {line}\n")
    except OSError:
        pass
    print(line, file=sys.stderr)


# ---------------------------------------------------------------- config

class ConfigError(ValueError):
    pass


def load_config(path: Path = CONFIG, watch_cfg: dict | None = None) -> dict:
    """[extract] of config/deals_kb.toml + sources named in config/deals.toml (URLs / their own keywords come from there)."""
    try:
        d = tomllib.loads(path.read_text(encoding="utf-8")).get("extract") or {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"cannot read {path.name}: {e}") from e
    out = {}
    for k, lo, hi in (("max_per_run", 1, 20), ("max_tries", 1, 10)):
        v = d.get(k)
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            raise ConfigError(f"[extract] {k} must be an integer in {lo}–{hi}")
        out[k] = v
    kws = d.get("keywords", [])
    if not isinstance(kws, list) or not all(isinstance(x, str) and x.strip() for x in kws):
        raise ConfigError("[extract] keywords must be a non-empty list of strings")
    wc = watch_cfg if watch_cfg is not None else W.load_config()
    by_id = {s["id"]: s for s in wc["sources"]}
    heat, feeds = [], []
    for sid in d.get("heat_sources", []):
        s = by_id.get(sid)
        if s is None or s["kind"] != "discourse_heat":
            raise ConfigError(f"[extract] heat_sources entry {sid!r} is not a kind = discourse_heat source in config/deals.toml")
        heat.append(sid)
    for sid in d.get("feed_sources", []):
        s = by_id.get(sid)
        if s is None or s["kind"] != "feed":
            raise ConfigError(f"[extract] feed_sources entry {sid!r} is not a kind = feed source in config/deals.toml")
        if urlparse(s["url"]).hostname not in FEED_HOSTS:
            raise ConfigError(f"[extract] feed_sources only accepts feeds with full OP text ({', '.join(FEED_HOSTS)}); {sid} is not one")
        feeds.append({"id": sid, "url": s["url"], "keywords": list(s.get("keywords") or []) + list(kws)})
    mails = []
    for sid in d.get("mail_sources", []):               # offers judged from the mailbox: content is in the inbox entry, ⛔ fetch again
        s = by_id.get(sid)
        if s is None or s["kind"] != "hotmail":
            raise ConfigError(f"[extract] mail_sources entry {sid!r} is not a kind = hotmail source in config/deals.toml")
        mails.append(sid)
    try:
        out["node_page"] = NP.load_config(path)
    except NP.PageConfigError as e:
        raise ConfigError(str(e)) from e
    out.update(heat_sources=heat, feeds=feeds, mail_sources=mails, user_agent=wc["user_agent"])
    return out


# ---------------------------------------------------------------- collect

def _topic_id(link: str) -> str:
    try:
        m = TP.TOPIC_PATH_RE.search(urlparse(link or "").path or "")
    except ValueError:                                   # malformed link: unrecognised (⛔ raise and abort the whole run)
        return ""
    return m.group(2) if m else ""


def read_thread(link: str, feed: str, fetch) -> tuple[dict, datetime | None]:
    """Read a thread (same read-only path as watch.read_topic, fetched once) -> (thread, time of newest post). Time comes from the RSS pubDate (has a year;
    ⛔ infer the year from the thread's "MM-DD HH:MM" - old threads would look like new sources this year). OP not read -> TopicError
    (⛔ collect replies only: without the OP it could never be extracted; re-read next run)."""
    url = TP.topic_rss(link, feed)
    if not url:
        raise TP.TopicError("not a thread link of this forum", "link")
    try:
        root = W._root(fetch(url))
    except W.FeedError as e:
        raise TP.TopicError(str(e), e.kind) from None
    th = TP.from_root(root, url)
    if not str(th.get("op") or "").strip():
        raise TP.TopicError("OP not read", "empty")
    latest = None
    ch = W._child(root, "channel")
    for it in (c for c in (ch if ch is not None else []) if W._local(c.tag) == "item"):
        try:
            t = parsedate_to_datetime(W._text(W._child(it, "pubDate")))
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
        if t.tzinfo is not None and (latest is None or t > latest):
            latest = t
    return th, latest


def _sent(v) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(v), timezone.utc) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    except (ValueError, OverflowError, OSError):
        return None


def collect_mail(store: R.RawStore, e: dict, *, now: datetime, log=_log) -> int:
    """One email in the inbox (offer judged by the deals-watch mailbox; content is in the entry) -> store in deals_raw (kind = email,
    key = Message-ID). -> number newly stored (0 / 1). watch already replaced links in the body with 〔链接〕: enrichment ⛔ follows unsubscribe / tracking links."""
    m = e["mail"]
    meta = {"mail": {"title": e.get("title") or "", "from": m.get("from") or "", "text": m["text"]},
            "inbox": {k: v for k, v in e.items() if k != "mail"}}
    _, new = store.add(source_id=e["source"], kind="email", item_key=e["id"], url=e["link"], title=e.get("title") or "",
                       body=m["text"], meta=meta, posted_at=_sent(m.get("sent_at")), fetched_at=now)
    if new:
        log(f"collected email {str(e.get('title'))[:40]} ({str(m.get('from'))[:30]})")
    return int(new)


def collect_inbox(store: R.RawStore, entries: list[dict], heat_sources: list[str], *, fetch, now: datetime, sleep=time.sleep,
                  log=_log, mail_sources=()) -> tuple[int, list[dict]]:
    """Hot threads in the inbox -> read OP + newest 25 posts -> store in deals_raw; emails (from mail_sources, content included) are stored directly.
    -> (number newly stored, entries to put back in the inbox for the next run).
    A bad entry (malformed link / unexpected data) drops only that entry and logs, ⛔ abort the run (finally would put it back and every run would stall on it)."""
    added, back, n = 0, [], 0
    for e in entries:
        try:
            if isinstance(e.get("mail"), dict):
                if e.get("source") not in mail_sources:
                    log(f"inbox email source {e.get('source')!r} not registered in [extract] mail_sources, dropped: {str(e.get('title'))[:40]}")
                    continue
                try:
                    added += collect_mail(store, e, now=now, log=log)
                except (BD.DbError, K.UnknownWrite):
                    raise
                except Exception as ex:  # unexpected failure before storing (DB subprocess failed to start etc.): content is in the entry, put back for next run, ⛔ drop as bad
                    tries = int(e.get("tries") or 0) + 1
                    if tries >= MAX_READ_TRIES:
                        log(f"email not stored after {tries} tries, dropped: {str(e.get('title'))[:40]} ({type(ex).__name__})")
                    else:
                        back.append({**e, "tries": tries})
                        log(f"email not stored (try {tries}, retry next run): {str(e.get('title'))[:40]} ({type(ex).__name__})")
                continue
            if e.get("source") not in heat_sources:
                log(f"inbox source {e.get('source')!r} not registered in [extract] heat_sources, dropped: {str(e.get('title'))[:40]}")
                continue
            tid = _topic_id(e["link"])
            if not tid:
                log(f"inbox entry has no recognisable thread id, dropped: {str(e['link'])[:80]}")
                continue
            if store.by_key(e["source"], tid) is not None:
                continue                                 # already collected (re-heated threads are not collected again; new replies may be handled later)
            if n:
                sleep(GAP_S)
            n += 1
            try:
                th, latest = read_thread(e["link"], e.get("feed") or "https://www.uscardforum.com/", fetch)
            except Exception as ex:  # challenge page / redesign / bad data / OP not read: re-read this thread next run, keep collecting others
                tries = int(e.get("tries") or 0) + 1
                if tries >= MAX_READ_TRIES:
                    log(f"hot thread not read after {tries} tries, dropped: {str(e.get('title'))[:40]} {e['link']} ({type(ex).__name__})")
                else:
                    back.append({**e, "tries": tries})
                    log(f"hot thread not read (try {tries}, retry next run): {str(e.get('title'))[:40]} ({type(ex).__name__}: {str(ex)[:100]})")
                continue
        except (BD.DbError, K.UnknownWrite):
            raise                                        # DB problem: stop the run (finally puts entries back), retry next run
        except Exception as ex:  # unexpected bad entry: drop only this one
            log(f"bad inbox entry, dropped: {str(e)[:120]} ({type(ex).__name__}: {str(ex)[:80]})")
            continue
        _, new = store.add(source_id=e["source"], kind="forum", item_key=tid, url=X.topic_base(th.get("link") or e["link"]),
                           title=th.get("title") or e.get("title") or "", body=DG.thread_text(th),
                           meta={"thread": th, "inbox": e}, posted_at=latest, fetched_at=now)
        added += int(new)
        log(f"collected hot thread {th.get('title', '')[:40]} (OP + {len(th.get('posts') or [])} posts)")
    return added, back


def feed_entries(data: bytes) -> list[dict]:
    """Atom feed (RFD) -> [{"id", "title", "link", "published", "author", "text"}]; content is the OP HTML. Parsed via watch's safe path."""
    root = W._root(data)
    if W._local(root.tag) != "feed":
        raise W.FeedError(f"root element is <{W._local(root.tag)}>, not Atom", "format")
    out = []
    for e in (c for c in root if W._local(c.tag) == "entry"):
        title = " ".join(W._text(W._child(e, "title")).split())
        link = next(((c.get("href") or "").strip() for c in e if W._local(c.tag) == "link"
                     and c.get("rel", "alternate") == "alternate" and c.get("href")), "")
        # Only Atom <content>: each RFD entry also has <media:content> first (an image, local name is also content; using it gives an empty body)
        content = next((c for c in e if c.tag in (ATOM_NS + "content", "content")), None)
        text = TP.html_text((content.text or "") if content is not None else "", TP._host(link))   # malformed link -> "", ⛔ raise
        text = re.sub(r"\n?Statistics: Posted by .*\Z", "", text, flags=re.S).strip()   # RFD template tail
        author = W._child(e, "author")
        out.append({"id": W._text(W._child(e, "id")) or link, "title": title, "link": link,
                    "published": W._text(W._child(e, "published")) or W._text(W._child(e, "updated")),
                    "author": W._text(W._child(author, "name")) if author is not None else "", "text": text})
    return out


def _rfd_key(link: str) -> str:
    """RFD thread id (viewtopic.php?t=…); falls back to the whole link."""
    try:
        t = parse_qs(urlparse(link).query).get("t")
    except ValueError:
        t = None
    return t[0] if t else link


def collect_feed(store: R.RawStore, src: dict, *, fetch, now: datetime, log=_log) -> int:
    """RFD feed: OPs whose title matches keywords are stored in deals_raw (silent, ⛔ push) -> number newly stored. Fetch / parse failure -> log, nothing collected this run."""
    try:
        items = feed_entries(fetch(src["url"]))
    except W.FeedError as e:
        log(f"[{src['id']}] feed not read ({e.kind}): {e}")
        return 0
    added = 0
    for it in items:
        if not it["link"] or not W.kw_hits(it["title"], src["keywords"]) or not it["text"]:
            continue
        key = _rfd_key(it["link"])
        if store.by_key(src["id"], key) is not None:
            continue
        posted = None
        try:
            posted = datetime.fromisoformat(it["published"]) if it["published"] else None
        except ValueError:
            pass
        _, new = store.add(source_id=src["id"], kind="feed", item_key=key, url=it["link"], title=it["title"],
                           body=f"标题:{it['title']}\n楼主:{it['author']}\n{it['text']}", meta={"entry": it},   # model material (Chinese labels by design)
                           posted_at=posted, fetched_at=now)
        if new:
            added += 1
            log(f"[{src['id']}] collected {it['title'][:60]}")
    return added


# ---------------------------------------------------------------- enrichment (read links / web search)

def _public_host(host: str) -> bool:
    """Every address the host resolves to is public (⛔ follow links in a thread into the home LAN / localhost)."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)


def safe_link(url: str, *, resolver=_public_host) -> bool:
    """Read-only enrichment only connects to: https, no userinfo, default port, a hostname (⛔ IP literal) resolving to public addresses."""
    try:
        u = urlparse(url or "")
        port = u.port
    except ValueError:
        return False
    host = u.hostname or ""
    if u.scheme != "https" or not host or u.username or u.password or port not in (None, 443):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if host == "localhost" or host.endswith((".local", ".lan", ".home", ".internal", ".localdomain")):
        return False
    return resolver(host)


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Redirects when reading official pages: cross-host is allowed (e.g. delta.com/reserve150 -> apply.americanexpress.com), but every hop must pass
    safe_link (https, public host, default port); ⛔ redirect back to http / LAN."""

    def __init__(self, resolver=None):
        super().__init__()
        self.resolver = resolver or _public_host

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not safe_link(newurl, resolver=self.resolver):
            raise W.FeedError(f"redirect to unsafe address {newurl[:80]}, refused", "http")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_error_302(self, req, fp, code, msg, headers):
        """Do not read redirect response bodies (urllib would fp.read() them fully; a multi-GB 3xx body would eat memory / hold the ingest lock)."""
        return super().http_error_302(req, _NoBody(fp), code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class _NoBody:
    def __init__(self, fp):
        self._fp = fp

    def read(self, *a):
        return b""

    def close(self):
        if self._fp is not None:
            self._fp.close()

    def __getattr__(self, k):
        return getattr(self._fp, k)


def peer_ok(sock) -> bool:
    """Is the connected peer a public address? (public when safe_link resolved, but DNS switched to a LAN address at connect time = rebinding; caught here.)"""
    try:
        ip = sock.getpeername()[0]
        return ipaddress.ip_address(str(ip).split("%")[0]).is_global
    except (OSError, ValueError, IndexError, TypeError, AttributeError):   # no peer (not connected / not a socket): treat as not public
        return False


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    """Check the peer as soon as TCP connects (before the TLS handshake); with an environment proxy the peer is the proxy - a LAN proxy is always refused (better unread)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        orig = self._create_connection

        def create(*ca, **ck):
            s = orig(*ca, **ck)
            if not peer_ok(s):
                s.close()
                raise W.FeedError("connected address is not public (DNS may have been switched to a LAN address), refused", "http")
            return s
        self._create_connection = create


class PublicHTTPS(urllib.request.HTTPSHandler):
    """After every https connect (including each redirect hop), check the peer IP is public (⛔ trust only the safe_link resolution)."""

    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=getattr(self, "_context", None))


PAGE_TOTAL_S = 40          # max time to read one page (socket timeout only covers a single read; a slow-drip peer could hold the ingest lock)


def fetch_page_real(url: str, ua: str, *, resolver=None, opener=None, clock=time.monotonic, max_bytes: int | None = None) -> tuple[bytes, str]:
    """Enrichment page read -> (body bytes, final URL after redirects). Read-only GET, no cookies (default opener keeps none), each redirect hop checked and its body unread,
    peer checked as public on TCP connect, <= watch.MAX_BYTES, whole page <= PAGE_TOTAL_S s. Provenance records the final URL (⛔ the pre-redirect URL after a cross-site hop)."""
    op = opener or urllib.request.build_opener(PublicHTTPS(), SafeRedirect(resolver))
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "text/html, */*"})
    deadline, chunks, n = clock() + PAGE_TOTAL_S, [], 0
    try:
        with op.open(req, timeout=W.TIMEOUT_S) as r:
            final = r.geturl() if hasattr(r, "geturl") else url
            while True:
                b = r.read(65536)
                if not b:
                    break
                chunks.append(b)
                n += len(b)
                if n > (max_bytes or W.MAX_BYTES):
                    raise W.FeedError(f"page exceeds {max_bytes or W.MAX_BYTES} bytes", "http")
                if clock() > deadline:
                    raise W.FeedError(f"page read exceeded {PAGE_TOTAL_S}s", "http")
    except W.FeedError:
        raise
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise W.FeedError(f"page read failed: {type(e).__name__}: {str(e)[:120]}", "http") from None
    return b"".join(chunks), final or url


def make_read_article(*, fetch_page, registry, log=_log, resolver=_public_host):
    """-> read_article(url) → {"url", "title", "text", "author", "images", "error"}: pre-reads articles forwarded in group chats (WeChat / USCardForum101 / DoC / Frugal Flyer,
    registered as [[reader]] in config/deals_extsearch.toml). If unreadable, error says why (kept in the extraction record, never treated as if the article did not exist);
    read-only GET, each redirect checked, no cookies; fetch_page(url, max_bytes, ua) is injected, the real one is fetch_page_real."""
    def read_article(url: str) -> dict:
        rd = registry.reader_for(url)
        if rd is None:
            return {"url": url, "error": "no reader registered for this site"}
        if not safe_link(url, resolver=resolver):
            return {"url": url, "error": "unsafe / intranet link, not read"}
        try:
            got = fetch_page(url, rd.max_bytes, READER_UA)
            data, final = got if isinstance(got, tuple) else (got, url)
        except Exception as e:  # unreadable only means this article was not read; the reason goes into the extraction record
            log(f"article read failed: {url[:80]} ({type(e).__name__}: {str(e)[:100]})")
            return {"url": url, "error": f"page read failed: {type(e).__name__}: {str(e)[:100]}"}
        if rd.kind == "mp":
            a = ER.mp_article(data)
            return {"url": final or url, "title": a["title"], "text": a["text"] if a["ok"] else "", "author": a["author"],
                    "images": len(a["images"]), "error": a["reason"] if not a["ok"] else "", "kind": "page",
                    "fetched_at": datetime.now(timezone.utc).isoformat()}
        title, text = X.page_text(data)
        return {"url": final or url, "title": title, "text": text, "author": "", "images": 0,
                "error": "" if text else "no body text found in the page", "kind": "page", "fetched_at": datetime.now(timezone.utc).isoformat()}
    return read_article


def make_enrich(*, fetch_page, search, log=_log, resolver=_public_host, aliases=lambda node: (),
                now=lambda: datetime.now(timezone.utc), registry=None, read_article=None):
    """→ enrich(lookups, query, offers, queries, trace) → [{"url", "title", "text", "kind": page / search, "fetched_at"}].
    First read URLs named by the model that appear in the material (at most MAX_PAGES pages, read-only GET, each redirect checked, <=2MB); then one web search (query goes through live._scrub:
    emails / links / long numbers removed), keeping only results whose title / snippet mentions the merchants of these offers (merchant name or catalog node aliases(node)) - e.g.
    "American Express Delta" returned aa.com / American Eagle; at most MAX_SNIPPETS snippets, and one official merchant page is read if pages remain. Unreadable pages are skipped."""
    def page(url: str) -> dict | None:
        if not safe_link(url, resolver=resolver):
            log(f"enrichment skipped unsafe / LAN link: {url[:80]}")
            return None
        try:
            got = fetch_page(url)
            data, final = got if isinstance(got, tuple) else (got, url)      # a real page read gives (body, final URL)
            title, text = X.page_text(data)
        except Exception as e:  # an unreadable page only counts as that page not read
            log(f"enrichment page read failed: {url[:80]} ({type(e).__name__}: {str(e)[:100]})")
            return None
        return {"url": final or url, "title": title, "text": text, "kind": "page", "fetched_at": now().isoformat()} if text else None

    def by_source(queries, offers, out: list, trace: list | None) -> bool:
        """Queries the model gave per source: code checks them (merchant name present, country added), then searches / reads the registered sources. -> whether anything was actually searched (else fall back to the old single query)."""
        terms = ES.terms_of(offers, aliases)
        planned, dropped = ES.plan(queries, registry, offers, terms, scrub=L._scrub)
        if trace is not None:
            trace += [{"dropped": d} for d in dropped]
        if not planned:
            return False

        def read_one(url: str) -> dict | None:
            if read_article is not None and registry.reader_for(url):
                p = read_article(url)
                return p if p.get("text") and not p.get("error") else None
            return page(url)

        def search_page(url: str) -> bytes:
            got = fetch_page(url)
            return got[0] if isinstance(got, tuple) else got
        pages, recs = ES.run(planned, registry, offers, terms, search=search, fetch_search_page=search_page, read_page=read_one,
                             now=now, log=log)
        out += pages
        if trace is not None:
            trace += recs
        return True

    def enrich(lookups: list[str], query: str, offers: list[dict], queries=None, trace=None) -> list[dict]:
        out, seen, tried = [], set(), [0]            # tried: page requests sent (failed ones count too, ⛔ timeouts / empty pages do not use up slots)

        def page_counted(u: str) -> dict | None:
            tried[0] += 1
            return page(u)
        for u in lookups[:MAX_PAGES]:
            if u in seen:
                continue
            seen.add(u)
            p = page_counted(u)
            if p:
                out.append(p)
        if queries and registry is not None and by_source(queries, offers, out, trace):
            return out                                # searched by source already: do not search again with the old single query (quota is tight)
        q = " ".join(L._scrub(query or "").split()[:MAX_QUERY_WORDS])[:160]   # a 15-word query sent Bing off track, no result mentioned the merchant
        if not q:
            return out
        try:
            res = search(q)
        except Exception as e:  # rate limit / backend down: record as not searched, ⛔ retry (quota is tight)
            log(f"enrichment web search failed: {type(e).__name__}: {str(e)[:120]}")
            return out
        merch = [o.get("merchant", "").lower() for o in offers if o.get("merchant")]
        terms = sorted({t for m in merch for t in merchant_terms(m)} | {a.lower() for o in offers for a in aliases(o.get("node") or "")})
        snips, kept = 0, 0
        for r in (res or {}).get("results") or []:
            url = str((r or {}).get("url") or "").strip()
            if not url.startswith("https://") or url in seen:
                continue
            seen.add(url)
            try:
                labels = (urlparse(url).hostname or "").lower().split(".")
            except ValueError:                           # a malformed result link drops only that result (⛔ raise and lose pages already read)
                continue
            off = len(labels) >= 2 and labels[-1] in ("com", "ca") and any(m and labels[-2] == m.replace(" ", "") for m in merch)
            if not off and terms and not C.hits(f"{r.get('title') or ''} {r.get('content') or ''}", terms):
                continue                                 # official sites (merchant.com / .ca) kept; others must mention the merchant
            kept += 1
            if off and tried[0] < MAX_PAGES:
                p = page_counted(url)
                if p:
                    out.append(p)
                    continue
            if snips < MAX_SNIPPETS and str(r.get("content") or "").strip():
                snips += 1
                out.append({"url": url, "title": " ".join(str(r.get("title") or "").split())[:200],
                            "text": " ".join(str(r.get("content") or "").split()), "kind": "search", "fetched_at": now().isoformat()})
        log(f"enrichment web search \"{q}\": {len((res or {}).get('results') or [])} results, {kept} mention the merchant")
        return out
    return enrich


# ---------------------------------------------------------------- extract + store

def materials_of(row: dict) -> list[dict]:
    meta = row.get("meta") or {}
    if meta.get("thread"):
        return X.thread_materials(meta["thread"], row["url"])
    if meta.get("entry"):
        e = meta["entry"]
        return X.feed_materials(e.get("title") or row.get("title") or "", e.get("text") or "", row["url"], e.get("author") or "")
    if meta.get("chat"):                              # a WeChat group conversation chunk (iPad backup route; member names already pseudonymised)
        return X.chat_materials(meta["chat"])
    if meta.get("mail"):                              # offer judged from the deals mailbox
        m = meta["mail"]
        return X.mail_materials(m.get("title") or row.get("title") or "", m.get("text") or "", row["url"], m.get("from") or "")
    raise X.ExtractError("raw message has no content to build material from (meta lacks thread / entry / chat / mail)")


#: deals_raw.kind -> KB source class (source credibility follows it, `kb.SOURCE_CRED`)
SOURCE_KIND = {"wechat": "wechat", "zsxq": "zsxq", "xhs": "xhs", "email": "email"}


def known_for(kb: K.KB, mats: list[dict]) -> dict[str, dict]:
    """Nodes located in the catalog from the title + all material (OP and replies; the model can also recognise offers in replies) -> entries in those nodes
    (lets the model recognise an existing offer; known_offers at most 40, newest first)."""
    head = " ".join(f"{m['label']} {m['text']}" for m in mats)[:30_000]
    # Question routing only takes merchant nodes whose category word also matches; a thread often mentions several categories, keep every named merchant node (⛔ missing one loses the existing id and creates a duplicate)
    nodes = {n.id for n in kb.cat.route(head)} | {n.id for n in kb.cat.nodes if C.hits(head, n.aliases)}
    if not nodes:
        return {}
    rows = kb.offers(" WHERE o.node IN (" + ", ".join(BD.lit(n) for n in sorted(nodes)) + ")")
    return X.known_offers(rows)


def put_all(kb: K.KB, store: R.RawStore, row: dict, *, now: datetime, log=_log) -> dict:
    """Extraction result (already in row.result) -> KB.put each -> update row status. Before storing, mark the row unknown ("storing"): if the process is killed / the result write
    fails midway, the next run ⛔ re-writes it as extracted. KBError (invalid, not written) is skipped with a note; UnknownWrite -> stays unknown;
    DB error (DbError raised by KB.put = before writing, nothing written) -> back to extracted for re-ingest next run (re-putting an already-confirmed same-source write is idempotent); if that fails, stays unknown."""
    res = row.get("result") or {}
    urls = {int(m["n"]): m["url"] for m in res.get("materials") or []}
    src = {"url": row["url"], "source_kind": SOURCE_KIND.get(str(row.get("kind") or ""), "forum"), "title": row.get("title") or "",
           "posted_at": row.get("posted_at"),
           "fetched_at": row.get("fetched_at"), "source_id": row["source_id"], "item_key": row["item_key"]}
    row = store.update(row, status="unknown", note="storing (marked unknown until confirmed; if interrupted ⛔ re-run; check with kbctl show first)")
    refs, notes = [], []
    for i, o in enumerate(res.get("offers") or []):
        offer, source, oid = X.to_put(o, urls, src, i)
        try:
            r = kb.put(offer, source, offer_id=oid, now=now)
        except K.KBError as e:
            notes.append(f"\"{o.get('title', '')[:30]}\" not stored: {str(e)[:120]}")
            continue
        except K.UnknownWrite as e:
            log(f"#{row['id']} store outcome unknown: {e}")
            return store.update(row, status="unknown", offer_refs=refs, note=f"store outcome unknown, ⛔ re-run, check with kbctl show first: {str(e)[:200]}")
        except BD.DbError as e:
            log(f"#{row['id']} store not done (DB error, nothing written): {type(e).__name__}: {str(e)[:120]}")
            try:
                store.update(row, status="extracted", offer_refs=refs, note=f"store not done (DB error, nothing written), re-ingest next run: {str(e)[:160]}")
            except (BD.DbError, K.UnknownWrite, R.RawConflict) as e2:
                log(f"#{row['id']} could not revert to extracted, left unknown (⛔ re-run): {type(e2).__name__}")
            raise
        refs.append(K.ref(r["offer"]))
        log(f"#{row['id']} {r['outcome']} {K.ref(r['offer'])} {r['offer']['node']} {r['offer']['title'][:40]}({r['offer']['status']})")
    if not refs:
        # Nothing stored (all rejected by the DB): ⛔ mark done so cron / extract --write skip it; mark failed and re-extract next run (give up at max_tries)
        return store.update(row, status="failed", offer_refs=[], note="none of the extracted offers were stored: " + "; ".join(notes))
    return store.update(row, status="done", offer_refs=refs, note=";".join(notes))


def share_links_of(raw_mats: list[dict], read_article) -> list[str] | None:
    """Article links forwarded in the group, found in the materials **before redaction** (redaction cuts long link parameters, without which WeChat links are unreadable); None without read_article."""
    if read_article is None:
        return None
    try:
        return ER.share_links(raw_mats, ER.load())
    except ER.ExConfigError:
        return []


def process(row: dict, *, kb: K.KB, store: R.RawStore, agent, enrich, now: datetime, max_tries: int, log=_log, read_article=None) -> dict:
    """One raw message: not extracted yet -> extract (result stored first, status extracted) -> store. -> updated row."""
    if row["status"] != "extracted":
        try:
            raw_mats = materials_of(row)
            mats = X.cloud_safe(raw_mats)
        except X.ExtractError as e:
            return store.update(row, status="gave_up", tries=int(row["tries"]) + 1, note=str(e))
        rec = X.extract(mats, agent=agent, cat=kb.cat, known=known_for(kb, mats), today=K._today(now), enrich=enrich, log=log,
                        read_article=read_article, links=share_links_of(raw_mats, read_article),
                        known_fn=lambda ms: known_for(kb, ms))
        tries = int(row["tries"]) + 1
        if not rec["ok"]:
            st = "gave_up" if tries >= max_tries else "failed"
            log(f"#{row['id']} extraction failed (try {tries}{', giving up' if st == 'gave_up' else ', retry next run'}): {rec['why'][:200]}")
            return store.update(row, status=st, tries=tries, result=rec, note=f"model extraction failed: {rec['why'][:300]}")
        if not rec["offers"]:
            log(f"#{row['id']} not an offer in the catalog, skipped: {row.get('title', '')[:50]}")
            return store.update(row, status="skipped", tries=tries, result=rec, note="not an offer in the catalog")
        row = store.update(row, status="extracted", tries=tries, result=rec, enrich=rec["pages"],
                           note=f"extracted {len(rec['offers'])} offers; {rec['note']}" + (f"; enrichment: {rec['fill_note']}" if rec["fill_note"] else ""))
    return put_all(kb, store, row, now=now, log=log)


def run(*, kb: K.KB, store: R.RawStore, cfg: dict, agent, enrich, fetch, inbox: Path, now: datetime, max_n: int | None = None,
        extract_too: bool = True, sleep=time.sleep, log=_log, page_agent=None, method_agent=None, jargon_resolver=None,
        read_article=None) -> dict:
    """Collect -> extract -> store -> rewrite model summaries of changed nodes (page_agent) -> extract methods into the method library (method_agent)
    -> look up a batch from the jargon pending queue (jargon_resolver(seconds); only uses the time left in this run).
    An error affects only that entry (logged, retried next run), ⛔ take down the whole run."""
    out = {"collected": 0, "processed": [], "errors": 0}
    started = time.monotonic()
    entries = R.inbox_take(inbox)
    back = entries
    try:
        n, back = collect_inbox(store, entries, cfg["heat_sources"], fetch=fetch, now=now, sleep=sleep, log=log,
                                mail_sources=cfg.get("mail_sources") or ())
        out["collected"] += n
    finally:
        R.inbox_return(inbox, back)                      # put unprocessed entries back in the inbox (all of them on a mid-run DB error)
    for src in cfg["feeds"]:
        if out["collected"] or entries:
            sleep(GAP_S)
        out["collected"] += collect_feed(store, src, fetch=fetch, now=now, log=log)
    if not extract_too:
        return out
    for row in store.todo(max_n or cfg["max_per_run"], cfg["max_tries"]):
        try:
            got = process(row, kb=kb, store=store, agent=agent, enrich=enrich, now=now, max_tries=cfg["max_tries"], log=log,
                          read_article=read_article)
            out["processed"].append({"id": got["id"], "status": got["status"], "offers": got.get("offer_refs") or []})
        except (K.UnknownWrite, R.RawConflict, BD.DbError, K.KBError) as e:
            out["errors"] += 1
            log(f"#{row['id']} not finished this run: {type(e).__name__}: {str(e)[:200]}")
    pc = cfg.get("node_page") or {}
    if page_agent is not None and pc.get("max_per_run"):
        try:          # node summaries are incidental: a DB error is recorded for this step only (⛔ fail the extraction run)
            r = NP.run(kb, page_agent, now=now, max_n=pc["max_per_run"], max_tries=pc["max_tries"], log=log)
            r.pop("pages", None)
            out["node_pages"] = r
            out["errors"] += r["errors"]
        except (BD.DbError, ValueError) as e:      # ValueError includes KBError and DB-read JSONDecodeError
            out["errors"] += 1
            log(f"node model summaries did not run this time: {type(e).__name__}: {str(e)[:200]}")
    if method_agent is not None:
        try:          # method library is incidental: broken catalog / DB error recorded for this step only (⛔ fail the offer extraction run)
            mkb = MK.MethodKB(kb.pg, kb.schema)
            # Whole run (collect + extract + summaries + methods) <= ROUND_MAX_S: method extraction only uses the remaining time (⛔ a run over 30 min blocks the next cron run on the lock)
            left = max(0.0, ROUND_MAX_S - (time.monotonic() - started))
            r = MX.run(mkb, MX.Progress(kb.pg, kb.schema), method_agent, now=now, max_n=mkb.cat.max_per_run,
                       max_tries=mkb.cat.max_tries, log=log, max_seconds=min(left, MX.RUN_MAX_S))
            out["methods"] = r
            out["errors"] += r["errors"]
        except (BD.DbError, ValueError) as e:      # ValueError includes MethodCatalogError / KBError / JSONDecodeError
            out["errors"] += 1
            log(f"method extraction did not run this time: {type(e).__name__}: {str(e)[:200]}")
    if jargon_resolver is not None:     # glossary lookup is incidental: the resolver handles its own errors and skips if less than J.RESOLVE_MIN_S seconds remain
        left = max(0.0, ROUND_MAX_S - (time.monotonic() - started))
        out["jargon"] = jargon_resolver(min(left, J.RESOLVE_MAX_S))
    return out


# ---------------------------------------------------------------- entry point

def _real_search(q: str) -> dict:
    from gideon.connectors import web as WEB
    return WEB.web_search(q, purpose=SEARCH_PURPOSE)


def _show(store: R.RawStore, rid: int, out) -> int:
    r = store.get(rid)
    if r is None:
        print(f"no raw message #{rid}", file=sys.stderr)
        return 1
    body = r.pop("body", "")
    r.pop("meta", None)
    print(json.dumps(r, ensure_ascii=False, indent=1, default=str), file=out)
    print(f"\nText opening:\n{body[:1500]}", file=out)
    return 0


def field_fill(rec: dict) -> dict:
    """Field fill rate of one extraction: how many wanted offer fields (extract.WANTED) have a value -> {"offers", "filled", "wanted", "rate"}."""
    offers = (rec or {}).get("offers") or []
    wanted = len(offers) * len(X.WANTED)
    filled = sum(len(X.WANTED) - len(X.missing(o)) for o in offers)
    return {"offers": len(offers), "filled": filled, "wanted": wanted, "rate": round(filled / wanted, 2) if wanted else None}


def _replay(store: R.RawStore, rid: int, *, kb, agent, enrich, read_article, now, out) -> int:
    """Replay (acceptance): re-extract a stored raw message with the current flow (pre-read articles -> extract -> per-source search -> judge -> check conflicts), display only, never write the DB / change status;
    also shows the stored previous result, fill rates side by side."""
    row = store.get(rid)
    if row is None:
        print(f"no #{rid}", file=sys.stderr)
        return 1
    try:
        raw_mats = materials_of(row)
        mats = X.cloud_safe(raw_mats)
    except X.ExtractError as e:
        print(f"cannot build materials: {e}", file=sys.stderr)
        return 1
    new = X.extract(mats, agent=agent, cat=kb.cat, known=known_for(kb, mats), today=K._today(now), enrich=enrich, read_article=read_article,
                    links=share_links_of(raw_mats, read_article), note_jargon=False,
                    known_fn=lambda ms: known_for(kb, ms),
                    log=lambda m: print(m, file=sys.stderr))   # logs go to stderr, stdout carries only JSON
    old = row.get("result") or {}
    brief = lambda r: [{k: o.get(k) for k in ("node", "merchant", "title", "reward", "end_day")} | {"missing": X.missing(o)}
                       for o in (r or {}).get("offers") or []]
    print(json.dumps({"id": rid, "status": row["status"], "before": {"fill": field_fill(old), "offers": brief(old)},
                      "after": {"fill": field_fill(new), "offers": brief(new), "ok": new["ok"], "why": new["why"], "reads": new.get("reads"),
                                "queries": new.get("queries"), "dropped": new.get("dropped"), "conflicts": new.get("conflicts"),
                                "doubts": new.get("doubts"), "unread_images": new.get("unread_images"),
                                "pages": new.get("pages"), "note": new.get("note"), "fill_note": new.get("fill_note")}},
                     ensure_ascii=False, indent=1, default=str), file=out)
    return 0 if new["ok"] else 1


def _positive(v: str) -> int:
    """--max: 1–20 (⛔ 0 falling back to the default and still calling the model, or a negative value only rejected by SQL after a collect pass)."""
    try:
        n = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if not 1 <= n <= 20:
        raise argparse.ArgumentTypeError("must be between 1 and 20")
    return n


def main(argv: list[str] | None = None, *, kb=None, store=None, agent=None, fetch=None, enrich=None, inbox: Path | None = None,
         now: datetime | None = None, sleep=time.sleep, out=sys.stdout, page_agent=None, method_agent=None,
         jargon_resolver=None, read_article=None) -> int:
    ap = argparse.ArgumentParser(prog="ingest", description="Deals knowledge base extraction pipeline")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="collect -> extract -> store (cron job)")
    r.add_argument("--max", type=_positive, default=None, help="max entries to extract this run, 1–20 (default [extract] max_per_run)")
    sub.add_parser("collect", help="collect only, no extraction")
    ex = sub.add_parser("extract", help="read one thread now and show the extraction")
    ex.add_argument("--url", required=True)
    ex.add_argument("--write", action="store_true", help="store raw text and ingest (default: show only)")
    rp = sub.add_parser("replay", help="re-extract a stored raw message with the current flow, show + compare with the stored result only, never write the DB")
    rp.add_argument("id", type=int)
    sh = sub.add_parser("show", help="show one raw message")
    sh.add_argument("id", type=int)
    a = ap.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"bad config: {e}", file=sys.stderr)
        return 1
    kb = kb or K.default_kb()
    if kb is None:
        print("not connected to the NAS gideon DB (config/backlog.toml not in DB mode?)", file=sys.stderr)
        return 1
    store = store or R.RawStore(kb.pg, kb.schema)
    fetch = fetch or (lambda u: W.fetch_real(u, cfg["user_agent"]))
    agent = agent or X.make_agent(log=_log)
    def _page(u, mb=None, ua=None):
        return fetch_page_real(u, ua or cfg["user_agent"], max_bytes=mb)
    try:
        reg = ER.load()
    except ER.ExConfigError as e:
        _log(f"cannot read the source registry, treated as unregistered: {e}")
        reg = None
    if reg is not None and read_article is None:
        read_article = make_read_article(fetch_page=_page, registry=reg)
    enrich = enrich or make_enrich(fetch_page=_page, search=_real_search, registry=reg, read_article=read_article,
                                   aliases=lambda node: kb.cat.node(node).aliases if kb.cat.node(node) else ())
    inbox = inbox or R.inbox_path()
    try:
        if a.cmd == "show":
            return _show(store, a.id, out)
        if a.cmd == "replay":
            return _replay(store, a.id, kb=kb, agent=agent, enrich=enrich, read_article=read_article, now=now, out=out)
        if a.cmd == "extract" and not a.write:          # display only: no DB write, no lock
            return _extract_one(a.url, False, kb=kb, store=store, agent=agent, enrich=enrich, fetch=fetch, cfg=cfg, now=now, out=out,
                              read_article=read_article)
        path = inbox.parent / "ingest.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as lk:                      # extract --write takes the same lock (⛔ racing the cron job on the same row)
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                print("previous run still in progress, skipping this run", file=out)
                return 0
            if a.cmd == "extract":
                return _extract_one(a.url, True, kb=kb, store=store, agent=agent, enrich=enrich, fetch=fetch, cfg=cfg, now=now, out=out,
                              read_article=read_article)
            res = run(kb=kb, store=store, cfg=cfg, agent=agent, enrich=enrich, fetch=fetch, inbox=inbox, now=now, max_n=getattr(a, "max", None),
                      extract_too=a.cmd == "run", sleep=sleep,
                      page_agent=(page_agent or NP.make_agent(log=_log)) if a.cmd == "run" else None,
                      method_agent=(method_agent or MX.make_agent(log=_log)) if a.cmd == "run" else None,
                      jargon_resolver=(jargon_resolver or J.make_resolver(log=_log)) if a.cmd == "run" else None,
                      read_article=read_article)
        np_ = res.get("node_pages") or {}
        mr = res.get("methods") or {}
        _log(f"{a.cmd} collected={res['collected']} processed={res['processed']} errors={res['errors']}"
             + (f" node_pages=written:{[x['node'] for x in np_.get('written', [])]} reused:{[x['node'] for x in np_.get('reused', [])]} "
                f"failed:{[x['node'] for x in np_.get('failed', [])]}" if np_ else "")
             + (f" methods=ready:{mr.get('ready')} processed:{mr.get('processed')}" if mr else "")
             + (f" jargon={res['jargon'].get('outcome')}:{res['jargon'].get('asked')}" if res.get("jargon") else ""))
        print(json.dumps(res, ensure_ascii=False, indent=1), file=out)
        return 0
    except BD.DbError as e:
        _log(f"{a.cmd} DBERROR {type(e).__name__} {str(e)[:200]}")
        print(f"DB error ({type(e).__name__}): {str(e)[:200]}", file=sys.stderr)
        return 1


def _extract_one(url: str, write: bool, *, kb, store, agent, enrich, fetch, cfg, now, out, read_article=None) -> int:
    """Operator / acceptance: read one thread (forum URL) now -> extract -> show; --write stores the raw text (deals_raw) and ingests, same path as the cron job."""
    try:
        th, latest = read_thread(url, "https://www.uscardforum.com/", fetch)
    except TP.TopicError as e:
        print(f"thread not read ({e.kind}): {e}", file=sys.stderr)
        return 1
    if write:
        sid = cfg["heat_sources"][0] if cfg["heat_sources"] else "uscardforum-wanka"
        row, new = store.add(source_id=sid, kind="forum", item_key=_topic_id(url) or url, url=X.topic_base(th.get("link") or url),
                             title=th.get("title") or "", body=DG.thread_text(th), meta={"thread": th, "manual": True},
                             posted_at=latest, fetched_at=now)
        if not new and row["status"] in ("done", "skipped", "unknown", "gave_up"):
            print(f"thread already collected (#{row['id']}, status {row['status']}), not extracted again", file=out)
            return _show(store, int(row["id"]), out)
        got = process(row, kb=kb, store=store, agent=agent, enrich=enrich, now=now, max_tries=cfg["max_tries"], read_article=read_article)
        return _show(store, int(got["id"]), out)
    mats = X.cloud_safe(X.thread_materials(th, url))
    rec = X.extract(mats, agent=agent, cat=kb.cat, known=known_for(kb, mats), today=K._today(now), enrich=enrich, read_article=read_article)
    print(json.dumps(rec, ensure_ascii=False, indent=1, default=str), file=out)
    return 0 if rec["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
