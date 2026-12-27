# -*- coding: utf-8 -*-
"""Deals extraction: reading articles / site-search results (manual docs/design/deals-extract-search.md, registry config/deals_extsearch.toml).

Pure functions, no network (the caller injects fetch for reading pages):
- `load` reads the registry (sources / article reader sites), raising `ExConfigError` when broken;
- `share_links` finds article links forwarded by chat members that are worth pre-reading (WeChat articles mp.weixin.qq.com, 美卡101 / DoC / Frugal Flyer articles);
- `mp_article` WeChat article page → title / author / text / images / why unreadable (measured: js_content comes back only with the full share parameters + a desktop UA;
  with them trimmed you get a 302 "未知错误" (unknown error); the page is ~4MB);
- `result_links` site-search results page (WordPress search) → [(title, link)].
"""
from __future__ import annotations

import html
import re
import tomllib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

CONFIG = Path(__file__).resolve().parents[3] / "config" / "deals_extsearch.toml"
HOW = ("site", "web", "official", "mp")
COUNTRIES = ("US", "CA", "CN", "any")
READER_KINDS = ("mp", "article")
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
URL_RE = re.compile(r"(?i)https?://[^\s<>\"'()\[\]{}「」,。，、；：）】》！？]+")
MP_TEXT_MAX = 12_000
#: These titles on a WeChat article page = body unreadable (the reason goes into the extraction record)
# Chinese by design: page markers matched on screen, and reasons the family reads in extraction results.
MP_ERRORS = (("未知错误", "公众号链接参数不全 / 已失效(页面写「未知错误」,分享链接要带完整的 srcid / sharer_shareinfo 参数)"),
             ("环境异常", "公众号要求验证(环境异常),这台机器的网络被拦"),
             ("已被发布者删除", "文章已被发布者删除"), ("已被删除", "文章已被删除"),
             ("违反", "文章因违规被屏蔽"), ("无法查看", "公众号文章无法查看"), ("参数错误", "公众号链接参数错误"))


class ExConfigError(ValueError):
    """config/deals_extsearch.toml is invalid."""


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    country: str
    how: str
    hosts: tuple[str, ...] = ()
    search_url: str = ""
    note: str = ""


@dataclass(frozen=True)
class Reader:
    kind: str
    hosts: tuple[str, ...]
    max_bytes: int


@dataclass(frozen=True)
class Registry:
    sources: tuple[Source, ...]
    readers: tuple[Reader, ...]
    max_queries: int = 4
    max_hits: int = 5
    max_reads: int = 4
    max_preread: int = 3
    by_id: dict = field(default_factory=dict)

    def source(self, sid: str) -> Source | None:
        return self.by_id.get(sid)

    def reader_for(self, url: str) -> Reader | None:
        h = host_of(url)
        return next((r for r in self.readers if h in r.hosts), None)

    def source_of(self, url: str) -> Source | None:
        h = host_of(url)
        return next((s for s in self.sources if h in s.hosts), None)


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def load(path: Path = CONFIG) -> Registry:
    """Read the registry; a wrong structure (e.g. [[source]] written as [source]) raises ExConfigError, never a leaked AttributeError."""
    try:
        d = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ExConfigError(f"{path.name} unreadable: {type(e).__name__}: {e}") from e
    try:
        return _build(d)
    except (AttributeError, TypeError, KeyError) as e:
        raise ExConfigError(f"{path.name} has the wrong structure (source / reader must be [[source]] / [[reader]] table arrays): {type(e).__name__}: {e}") from e


