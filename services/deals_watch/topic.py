# -*- coding: utf-8 -*-
"""Deals topic reader for Discourse forums: before pushing, read the opening post + replies and hand them to digest.py
for an in-depth summary.

Read-only paths (verified against the live forum, see `docs/design/deals-digest.md`):
- `/t/<slug>/<id>.rss` returns 200: channel `<description>` = opening post source (markdown), `<item>` = the **latest
  25 posts** (newest first; each has `dc:creator` / `description` (post HTML + a trailing "read full topic" link) /
  `link` .../t/<slug>/<id>/<post-no> / `pubDate`). `?page=2` is ignored (still the latest 25), so posts between the
  opening post and the latest 25 are unreadable; the thread says so in `note`.
- `/t/<id>.rss` (no slug), `/t/<slug>/<id>.md` and the JSON endpoints are all 403'd by Cloudflare.

This module only turns an **already safely parsed** XML root (watch.read_topic: read-only GET to the same host as the
feed + expat rejecting DOCTYPE / ENTITY) into the thread dict digest expects:
{"title", "link", "op", "op_own", "op_author", "posts": [{"n", "author", "at", "text", "own"}], "note"}.
No network, no byte parsing. Post HTML -> text: quote blocks become 〔引用 someone:…〕 ("quoting someone"; someone else's words - never a
data point of this post; `own` = the post with quote blocks removed, i.e. only the author's own words, used for
citation checks), images become 〔图〕 (image), off-site links keep their URL (application / terms pages), table cells are
separated.
The 〔…〕 markers, CUT and gap_note() are Chinese by design: they are fed to the Chinese digest prompt.
"""
from __future__ import annotations

import html
import re
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Vancouver")
TOPIC_PATH_RE = re.compile(r"/t/([A-Za-z0-9%._~-]+)/(\d+)(?:/\d+)?/?")   # topic link: /t/<slug>/<id> (optionally a post no.)
POST_NO_RE = re.compile(r"/t/[^/]+/(\d+)/(\d+)/?\Z")                       # post link: /t/<slug>/<topic>/<post-no>
GUID_NO_RE = re.compile(r"-post-(\d+)-(\d+)\Z")                            # fallback: guid www.x.com-post-<topic>-<post>
RSS_ID_RE = re.compile(r"/t/[^/]+/(\d+)\.rss\Z")                            # topic id in the read URL
MD_IMG_RE = re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)")                         # markdown images in the opening post source
# Quotes in the opening post markdown: [quote="someone, post:3, topic:42"]…[/quote] (innermost first, nested ones inside-out)
MD_QUOTE_RE = re.compile(r"\[quote\b[^\]]*\](?:(?!\[quote\b).)*?\[/quote\]", re.S | re.I)
MD_QUOTE_TAG_RE = re.compile(r"\[/?quote\b[^\]]*\]", re.I)
# Markdown may also contain raw HTML quotes <blockquote>…</blockquote>
HTML_QUOTE_RE = re.compile(r"<blockquote\b[^>]*>(?:(?!<blockquote\b).)*?</blockquote\s*>", re.S | re.I)
HTML_QUOTE_OPEN_RE = re.compile(r"<blockquote\b.*\Z", re.S | re.I)
POST_MAX = 1200          # max chars per post given to the model (longer ones are cut and marked)
OP_MAX = 4000            # max chars for the opening post
TOTAL_MAX = 24_000       # cap for opening post + replies; oldest replies are dropped first (heat is about recent discussion)
CUT = "…(这楼太长,后面截掉了)"


class TopicError(Exception):
    """Topic cannot be read: kind = link (not a topic link on this site) / http / format (not a topic RSS / not this topic) / empty (no posts at all)."""

    def __init__(self, msg: str, kind: str):
        super().__init__(msg)
        self.kind = kind


