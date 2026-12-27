# -*- coding: utf-8 -*-
"""Parsers for Klasso's own data API: while the page loads or a conversation opens, responses from
reloaded-api.klasso.example/ss2_gql are captured read-only. Messages are identified by message id (instead of guessing
from text-block hashes) and attachments are attributed to their exact message; images additionally get a content
fingerprint (byte hash + perceptual hash) recorded in a ledger as a fallback.

All pure functions (no network): response text -> structure. If the shape changed and cannot be parsed, return None
(the caller falls back to page scraping and alerts the owner); never raise.
Observed shape: opening a conversation triggers a `conversation(id)` query whose response is
`data.conversation.conversation.messagesConnection.edges[].message` = {id: "msg.…", content (markdown body), createDate (UTC),
authorId, isRemoved, item: {primaryType, compositeImageUrl, attachment: {url}, videoUrl…}}; sender names come from
`person…` queries in the same batch (`PersonPayload.person.{id, displayName}`). Assets live on assets.klasso.example
(signature in the query string; the path is stable = asset id).
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Vancouver")
ASSET_HOSTS = ("imaging.klasso.example", "assets.klasso.example")
PHASH_MAX_DIST = 6                    # 16x16 dHash (256 bits): Hamming distance <= 6 (~2%) = same image recompressed/rescaled; calendars of different months differ far more
PHASH_SIZE = 16


def asset_id(url: str) -> str:
    """Asset identity = host + path (signature/expiry live in the query, so re-signing keeps it); non-http(s) -> "".
    imaging.klasso.example/?url=<s3 url> always has path "/": identity is the s3 host+path from the url param (minus :::signature).
    A bare host without a url param is not an identity (otherwise every image would collide on one id)."""
    u = urlsplit(url or "")
    if u.scheme not in ("http", "https"):
        return ""
    if u.hostname == "imaging.klasso.example" and u.path in ("", "/"):
        inner = (parse_qs(u.query).get("url") or [""])[0].split(":::")[0]
        iu = urlsplit(inner)
        return f"{iu.netloc}{iu.path}" if iu.netloc and iu.path else inner
    path = u.path.split(":::")[0]                      # feed images on assets.klasso.example append the signature to the path (…jpg:::<expiry>:::<sig>); not part of identity
    return f"{u.netloc}{path}" if path else ""


def asset_ok(url: str) -> bool:
    u = urlsplit(url or "")
    return u.scheme == "https" and (u.hostname or "") in ASSET_HOSTS


def video_attachment(item: dict) -> dict | None:
    """Klasso GraphQL uses camelCase; dynamic REST also accepts snake_case."""
    url = item.get("videoUrl") or item.get("video_url")
    cover = item.get("compositeImageUrl") or item.get("composite_image_url") or item.get("main_image_url")
    try:
        if isinstance(url, str) and asset_ok(url) and (aid := asset_id(url)):
            return {"kind": "video", "url": url, "name": "", "asset": aid,
                    "cover": cover if isinstance(cover, str) and asset_ok(cover) else ""}
    except ValueError:
        pass
    return None


def _local(ts: str) -> str:
    try:
        d = datetime.fromisoformat(ts.split(".")[0]).replace(tzinfo=timezone.utc).astimezone(TZ)
        return d.strftime("%b %-d, %Y %-I:%M %p")
    except (ValueError, AttributeError):
        return str(ts or "")


def _age_days(ts: str, now: datetime) -> float:
    try:
        d = datetime.fromisoformat(ts.split(".")[0]).replace(tzinfo=timezone.utc)
        return (now.astimezone(timezone.utc) - d).total_seconds() / 86400
    except (ValueError, AttributeError):
        return 1e9


def age_days(msg: dict, now: datetime) -> float:
    return _age_days(msg.get("created", ""), now)


def parse_people(body: str) -> dict[str, str]:
    """Any {id, displayName} dict in a response -> {person id: name} (source of sender names)."""
    out: dict[str, str] = {}

    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("id"), str) and isinstance(o.get("displayName"), str):
                out[o["id"]] = o["displayName"]
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    try:
        walk(json.loads(body))
    except (ValueError, TypeError, RecursionError):
        pass
    return out


def _attachments(m: dict) -> list[dict]:
    """A message's own attachments: item.compositeImageUrl (image / carousel composite), item.attachment.url (original:
    image / PDF / file), and an attachments list directly on the message (fallback). Only this message's own fields are
    read, never neighbouring messages. Deduped by asset id."""
    out: list[dict] = []
    seen: set[str] = set()

    def add(url, kind, name=""):
        a = asset_id(url) if isinstance(url, str) else ""
        if a and a not in seen:
            seen.add(a)
            out.append({"kind": kind, "url": url, "name": name or "", "asset": a})

    it = m.get("item")
    if isinstance(it, dict):
        if video := video_attachment(it):
            out.append(video)
            seen.add(video["asset"])
        add(it.get("compositeImageUrl"), "image")
        att = it.get("attachment")
        if isinstance(att, dict):
            add(att.get("url"), "file", str(att.get("name") or att.get("fileName") or ""))
    for att in m.get("attachments") or []:
        if isinstance(att, dict):
            add(att.get("url"), "file", str(att.get("name") or att.get("fileName") or ""))
    return out


def parse_conversation(body: str, people: dict[str, str] | None = None) -> tuple[str, list[dict]] | None:
    """One ss2_gql response -> (conversation id, [messages]); not a conversation response -> None. Message = {id, sender,
    sender_id, created (raw UTC), when (local), text, attachments}. Removed (isRemoved) and id-less messages are dropped
    (without an id there is no identity)."""
    try:
        j = json.loads(body)
        conv = j["data"]["conversation"]["conversation"]
        cid = conv["id"]
        edges = conv["messagesConnection"]["edges"]
        if not isinstance(cid, str) or not isinstance(edges, list):
            return None
    except (ValueError, KeyError, TypeError):
        return None
    people = dict(people or {})
    people.update(parse_people(body))
    out = []
    for e in edges:
        m = e.get("message") if isinstance(e, dict) else None
        if not isinstance(m, dict) or not isinstance(m.get("id"), str) or m.get("isRemoved"):
            continue
        text = m.get("content")
        full = isinstance(text, str) and bool(text.strip())
        text = text if full else str(m.get("contentPreview") or "")
        # preview-only = no body but a text preview; pure attachments (no body, no preview) do not count
        out.append({**({} if full or not text.strip() else {"preview_only": True}), "id": m["id"], "sender_id": str(m.get("authorId") or ""), "sender": people.get(str(m.get("authorId") or ""), ""),
                    "created": str(m.get("createDate") or ""), "when": _local(str(m.get("createDate") or "")),
                    "text": text.strip(), "attachments": _attachments(m)})
    out.sort(key=lambda x: x["created"])
    return cid, out


def looks_like_conversation(body: str) -> bool:
    """Is the response a single-conversation query result (`data.conversation` key; the list is `data.conversationsSearch`
    and does not count)? Combined with parse_conversation returning None it means "shape changed". Diagnostics only
    (distinguishes "not captured" from "not recognized"); never changes parse results."""
    try:
        d = json.loads(body).get("data")
    except (ValueError, TypeError, AttributeError, RecursionError):
        return False
    return isinstance(d, dict) and "conversation" in d


_MD_LINE = re.compile(r"^[^\S\n]*(?:[*+-][^\S\n]+|\d+\.[^\S\n]+|#{1,6}[^\S\n]+|>[^\S\n]?)", re.M)   # line-start list marker / heading / quote (literal ones are escaped by turndown as \- 1\. \#)
_MD_TOKEN = re.compile(r"\\([!-/:-@\[-`{-~])"                                                   # 1 escape -> literal char
                       r"|!?\[((?:\\.|[^\\\]\n])*)\]\((?:\\.|[^\\)\s])*(?:\s+\"(?:\\.|[^\"\\])*\")?\)"   # 2 [text](link "title") / ![alt](src) -> text
                       r"|<(https?://[^>\s]+)>"                                                  # 3 <url> -> url
                       r"|(`+)(.+?)(?<!`)\4(?!`)"                                                # 4,5 `code`: turndown does not escape inside, literal content, kept as is
                       r"|[*_`]")                                                                # bold / italic syntax, stray ` -> removed


def _md_text(s: str) -> str:
    r"""Full conversation `content` (markdown) -> the plain text shown on the page, **for comparison only**; never
    changes the stored / pushed original.
    content is turndown-style (seen in real data: `**bold**`, `_italic_`, `*   ` lists, `\-` escapes, `[text](link)`):
    literal * _ ` [ ] \ and line-start - + # > 1. are escaped, so unescaped ones are syntax and get removed, escaped ones
    become literal chars; inside `code` nothing is escaped and it is kept as is.
    ~ is never touched: turndown does not escape ~, so literal paired ~~ ("Code ~~A12~~") is indistinguishable from
    strikethrough, and no real sample contains ~ at all. Unrecognized -> keep as is: real strikethrough at worst causes a
    false "missing full text" report; an edited preview is never hidden as "read".
    Line-start detection runs on the original (a "- Ms. T" after a zero-width space is literal; `_sq` strips the ZWSP).
    `contentPreview` is already plain text and must not go through this (its _ * [A](B) are literal; stripping them
    would make A_12 and A12 look identical)."""
    def tok(m: re.Match) -> str:
        if m.group(1) is not None:
            return m.group(1)
        if m.group(2) is not None:
            return _MD_TOKEN.sub(tok, m.group(2))
        if m.group(4) is not None:                    # CommonMark: if both ends have one space (turndown pads code containing `), strip one each
            c = m.group(5)
            return c[1:-1] if len(c) > 2 and c[0] == c[-1] == " " and c.strip() else c
        return m.group(3) or ""
    return _MD_TOKEN.sub(tok, _MD_LINE.sub("", str(s or "")))