def _build(d: dict) -> Registry:
    for k in ("source", "reader"):
        v = d.get(k, [])
        if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
            raise ExConfigError(f"{k} must be a [[{k}]] table array")
    if not isinstance(d.get("settings", {}), dict):
        raise ExConfigError("[settings] must be a table")
    st = d.get("settings") or {}
    nums = {}
    for k in ("max_queries", "max_hits", "max_reads", "max_preread"):
        v = st.get(k)
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 10:
            raise ExConfigError(f"[settings] {k} must be an integer 1–10")
        nums[k] = v
    sources, seen = [], set()
    for x in d.get("source") or []:
        sid = str(x.get("id") or "")
        if not ID_RE.fullmatch(sid) or sid in seen:
            raise ExConfigError(f"source id {sid!r} is invalid or duplicated")
        seen.add(sid)
        how, country = x.get("how"), x.get("country")
        if how not in HOW or country not in COUNTRIES or not str(x.get("name") or "").strip():
            raise ExConfigError(f"source {sid}: invalid how / country / name")
        if not isinstance(x.get("hosts") or [], list) or not all(isinstance(h, str) for h in x.get("hosts") or []):
            raise ExConfigError(f"source {sid}: hosts must be a list of strings")
        hosts = tuple(str(h).lower() for h in x.get("hosts") or [])
        if how != "official" and not hosts:
            raise ExConfigError(f"source {sid}: {how} requires hosts")
        su = str(x.get("search_url") or "")
        if how == "site" and ("{q}" not in su or not su.startswith("https://") or host_of(su) not in hosts):
            raise ExConfigError(f"source {sid}: site requires an https search_url (containing {{q}}, domain in hosts)")
        if how != "site" and su:
            raise ExConfigError(f"source {sid}: search_url only with how = site")
        sources.append(Source(sid, str(x["name"]).strip(), country, how, hosts, su, str(x.get("note") or "")))
    if not sources:
        raise ExConfigError("no source registered")
    readers = []
    for x in d.get("reader") or []:
        if not isinstance(x.get("hosts"), list) or not all(isinstance(h, str) for h in x["hosts"]):
            raise ExConfigError(f"reader {x.get('kind')!r}: hosts must be a list of strings")
        hosts = tuple(str(h).lower() for h in x.get("hosts") or [])
        mb = x.get("max_bytes")
        if x.get("kind") not in READER_KINDS or not hosts or not isinstance(mb, int) or not 100_000 <= mb <= 20_000_000:
            raise ExConfigError(f"reader {x.get('kind')!r}: invalid kind / hosts / max_bytes")
        readers.append(Reader(x["kind"], hosts, mb))
    return Registry(tuple(sources), tuple(readers), by_id={s.id: s for s in sources}, **nums)


# ---------------------------------------------------------------- article links forwarded in the material

SHARE_TRACK = ("srcid", "sharer_shareinfo", "sharer_shareinfo_first", "mpshare", "scene", "clicktime", "enterid", "ascene", "devicetype",
               "version", "nettype", "abtest_cookie", "lang", "session_us", "exportkey", "pass_ticket", "wx_header", "chksm")


def provenance_url(u: str) -> str:
    """Link used as the material's provenance: drop #fragment and, for WeChat articles, share-tracking parameters (srcid / sharer_shareinfo …: who shared, which
    open), keeping only __biz / mid / idx / sn that identify the article; ⛔ don't send sharer info to the cloud in prompts. Pages are still read with the full link."""
    u = clean_url(u)
    if host_of(u) != "mp.weixin.qq.com" or "?" not in u:
        return u
    base, q = u.split("?", 1)
    keep = [kv for kv in q.split("&") if kv.split("=", 1)[0] not in SHARE_TRACK]
    return base + ("?" + "&".join(keep) if keep else "")


def clean_url(u: str) -> str:
    """Strip trailing punctuation and #fragment (the #rd tail of WeChat share links stops some clients from reading)."""
    u = u.rstrip(".,;:!?)]»")
    return u.split("#", 1)[0]


def share_links(mats: list[dict], reg: Registry) -> list[str]:
    """URLs in the material body with a registered reader (deduped, in order, at most max_preread); the material's own link doesn't count."""
    own = {m.get("url") for m in mats}
    out: list[str] = []
    for m in mats:
        for u in URL_RE.findall(str(m.get("text") or "")):
            u = clean_url(u)
            if u.startswith("https://") and u not in own and u not in out and reg.reader_for(u):
                out.append(u)
    return out[:reg.max_preread]


# ---------------------------------------------------------------- WeChat articles