def topic_rss(link: str, feed_url: str) -> str | None:
    """Original topic link -> read URL https://<host>/t/<slug>/<id>.rss. Only accepts Discourse topic paths on the
    feed's host over https with no userinfo / port (never follow other addresses in a post to other hosts); else None."""
    try:
        u, host = urlparse((link or "").strip()), urlparse(feed_url).hostname
        port = u.port
    except ValueError:                                   # malformed URL (non-numeric port / broken host): unreadable, don't abort the run
        return None
    if u.scheme != "https" or not host or u.hostname != host or port not in (None, 443) or u.username or u.password:
        return None
    m = TOPIC_PATH_RE.fullmatch(u.path)
    return f"https://{host}/t/{m.group(1)}/{m.group(2)}.rss" if m else None


class _Text(HTMLParser):
    """Discourse post HTML (cooked) -> two plain texts: out = full text (quote blocks marked 〔引用 someone:…〕, for the
    model); own = only the post author's own words (quote blocks excluded entirely, for citation checks; a regex strip
    of the full text missed quotes containing 〔图〕 or truncated without a closing marker)."""
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "table", "ul", "ol", "hr"}
    CELL = {"td", "th"}                                  # separate adjacent cells: never glue "$100" "000" into "$100000"
    SKIP = {"script", "style", "noscript", "template"}
    VOID = {"br", "hr", "img", "wbr", "input", "meta", "link", "source", "area", "col", "embed", "param", "track"}

    def __init__(self, host: str):
        super().__init__(convert_charrefs=True)
        self.host, self.out, self.own = host, [], []
        self.stack: list[tuple[str, str]] = []           # (tag, action on pop)
        self.skip = 0                                    # >0: inside content to drop (scripts / quote title row / image box)
        self.quote = 0                                   # >0: inside a quote block (someone else's words, not in own)
        self.href: list[str] = []

    def _emit(self, t: str) -> None:
        self.out.append(t)
        if not self.quote:
            self.own.append(t)

    def handle_startendtag(self, tag, attrs):           # self-closing like <br/>: treat as start tag only, never push
        self._void(tag, {k: (v or "") for k, v in attrs})

    def _void(self, tag, a):
        if self.skip:
            return
        if tag == "img" and "emoji" not in set(a.get("class", "").split()):
            self._emit("〔图〕")
        elif tag in ("br", "hr"):
            self._emit("\n")

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in self.VOID:                             # void elements have no end tag: never push
            self._void(tag, a)
            return
        cls = set(a.get("class", "").split())
        end = ""
        if self.skip or tag in self.SKIP:
            self.skip += 1
            end = "\0skip"
        elif (tag == "aside" and "quote" in cls) or (tag == "blockquote" and not any(t == "aside" for t, _ in self.stack)):
            who = a.get("data-username", "").strip() if tag == "aside" else ""
            self._emit("\n")
            self.out.append(f"〔引用{(' ' + who) if who else ''}:")
            self.quote += 1
            end = "\0q"
        elif tag == "div" and "title" in cls and any(t == "aside" for t, _ in self.stack):
            self.skip += 1                               # the quote's "someone:" title row (with avatar); author already written above
            end = "\0skip"
        elif tag == "a" and "lightbox" in cls:
            self._emit("〔图〕")
            self.skip += 1
            end = "\0skip"
        elif tag == "a":
            self.href.append(a.get("href", ""))
            end = "\0a"
        elif tag == "li":
            self._emit("\n• ")
        elif tag in self.BLOCK:
            self._emit("\n")
        self.stack.append((tag, end))

    def handle_endtag(self, tag):
        if not any(t == tag for t, _ in self.stack):     # stray end tag (an unopened </span>): must not pop the whole stack / close quotes early
            return
        while self.stack:                                # tolerant: pop unclosed inner tags too
            t, end = self.stack.pop()
            if end == "\0skip":
                self.skip -= 1
            elif end == "\0q":
                self.out.append("〕")
                self.quote -= 1
                self._emit("\n")
            elif end == "\0a":
                h = self.href.pop() if self.href else ""
                hh = _host(h) if h.startswith(("http://", "https://")) else ""
                if hh and hh != self.host:
                    self._emit(f"({h[:200]})")           # off-site links (application / terms) keep the URL; on-site links keep text only
            if t in self.BLOCK:
                self._emit("\n")
            elif t in self.CELL:
                self._emit(" | ")
            if t == tag:
                break

    def handle_data(self, data):
        if not self.skip:
            self._emit(data)


