# -*- coding: utf-8 -*-
"""Deals source: read-only Zhishi Xingqiu (zsxq, a paid Chinese community platform). One page of api.zsxq.com topics
-> watch.py items. This source kind is supported but not configured in the public config.

Observed API behaviour (design doc docs/design/deals-zsxq.md):
- GET https://api.zsxq.com/v2/groups/<group_id>/topics?scope=all&count=20 with Cookie zsxq_access_token=<token> +
  browser UA / signature headers / Origin / Referer (wx.zsxq.com) -> 200 {"succeeded": true, "resp_data": {"topics": [...]}}.
  Without signature headers the first few requests succeed and then one returns 1059 => signatures are spot-checked,
  so every request carries them, computed like the web client (`sign_headers`, no secret key).
- Response header X-Expire-In = seconds left on this token (the web client prompts re-login below 600 s) => fixed
  lifetime (30 days from login), not extended by use. No Set-Cookie with a new token has been observed (if one
  arrives it is written back to the secret store and read back, `Client.rotate`).
- Failure = HTTP 200 + {"succeeded": false, "code": N}: 401 unauthenticated / 1059 X-Signature check failed / 1005 not a
  member / 1027 not renewed... (error table from the web client, `AUTH` / `MEMBER` / `SIGN`).
- Login is only via WeChat QR scan or phone + SMS code (with a slider captcha); no password login => no automatic
  re-login: an invalid token only triggers a reminder to the owner via Elsa.

Read-only: only GETs the registered topics / in-group search (used by live deals search, `search_url`) URLs (https,
api.zsxq.com, never follows redirects), <= MAX_BYTES. The token lives only in memory (from secretstore) and never
reaches logs / state / exception strings; state keeps only the first 16 hex chars of its sha256 (for lifetime tracking).
The only side effect besides reading: if a successful response returns a new token, it is written back only when the
secret store still holds the token used for this request (secretstore.put reads back itself).

ApiError / CacheError messages and the *_msg() / steps() texts are Chinese by design: they surface in reminders
pushed to the owner via Elsa.
"""
from __future__ import annotations

import fcntl
import hashlib
import html
import http.client
import http.cookies
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

API_HOST = "api.zsxq.com"
WEB = "https://wx.zsxq.com"
COOKIE = "zsxq_access_token"
SECRET = "deals-zsxq.token"      # name in the secret store (value = the web cookie zsxq_access_token)
# Same request headers as the web client: the session is the owner's paid membership, so never use a script-looking UA
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
COUNT = 20                       # topics per page (about 5 days of posts in an active group)
MAX_BYTES = 2_000_000
TIMEOUT_S = 20
DAY_S = 86400
EXPIRE_MAX_S = 400 * DAY_S       # X-Expire-In above this is treated as unreadable (observed 30 days; absurd values overflow date maths and crash the run)
GROUP_RE = re.compile(r"\d{5,20}")
TOPICS_PATH_RE = re.compile(r"/v2/groups/(\d{5,20})/topics\Z")
#: In-group full-text search: GET /v2/search/groups/<group>/topics?keyword=<word>&count=30 with the same cookie + signature
#: headers -> 200 resp_data.topics (covers the group's whole history, not just the locally cached pages); same topic shape, minus the group field
SEARCH_PATH_RE = re.compile(r"/v2/search/groups/(\d{5,20})/topics\Z")
SEARCH_COUNT = 30                # max topics per keyword
KEYWORD_MAX = 30                 # max keyword length (words extracted from the question, `deals.live.star_words`; never send the whole sentence)
KEYWORD_BAD_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,200}")   # only use a secret / returned token of this shape (never write "deleted" / empty into the secret store)
# Three kinds of rejection (acted on only after 2 consecutive rounds, watch._zsxq_failed): login expired -> owner must
# log in again and replace the credential; membership / trial expired or not a member -> owner decides whether to renew
# (a new credential won't help); signature failure = the group started requiring signature headers, needs a code change (deals.ops)
AUTH = {401: "未认证(登录过期或被登出)"}
MEMBER = {1005: "登录的用户不是星球成员", 1027: "没有续期,内容过期", 1039: "免费体验成员不允许该请求", 14210: "成员体验已到期"}
SIGN = {1059: "X-Signature 校验失败"}
TITLE_MAX = 60
EXCERPT_MAX = 90
E_RE = re.compile(r"<e\b([^<>]*)>", re.S)       # zsxq rich text: <e type="text_bold|hashtag|mention|web|…" title="%xx…" href="%xx…" />
ATTR_RE = re.compile(r'([A-Za-z_][\w-]*)\s*=\s*"([^"]*)"')
URL_IN_TEXT_RE = re.compile(r"https?://\S+", re.I)