def _merge_text(a: str, b: str) -> str:
    """Losslessly merge two texts of the same message: if one contains the other (whitespace-collapsed) keep the longer;
    if both have unique content (can't tell which is newer) keep both.
    Both are always the same kind (same key: both markdown full text or both plain previews), so markdown is NOT stripped
    (that would drop a new version that only changed a link target or A_12 -> A12)."""
    na, nb = (re.sub(r"\s*(?:\.\.\.|…)$", "", re.sub(r"\s+", " ", x.replace("\u200b", "")).strip()) for x in (a, b))   # the "..." of a truncated preview is not content
    if nb in na:
        return a
    if na in nb:
        return b
    return f"{a}\n{b}"


def edge_count(body: str) -> int:
    """Number of edges in a conversation response (including removed / id-less ones that parse_conversation drops); used to tell if the first screen is full; unrecognized -> 0."""
    try:
        return len(json.loads(body)["data"]["conversation"]["conversation"]["messagesConnection"]["edges"])
    except (ValueError, KeyError, TypeError):
        return 0


def idless_count(body: str) -> int:
    """Number of non-removed messages without an id in a conversation response (parse_conversation drops them: no
    identity, never pushed); a null / non-object message (partial GraphQL error) also counts; unrecognized -> 0."""
    try:
        edges = json.loads(body)["data"]["conversation"]["conversation"]["messagesConnection"]["edges"]
    except (ValueError, KeyError, TypeError):
        return 0
    n = 0
    for e in edges if isinstance(edges, list) else []:
        m = e.get("message") if isinstance(e, dict) else None
        if not isinstance(m, dict) or (not m.get("isRemoved") and not isinstance(m.get("id"), str)):
            n += 1
    return n


