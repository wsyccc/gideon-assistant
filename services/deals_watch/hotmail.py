# -*- coding: utf-8 -*-
"""Deals · read-only Hotmail mailbox: Outlook.com IMAP + OAuth2 -> watch.py items. Design: docs/design/deals-hotmail.md.

- Authorization: IMAP for personal Microsoft accounts accepts only OAuth2 (XOAUTH2). We use Thunderbird's public client id
  (public client, no secret; verified that the consumers endpoint issues device codes for it and the token endpoint answers
  authorization_pending), so the owner does not have to register an Azure app; if Microsoft ever rejects it
  (invalid_client), set client_id in the config to a self-registered app. The `auth` subcommand runs the device-code flow
  once: link + code sent to the owner via Elsa (valid 15 minutes) -> refresh token -> **log in to IMAP with it once and
  open the inbox read-only** (if a different mailbox was authorized, login fails and nothing is stored) -> write it to the
  server secret store (secretstore.put reads back).
- Each round: refresh token (secret store -> memory only) -> access token -> XOAUTH2 login to outlook.office365.com:993 ->
  EXAMINE inbox (read-only) -> headers of the newest LATEST mails in the last SINCE_DAYS days -> full body only for unseen
  ones (BODY.PEEK: does not mark as read). `ReadOnly` allows only EXAMINE, UID SEARCH and UID FETCH (PEEK only); no STORE /
  COPY / MOVE / EXPUNGE / APPEND.
- Microsoft returns a new refresh token with each access token; the old one keeps working (not single-use). Written back
  every ROTATE_S (re-read the secret store first and write only if it still holds the token we used, so a fresh
  re-authorization is never overwritten).
- Refresh token / access token / XOAUTH2 string never go into logs / state / exception text; state stores only the first
  16 hex chars of the sha256.
"""
from __future__ import annotations

import contextlib
import email
import hashlib
import html
import http.client
import imaplib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urlparse

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from services.gmail_watch import imapfetch as IM   # reuse Gmail header / body parsing (its fetch half uses Gmail-only X-GM-*, so fetching is written here)

HOST, PORT = "outlook.office365.com", 993
LOGIN_HOST = "login.microsoftonline.com"
AUTHORITY = f"https://{LOGIN_HOST}/consumers/oauth2/v2.0"   # consumers = personal Microsoft accounts (hotmail / outlook.com / live)
DEVICE_URL, TOKEN_URL = AUTHORITY + "/devicecode", AUTHORITY + "/token"
SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"
CLIENT_ID = "9e5f94bc-e8a4-4e73-b8be-63364c29d753"        # Thunderbird's public client id (published in Mozilla source; public client, no secret)
TOKEN_NAME = "deals-hotmail.refresh"                       # the *name* in the secret store (value = refresh token)
RUNS_ON = "server"             # refresh token is read / written only on this host (secrets stay on their host; --peek elsewhere must not pull it)
UA = "Gideon-deals/0.1 (personal read-only)"
USER_RE = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]{1,63}(?:\.[A-Za-z0-9\-]{1,63})*\.[A-Za-z]{2,20}")
CLIENT_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SENDER_RE = re.compile(r"(?:[a-z0-9._%+\-]{1,64}@|@)?[a-z0-9\-]{1,63}(?:\.[a-z0-9\-]{1,63})*\.[a-z]{2,20}")
RT_RE = re.compile(r"[!-~]{20,10000}")                     # accepted refresh-token shape (printable ASCII, no whitespace; rejects empty / mis-pasted values)
CODE_RE = re.compile(r"[A-Z0-9-]{4,20}")
MID_RE = re.compile(r"<[^\s<>]{3,250}>")
LATEST = 30                    # newest N mails per round (more than this between rounds = possible gap, noted in the push)
SINCE_DAYS = 30                # only search this many recent days (SEARCH ALL is too heavy on a big inbox)
BODY_MAX = 2_000_000           # larger mails skip the body (subject + sender only); bodies are always partial-fetched BODY.PEEK[]<0.BODY_MAX+1>
TEXT_CAP = 100_000             # body chars seen by keyword / exclude filters (memory only; truncating to 6000 would miss later words)
EXCERPT_SCAN = 4_000           # excerpt scans only this many leading chars (regexes run on a bounded string)
RESP_MAX = 1_000_000           # max response size from the Microsoft login endpoint
TIMEOUT_S = 30
ROTATE_S = 12 * 3600           # how often a new refresh token is written back (Microsoft expires them after ~90 days unused; twice a day is plenty)
POLL_MAX_S = 1200              # max device-code wait (Microsoft grants 900 s)
NET_RETRIES = 5                # consecutive network failures tolerated while waiting for authorization
TITLE_MAX, EXCERPT_MAX = 80, 90
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
HDRS = "(FROM SUBJECT DATE MESSAGE-ID)"
# Microsoft rejected the refresh token: expired / revoked / password changed / consent needed -> owner must re-authorize
AUTH_ERRORS = ("invalid_grant", "interaction_required", "consent_required", "login_required")
# Microsoft rejects the app (client id disabled / scope denied) -> change the config (own app), not a re-auth issue
CLIENT_ERRORS = ("invalid_client", "unauthorized_client", "invalid_scope", "unsupported_grant_type")
# "view in browser" link of promo mail (the web copy, used as the item link); usually the first body line, dropped from
# the excerpt. Chinese alternatives match Chinese mail.
VIEW_RE = re.compile(r"view\s+(?:this\s+|it\s+|the\s+|our\s+)?(?:e-?mail\s+|message\s+|newsletter\s+)?"
                     r"(?:online|on\s+(?:the\s+)?web|in\s+(?:a\s+|your\s+)?(?:web\s+)?browser|as\s+a\s+web\s*page)"
                     r"|web\s+version|online\s+version|在浏览器(?:中|里)?(?:查看|打开|浏览)|网页版|浏览器(?:中|里)?查看", re.I)