class ApiError(Exception):
    """kind: auth (owner must log in again for a new token) / member (membership expired / not a member) / sign (needs
    signature headers) / secret (token not available from the secret store) / http / format / empty. The message never
    contains the token; sha = first 16 hex chars of the sha256 of the token used (only when one was obtained)."""

    def __init__(self, msg: str, kind: str, sha: str = ""):
        super().__init__(msg)
        self.kind = kind
        self.sha = sha


def topics_url(group_id: str, count: int = COUNT) -> str:
    return f"https://{API_HOST}/v2/groups/{group_id}/topics?scope=all&count={count}"


def search_url(group_id: str, keyword: str, count: int = SEARCH_COUNT) -> str:
    """In-group full-text search URL; non-numeric group id / empty, overlong or control-char keyword -> ValueError (never build and sign an odd URL)."""
    kw = " ".join(str(keyword or "").split())
    if not GROUP_RE.fullmatch(str(group_id or "")) or not kw or len(kw) > KEYWORD_MAX or KEYWORD_BAD_RE.search(kw):
        raise ValueError("invalid group id or search keyword")
    return f"https://{API_HOST}/v2/search/groups/{group_id}/topics?keyword={quote(kw, safe='')}&count={int(count)}"


def topic_link(group_id: str, topic_id: str) -> str:
    """Web URL of a topic (front-end route group/:group_id/topic/:id, checked against the wx.zsxq.com route table)."""
    return f"{WEB}/group/{group_id}/topic/{topic_id}"