def parse_captured(bodies: list[dict]) -> dict[str, list[dict]] | None:
    """[{"url","body"}] -> {conversation id: [messages]}; no conversation response parsed -> None (caller treats it as "API parse failed")."""
    people: dict[str, str] = {}
    for b in bodies:
        people.update(parse_people(b.get("body", "")))
    out: dict[str, list[dict]] = {}
    for b in bodies:
        r = parse_conversation(b.get("body", ""), people)
        if r:
            merge_captured(out.setdefault(r[0], []), r[1])
    return out or None


def merge_captured(messages: list[dict], incoming: list[dict]) -> None:
    """Keep the body of the version that arrived first; a later response may add video and refresh resource signatures."""
    existing = {m["id"]: m for m in messages}
    for msg in incoming:
        old = existing.get(msg["id"])
        if old is None:
            messages.append(msg)
            existing[msg["id"]] = msg
        elif videos := {a["asset"]: a for a in msg["attachments"] if a["kind"] == "video"}:
            old["attachments"] = [a for a in old["attachments"] if a["asset"] not in videos] + list(videos.values())


def message_text(m: dict) -> str:
    head = " | ".join(x for x in (m.get("sender"), m.get("when")) if x)
    return (head + "\n\n" if head else "") + m.get("text", "")


# ---------------------------------------------------------------- image fingerprints (signed URLs change; not an identity)