class _Node(HTMLParser):
    """Collect the text inside the element with id = js_content (follow tag depth, stop when it closes), plus image URLs."""
    BLOCK = {"p", "div", "li", "br", "section", "h1", "h2", "h3", "h4", "tr", "blockquote"}
    SKIP = {"script", "style", "noscript"}
    VOID = {"br", "img", "hr", "input", "meta", "link", "source", "wbr", "area", "col"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.on = False
        self.done = False
        self.skip = 0
        self.out: list[str] = []
        self.images: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.done:
            return
        if not self.on:
            if a.get("id") == "js_content":
                self.on, self.depth = True, 1
            return
        if tag in self.VOID:                                         # void tags don't add depth
            if tag == "br":
                self.out.append("\n")
            if tag == "img":
                src = a.get("data-src") or a.get("src") or ""
                if src.startswith("https://"):
                    self.images.append(src)
            return
        self.depth += 1
        if tag in self.SKIP:
            self.skip += 1
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_startendtag(self, tag, attrs):             # <img ... /> would by default also trigger endtag, breaking depth
        if tag in self.VOID:
            self.handle_starttag(tag, attrs)
        # self-closed non-void elements (SVG <path />) neither add depth nor get a closing tag: skip

    def handle_endtag(self, tag):
        if not self.on or self.done or tag in self.VOID:
            return
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag in self.BLOCK:
            self.out.append("\n")
        self.depth -= 1
        if self.depth <= 0:
            self.done = True

    def handle_data(self, data):
        if self.on and not self.done and not self.skip:
            self.out.append(data)


def _first(pats: list[str], s: str) -> str:
    for p in pats:
        m = re.search(p, s, re.S)
        if m and m.group(1).strip():
            return " ".join(html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).split())
    return ""


def mp_article(raw: bytes | str) -> dict:
    """WeChat article page → {"ok", "title", "author", "text", "images", "reason"}. ok = body read; otherwise reason says why (recorded, ⛔ never treat as no article)."""
    s = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw or "")
    title = _first([r'og:title" content="([^"]*)', r"var msg_title = '([^']*)", r"<title>(.*?)</title>"], s)
    author = _first([r'id="js_name"[^>]*>(.*?)<', r'var nickname = "([^"]*)"', r'og:article:author" content="([^"]*)'], s)
    if "id=\"js_content\"" not in s:
        why = next((w for k, w in MP_ERRORS if k in title or k in s[:4000]), "页面里没有 js_content 正文(改版 / 被拦)")
        return {"ok": False, "title": title, "author": author, "text": "", "images": [], "reason": why}
    p = _Node()
    try:
        p.feed(s)
        p.close()
    except Exception:  # bad HTML only makes this article unreadable
        return {"ok": False, "title": title, "author": author, "text": "", "images": [], "reason": "页面解析失败"}
    lines = [" ".join(x.split()) for x in "".join(p.out).splitlines()]
    text = "\n".join(x for x in lines if x)
    if len(text) < 20:
        # image-only article: almost no text, images must be read for content (see "图片" (images) in deals-extract-search.md)
        return {"ok": False, "title": title, "author": author, "text": text, "images": p.images[:20],
                "reason": f"正文几乎没有文字(图片 {len(p.images)} 张,图片内容没读)"}
    return {"ok": True, "title": title, "author": author, "text": text[:MP_TEXT_MAX], "images": p.images[:20], "reason": ""}


# ---------------------------------------------------------------- site-search results page

class _Heads(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.h = 0
        self.href = ""
        self.buf: list[str] = []
        self.out: list[tuple[str, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("h1", "h2", "h3", "h4"):
            self.h += 1
        elif tag == "a" and self.h:
            self.href = (dict(attrs).get("href") or "").strip()
            self.buf = []

    def handle_endtag(self, tag):
        if tag in ("h1", "h2", "h3", "h4") and self.h:
            self.h -= 1
        elif tag == "a" and self.href:
            t = " ".join("".join(self.buf).split())
            if t:
                self.out.append((t, self.href))
            self.href, self.buf = "", []

    def handle_data(self, data):
        if self.href:
            self.buf.append(data)


def result_links(page: bytes | str, base: str, hosts: tuple[str, ...], limit: int = 10) -> list[tuple[str, str]]:
    """Site-search results page (WordPress search: each result is one link in a heading) → [(title, absolute link)]; only domains in hosts, deduped."""
    s = page.decode("utf-8", errors="replace") if isinstance(page, bytes) else str(page or "")
    p = _Heads()
    try:
        p.feed(s)
        p.close()
    except Exception:
        return []
    out, seen = [], set()
    for t, h in p.out:
        try:
            u = clean_url(urljoin(base, h))
        except ValueError:                                           # a malformed link (e.g. broken IPv6 brackets) only drops this one
            continue
        if not u.startswith("https://") or host_of(u) not in hosts or u in seen or urlparse(u).path in ("", "/"):
            continue
        seen.add(u)
        out.append((t, u))
    return out[:limit]