def token_sha(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


# Request signing (unsigned requests succeed a few times, then one returns 1059 "X-Signature 校验失败" (verification failed) => spot-checked, so
# always sign like the web client). From the web client bundle: X-Signature = hex SHA1(full URL + " " + unix seconds +
# " " + X-Request-Id), with single quotes after "?" replaced by %27; no secret key. X-Request-Id = 32 random hex chars
# with "-" after the 8th / 12th / 16th / 20th (copied from the client); X-Aduid = a stable id of the same format stored in
# the browser (derived here from the credential: new credential = new browser); X-Version = a front-end constant (v2 API).
X_VERSION = "2.99.0"


def _rid_format(hex32: str) -> str:
    out = ""
    for i, c in enumerate(hex32[:32]):
        out += c + ("-" if i in (8, 12, 16, 20) else "")
    return out


def sign_headers(url: str, *, ts: int, rid: str, aduid: str) -> dict:
    base, sep, query = url.partition("?")
    signed = base + ("?" + query.replace("'", "%27") if sep else "")
    sig = hashlib.sha1(f"{signed} {ts} {rid}".encode("utf-8")).hexdigest()
    return {"X-Request-Id": rid, "X-Version": X_VERSION, "X-Signature": sig, "X-Timestamp": str(ts), "X-Aduid": aduid}


@dataclass
class Reply:
    body: bytes
    sha: str                     # first 16 hex chars of the sha256 of the token used
    expire_in: int | None        # response header X-Expire-In (seconds; missing / non-numeric / absurd -> None)
    new: str | None = field(default=None, repr=False)   # new token returned by the response (memory only; written back by Client.rotate after a successful parse)


def http_get(url: str, headers: dict) -> tuple[int, object, bytes]:
    """Real GET: never follows redirects (login page / other hosts); 4xx / 5xx also return status and body for judgement. -> (status, headers, body <= MAX_BYTES+1)."""
    class _No(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            raise ApiError(f"接口重定向({code}),拒", "http")

    opener = urllib.request.build_opener(_No)
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        try:
            with opener.open(req, timeout=TIMEOUT_S) as r:
                return r.status, r.headers, r.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read(MAX_BYTES + 1)
    except ApiError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as e:   # timeout / DNS / reset / TLS: unreadable this round
        raise ApiError(f"读不到:{type(e).__name__}", "http") from None


def _expire_in(hdrs) -> int | None:
    v = str(hdrs.get("X-Expire-In") or "").strip() if hdrs is not None else ""
    if not re.fullmatch(r"[0-9]{1,12}", v):              # not str.isdigit: superscript "²" counts as a digit and int() would crash the run
        return None
    return int(v) if int(v) <= EXPIRE_MAX_S else None


def new_token(hdrs, old: str, now: float) -> str | None:
    """Set-Cookie in the response carries a **new, valid** zsxq_access_token -> the new value; none / a cookie deletion
    (Max-Age <= 0, expiry in the past, value not token-shaped) / same as the old one -> None."""
    for sc in (hdrs.get_all("Set-Cookie") or []) if hdrs is not None else []:
        c = http.cookies.SimpleCookie()
        try:
            c.load(sc)
        except http.cookies.CookieError:
            continue
        m = c.get(COOKIE)
        if m is None:
            continue
        v = m.value.strip()
        age = str(m["max-age"]).strip()
        if age and (not age.isdigit() or int(age) <= 0):
            continue
        if m["expires"]:
            try:
                if parsedate_to_datetime(m["expires"]).timestamp() <= now:
                    continue
            except (TypeError, ValueError, IndexError, OverflowError):
                continue
        if TOKEN_RE.fullmatch(v) and v != old:
            return v
    return None


def _secretstore():
    from gideon import secretstore      # lazy import: tests inject get / put and never touch the secret store
    return secretstore


class Client:
    """Reads one group's topics. get(name) / put(name, value) = secret store read / write (default secretstore; put reads
    back itself); http(url, headers) -> (status, headers, body). The token lives only in this object's memory."""

    def __init__(self, *, secret: str = SECRET, ua: str = UA, get=None, put=None, http=http_get, clock=time.time,
                 nonce=None, lock_path: Path | None = None):
        self.secret, self.ua = secret, ua
        self._lock_path = lock_path            # None = default <state dir>/deals/zsxq-rotate.lock (`rotate_lock_path`)
        self._get = get or (lambda n: _secretstore().get(n))
        self._put = put or (lambda n, v: _secretstore().put(n, v))
        self._http, self._clock = http, clock
        self._nonce = nonce or (lambda: os.urandom(16).hex())   # 32 hex chars for X-Request-Id (tests inject a fixed one)
        self._tok: str | None = None

    def _read(self) -> str:
        try:
            v = str(self._get(self.secret) or "").strip()
        except Exception as e:                           # secret store unreachable / name missing: never include the exception text (may hold value fragments), class name only
            raise ApiError(f"秘密表取不到 {self.secret}({type(e).__name__})", "secret") from None
        if not TOKEN_RE.fullmatch(v):
            raise ApiError(f"秘密 {self.secret} 不像星球的登录凭证(空的或有别的字符)", "secret")
        return v

    def _token(self) -> str:
        if self._tok is None:
            self._tok = self._read()
        return self._tok

    def sha(self) -> str:
        """First 16 hex chars of the sha256 of the current token (the first call reads the secret store; no network)."""
        return token_sha(self._token())

    def get(self, url: str) -> Reply:
        u = urlparse(url)
        if (u.scheme != "https" or u.hostname != API_HOST or u.port or u.username or u.password
                or not (TOPICS_PATH_RE.match(u.path) or SEARCH_PATH_RE.match(u.path))):
            raise ApiError("不是登记的知识星球 topics / 站内搜索地址,拒", "http")
        tok = self._token()
        sha = token_sha(tok)
        aduid = _rid_format(hashlib.sha256(f"aduid:{tok}".encode("utf-8")).hexdigest())
        signed = sign_headers(url, ts=int(self._clock()), rid=_rid_format(self._nonce()), aduid=aduid)
        try:
            status, hdrs, body = self._http(url, {
                "User-Agent": self.ua, "Accept": "application/json, text/plain, */*",
                "Origin": WEB, "Referer": WEB + "/", **signed, "Cookie": f"{COOKIE}={tok}"})
        except ApiError:
            raise
        except (OSError, http.client.HTTPException, ValueError) as e:   # never include the exception text: transport errors may contain request headers
            raise ApiError(f"读不到:{type(e).__name__}", "http", sha) from None
        if len(body) > MAX_BYTES:
            raise ApiError(f"响应超过 {MAX_BYTES} 字节", "http", sha)
        if status == 401:
            raise ApiError(f"HTTP 401:{AUTH[401]}", "auth", sha)
        if status != 200:                                # 403 is usually a firewall / risk control, not necessarily the token: count as unreadable
            raise ApiError(f"HTTP {status}", "http", sha)
        return Reply(body, sha, _expire_in(hdrs), new_token(hdrs, tok, self._clock()))

    def rotate(self, reply: Reply) -> str:
        """The API accepted this request (succeeded = true, `accepted`) and the response returned a new token (rolling
        renewal) -> write it back to the secret store. Never write just because of HTTP 200: rejections are 200 too.
        Re-read the secret store first: if it no longer holds the token used (the owner just replaced it manually),
        don't write, so a stale response never overwrites the new credential.
        Both the scheduled watch and live deals search write: re-read + write happen under one file lock
        (`rotate_lock_path`), so both can't pass "still the old value" and then write in turn with a late stale response
        overwriting the fresh credential. A manual `secret put` doesn't take this lock, so that window remains.
        A returned new credential means the server already switched, so dev dry-run / peek writes it too (not writing could
        lose the login; it is the same production credential).
        -> "" no new token / "ok" written and read back / "skipped:…" / "failed:<reason class>" (on write failure the old one stays in use and in the store)."""
        if not reply.new:
            return ""
        try:
            with open(self._lock_path or rotate_lock_path(), "a") as lock:   # lock lifetime = this re-read + write
                fcntl.flock(lock, fcntl.LOCK_EX)
                return self._rotate_locked(reply)
        except OSError as e:                                 # opening / locking the lock file failed (other errors are swallowed below)
            return f"failed:lock {type(e).__name__}"

    def _rotate_locked(self, reply: Reply) -> str:
        try:
            cur = self._read()
        except ApiError as e:
            return f"failed:{e.kind}"
        if token_sha(cur) != reply.sha:
            self._tok = cur
            return "skipped:secret store already holds a different credential"
        try:
            self._put(self.secret, reply.new)
        except Exception as e:                               # never include the exception text
            return f"failed:{type(e).__name__}"
        self._tok = reply.new
        return "ok"


def rotate_lock_path() -> Path:
    """File lock for credential write-back (same state dir as watch.default_state_path); creates the directory if missing."""
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    p = Path(base) / "deals" / "zsxq-rotate.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------- parsing

def accepted(body: bytes) -> bool:
    """The API accepted this request (a JSON object with succeeded = true; whether the topic shape is recognised is separate)."""
    try:
        d = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return False
    return isinstance(d, dict) and d.get("succeeded") is True


# Text from zsxq may contain lone surrogates (\ud800 is valid JSON but fails UTF-8 encoding -> whole push batch crashes) and control chars (terminal escapes; --peek prints to the terminal)
BAD_CHARS_RE = re.compile(r"[\ud800-\udfff]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(s) -> str:
    return BAD_CHARS_RE.sub("", str(s or ""))


def render_text(text: str) -> str:
    """zsxq rich text -> plain text: <e type=… title="%xx"/> becomes its title (bold / hashtag #…# / @mention / link
    text); a link without text gives its URL; then HTML entities are decoded. Newlines kept, runs of blank lines collapsed."""
    def one(m):
        a = dict(ATTR_RE.findall(m.group(1)))
        title = unquote(html.unescape(a.get("title", "")), errors="replace")
        if a.get("type") == "web" and not title.strip():
            return unquote(html.unescape(a.get("href", "")), errors="replace")
        return title
    s = clean(html.unescape(E_RE.sub(one, str(text or ""))))
    out: list[str] = []
    for ln in s.replace("\r", "\n").split("\n"):
        ln = " ".join(ln.split())
        if ln or (out and out[-1]):
            out.append(ln)
    return "\n".join(out).strip()


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def _count(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _parts(t: dict) -> list[dict]:
    """Body blocks of a topic (talk; question + answer; task / solution)."""
    return [t[k] for k in ("talk", "question", "answer", "task", "solution") if isinstance(t.get(k), dict)]


def item(t, group_id: str) -> dict | None:
    """One topic -> item {"id", "title", "link", "categories": [], "published", "author", "excerpt", "text",
    "comments", "likes", "images"}; from another group / without id -> None. All text goes through clean (lone surrogates / control chars).
    Title / excerpt fallbacks and the 〔…〕 markers are Chinese by design (shown in pushes)."""
    if not isinstance(t, dict):
        return None
    g = t.get("group") if isinstance(t.get("group"), dict) else {}
    if str(g.get("group_id", "")) != group_id:
        return None
    tid = t.get("topic_uid") if isinstance(t.get("topic_uid"), str) else t.get("topic_id")
    tid = str(tid) if isinstance(tid, (int, str)) and not isinstance(tid, bool) else ""
    if not re.fullmatch(r"\d{5,25}", tid):
        return None
    parts = _parts(t)
    full = "\n\n".join(x for x in (render_text(p.get("text")) for p in parts if isinstance(p.get("text"), str)) if x)
    lines = [ln for ln in full.split("\n") if ln.strip()]
    if lines:
        title, rest = _cut(lines[0], TITLE_MAX), " ".join(lines[1:])
        if len(lines[0]) > TITLE_MAX:                    # first line too long: title takes the head, excerpt continues from the cut
            rest = (lines[0][TITLE_MAX - 1:] + " " + rest).strip()
    else:                                                # images / attachments only: use zsxq's own truncated title
        title, rest = _cut(" ".join(clean(t.get("title")).split()), TITLE_MAX) or "(只有图片 / 附件)", ""
    owner = next((p["owner"] for p in parts if isinstance(p.get("owner"), dict)), {})
    imgs = sum(len(p["images"]) for p in parts if isinstance(p.get("images"), list))
    files = sum(len(p["files"]) for p in parts if isinstance(p.get("files"), list))
    excerpt = _cut(" ".join(URL_IN_TEXT_RE.sub("〔链接〕", rest).split()), EXCERPT_MAX)
    extra = "、".join(x for x in (f"{imgs} 张图" if imgs else "", f"{files} 个附件" if files else "") if x)
    if extra:
        excerpt = (excerpt + " " if excerpt else "") + f"〔{extra}〕"
    return {"id": tid, "title": title, "link": topic_link(group_id, tid), "categories": [],
            "published": clean(t.get("create_time")),
            "author": _cut(" ".join(clean(owner.get("name")).split()), 20),
            "excerpt": excerpt, "text": full,            # full text (keywords match against it; must reach the pending queue, watch._pend_item)
            "comments": _count(t.get("comments_count")), "likes": _count(t.get("likes_count")), "images": imgs}


def parse(body: bytes, group_id: str, sha: str = "", *, search: bool = False) -> list[dict]:
    """search = an in-group search response (`search_url`): topics lack the group field -> fill in the searched group
    (topics carrying a different group are still dropped). topics response -> items (API order = newest first). Failure
    codes -> ApiError (auth / member / sign / http); not JSON / no topics -> format; topics present but none recognised ->
    empty (signals an API change). An empty list = the group has no posts yet, valid (-> [])."""
    try:
        d = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ApiError("响应不是 JSON(接口改版或被拦)", "format", sha) from None
    if not isinstance(d, dict):
        raise ApiError("响应不是 JSON 对象", "format", sha)
    if d.get("succeeded") is not True:
        code = d.get("code") if isinstance(d.get("code"), int) and not isinstance(d.get("code"), bool) else None
        for table, kind in ((AUTH, "auth"), (MEMBER, "member"), (SIGN, "sign")):
            if code in table:
                raise ApiError(f"code {code}:{table[code]}", kind, sha)
        raise ApiError(f"接口回失败(code {code})", "http", sha)
    rd = d.get("resp_data")
    topics = rd.get("topics") if isinstance(rd, dict) else None
    if not isinstance(topics, list):
        raise ApiError("响应里没有 topics(接口改版?)", "format", sha)
    out, ids = [], set()
    for t in topics:
        if search and isinstance(t, dict) and "group" not in t:
            t = {**t, "group": {"group_id": group_id}}
        it = item(t, group_id)
        if it is not None and it["id"] not in ids:
            ids.add(it["id"])
            out.append(it)
    if topics and not out:
        raise ApiError(f"这页 {len(topics)} 条里没有一条认得的主题(接口改版?)", "empty", sha)
    return out


# ---------------------------------------------------------------- token lifetime / invalidation / expiry reminders (state = this source's st in watch.py)
# st["tokens"] = {sha16: {"first_ok", "last_ok", "expire_at", "dead_at"}}: per token, first / latest successful read, expiry
# estimated from X-Expire-In, and when it was first judged invalid (the "real lifetime" in the design doc comes from this).
# st["dead"] = {"sha", "at", "why"}: the token judged invalid (login expired); the same token is not used again within
# DEAD_RECHECK_S (never hit the API with a dead token every 2 hours); a new token in the secret store (sha changed) is
# read immediately. st["dead_told"] / st["member_told"] / st["expiring_told"] = tokens already reminded about via Elsa (at most once each).
DEAD_RECHECK_S = 24 * 3600
LIFE_CAP = 6


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e11 else None


def life(st: dict) -> dict[str, dict]:
    """Read st["tokens"] (bad entries are dropped so the run doesn't crash)."""
    raw = st.get("tokens")
    out = {}
    for k, v in (raw.items() if isinstance(raw, dict) else []):
        if isinstance(k, str) and re.fullmatch(r"[0-9a-f]{16}", k) and isinstance(v, dict):
            out[k] = {f: _num(v.get(f)) for f in ("first_ok", "last_ok", "expire_at", "dead_at")}
    return out


def _keep(st: dict, lf: dict[str, dict]) -> None:
    newest = sorted(lf, key=lambda k: max(x or 0 for x in lf[k].values()), reverse=True)[:LIFE_CAP]
    st["tokens"] = {k: lf[k] for k in newest}


def note_ok(st: dict, sha: str, now: float, expire_in: int | None) -> None:
    """This token read successfully: record lifetime; clear any invalid mark (for this or an older token)."""
    lf = life(st)
    e = lf.setdefault(sha, {"first_ok": None, "last_ok": None, "expire_at": None, "dead_at": None})
    e["first_ok"] = e["first_ok"] or now
    e["last_ok"] = now
    if expire_in is not None:
        e["expire_at"] = now + expire_in
    _keep(st, lf)
    st.pop("dead", None)


def note_dead(st: dict, sha: str, now: float, why: str, *, skip: bool) -> None:
    """This token was judged invalid: record when it first failed; skip = don't use it for DEAD_RECHECK_S from now on
    (only skip once the reminder was delivered; if not delivered, read again next round and remind again if still rejected)."""
    lf = life(st)
    e = lf.setdefault(sha, {"first_ok": None, "last_ok": None, "expire_at": None, "dead_at": None})
    e["dead_at"] = e["dead_at"] or now
    _keep(st, lf)
    if skip:
        st["dead"] = {"sha": sha, "at": now, "why": str(why)[:120]}


def skip_dead(st: dict, sha: str, now: float) -> float | None:
    """Current token was judged invalid and the recheck time hasn't come -> seconds left to wait; else None (read as usual)."""
    d = st.get("dead") if isinstance(st.get("dead"), dict) else {}
    at = _num(d.get("at"))
    if d.get("sha") != sha or at is None or now - at >= DEAD_RECHECK_S or now < at:
        return None
    return DEAD_RECHECK_S - (now - at)


def expiring(st: dict, sha: str, now: float, days: int) -> float | None:
    """This token has less than `days` days left and hasn't been reminded about -> seconds left; else None. days = 0 disables."""
    if days <= 0 or st.get("expiring_told") == sha:
        return None
    at = life(st).get(sha, {}).get("expire_at")
    if at is None or at - now > days * DAY_S:
        return None
    return max(0.0, at - now)


def day(ts: float | None, tz) -> str:
    """Timestamp -> "12月21日" (family timezone); missing / absurd -> "不知道哪天" ("unknown day"; never let a bad value crash the run)."""
    try:
        d = datetime.fromtimestamp(ts, tz) if ts is not None else None
    except (OverflowError, OSError, ValueError):
        d = None
    return f"{d.month}月{d.day}日" if d else "不知道哪天"


def steps(secret: str) -> str:
    """How to renew the login (goes in the "细节" line: it contains ego / the site name, which the three main lines must not). Alex only logs in in friday's ego and tells Elsa /
    the system bot; the system fetches the credential from ego, stores it and test-reads (`gideon.sitelogin`, capability login.capture); ⛔ no more F12 cookie copying / secret put steps.
    The secret parameter stays (all callers pass it) but is unused here: the system writes the secret name itself."""
    del secret
    return ("细节:去 friday 的 ego 浏览器打开 wx.zsxq.com,用微信扫码登录一下;然后跟我(Elsa 或系统机器人)说一声「知识星球登好了」,"
            "我自己去 ego 取登录凭证、存好并试读一次,回你到哪天过期,不用你复制任何东西")


def dead_msg(name: str, why: str, entry: dict, *, rounds: int, secret: str, tz) -> tuple[str, str]:
    """Login expired (rejected for `rounds` consecutive rounds) -> reminder to the owner via Elsa (once per token). The body passes the plain-language gate (pinned by a test)."""
    used = ""
    if entry.get("first_ok"):
        used = f";这次的登录从 {day(entry['first_ok'], tz)} 用到 {day(entry.get('last_ok'), tz)}"
    title = f"{name} 的登录过期了,新帖暂时收不到"
    body = "\n".join([
        f"结论:{title}",
        f"发生了什么:连续 {rounds} 次读星球都被拒({why}){used}。星球的登录大约 30 天一换,只能扫码或短信验证码登录,"
        "Gideon 没法自己续",
        "要你做什么:有空去 friday 的 ego 浏览器重新登录一次星球,然后跟我说一声(办法在下面);我取好凭证后 2 小时内自动接上",
        steps(secret)])
    return title, body


def member_msg(name: str, why: str, *, rounds: int) -> tuple[str, str]:
    """Membership / trial expired or no longer a member -> one reminder via Elsa (a new credential won't help; the owner decides whether to renew; renewal resumes automatically next round)."""
    title = f"{name} 读不到了:星球说会员不在有效期(或不是成员了)"
    body = "\n".join([
        f"结论:{title}",
        f"发生了什么:连续 {rounds} 次读星球都被拒({why}),登录本身没过期,是会员资格的问题",
        "要你做什么:要继续看就在星球里续费或重新加入(不用换登录凭证);续好之后 2 小时内自动接上,不续就不用管"])
    return title, body


def expiring_msg(name: str, left_s: float, entry: dict, *, secret: str, tz) -> tuple[str, str]:
    """Token about to expire (estimated from X-Expire-In) -> one early reminder via Elsa."""
    # round to the nearest whole day: with remind_days = 2 it fires the round just under 2 days, floor would call 1.99 days "1 天"
    when = "不到 1 天" if left_s < DAY_S else f"约 {int(left_s / DAY_S + 0.5)} 天"
    title = f"{name} 的登录还有{when}到期({day(entry.get('expire_at'), tz)})"
    body = "\n".join([
        f"结论:{title},到期后新帖就收不到了",
        "发生了什么:星球的登录固定 30 天一换,用着也不会自动延长;只能扫码或短信验证码登录,Gideon 没法自己续",
        "要你做什么:到期前有空去 friday 的 ego 浏览器重新登录一次星球,然后跟我说一声(办法在下面);不换的话真过期时会再提醒你",
        steps(secret)])
    return title, body


def sign_msg(name: str, why: str, *, rounds: int, url: str) -> tuple[str, str]:
    """Signature failure (repeated 1059: zsxq changed its signing algorithm?) -> FYI to the owner via deals.ops (a code issue, nothing for them to do)."""
    title = f"{name} 的请求签名对不上了,新帖暂时读不到"
    body = "\n".join([
        f"结论:{title}",
        f"发生了什么:连续 {rounds} 次读星球都回「{why}」,星球可能改了签名算法,现在的读法要对一下",
        "要你做什么:不用你做,撸毛专家会改好;改好之前星球的新帖不推",
        f"细节:接口 {url}"])
    return title, body


# ---------------------------------------------------------------- local topic cache (design doc docs/design/deals-answer.md)
# Deals Q&A checks every source in the source table, zsxq included; but zsxq is the owner's paid account (ban / risk
# control), so never connect to it per question: the scheduled watch merges every page it reads into this local copy
# (deduped by id, newest CACHE_MAX kept) and live search looks here. It is only a copy of read content, not used for
# dedup / push; if broken it is rebuilt (worst case a few days of posts lost); readers report a bad file as "unreadable", never as "no posts".
CACHE_MAX = 400                  # ≈ 100 days (20 topics per page ≈ 5 days)
CACHE_TEXT_MAX = 4000            # chars stored per topic (source text shown to the model when live search composes an answer)
CACHE_SUFFIX = ".topics.json"


class CacheError(Exception):
    """Local topic cache exists but is unreadable / malformed."""


def cache_file(state_dir: Path, source_id: str) -> Path:
    """<deals state dir>/<source id>.topics.json (source id = the one in config/deals.toml and in the source table)."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,40}", source_id or ""):
        raise ValueError(f"invalid source id: {source_id!r}")
    return Path(state_dir) / (source_id + CACHE_SUFFIX)


def cache_load(path: Path) -> dict | None:
    """-> {"group_id", "updated", "topics": [...]}; file missing -> None; present but broken -> CacheError."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise CacheError("读不了:" + type(e).__name__) from None
    try:
        d = json.loads(raw)
    except ValueError:
        raise CacheError("不是 JSON") from None
    if not isinstance(d, dict) or not isinstance(d.get("topics"), list):
        raise CacheError("格式不对(没有 topics 列表)")
    d["topics"] = [t for t in d["topics"] if isinstance(t, dict) and isinstance(t.get("id"), str)]
    return d


def cache_put(path: Path, group_id: str, items: list[dict], now: float) -> int:
    """Merge the topics read on this page into the local cache: a newly read topic with the same id replaces the old one
    (reply counts change); keep the newest CACHE_MAX by publish time; atomic write. -> number of topics stored. A broken
    old file / one from another group -> rebuilt from this page."""
    try:
        old = cache_load(path) or {}
    except CacheError:
        old = {}
    keep = {t["id"]: t for t in old.get("topics") or [] if old.get("group_id") == group_id}
    for it in items:
        keep[it["id"]] = {"id": it["id"], "title": it.get("title") or "", "link": it.get("link") or "",
                          "published": it.get("published") or "", "author": it.get("author") or "",
                          "text": str(it.get("text") or "")[:CACHE_TEXT_MAX], "comments": it.get("comments") or 0}
    topics = sorted(keep.values(), key=lambda t: str(t.get("published") or ""), reverse=True)[:CACHE_MAX]
    # An empty page (no posts / group cleared) must not refresh "updated": retained old topics must not look freshly read
    updated = now if items or not keep else old.get("updated", now)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("." + p.name + "." + str(os.getpid()) + ".tmp")
    try:
        # Paid-group text / author names: readable by this account only (default umask 022 would create 0644, readable by other local accounts)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"group_id": group_id, "updated": updated, "topics": topics}, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        if tmp.exists():                                 # write / replace failed: never leave a temp copy containing paid-post text
            tmp.unlink()
    return len(topics)