def phash(data: bytes) -> str:
    """16x16 dHash (256 bits, hex); Pillow missing / undecodable -> "" (caller uses only the byte hash)."""
    try:
        from PIL import Image
    except ImportError:
        return ""
    try:
        im = Image.open(io.BytesIO(data)).convert("L").resize((PHASH_SIZE + 1, PHASH_SIZE))
        px = list(im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata())
    except (OSError, ValueError, SyntaxError, TypeError, ArithmeticError, MemoryError, Image.DecompressionBombError):
        return ""                        # bad / truncated / unsupported image: a fingerprint failure must not break the watcher; fall back to byte hash
    bits = 0
    for y in range(PHASH_SIZE):
        for x in range(PHASH_SIZE):
            bits = (bits << 1) | (1 if px[y * (PHASH_SIZE + 1) + x] > px[y * (PHASH_SIZE + 1) + x + 1] else 0)
    return f"{bits:064x}"


def fingerprint(data: bytes) -> dict:
    return {"sha": hashlib.sha256(data).hexdigest()[:24], "ph": phash(data)}


def _ham(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def fp_known(fp: dict, ledger: list[dict]) -> bool:
    for r in ledger:
        if r.get("sha") == fp["sha"]:
            return True
        if fp.get("ph") and r.get("ph") and len(fp["ph"]) == len(r["ph"]) and _ham(fp["ph"], r["ph"]) <= PHASH_MAX_DIST:
            return True
    return False


# ---------------------------------------------------------------- PDF attachment text extraction

def is_pdf(b: bytes) -> bool:
    return b.lstrip()[:5] == b"%PDF-"


_PDF_ERRORS = (ImportError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RuntimeError, NotImplementedError, ArithmeticError)


def pdf_text(data: bytes, limit: int = 6000) -> str:
    """Extract text with pypdf; pypdf missing / bad PDF returns whatever was extracted (maybe empty); never breaks the watcher."""
    try:
        logging.getLogger("pypdf").setLevel(logging.CRITICAL)
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
        errors = _PDF_ERRORS + (PyPdfError,)
    except ImportError:
        return ""
    out: list[str] = []
    try:
        for pg in PdfReader(io.BytesIO(data)).pages:
            try:
                out.append(pg.extract_text() or "")
            except errors:
                continue
    except errors:
        pass
    return re.sub(r"\n\s*\n+", "\n", "\n".join(out)).strip()[:limit]


# ---------------------------------------------------------------- feed / notifications / conversation list (read-only search for school_search)
# Observed: the feed page itself calls `app.klasso.example/api/person/parent/feed` (limit=1 then limit=8; response
# `response.items.objects[].item`; items have no body field, the teacher's caption = comment `comments.objects[].text`,
# author `author.display_name`). The notifications page calls `api/person/parent/notifications`
# (`response.sections[].objects[]` = {id, html, timestamp}). Opening `app.klasso.example/c` makes the page call ss2_gql
# `conversations` (`data.conversationsSearch.conversationsConnection.edges[].conversation`, each with the last message's
# `contentPreview`) and auto-open the newest conversation (`conversation` response = full text, see parse_captured).
# We only capture the page's own responses; we never send requests ourselves.
# Item "kind" values below ("动态" feed, "通知" notification, "会话预览" conversation preview, "消息" message, and the
# missing-part names) are data shown in Chinese search results and matched by school_search; Chinese by design.

FEED_API_RE = r"app\.klasso\.example/api/person/parent/feed"
NOTIF_API_RE = r"app\.klasso\.example/api/person/parent/notifications"
GQL_API_RE = r"klasso\.example/ss2_gql"
SITE_API_RE = f"{FEED_API_RE}|{NOTIF_API_RE}|{GQL_API_RE}"
MSG_URL = "https://app.klasso.example/c"


def _epoch_local(ts) -> str:
    """Unix seconds -> local "Nov 5, 2026 3:12 PM" (same format as web feed timestamps; school_search.when_day parses it)."""
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).astimezone(TZ).strftime("%b %-d, %Y %-I:%M %p")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _objs(o) -> list:
    v = o.get("objects") if isinstance(o, dict) else None
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _ok_response(body: str) -> dict | None:
    try:
        j = json.loads(body)
    except (ValueError, TypeError, RecursionError):
        return None
    r = j.get("response") if isinstance(j, dict) and j.get("status") == "OK" else None
    return r if isinstance(r, dict) else None