ZW_RE = re.compile(r"[­͏؜ᅟᅠ឴឵᠎​-‏‪-‮⁠-⁯ㅤ﻿ﾠ]")
LINK_NOTE_RE = re.compile(r"\(https?://[^\s()]*\)")   # the " (url) " notes imapfetch.html_to_text adds after links (no \s* on both ends: quadratic on long whitespace)
HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?")
CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")


class MailError(Exception):
    """kind: unauthorized (no refresh token in the secret store yet) / secret (store unreachable / value malformed) / auth
    (Microsoft rejected the refresh token; re-authorize) / client (Microsoft rejects the app) / login (IMAP rejected the new
    access token: IMAP disabled on the mailbox?) / http (network, 5xx, IMAP command failure) / format (unrecognized reply) /
    declined, expired (owner declined / code expired during authorization). sha = first 16 hex of the refresh token's
    sha256. Messages never contain a token or Microsoft's raw text (only the AADSTS code from error_description)."""

    def __init__(self, msg: str, kind: str, sha: str = ""):
        super().__init__(msg)
        self.kind, self.sha = kind, sha


def token_sha(v: str) -> str:
    return hashlib.sha256(v.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- Microsoft login endpoint

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MailError(f"Microsoft login endpoint returned a redirect ({code}); refused", "http")


def http_post(url: str, form: dict) -> tuple[int, dict]:
    """POST only to the Microsoft login endpoint (https, login.microsoftonline.com, no port / userinfo, no redirects)
    -> (status, JSON object; {} if unrecognized)."""
    u = urlparse(url)
    if u.scheme != "https" or u.hostname != LOGIN_HOST or u.port or u.username or u.password:
        raise MailError("not a Microsoft login endpoint URL; refused", "http")
    req = urllib.request.Request(url, data=urlencode(form).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json",
                                          "User-Agent": UA})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=TIMEOUT_S) as r:
            status, raw = r.status, r.read(RESP_MAX + 1)
    except MailError:
        raise
    except urllib.error.HTTPError as e:                  # 400 with a JSON error (authorization_pending / invalid_grant ...)
        status = e.code
        try:
            raw = e.read(RESP_MAX + 1)
        except (OSError, http.client.HTTPException):
            raw = b""
    except (OSError, http.client.HTTPException, ValueError) as e:   # no exception text
        raise MailError(f"cannot reach Microsoft login: {type(e).__name__}", "http") from None
    if len(raw) > RESP_MAX:
        raise MailError("Microsoft login response too large", "format")
    try:
        d = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        d = {}
    return status, d if isinstance(d, dict) else {}


def _why(d: dict) -> str:
    """Error reply -> "invalid_grant AADSTS70000" (never Microsoft's full description: it carries trace ids etc.)."""
    err = re.sub(r"[^a-z_]", "", str(d.get("error") or "")[:40])
    codes = re.findall(r"AADSTS\d{4,7}", str(d.get("error_description") or ""))[:1]
    return " ".join([err or "no error code", *codes])


def _err_kind(d: dict, other: str) -> str:
    e = str(d.get("error") or "")
    return "auth" if e in AUTH_ERRORS else "client" if e in CLIENT_ERRORS else other


def refresh(post, client_id: str, rt: str) -> tuple[str, str]:
    """refresh token -> (access token, new refresh token from Microsoft or ""). Failure -> MailError(auth / client / http /
    format)."""
    sha = token_sha(rt)
    status, d = post(TOKEN_URL, {"client_id": client_id, "grant_type": "refresh_token", "refresh_token": rt, "scope": SCOPE})
    acc, new = d.get("access_token"), d.get("refresh_token")
    if status == 200 and isinstance(acc, str) and acc:
        return acc, (new if isinstance(new, str) and RT_RE.fullmatch(new) and new != rt else "")
    if status == 200:
        raise MailError("Microsoft returned 200 without an access token", "format", sha)
    kind = _err_kind(d, "http")
    what = {"auth": "Microsoft rejected this authorization", "client": "Microsoft no longer accepts the login app"}.get(
        kind, f"token refresh failed (HTTP {status})")
    raise MailError(f"{what} ({_why(d)})", kind, sha)


def device_start(post, client_id: str) -> dict:
    """Device-code flow step 1 -> {user_code, uri, device_code, expires_in, interval}."""
    status, d = post(DEVICE_URL, {"client_id": client_id, "scope": SCOPE})
    code, uri, dev = d.get("user_code"), d.get("verification_uri"), d.get("device_code")
    if status != 200 or not (isinstance(code, str) and isinstance(uri, str) and isinstance(dev, str) and dev):
        raise MailError(f"Microsoft issued no device code (HTTP {status} {_why(d)})", _err_kind(d, "http"))
    u = urlparse(uri)
    host = u.hostname or ""
    if not (CODE_RE.fullmatch(code) and u.scheme == "https" and not u.username and not u.port
            and (host == "microsoft.com" or host.endswith((".microsoft.com", ".live.com", ".microsoftonline.com")))):
        raise MailError("unrecognized device code / verification link from Microsoft", "format")

    def num(k, lo, hi, dflt):
        v = d.get(k)
        return min(hi, max(lo, int(v))) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else dflt
    return {"user_code": code, "uri": uri, "device_code": dev,
            "expires_in": num("expires_in", 60, POLL_MAX_S, 900), "interval": num("interval", 1, 60, 5)}