def html_texts(cooked: str, host: str = "") -> tuple[str, str]:
    """Post HTML -> (full text, author's own words); whitespace collapsed per line, blank lines dropped. An unclosed quote block counts as quote to the end (truncated ones too)."""
    p = _Text(host)
    p.feed(cooked or "")
    p.close()
    return _lines("".join(p.out)), _lines("".join(p.own))


def html_text(cooked: str, host: str = "") -> str:
    return html_texts(cooked, host)[0]


def md_own(md: str) -> str:
    """The author's own words in the opening post markdown: drop [quote]…[/quote] (inside-out), stray quote tags and
    ">" quote blocks (including lazy continuation lines without ">", up to the next blank line)."""
    prev = None
    while prev != md:
        prev, md = md, HTML_QUOTE_RE.sub("\n", MD_QUOTE_RE.sub("\n", md))
    md = HTML_QUOTE_OPEN_RE.sub("\n", MD_QUOTE_TAG_RE.sub("\n", md))   # unclosed <blockquote>: quote to the end
    keep, inq = [], False
    for ln in md.splitlines():
        if ln.lstrip().startswith(">"):
            inq = True
        elif not ln.strip():
            inq = False
        elif not inq:
            keep.append(ln)
    return _lines("\n".join(keep))


def _lines(text: str) -> str:
    return "\n".join(ln for ln in (" ".join(x.split()) for x in (text or "").replace("\0", "").splitlines()) if ln)


def _wordy(c: str) -> bool:
    return c.isascii() and (c.isalnum() or c in ".,$")


def _cap(text: str, n: int) -> str:
    """Truncate overlong text and append CUT; never cut inside a number / English word ("$1000" cut to "$100" + marker would be read as a full amount)."""
    if len(text) <= n:
        return text
    k = n - len(CUT)
    while k > 0 and _wordy(text[k - 1]) and _wordy(text[k]):
        k -= 1
    return text[:k] + CUT


def _when(pub: str) -> str:
    try:
        return parsedate_to_datetime(pub).astimezone(TZ).strftime("%m-%d %H:%M") if pub else ""
    except (TypeError, ValueError, IndexError, OverflowError):
        return ""


def _host(u: str) -> str:
    """Hostname of a link; malformed URL (urlparse raises ValueError, e.g. https://[x) -> "", so one bad link in a post cannot abort the whole push batch."""
    try:
        return urlparse(u).hostname or ""
    except ValueError:
        return ""


def _path(u: str) -> str:
    try:
        return urlparse(u).path
    except ValueError:
        return ""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name: str):
    return next((c for c in el if _local(c.tag) == name), None)


def _strip_read_more(cooked: str, link: str) -> str:
    """Drop the trailing "read full topic" paragraph the template appends (its own <p> with a single link to this post)."""
    m = re.search(r"<p\b[^<>]*>\s*<a\b([^<>]*)>[^<>]*</a>\s*</p>\s*\Z", cooked or "")
    if m:
        h = re.search(r'(?<![\w:-])href\s*=\s*"([^"]*)"', m.group(1))
        if h and html.unescape(h.group(1)).strip() == link:
            return cooked[: m.start()]
    return cooked