def _feed_entry(it) -> dict | None:
    """One feed item (`item` in the feed list or `response.item` from item_v2) -> {kind:"动态", key:"item:<id>", when,
    created, caption, text, images, pages_total}; not an item -> None. Images = main image + per-page composites, deduped
    by asset id (the main image is page 1, possibly with a different signature)."""
    if not isinstance(it, dict) or not isinstance(it.get("item_id"), str):
        return None
    lines = [str(it.get("class_name") or "")]
    tagged = [str(p.get("display_name") or "") for p in _objs(it.get("people_tags"))]
    if any(tagged):
        lines.append("标记:" + ", ".join(t for t in tagged if t))
    for c in _objs(it.get("comments")):
        t = c.get("text")
        if isinstance(t, str) and t.strip():
            au = c.get("author")
            who = str(au.get("display_name") or "") if isinstance(au, dict) else ""
            lines.append(f"{who}: {t.strip()}" if who else t.strip())
    pages = _objs(it.get("pages"))
    videos: dict[str, dict] = {}
    for page in [*pages, it]:
        if (v := video_attachment(page)) and (v["asset"] not in videos or not videos[v["asset"]]["cover"]):
            videos[v["asset"]] = v
    imgs: dict[str, str] = {}
    for u in [it.get("main_image_url")] + [p.get("composite_image_url") for p in _objs(it.get("pages"))]:
        if isinstance(u, str) and asset_ok(u) and (a := asset_id(u)) and a not in imgs:
            imgs[a] = u
    caps = [c["text"].strip() for c in _objs(it.get("comments")) if isinstance(c.get("text"), str) and c["text"].strip()]
    created = it.get("create_date")
    n = it.get("num_pages")
    return {"kind": "动态", "key": f"item:{it['item_id']}", "when": _epoch_local(created), "caption": caps[0] if caps else "",
            "created": float(created) if isinstance(created, (int, float)) and not isinstance(created, bool) else None,
            "text": "\n".join(x for x in lines if x), "images": list(imgs.values()),
            "pages_total": n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else len(pages),
            **({"videos": list(videos.values()), "video_has_text": bool(caps),
                "pages_read": sum(bool(video_attachment(p) or p.get("composite_image_url")) for p in pages)} if videos else {})}


def parse_feed_json(body: str) -> list[dict] | None:
    """`api/person/parent/feed` response -> [{kind:"动态", key:"item:<id>", when, text, images, pages_total…}]; wrong shape -> None.
    Text = class + tagged people + each text comment (the teacher's caption is the first comment).
    Note: the list only includes page 1 of multi-page posts (num_pages > 1); all pages require item_v2 (parse_item_json)."""
    r = _ok_response(body)
    items = r.get("items") if r else None
    objs = items.get("objects") if isinstance(items, dict) else None
    if not isinstance(objs, list):
        return None
    out = [e for o in objs if (e := _feed_entry(o.get("item") if isinstance(o, dict) else None))]
    return out if out or not objs else None                 # items present but none recognized = item shape changed; never treat as "no feed"


ITEM_API_RE = r"app\.klasso\.example/api/item_v2\b"
ITEM_URL = "https://app.klasso.example/#/item/{}"            # navigate here directly; the page itself calls GET api/item_v2?item_id=… (all pages); never click anything


def parse_item_json(body: str) -> dict | None:
    """`api/item_v2` response (single item detail, `response.item`, all pages) -> one entry shaped like parse_feed_json's; wrong shape -> None."""
    r = _ok_response(body)
    return _feed_entry(r.get("item")) if r else None


def feed_from_bodies(bodies: list[dict]) -> list[dict] | None:
    """Captured feed responses (limit=1 then limit=8, overlapping) -> merged by key, newest first; nothing parsed -> None
    (not captured / shape changed). Only the limit=1 preload parsed (full list missing / failed) -> also None: one item is
    never taken as the whole list (caller falls back to the web page and alerts)."""
    out: dict[str, dict] = {}
    ok = False
    for b in bodies:
        url = str(b.get("url", ""))
        if not re.search(FEED_API_RE, url):
            continue
        xs = parse_feed_json(str(b.get("body", "")))
        if xs is None:
            continue
        ok = ok or (parse_qs(urlsplit(url).query).get("limit") or [""])[0] != "1"
        for x in xs:
            old = out.setdefault(x["key"], x)
            if old is not x and x.get("videos"):
                old.update(videos=list({v["asset"]: v for v in [*old.get("videos", ()), *x["videos"]]}.values()),
                           video_has_text=x["video_has_text"], pages_read=max(old.get("pages_read", 0), x["pages_read"]))
    if not ok:
        return None
    return sorted(out.values(), key=lambda x: -(x.get("created") or 0))