def device_poll(post, client_id: str, dev: dict, *, sleep=time.sleep, clock=time.time) -> dict:
    """Wait for the owner to enter the code and consent -> {access_token, refresh_token}. Declined -> declined; timeout ->
    expired."""
    deadline, interval, net = clock() + dev["expires_in"], dev["interval"], 0
    while clock() < deadline:
        sleep(interval)
        try:
            status, d = post(TOKEN_URL, {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                         "client_id": client_id, "device_code": dev["device_code"]})
        except MailError as e:
            net += 1
            if e.kind != "http" or net >= NET_RETRIES:
                raise
            continue
        net = 0
        acc, rt = d.get("access_token"), d.get("refresh_token")
        if status == 200 and isinstance(acc, str) and acc and isinstance(rt, str) and RT_RE.fullmatch(rt):
            return {"access_token": acc, "refresh_token": rt}
        err = d.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        if err == "authorization_declined":
            raise MailError("declined on the Microsoft page", "declined")
        if err in ("expired_token", "bad_verification_code"):
            raise MailError("device code expired", "expired")
        if status == 200:
            raise MailError("Microsoft returned 200 without a refresh token", "format")
        raise MailError(f"Microsoft returned an error while waiting (HTTP {status} {_why(d)})", _err_kind(d, "http"))
    raise MailError("not authorized before the code expired", "expired")


# ---------------------------------------------------------------- IMAP (read-only)

def xoauth2(user: str, access: str) -> bytes:
    return f"user={user}\x01auth=Bearer {access}\x01\x01".encode()


class ReadOnly:
    """Read-only wrapper around an IMAP connection: only EXAMINE (select readonly), UID SEARCH, UID FETCH (no non-PEEK
    BODY[] / RFC822 / BINARY[], which mark mail as read) and logout. Other commands (STORE / COPY / MOVE / EXPUNGE / APPEND /
    CREATE ...) simply do not exist here."""

    FETCH_BAD = re.compile(r"BODY\[|BINARY\[|RFC822(?!\.SIZE)", re.I)

    def __init__(self, c):
        self._c = c

    def select(self, box: str = "INBOX"):
        return self._c.select(box, readonly=True)

    def uid(self, cmd: str, *args):
        c = str(cmd).upper()
        if c not in ("SEARCH", "FETCH"):
            raise MailError(f"read-only: UID {c} not allowed", "format")
        if c == "FETCH" and self.FETCH_BAD.search(re.sub(r"BODY\.PEEK\[", "", str(args[-1] if args else ""), flags=re.I)):
            raise MailError("read-only: FETCH allows only BODY.PEEK (no mark-as-read)", "format")
        return self._c.uid(c, *args)

    def response(self, key: str):
        """Untagged responses already received (UIDVALIDITY etc.; read-only, sends no command)."""
        return self._c.response(key)

    def logout(self):
        return self._c.logout()


def since(now: float, days: int) -> str:
    d = datetime.fromtimestamp(now, timezone.utc).date() - timedelta(days=days)
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def _fetch(ro: ReadOnly, uid: int, what: str) -> tuple[bytes, bytes] | None:
    """-> (attribute part of the FETCH reply, literal data); None = moved / deleted after SEARCH (OK with no data)."""
    typ, data = ro.uid("FETCH", str(uid), what)
    if typ != "OK":
        raise MailError(f"failed to fetch UID {uid}", "http")
    items = [d for d in data or () if isinstance(d, tuple) and len(d) > 1]
    if not items:
        return None
    meta = b" ".join((d[0] if isinstance(d[0], bytes) else str(d[0]).encode()) if isinstance(d, tuple) else d
                     for d in data if isinstance(d, (tuple, bytes)))
    return meta, items[0][1] or b""


def _size(meta: bytes) -> int | None:
    m = re.search(rb"RFC822\.SIZE (\d{1,12})", meta)
    return int(m.group(1)) if m else None


def _count(data) -> int | None:
    """[b'123'] from select -> 123."""
    try:
        v = data[0]
        v = v.decode("ascii") if isinstance(v, bytes) else str(v)
        return int(v) if v.isdigit() else None
    except (TypeError, IndexError, UnicodeDecodeError, ValueError):
        return None


# ---------------------------------------------------------------- parsing