def from_root(root, url: str = "") -> dict:
    """Topic RSS root element -> thread. Not RSS -> TopicError(format); neither opening post nor any reply -> TopicError(empty).
    url = read URL: the channel link must be this topic and every post must belong to it, so a forum RSS / another topic
    reached via an on-site redirect is never handed to the model as the original; empty posts (no text) don't count as replies."""
    if _local(root.tag) != "rss":
        raise TopicError(f"root element is <{_local(root.tag)}>, not a topic RSS", "format")
    ch = _child(root, "channel")
    if ch is None:
        raise TopicError("topic RSS has no channel", "format")
    host = _host(url)
    want = RSS_ID_RE.search(_path(url))
    want = want.group(1) if want else None
    title = " ".join(((_child(ch, "title").text if _child(ch, "title") is not None else "") or "").split())
    link = ((_child(ch, "link").text if _child(ch, "link") is not None else "") or "").strip()
    m = TOPIC_PATH_RE.fullmatch(_path(link))
    if want is not None and (m is None or m.group(2) != want):
        raise TopicError(f"response is not this topic (channel link {link[:80]!r})", "format")
    desc = _child(ch, "description")
    raw = MD_IMG_RE.sub("〔图〕", (desc.text or "") if desc is not None else "")
    op, op_own = _lines(raw), md_own(raw)
    posts: dict[int, dict] = {}
    for it in (c for c in ch if _local(c.tag) == "item"):
        plink = ((_child(it, "link").text if _child(it, "link") is not None else "") or "").strip()
        guid = ((_child(it, "guid").text if _child(it, "guid") is not None else "") or "").strip()
        m = POST_NO_RE.search(_path(plink)) or GUID_NO_RE.search(guid)
        if not m or (want is not None and m.group(1) != want):
            continue                                     # post number unrecognised / post from another topic
        n = int(m.group(2))
        d = _child(it, "description")
        text, own = html_texts(_strip_read_more((d.text or "") if d is not None else "", plink), host)
        if not text:
            continue                                     # empty post: must not count as a reply (would force the model to cite an empty post)
        who = _child(it, "creator")
        pub = _child(it, "pubDate")
        posts[n] = {"n": n, "author": " ".join(((who.text if who is not None else "") or "").split())[:40],
                    "at": _when((pub.text or "").strip() if pub is not None else ""), "text": text, "own": own}
    first = posts.pop(1, None)                           # identify the opening post before capping: it uses OP_MAX, never POST_MAX-then-compare
    op_author = first["author"] if first else ""
    if first and (not op or len(first["text"]) > len(op)):
        op, op_own = first["text"], first["own"]         # small topics carry the opening post in an item (HTML); use it if fuller than the channel description
    for p in posts.values():
        p["text"], p["own"] = _cap(p["text"], POST_MAX), _cap(p["own"], POST_MAX)
    if not op and not posts:
        raise TopicError("topic RSS has neither an opening post nor any reply (forum layout may have changed)", "empty")
    op, op_own = _cap(op, OP_MAX), _cap(op_own, OP_MAX)
    shown, used = [], len(op)
    for p in sorted(posts.values(), key=lambda p: -p["n"]):   # fill newest-first; drop what doesn't fit (the oldest)
        if used + len(p["text"]) > TOTAL_MAX:
            break
        shown.append(p)
        used += len(p["text"])
    shown.sort(key=lambda p: p["n"])
    return {"title": title, "link": link, "op": op, "op_own": op_own, "op_author": op_author, "posts": shown,
            "note": gap_note([p["n"] for p in shown], len(posts), len(posts) - len(shown))}


def gap_note(ns: list[int], given: int, dropped: int) -> str:
    """Post numbers read (ascending) -> "#2–#10、#13 没读到,…" ("… not read"; Chinese: fed to the digest prompt). Lists **every** gap
    before the last post read, not just the first. A leading gap = forum RSS only serves the latest posts; middle gaps =
    deleted / empty posts; posts dropped for length are reported separately."""
    if not ns:
        return ""
    runs, prev = [], 1
    for n in sorted(set(ns)):                            # walk the post numbers read (never count every number: one huge post no. would hang the run)
        if n > prev + 1:
            runs.append(f"#{prev + 1}" if n == prev + 2 else f"#{prev + 1}–#{n - 1}")
        prev = max(prev, n)
    if not runs:
        return ""
    why = [f"论坛 RSS 只给最新 {given} 楼"] if ns[0] > 2 else []
    if dropped:
        why.append(f"太长又舍了最老的 {dropped} 楼")
    if len(runs) > (1 if ns[0] > 2 else 0):
        why.append("中间缺的可能删了或是空楼")
    text = "、".join(runs[:6]) + (f" 等 {len(runs)} 段" if len(runs) > 6 else "")
    return f"{text} 没读到," + ",".join(why)