def _html_text(s: str) -> str:
    import html as _html
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", "", s or ""))).strip()


def parse_notifications_json(body: str) -> list[dict] | None:
    """`api/person/parent/notifications` response -> [{kind:"通知", key:"notif:<id>", when, text}]; wrong shape -> None."""
    r = _ok_response(body)
    secs = r.get("sections") if r else None
    if not isinstance(secs, list) or not all(isinstance(s, dict) and isinstance(s.get("objects"), list) for s in secs):
        return None
    out = []
    for s in secs:
        for n in _objs(s):
            text = _html_text(str(n.get("html") or ""))
            if isinstance(n.get("id"), str) and text:
                out.append({"kind": "通知", "key": f"notif:{n['id']}", "when": _epoch_local(n.get("timestamp")), "text": text})
    return out if out or not any(_objs(s) for s in secs) else None     # notifications present but none recognized = shape changed


def parse_conversation_list(body: str) -> list[dict] | None:
    """ss2_gql `conversations` response -> last-message preview per conversation [{kind:"会话预览", key:"convprev:<msg id>",
    when, text, conv}]; not a conversation-list response -> None. Keyed by message id: a new message = a new entry, old
    previews stay searchable in the cache."""
    try:
        edges = json.loads(body)["data"]["conversationsSearch"]["conversationsConnection"]["edges"]
        if not isinstance(edges, list):
            return None
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    out, known = [], 0
    for e in edges:
        c = e.get("conversation") if isinstance(e, dict) else None
        if not isinstance(c, dict) or not isinstance(c.get("id"), str):
            continue
        known += 1
        if c.get("isHidden"):
            continue
        author = c.get("author") if isinstance(c.get("author"), dict) else {}
        name = " · ".join(x for x in (str(author.get("displayName") or ""), str(c.get("label") or "")) if x)
        mc = c.get("messagesConnection")
        msgs = [x.get("message") for x in (mc.get("edges") or [] if isinstance(mc, dict) else []) if isinstance(x, dict)]
        for m in msgs:
            if not isinstance(m, dict) or not isinstance(m.get("id"), str) or m.get("isRemoved"):
                continue
            prev = str(m.get("contentPreview") or "").replace("​", "").strip()
            if prev:
                out.append({"kind": "会话预览", "key": f"convprev:{m['id']}", "when": _local(str(m.get("createDate") or "")),
                            "text": name + "\n" + re.sub(r"\n\s*\n+", "\n", prev), "conv": c["id"]})     # first line is always the header line (may be empty)
    return out if known or not edges else None                # conversations present but none recognized = shape changed


def _conv_count(body: str) -> int:
    try:
        return len(json.loads(body)["data"]["conversationsSearch"]["conversationsConnection"]["edges"] or [])
    except (ValueError, KeyError, TypeError, RecursionError):
        return 0