class _Links(HTMLParser):
    """<a href> elements and their text (to find the "view in browser" link)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._cur: list | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.flush()
            self._cur = [dict(attrs).get("href") or "", []]

    def handle_endtag(self, tag):
        if tag == "a":
            self.flush()

    def handle_data(self, data):
        if self._cur is not None:
            self._cur[1].append(data)

    def flush(self):
        if self._cur is not None:
            self.links.append((self._cur[0].strip(), " ".join("".join(self._cur[1]).split())))
            self._cur = None


def _leaves(part):
    """Leaf parts of a mail; never descends into attached messages (message/rfc822 etc.): that is someone else's mail and
    its body / web link do not belong to this one."""
    if part.get_content_maintype() == "message":
        return
    if part.is_multipart():
        for p in part.iter_parts():
            yield from _leaves(p)
    else:
        yield part


def _content(part) -> str:
    try:
        return part.get_content()
    except (LookupError, ValueError, KeyError, AttributeError):
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def body(raw: bytes) -> tuple[str, str]:
    """Raw mail -> (body text, web-version link). Uses the HTML-derived text (imapfetch.html_to_text) when the plain part is
    short or a placeholder."""
    m = email.message_from_bytes(raw or b"", policy=policy.default)
    plain, htmls = [], []
    for part in _leaves(m):
        if part.get_filename() or part.get_content_disposition() == "attachment":
            continue
        if part.get_content_type() == "text/plain":
            plain.append(_content(part))
        elif part.get_content_type() == "text/html":
            htmls.append(_content(part))
    p, h = "\n".join(plain).strip(), IM.html_to_text("\n".join(htmls))
    text = h if h and (not p or len(p) * 4 < len(h) or len(p) < 300 and IM._PLACEHOLDER.search(p)) else p
    return text, view_link("\n".join(htmls))


def headers(raw: bytes) -> dict:
    """Headers -> imapfetch.parse_headers format. That raises on e.g. a non-ASCII Message-ID (compat32 returns Header
    objects, not strings), so fall back to policy.default; one odd mail must not abort every round."""
    try:
        return IM.parse_headers(raw)
    except Exception:
        m = email.message_from_bytes(raw or b"", policy=policy.default)

        def g(k):
            try:
                return str(m.get(k) or "")
            except Exception:
                return ""
        name, addr = parseaddr(g("From"))
        return {"from_name": name, "from_addr": addr.lower(), "subject": g("Subject"), "date": g("Date"),
                "message_id": g("Message-ID").strip(), "received": False}


def view_link(html_text: str) -> str:
    """The "View in browser" link of a promo mail (http(s), <= 2000 chars); none -> ""."""
    p = _Links()
    try:
        p.feed(html_text or "")
        p.close()
    except (AssertionError, ValueError):                 # broken HTML: keep what was parsed
        pass
    p.flush()
    for href, text in p.links:
        if VIEW_RE.search(text) and re.fullmatch(r"https?://[^\s<>\"]{4,2000}", href, re.I) and _plain_host(href):
            return href
    return ""


def _plain_host(href: str) -> bool:
    """The link's host part is a bare hostname (+ port): no userinfo, no brackets / parentheses or other markdown syntax, which
    a sender could use to close the link early in the Elsa card and show something else (path and query are encoded by
    watch._url)."""
    try:
        u = urlparse(href)
        u.port
    except ValueError:
        return False
    host_port = u.netloc.rsplit(":", 1)
    return (u.scheme.lower() in ("http", "https") and not ("@" in u.netloc) and bool(HOST_RE.fullmatch(host_port[0]))
            and (len(host_port) == 1 or host_port[1].isdigit()))


def clean(s) -> str:
    """Collapse to one line; drop zero-width / control / lone-surrogate chars (promo preheaders are padded with zero-width
    filler)."""
    return " ".join(CTRL_RE.sub("", ZW_RE.sub("", str(s or ""))).split())


ENTITY_JUNK_RE = re.compile(r"&(?:#\d{1,7}|#x[0-9a-fA-F]{1,6}|[A-Za-z]{2,8});")
LINK_RE = re.compile(r"(?:https?://|www\.)\S+", re.I)
LINKS_RE = re.compile(r"〔链接〕(?:\s*〔链接〕)+")


def compact(text) -> str:
    """Mail body -> compact text for the store / judgment / KB: unescape HTML entities (twice, for double escaping), drop
    zero-width / control chars and leftover entities, replace links with 〔链接〕 ("link"; runs merged into one; Chinese placeholder
    because the downstream prompt / KB are Chinese), collapse to one line. Promo mail starts with `&#847; &zwnj;` filler and
    long tracking links, so clean before truncating (the store keeps only STORE_TEXT_MAX chars; filler would push out the
    real terms). Links never reach the model / KB (a single GET on an unsubscribe link unsubscribes)."""
    t = clean(html.unescape(html.unescape(str(text or ""))))
    t = ENTITY_JUNK_RE.sub(" ", t)
    return " ".join(LINKS_RE.sub("〔链接〕", LINK_RE.sub("〔链接〕", t)).split())


def excerpt(text: str) -> str:
    """First sentences of the body without link notes, the "view in browser" line or zero-width chars; <= EXCERPT_MAX chars.
    Scans only the first EXCERPT_SCAN chars."""
    lines = [clean(LINK_NOTE_RE.sub(" ", ln)) for ln in (text or "")[:EXCERPT_SCAN].splitlines()]
    t = " ".join(ln for ln in lines if ln and not (VIEW_RE.search(ln) and len(ln) <= 120))
    return t if len(t) <= EXCERPT_MAX else t[:EXCERPT_MAX - 1] + "…"


def msg_id(h: dict, size: int | None = None, slot: str = "") -> str:
    """Dedup id: the Message-ID as is; missing / malformed -> the mailbox slot "UIDVALIDITY:UID" (unique per mail, stable
    across rounds; sender + date + subject + size alone would collide for two same-length mails with different bodies);
    the hash is used only when there is no UIDVALIDITY either."""
    mid = str(h.get("message_id") or "").strip()
    if MID_RE.fullmatch(mid):
        return mid
    if slot:
        return "u:" + slot
    key = "\n".join([*(str(h.get(k) or "") for k in ("from_addr", "date", "subject")), str(size)])
    return "h:" + hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:24]


def sent_at(date: str) -> float | None:
    try:
        d = parsedate_to_datetime(date)
        return d.timestamp() if d.tzinfo else None
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def item(h: dict, mid: str, raw: bytes | None) -> dict:
    """One mail -> a watch.py item. The sender name goes into 【】; link = web version (none -> tell the owner to check the
    inbox); sent_at = send time (shown in the push so two mails with the same subject and excerpt are not merged by the push
    service's content dedup); text = full subject + sender + body (for keyword / exclude filters only; title and 【】 are
    truncated). Placeholder strings below are shown to the family (Chinese by design)."""
    # User-facing placeholders (Chinese by design).
    subj = clean(h.get("subject")) or "(没有主题)"
    who = clean(h.get("from_name")) or clean(h.get("from_addr")) or "(不知道谁发的)"
    text, link = "", ""
    if raw:
        try:
            text, link = body(raw)
        except Exception:                                # mail formats vary wildly: an unreadable body counts as no body, never aborts the round
            text, link = "", ""
    return {"id": mid, "title": subj if len(subj) <= TITLE_MAX else subj[:TITLE_MAX - 1] + "…", "link": link,
            "categories": [who[:30]], "published": clean(h.get("date"))[:40], "sent_at": sent_at(str(h.get("date") or "")),
            "excerpt": excerpt(text), "text": clean(f"{subj} {who} {text[:TEXT_CAP]}"),
            "from_addr": clean(h.get("from_addr")).lower()[:200], "nolink": "没有网页版,到 Hotmail 收件箱看原信",
            "has_body": bool(compact(text).replace("〔链接〕", "").strip())}   # for judging: is there a body to judge (mailjudge.has_body)


def sender_hits(addr: str, senders) -> list[str]:
    """Which configured senders match (exact address, or "@domain" / "domain" = that domain or a subdomain)."""
    a = str(addr or "").strip().lower()
    dom = a.rpartition("@")[2] if "@" in a else ""
    out = []
    for s in senders or ():
        s = str(s).strip().lower()
        if not s or s in out:
            continue
        if "@" in s.lstrip("@"):
            ok = a == s
        else:
            d = s.lstrip("@")
            ok = bool(dom) and (dom == d or dom.endswith("." + d))
        if ok:
            out.append(s)
    return out


# ---------------------------------------------------------------- local mail store
# Design decision: a mostly-marketing mailbox can be registered with notify = false: new mail is still read (read-only) and
# kept in this local store (searched by live deals search / the KB) but not pushed via Elsa. Mail is stored whether or not
# it is pushed (watch.run_source calls cache for every new mail); it is only a content copy and plays no part in dedup; a
# corrupt file or one for another mailbox is rebuilt from the current batch. The body is private mail: readable only by
# this account (0600), written atomically, no temp files left behind.
STORE_SUFFIX = ".mails.json"
STORE_MAX = 500                  # keep the newest N (a dozen promos a day ~ one month)
STORE_TEXT_MAX = 6000            # body chars stored per mail (text = full subject + sender + body)


class StoreError(Exception):
    """Local store exists but cannot be read (io = True: transient disk / permission) / is malformed (io = False: corrupt,
    may be rebuilt)."""

    def __init__(self, msg: str, io: bool = False):
        super().__init__(msg)
        self.io = io


STORE_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,100}")   # same source-id rule as watch.load_config, plus a length cap (used as a filename)


def store_id_ok(source_id: str) -> bool:
    return bool(STORE_ID_RE.fullmatch(source_id or ""))


def store_file(state_dir: Path, source_id: str) -> Path:
    """<deals state dir>/<source id>.mails.json (source id from config/deals.toml)."""
    if not store_id_ok(source_id):
        raise ValueError(f"invalid source id: {source_id!r}")
    return Path(state_dir) / (source_id + STORE_SUFFIX)


def store_load(path: Path) -> dict | None:
    """-> {"user", "updated", "mails": [...] (newest first)}; missing file -> None; present but corrupt -> StoreError."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        raise StoreError("not UTF-8") from None
    except OSError as e:
        raise StoreError("unreadable: " + type(e).__name__, io=True) from None
    try:
        d = json.loads(raw)
    except ValueError:
        raise StoreError("not JSON") from None
    if not isinstance(d, dict) or not isinstance(d.get("mails"), list):
        raise StoreError("malformed (no mails list)")
    d["mails"] = [m for m in d["mails"] if isinstance(m, dict) and isinstance(m.get("id"), str)]
    return d