def parse_site_bodies(bodies: list[dict]) -> tuple[list[dict], list[str]]:
    """Captured [{"url","body"}] (feed / notifications / ss2_gql mixed) -> (entries, missing parts).
    Entries: feed, notifications, conversation previews, plus full messages of the auto-opened conversation (kind "消息",
    key "msg:<id>"). Deduped by key (the two feed requests overlap).
    Missing parts ⊆ ["动态", "通知", "会话列表", "最新会话全文"]: no response of that kind parsed (not captured / shape
    changed); the caller alerts and declares the search incomplete."""
    got: dict[str, bool] = {"动态": False, "通知": False, "会话列表": False}
    items: list[dict] = []

    def add(part: str, xs: list[dict] | None) -> None:
        if xs is not None:
            got[part] = True
            items.extend(xs)

    gql = []
    for b in bodies:
        url, body = str(b.get("url", "")), str(b.get("body", ""))
        if re.search(FEED_API_RE, url):
            add("动态", parse_feed_json(body))
        elif re.search(NOTIF_API_RE, url):
            add("通知", parse_notifications_json(body))
        elif re.search(GQL_API_RE, url):
            gql.append(b)
            add("会话列表", parse_conversation_list(body))
    people: dict[str, str] = {}
    for b in gql:
        people.update(parse_people(b.get("body", "")))
    convs = [r for b in gql if (r := parse_conversation(b.get("body", ""), people))]
    pre_only: set[str] = set()
    if any(_conv_count(b.get("body", "")) for b in gql) and not convs:   # conversations listed but the auto-opened conversation's full text was not captured: report missing, don't claim it was searched
        got["最新会话全文"] = False
    for cid, ms in convs:              # keep every version from every response (don't pick the newer here): body -> message, preview only -> preview; same key merged losslessly below
        for m in ms:
            if not m.get("text"):
                continue
            if m.get("preview_only"):                                  # preview only: report missing if no matching full text is found
                pre_only.add(f"convprev:{m['id']}")
                items.append({"kind": "会话预览", "key": f"convprev:{m['id']}", "when": m["when"], "conv": cid,
                              "text": " | ".join(x for x in (m.get("sender"), m.get("when")) if x) + "\n" + m["text"]})
            else:
                items.append({"kind": "消息", "key": f"msg:{m['id']}", "when": m["when"], "conv": cid,      # header line (always present, may be empty) + blank line + body
                              "text": " | ".join(x for x in (m.get("sender"), m.get("when")) if x) + "\n\n" + m["text"]})
    out: dict[str, dict] = {}
    for it in items:                                   # multiple copies per key (list preview / preview-only message): merge bodies losslessly, keep the first header
        if it["key"] not in out:
            out[it["key"]] = it
        elif it["kind"] == "会话预览" == out[it["key"]]["kind"]:     # only previews have a header first line: first header wins, bodies merged
            o = out[it["key"]]
            h1, h2 = str(o["text"]).partition("\n")[0], str(it["text"]).partition("\n")[0]
            head = h1 if _sq(h2) in _sq(h1) else h2 if _sq(h1) in _sq(h2) else f"{h1} · {h2}"     # keep names unique to either header
            out[it["key"]] = {**o, "text": head + "\n" + _merge_text(str(o["text"]).partition("\n")[2], str(it["text"]).partition("\n")[2])}
        else:                                                        # other kinds: merge whole text
            out[it["key"]] = {**out[it["key"]], "text": _merge_text(str(out[it["key"]]["text"]), str(it["text"]))}
    for k, it in out.items():          # a preview not matching the same message's full text (edited / out of sync): can't tell which is newer, report missing
        full = out.get("msg:" + k[9:]) if k.startswith("convprev:") else None
        if (full and _body(it) not in _msg_body(full)) or (k in pre_only and not full):
            got["最新会话全文"] = False
    return list(out.values()), [k for k, ok in got.items() if not ok]


def _sq(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "").replace("\u200b", "")).strip().lower()


def _body(it: dict) -> str:
    """Preview body of a conversation-preview entry without its first line (header "sender · label", always present, may be empty); plain text, compared as is."""
    return re.sub(r"\s*(?:\.\.\.|…)$", "", _sq(str(it.get("text", "")).partition("\n")[2]))     # Klasso appends "..." to truncated previews


def _msg_body(it: dict) -> str:
    """Body only of a message entry (header line + blank line + body), markdown rendered to plain text before comparing (`_md_text`)."""
    return _sq(_md_text(str(it.get("text", "")).partition("\n\n")[2]))


def shadowed(hits: dict[str, dict], live: set[str]) -> set[str]:
    """Among a search's hits {key: entry}, when both `convprev:<id>` and `msg:<id>` hit, **both were read in this same
    fetch** (live), and the preview body appears whole in the full text -> report only the full text (hidden only in the
    output, the cache is untouched; stale or non-matching entries are all reported: better duplicate than hide new content).
    Legacy web keys (`feed:<time>#n`, `notif:<weekday, date>|<text>#n`) are excluded: they have no site id, and matching by
    time / text / comment has known counterexamples."""
    return {k for k, it in hits.items() if k.startswith("convprev:") and k in live and "msg:" + k[9:] in live and (full := hits.get("msg:" + k[9:]))
            and _body(it) and _body(it) in _msg_body(full)}