def store_put(path: Path, user: str, items: list[dict], now: float) -> int:
    """Merge this round's new mail into the local store: newer copy of the same Message-ID wins, newest first, keep
    STORE_MAX; atomic 0600 write -> number stored. A corrupt old file (not JSON / malformed) is rebuilt from this batch; an
    unreadable one (disk / permission) raises StoreError rather than being overwritten by this batch."""
    try:
        old = store_load(path) or {}
    except StoreError as e:
        if e.io:
            raise
        old = {}
    fresh = [{"id": str(it["id"]), "title": str(it.get("title") or ""), "from": str((it.get("categories") or [""])[0]),
              "from_addr": str(it.get("from_addr") or ""), "published": str(it.get("published") or ""),
              "sent_at": it.get("sent_at"), "link": str(it.get("link") or ""), "excerpt": str(it.get("excerpt") or ""),
              "text": compact(it.get("text"))[:STORE_TEXT_MAX], "stored_at": now,
              **({"has_body": it["has_body"]} if isinstance(it.get("has_body"), bool) else {})} for it in items if it.get("id")]
    mine = [m for m in old.get("mails") or [] if old.get("user") == user]
    was = {m["id"]: m for m in mine}
    for m in fresh:                                      # re-storing the same mail (retry / re-read) keeps existing judgment / push results
        m.update({k: was[m["id"]][k] for k in MARK_KEYS if k in was.get(m["id"], {})})   # (else: model re-run, re-push)
    ids = {m["id"] for m in fresh}
    mails = (fresh + [m for m in mine if m["id"] not in ids])[:STORE_MAX]
    _store_write(Path(path), {"user": user, "updated": now if fresh else old.get("updated", now), "mails": mails})
    return len(mails)


# Per-mail keys recorded by model judgment (mailjudge): judge = checked judgment, judge_tries = failed attempts,
# pushed = push result. All live in this 0600 store, never in state.json (0644).
MARK_KEYS = ("judge", "judge_tries", "pushed")


def store_mark(path: Path, user: str, marks: dict[str, dict]) -> int:
    """Record judgment / push results on stored mail (marks = {Message-ID: {key: value}}, keys limited to MARK_KEYS; value
    None = delete the key) -> number marked. Missing store / other mailbox -> StoreError (never starts a new file from these
    marks); unreadable / corrupt raises as store_load does; unknown ids are skipped. Atomic 0600 write, then read back and
    verified (mismatch = StoreError io)."""
    bad = {k for m in marks.values() for k in m} - set(MARK_KEYS)
    if bad:
        raise ValueError(f"store cannot record these keys: {sorted(bad)}")
    d = store_load(path)
    if d is None or d.get("user") != user:
        raise StoreError("store missing, or belongs to another mailbox")
    hit = [m for m in d["mails"] if m["id"] in marks]
    for m in hit:
        for k, v in marks[m["id"]].items():
            if v is None:
                m.pop(k, None)
            else:
                m[k] = v
    if not hit:
        return 0
    _store_write(Path(path), d)
    got = {m["id"]: m for m in (store_load(path) or {}).get("mails") or []}
    for m in hit:
        if any(got.get(m["id"], {}).get(k) != (None if v is None else v) for k, v in marks[m["id"]].items()):
            raise StoreError("store read-back mismatch after write", io=True)
    return len(hit)


def _store_write(p: Path, data: dict) -> None:
    """Atomic 0600 write: temp file in the same dir, then rename; no temp files left (also removes ones left by a killed run)."""
    p.parent.mkdir(parents=True, exist_ok=True)
    for stale in p.parent.glob(f".{p.name}.*.tmp"):     # temp copies with mail bodies left by a kill / power loss (finally never ran)
        with contextlib.suppress(OSError):
            stale.unlink()
    tmp = p.with_name("." + p.name + "." + str(os.getpid()) + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        if tmp.exists():                                 # write / rename failed: do not leave a temp copy with mail bodies
            tmp.unlink()


# ---------------------------------------------------------------- client

def _secretstore(host_id=None):
    """The real secret store (lazy import: tests inject has / get / put). Never read / written off RUNS_ON: the store is
    queried over ssh, so --peek on a laptop would pull the refresh token into that process."""
    if host_id is None:
        from gideon.hostid import host_id
    try:
        here = host_id()
    except Exception:                                    # unknown host = not the server
        here = "?"
    if here != RUNS_ON:
        raise MailError(f"refresh token is only read / written on {RUNS_ON}; this host is {here}", "secret")
    from gideon import secretstore
    return secretstore


def connect_imap():
    """IMAP4_SSL to Outlook **with certificate and hostname verification**: without ssl_context imaplib uses an unverified
    default context, and an impostor server would receive the access token inside XOAUTH2."""
    return imaplib.IMAP4_SSL(HOST, PORT, ssl_context=ssl.create_default_context(), timeout=TIMEOUT_S)


class Client:
    """Reads one Hotmail inbox. has(name) / get(name) / put(name, value) = secret store (default secretstore, RUNS_ON only;
    put reads back and returns the sha256); post(url, form) -> (status, JSON); imap() -> imaplib connection (default
    connect_imap). write_back=False (dev-session dry-run) = never write a new refresh token back. The refresh token lives
    only in this object's memory. After latest(), more = older mail in the window was not looked at."""

    def __init__(self, *, user: str, secret: str = TOKEN_NAME, client_id: str = CLIENT_ID, has=None, get=None, put=None,
                 post=http_post, imap=None, clock=time.time, write_back: bool = True):
        self.user, self.secret, self.client_id, self.write_back = user, secret, client_id, write_back
        self._has = has or (lambda n: bool(_secretstore().load_store().digest(n)))
        self._get = get or (lambda n: _secretstore().get(n))
        self._put = put or (lambda n, v: _secretstore().put(n, v))
        self._post, self._clock = post, clock
        self._imap = imap or connect_imap
        self._rt: str | None = None
        self._new = ""
        self.more, self.uidvalidity, self.top = False, None, None

    def _read(self) -> str:
        try:
            present = self._has(self.secret)
        except MailError:
            raise
        except Exception as e:                           # no exception text (may contain value fragments); class name only
            raise MailError(f"secret store unreachable ({type(e).__name__})", "secret") from None
        if not present:
            raise MailError(f"no {self.secret} in the secret store (not authorized yet)", "unauthorized")
        try:
            v = str(self._get(self.secret) or "").strip()
        except Exception as e:
            raise MailError(f"cannot read {self.secret} from the secret store ({type(e).__name__})", "secret") from None
        if not RT_RE.fullmatch(v):
            raise MailError(f"secret {self.secret} does not look like a refresh token (empty or contains whitespace)", "secret")
        return v

    def _token(self) -> str:
        if self._rt is None:
            self._rt = self._read()
        return self._rt

    def sha(self) -> str:
        """First 16 hex of the current refresh token's sha256 (first call reads the secret store; no Microsoft call)."""
        return token_sha(self._token())

    def login(self, access: str, sha: str = "") -> ReadOnly:
        """XOAUTH2 IMAP login -> read-only wrapper."""
        try:
            c = self._imap()
        except (OSError, imaplib.IMAP4.error) as e:
            raise MailError(f"cannot reach the Outlook mail server: {type(e).__name__}", "http", sha) from None
        try:
            c.authenticate("XOAUTH2", lambda _chal: xoauth2(self.user, access))
        except imaplib.IMAP4.abort as e:
            _quiet_logout(c)
            raise MailError(f"connection dropped during Outlook login: {type(e).__name__}", "http", sha) from None
        except imaplib.IMAP4.error:
            _quiet_logout(c)
            raise MailError(f"Outlook rejected the IMAP login for {self.user} (IMAP may be disabled in the mailbox settings, or a"
                            " different mailbox was authorized)", "login", sha) from None
        except OSError as e:
            _quiet_logout(c)
            raise MailError(f"connection error during Outlook login: {type(e).__name__}", "http", sha) from None
        return ReadOnly(c)

    def latest(self, known=(), *, limit: int = LATEST, bodies: bool = True, floor=None) -> list[dict]:
        """Newest `limit` mails of the last SINCE_DAYS days -> items (newest first, deduped by Message-ID); with
        bodies=True, full bodies only for ids not in known. floor = {"v": UIDVALIDITY, "uid": n}: under the same
        UIDVALIDITY, UIDs <= n existed at baseline time and are skipped (so after deleting a few new mails, older ones that
        slide into the window are not pushed as new). Afterwards self.uidvalidity / self.top = this round's UIDVALIDITY /
        the highest UID in the window (the caller stores them as the new floor at baseline / on UIDVALIDITY change)."""
        rt = self._token()
        sha = token_sha(rt)
        access, self._new = refresh(self._post, self.client_id, rt)
        ro = self.login(access, sha)
        try:
            items, self.more, self.uidvalidity, self.top = _inbox(ro, set(known), limit=limit, bodies=bodies,
                                                                  now=self._clock(), sha=sha, floor=floor)
            return items
        except (imaplib.IMAP4.error, OSError) as e:      # abort is a subclass of error
            raise MailError(f"error reading the inbox: {type(e).__name__}", "http", sha) from None
        finally:
            _quiet_logout(ro)

    def rotate(self, saved, now: float) -> tuple[str, dict]:
        """Microsoft returned a new refresh token and ROTATE_S has passed since the last write -> write it back. Re-read
        first: if the store no longer holds the token we used (just re-authorized), skip. -> ("" (nothing to do) / "ok" /
        "skipped:..." / "failed:...", state record {sha, at})."""
        sha = self.sha()
        rec = saved if isinstance(saved, dict) and saved.get("sha") == sha else {"sha": sha, "at": now}
        try:
            at = float(rec.get("at"))
        except (TypeError, ValueError, OverflowError):
            at = now
        rec = {"sha": sha, "at": at if at == at and at <= now else now}   # NaN / future timestamps count as just written
        if not self._new or not self.write_back or now - rec["at"] < ROTATE_S:   # dry-run never touches the real store (the old token keeps working)
            return "", rec
        try:
            cur = self._read()
        except MailError as e:
            return f"failed:{e.kind}", rec
        if token_sha(cur) != sha:
            self._rt, self._new = cur, ""
            return "skipped:secret store already holds a different authorization", {"sha": token_sha(cur), "at": now}
        want = hashlib.sha256(self._new.encode("utf-8")).hexdigest()
        try:
            got = self._put(self.secret, self._new)
        except Exception as e:                           # no exception text
            return f"failed:{type(e).__name__}", rec
        if got != want:
            return "failed:read-back mismatch", rec
        self._rt, self._new = self._new, ""
        return "ok", {"sha": token_sha(self._rt), "at": now}


def _quiet_logout(c) -> None:
    try:
        c.logout()
    except Exception:                                    # logout failure does not matter (the connection is closing anyway)
        pass


def _inbox(ro: ReadOnly, known: set, *, limit: int, bodies: bool, now: float, sha: str,
           floor=None) -> tuple[list[dict], bool, int | None, int | None]:
    """-> (items, older unseen mail left in the window, UIDVALIDITY, highest UID in the window)."""
    typ, _ = ro.select("INBOX")
    if typ != "OK":
        raise MailError("failed to open the inbox read-only", "http", sha)
    v = _count(ro.response("UIDVALIDITY")[1])
    typ, data = ro.uid("SEARCH", None, "SINCE", since(now, SINCE_DAYS))
    if typ != "OK":
        raise MailError("inbox search failed", "http", sha)
    found = sorted({int(x) for x in ((data or [b""])[0] or b"").split() if x.isdigit()}, reverse=True)
    top = found[0] if found else None
    if isinstance(floor, dict) and v is not None and floor.get("v") == v and isinstance(floor.get("uid"), int):
        found = [u for u in found if u > floor["uid"]]
    out, ids = [], set()
    for uid in found[:limit]:
        got = _fetch(ro, uid, f"(RFC822.SIZE BODY.PEEK[HEADER.FIELDS {HDRS}])")
        if got is None:                                  # moved after SEARCH: skip it this round
            continue
        h = headers(got[1])
        if IM.headers_blank(h):
            continue
        size = _size(got[0])
        mid = msg_id(h, size, f"{v}:{uid}" if v is not None else "")
        if mid in ids:                                   # copies of the same mail (same Message-ID): keep the newest
            continue
        ids.add(mid)
        raw = None
        if bodies and mid not in known and (size is None or size <= BODY_MAX):
            b = _fetch(ro, uid, f"(BODY.PEEK[]<0.{BODY_MAX + 1}>)")   # partial fetch: at most BODY_MAX + 1 bytes even without a reported size
            raw = b[1] if b and len(b[1]) <= BODY_MAX else None
        out.append(item(h, mid, raw))
    return out, len(found) > limit, v, top


# ---------------------------------------------------------------- messages to the owner (user-facing Chinese by design; bodies
# must pass the plain-language gate, locked by tests)

AUTH_CMD = "bin/gideon-python services/deals_watch/hotmail.py auth --notify --real"


def auth_msg(user: str, dev: dict) -> tuple[str, str]:
    mins = max(1, dev["expires_in"] // 60)
    title = "Hotmail 邮箱要你授权一次,Gideon 才能读特价邮件"
    body = "\n".join([
        f"结论:{title}",
        "发生了什么:微软不让程序用密码读邮箱,要你在微软的页面点一次同意。同意页上写的应用名是 Thunderbird(借用它公开的身份),"
        "权限是微软的邮箱统一档;Gideon 只读邮件,不发信、不删信、不标已读",
        f"要你做什么:{mins} 分钟内在手机或电脑打开下面的链接,输入码 {dev['user_code']},用 {user} 登录后点同意;"
        "过期了跟主会话说「重发 Hotmail 授权码」",
        f"细节:[打开微软授权页]({dev['uri']}),输入码 {dev['user_code']}"])
    return title, body


def done_msg(user: str, n: int | None) -> tuple[str, str]:
    title = "Hotmail 邮箱授权好了,特价邮件开始读"
    seen = f",收件箱现在有 {n} 封" if n is not None else ""
    body = "\n".join([
        f"结论:{title}",
        f"发生了什么:已确认登录的是 {user},收件箱能只读打开{seen}。下一轮先记下现有的邮件,之后只推新来的",
        "要你做什么:不用你做"])
    return title, body


def dead_msg(name: str, why: str, *, rounds: int, user: str) -> tuple[str, str]:
    """Refresh token rejected for `rounds` consecutive rounds -> remind once via Elsa (once per authorization)."""
    title = f"{name} 的授权失效了,特价邮件暂时收不到"
    body = "\n".join([
        f"结论:{title}",
        f"发生了什么:连续 {rounds} 次用授权换登录都被微软拒了。多半是 {user} 改过密码、在微软账号里撤了授权,或太久没用",
        "要你做什么:有空跟主会话说「重发 Hotmail 授权码」,Elsa 会发来链接和码,15 分钟内输码同意;同意后半小时内自动接上",
        f"细节:微软回的是 {why};主会话运行 `{AUTH_CMD}`"])
    return title, body


# ---------------------------------------------------------------- authorization (device code, one-off)

def authorize(client: Client, *, notify=None, log=print, sleep=time.sleep, clock=time.time,
              lock=contextlib.nullcontext) -> int:
    """Device-code flow: request a code -> print it / (notify) send it to the owner via Elsa (failed = the code cannot reach
    them; stop instead of waiting 15 minutes) -> wait for consent -> log in to IMAP once with the new token and open the
    inbox read-only -> write to the secret store inside lock() (success only if put's sha256 equals the local one; lock =
    the deals-watch lock, so a round's write-back cannot interleave and overwrite the new authorization) -> (notify) tell
    them it is done. -> 0 done / 1 failed / 3 declined or expired (store untouched) / 4 store write outcome unknown (no
    "done" message)."""
    try:
        dev = device_start(client._post, client.client_id)
    except MailError as e:
        log(f"device code request failed ({e.kind}): {e}")
        return 1
    title, body = auth_msg(client.user, dev)
    log(f"authorize: within {dev['expires_in'] // 60} minutes open {dev['uri']}, enter {dev['user_code']}, sign in as {client.user} and consent")
    if notify is not None:
        res = notify(title, body, "code")
        log(f"device code sent to the owner via Elsa: {res}")
        if res == "failed":
            log("device code was not delivered, so the owner cannot see it; not waiting. Re-run later")
            return 1
    try:
        tok = device_poll(client._post, client.client_id, dev, sleep=sleep, clock=clock)
    except MailError as e:
        log(f"authorization did not complete ({e.kind}): {e}")
        return 3 if e.kind in ("declined", "expired") else 1
    rt = tok["refresh_token"]
    try:
        ro = client.login(tok["access_token"])
    except MailError as e:
        log(f"got authorization but IMAP login with it failed ({e.kind}): {e}; not stored")
        return 1
    try:
        typ, data = ro.select("INBOX")
    except (imaplib.IMAP4.error, OSError) as e:
        typ, data = f"error {type(e).__name__}", None
    finally:
        _quiet_logout(ro)
    if typ != "OK":
        log(f"got authorization but opening the inbox read-only failed ({typ}); not stored")
        return 1
    n = _count(data)
    want = hashlib.sha256(rt.encode("utf-8")).hexdigest()
    try:
        with lock():
            got = client._put(client.secret, rt)
    except Exception as e:                               # no exception text. The write may have landed with only the read-back lost: outcome unknown, do not call it void
        log(f"secret store write outcome unknown ({type(e).__name__}): it may have been stored. Check the next deals-watch"
            " log first and re-run authorization only if it still says not authorized; do not re-run right now")
        return 4
    if got != want:
        log("secret store read-back mismatch (store does not hold this authorization); not stored, start over")
        return 1
    client._rt, client._new = rt, ""
    log(f"authorized: refresh token written to secret {client.secret} (read-back ok, sha {token_sha(rt)[:8]}...); inbox has {n} mails")
    if notify is not None:
        t2, b2 = done_msg(client.user, n)
        log(f"told the owner authorization is done: {notify(t2, b2, 'done')}")
    return 0


def main(argv=None) -> int:
    import argparse
    import os
    ap = argparse.ArgumentParser(description="Deals · Hotmail mailbox: one-off device-code authorization (refresh token goes to the server secret store)")
    ap.add_argument("cmd", choices=["auth"])
    ap.add_argument("--source", metavar="ID", help="id of the kind=hotmail source in config/deals.toml (optional if there is only one)")
    ap.add_argument("--notify", action="store_true", help="send the authorization link + code to the owner via Elsa DM (default: print to the terminal only)")
    ap.add_argument("--real", action="store_true", help="really send to Feishu even from a dev session (default dry-run)")
    a = ap.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import watch as W
    srcs = [s for s in W.load_config()["sources"] if s["kind"] == "hotmail" and (s["id"] == a.source or not a.source)]
    if len(srcs) != 1:
        print(f"specify exactly one kind=hotmail source (--source); {len(srcs)} matched")
        return 2
    src = srcs[0]
    client = Client(user=src["user"], secret=src["secret"], client_id=src["client_id"])
    notify = None
    if a.notify:
        from gideon import notifyclient
        tag = f"{int(time.time())}-{os.urandom(3).hex()}"

        def notify(title, body, what):
            return notifyclient.push(title, body, W.CATEGORY, f"deals-{src['id']}-auth-{what}-{tag}", service="deals-watch",
                                     to="alex", real=a.real)

    @contextlib.contextmanager
    def lock():                                          # each deals-watch round takes this lock too (watch.main): no round writes back while we store
        import fcntl
        p = W.default_state_path().parent
        p.mkdir(parents=True, exist_ok=True)
        with open(p / "watch.lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            yield
    return authorize(client, notify=notify, lock=lock)


if __name__ == "__main__":
    sys.exit(main())
