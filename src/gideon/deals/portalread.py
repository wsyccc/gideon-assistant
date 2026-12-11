# -*- coding: utf-8 -*-
"""Portal comparison · fetch / parse / cache (design docs/design/deals-portals.md; registry config/deals_portals.toml).

- `fetch_real(url, ...)`: read-only GET, no cookies, https only, redirects only within the same host (never follow a portal's
  redirect / activation links), <= max_kb per page,
  -> (HTTP status, body, final URL); 404 / 410 are returned as status (= merchant not on the portal); other failures raise ReadError.
- `PARSERS[parser](html, merchant)` -> one reading (`Reading`; pure functions, tests feed real page fixtures):
  state = ok (rate read) / none (page exists and the portal says no reward) / notfound (no page for this merchant) / failed
  (page read but rate not recognised -
  never guess); rate = main rate (the highest, with an "up to" flag), was = pre-boost rate, cats = per-category rates,
  excluded = excluded categories verbatim,
  new_user = page says new users only (True) / not stated (None); aggregators also carry quotes = [portal name, quoted rate].
- `Cache`: table `deals_portal_rate` in the NAS gideon DB (migration 0027), one row per read, append-only; `fresh` returns the
  latest sufficiently fresh row. Cache write failures only warn
  (next time reads live again, never failing the comparison); the cache is not an external side effect, so an unknown
  write outcome doesn't affect the answer.
`why` strings in readings are shown to the owner (Chinese by design); ReadError texts are internal (English).
"""
from __future__ import annotations

import html as H
import http.client
import json
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlparse

from ..dev import backlogdb as BD
from ..dev.backlogdb import lit

STATES = ("ok", "none", "notfound", "failed")
CACHED_STATES = ("ok", "none", "notfound")  # failed is never cached: next time reads live again
GONE = (404, 410)
TEXT_CAP = 240  # max chars kept of condition / excluded-category text (trimmed again in the answer)
CATS_MAX = 24
#: Portal redirect / activation links (fetching one counts as a click, so never fetch): neither registry page templates nor
#: redirect targets may contain these path segments
CLICK_RE = re.compile(r"(?i)/(?:shop/deal|click|redirect|out|go|visit|track|r)/")
PCT_RE = re.compile(r"(?i)(\d+(?:\.\d+)?)\s*%")
AMOUNT_RE = re.compile(r"\$\s*(\d+(?:\.\d+)?)")
UPTO_RE = re.compile(r"(?i)\bup\s*to\b")
NEW_USER_RE = re.compile(r"(?i)\bnew (?:members?|customers?|users?) only\b|\bfirst[- ]time (?:members?|customers?|shoppers?)\b"
                         r"|\bfirst (?:purchase|order) only\b|新用户专享|新会员专享|仅限新用户")
URL_IN_TEXT_RE = re.compile(r"(?i)https?://\S+|www\.\S+")
BOOST_RE = re.compile(r"(?i)\bCBB\b|\bboost")  # GCR's "% cash back for : CBB - ..." is a boost note, not an excluded category
EXCL_RE = re.compile(r"(?i)not (?:available|eligible)|excluded|exclusions|does not earn|do not earn|no cash back")


class ReadError(RuntimeError):
    """Page read failed (unreachable / timeout / HTTP 403 / cross-host redirect / oversized)."""


class _Gone(Exception):
    """Same-site redirect to a "not found" page (/404, /not-found): merchant not on the portal."""


#: Same-site redirect to a "not found" page: don't follow (Rakuten.com redirects to http, which the https rule would reject
#: anyway); treat as 404
NOT_FOUND_PATH_RE = re.compile(r"(?i)^/(?:404|not-?found|page-?not-?found)(?:[/.?]|$)")


@dataclass
class Merchant:
    """The merchant being queried: domain (walmart.ca), plain name, country, aliases from the question (incl. domain without TLD)."""
    domain: str
    name: str
    country: str
    aliases: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return self.domain.split(".")[0]

    def names(self) -> list[str]:
        """Names that identify this merchant on a page (lowercase, alphanumerics only): aliases + domain + domain without TLD."""
        return [n for n in dict.fromkeys(_key(x) for x in (*self.aliases, self.domain, self.label)) if n]


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9一-鿿]+", "", (s or "").lower())


def lines_of(page: str) -> list[str]:
    """Page -> text lines (scripts / styles removed, line breaks at tags, unescaped, blank lines dropped)."""
    body = re.sub(r"(?is)<script\b.*?</script>|<style\b.*?</style>|<noscript\b.*?</noscript>|<!--.*?-->", "\n", page or "")
    body = re.sub(r"<[^>]+>", "\n", body)
    out = []
    for ln in H.unescape(body).split("\n"):
        t = " ".join(ln.split())
        if t:
            out.append(t)
    return out


def title_of(page: str) -> str:
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", page or "")
    return " ".join(H.unescape(m.group(1)).split()) if m else ""


def meta_desc(page: str) -> str:
    """Page meta description; quotes pair with the opening quote type (an apostrophe like "Macy's" inside double quotes is
    not the end); name / content attributes in either order."""
    for tag in re.findall(r"(?is)<meta\b[^>]*>", page or ""):
        if not re.search(r"""(?i)\bname\s*=\s*(["'])description\1""", tag):
            continue
        m = re.search(r"""(?is)\bcontent\s*=\s*(["'])(.*?)\1""", tag)
        if m:
            return " ".join(H.unescape(m.group(2)).split())
    return ""


def _num(s: str) -> float:
    return float(s)


def rate_of(text: str) -> dict | None:
    """Rate text -> {"text", "pct" or "amount", "upto"}; unrecognised -> None. "No Cash Back" / 0% are treated as no reward by
    the caller."""
    t = " ".join((text or "").split())
    m = PCT_RE.search(t)
    if m:
        return {"text": t, "pct": _num(m.group(1)), "upto": bool(UPTO_RE.search(t))}
    m = AMOUNT_RE.search(t)
    if m:
        return {"text": t, "amount": _num(m.group(1)), "upto": bool(UPTO_RE.search(t))}
    return None


def _clean(text: str, cap: int = TEXT_CAP) -> str:
    """Condition text: links removed, spaces around slashes ("Movies/Music" would look like a path to the plain-language
    gate), cut at a word boundary."""
    t = URL_IN_TEXT_RE.sub("", " ".join((text or "").split()))
    t = re.sub(r"\s*/\s*", " / ", t).strip(" ;,")
    if len(t) <= cap:
        return t
    cut = t[:cap]
    sp = max(cut.rfind(" "), cut.rfind(","), cut.rfind(";"))
    return (cut[:sp] if sp > cap // 2 else cut).rstrip(" ,;") + " …"


def reading(state: str, **kw) -> dict:
    out = {"state": state, "rate": None, "was": None, "cats": [], "excluded": "", "conditions": "", "new_user": None,
           "store": "", "why": "", "quotes": []}
    out.update(kw)
    return out


def _mentions(lines: list[str], m: Merchant) -> bool:
    """Do these page lines contain the merchant name: aliases / domain / domain without TLD matched as **whole words** (no
    adjacent letters or digits: querying mart.ca must not match Walmart);
    or the whole text, alphanumerics only, equals a name ("Best Buy" = bestbuy)."""
    text = " ".join(lines).lower()
    # the other country's domain is present but this one isn't (GCR redirecting to a page titled "Amazon.com"): never match
    # by the TLD-less name
    sib = {d.lower() for d in re.findall(rf"(?<![a-z0-9.-]){re.escape(m.label.lower())}\.[a-z]{{2,}}(?:\.[a-z]{{2,}})?(?![a-z0-9-])", text)}
    if sib - {m.domain.lower()} and m.domain.lower() not in sib:
        return False
    names = [x.lower() for x in (*m.aliases, m.domain, m.label) if x]
    if any(re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", text) for n in names):
        return True
    keys = set(m.names())
    return any(_key(ln) in keys for ln in lines)


def _new_user(lines: list[str]) -> bool | None:
    return True if any(NEW_USER_RE.search(x) for x in lines) else None


def _pairs(lines: list[str], skip: tuple[str, ...] = ()) -> list[dict]:
    """Alternating "category / rate" table -> [{"name", "text", "pct" or "amount"}]; stops at the first unpaired item."""
    out, i = [], 0
    while i + 1 < len(lines) and len(out) < CATS_MAX:
        if lines[i] in skip:
            i += 1
            continue
        r = rate_of(lines[i + 1]) if re.fullmatch(r"(?i)(?:up to\s*)?\$?\d+(?:\.\d+)?%?", lines[i + 1]) else None
        if r is None or rate_of(lines[i]) is not None:
            break
        out.append({"name": _clean(lines[i], 60), **r})
        i += 2
    return out


# ---------------------------------------------------------------- per-portal parsers (pure functions; tests feed real page fixtures; `why` is owner-facing Chinese)

def parse_rakuten_ca(page: str, m: Merchant, url: str = "") -> dict:
    """Rakuten.ca merchant page: the main rate is in the block before the first "See all coupons" (up to "Shop Now", back to
    the share buttons / privacy notice);
    boosts read "was 1%, now" + "up to" + "10% Cash Back". The per-category table runs from "<merchant> Categories" to
    "Average Days to Report"."""
    ls = lines_of(page)
    try:
        j = ls.index("See all coupons")
    except ValueError:
        return reading("failed", why="页面上没认出费率那段")
    k = j - 1
    if k >= 0 and ls[k] == "Shop Now":
        k -= 1
    blk = []
    while k >= 0 and len(blk) < 4 and ls[k] not in ("Tweet", "Share", ".", "Privacy Policy", "Shop Without Adding"):
        blk.insert(0, ls[k])
        k -= 1
    text = " ".join(blk)
    hero = re.search(r"(?i)(?:was\s+(\$?\d+(?:\.\d+)?%?),\s*now\s+)?((?:up to\s+)?\$?\d+(?:\.\d+)?%?\s*Cash Back)", text)
    tail = ls[j + 1:j + 40]
    try:
        c0 = next(i for i, x in enumerate(tail) if x.endswith(" Categories"))
    except StopIteration:
        c0 = None
    store = tail[c0][: -len(" Categories")] if c0 is not None else (tail[0] if tail else "")
    if not _mentions([store] + tail[:2], m):
        return reading("failed", why=f"页面上的商家名「{store[:30]}」认不出是 {m.domain}")
    if re.search(r"(?i)\bno cash back\b", text) and not hero:
        return reading("none", store=store, why="页面写 No Cash Back")
    if not hero:
        return reading("failed", store=store, why="页面上没认出费率那段")
    rate = rate_of(hero.group(2))
    was = rate_of(f"was {hero.group(1)}") if hero.group(1) else None
    cond, cats = "", []
    try:
        s = ls.index("Special Conditions", j)
        cond = ls[s + 1] if s + 1 < len(ls) else ""
    except ValueError:
        pass
    try:
        c = next(i for i in range(j, min(len(ls), j + 80)) if ls[i].endswith(" Categories") and _mentions([ls[i]], m))
        end = next((i for i in range(c + 1, min(len(ls), c + 2 + CATS_MAX * 2)) if ls[i].startswith("Average Days")), None)
        cats = _pairs(ls[c + 1:end] if end else ls[c + 1:c + 1 + CATS_MAX * 2])
    except StopIteration:
        pass
    if rate and rate.get("pct") == 0 and not cats:
        return reading("none", store=store, why="页面写 0%")
    return reading("ok", rate=rate, was=was, cats=cats, excluded=_excluded_sentence(cond), conditions=_clean(cond),
                   new_user=_new_user([text, cond]), store=store)


def _excluded_sentence(cond: str) -> str:
    """The condition sentence saying what earns nothing ("Cash Back is not available on ...", "Not eligible for ..."), or empty."""
    return _clean(" ".join(x for x in re.split(r"(?<=[.;])\s+", cond or "") if EXCL_RE.search(x)))


def parse_rakuten_us(page: str, m: Merchant, url: str = "") -> dict:
    """Rakuten.com merchant page: title "<merchant> Coupons, Promo Codes & <rate> - month year | Rakuten" (rate = No Cash Back /
    [Up to] X% /
    $X Cash Back); the line or two after "Here's how much you'll earn" is the main rate (with boosts, a "was X%" line first)."""
    t = title_of(page)
    ls = lines_of(page)
    tm = re.match(r"(?i)(.+?) Coupons, Promo Codes & (.+?) - [A-Za-z]+ \d{4} \| Rakuten", t)
    if not tm:
        return reading("failed", why="页面标题认不出商家和费率")
    store = tm.group(1).strip()
    if not _mentions([store], m):
        return reading("failed", store=store, why=f"页面上的商家名「{store[:30]}」认不出是 {m.domain}")
    head = tm.group(2)
    t_none = bool(re.search(r"(?i)\bno cash back\b", head))
    # the body's main-rate block (after "Here's how much you'll earn") wins; the title is only a fallback; one saying no reward
    # and the other a rate = not read (never pick one)
    body, b_none, was = None, False, None
    try:
        i = ls.index("Here's how much you'll earn")
        for x in ls[i + 1:i + 3]:
            if re.match(r"(?i)was\s", x):
                was = rate_of(x)
            elif re.search(r"(?i)\bno cash back\b", x):
                b_none = True
                break
            elif re.search(r"(?i)cash back", x) and rate_of(x):
                body = rate_of(x)
                break
    except ValueError:
        pass
    rate = body or (None if t_none else rate_of(head))
    if (t_none and body is not None) or (b_none and rate_of(head) is not None and not t_none):
        return reading("failed", store=store, why="页面标题和正文的费率对不上")
    if t_none or b_none:
        return reading("none", store=store, why="页面写 No Cash Back")
    if rate is None:
        return reading("failed", store=store, why="页面上没认出费率")
    if rate.get("pct") == 0 or rate.get("amount") == 0:
        return reading("none", store=store, why="页面写 0%")
    return reading("ok", rate=rate, was=was, store=store, new_user=_new_user([head]))


def has_domain(text: str, domain: str) -> bool:
    """text contains this domain (whole token: walmart.ca must not match as a prefix of walmart.com, nor x.co of x.com)."""
    return bool(re.search(rf"(?i)(?<![\w.-]){re.escape(domain)}(?![\w-])", text or ""))


def parse_c1s(page: str, m: Merchant, url: str = "") -> dict:
    """Capital One Shopping merchant page: "Get (up to) X% back on purchases when you shop on <merchant>." + "*exclusions apply:
    ..." +
    the "Rewards By Categories" table; page present without that sentence = no reward. Pages are per domain (/s/walmart.ca/
    and /s/walmart.com/ differ):
    if the final URL contains /s/<domain>/ only that counts (a walmart.com URL mentioning walmart.ca elsewhere is not the
    Canadian page);
    only without it is the body checked for the domain. A rewards block (Rewards Offers / Rewards By Categories) without a
    recognisable sentence = not read, never cached as no reward."""
    ls = lines_of(page)
    title = title_of(page)
    store = title.split(" Promo Codes")[0].strip()
    if " Promo Codes" not in title or not _mentions([store], m):
        # right URL but not a merchant page (captcha / generic error pages also return 200): never cache as "no reward"
        return reading("failed", store=store, why="页面不像这家的商家页")
    um = re.search(r"/s/([^/]+)/", unquote(urlparse(url).path or ""))
    ok = um.group(1).lower() == m.domain if um else has_domain(" ".join(ls), m.domain)
    if not ok:
        return reading("failed", store=store, why=f"页面不是 {m.domain} 的(可能被跳到别的国家站)")
    got = next((x for x in ls if re.match(r"(?i)get (?:up to )?\d+(?:\.\d+)?% back on purchases when you shop on ", x)), "")
    if not got:
        if "Rewards Offers" in ls or "Rewards By Categories" in ls:
            return reading("failed", store=store, why="页面有返利区但没认出费率")
        return reading("none", store=store, why="页面上没有返利这一项")
    rate = rate_of(got)
    excl = next((x for x in ls if x.lower().startswith("*exclusions apply")), "")
    cats = []
    try:
        i = ls.index("Rewards By Categories")
        cats = _pairs(ls[i + 1:i + 1 + CATS_MAX * 4], skip=("Category", "Rewards"))
    except ValueError:
        pass
    return reading("ok", rate=rate, cats=cats, excluded=_clean(excl.lstrip("*").split(":", 1)[-1]) if excl else "",
                   conditions=_clean(excl.lstrip("*")), new_user=_new_user([got, excl]), store=store)


def parse_gcr(page: str, m: Merchant, url: str = "") -> dict:
    """Great Canadian Rebates details page: "Cash Back Rebate from GCR:" followed by [Up to] X%; "Conditions :" lists "X% cash
    back for : <category>" per line;
    a blank number ("% cash back for : Groceries...") = no reward. Unknown merchants get a generic page (no merchant name in
    the title) = not listed."""
    t = title_of(page)
    ls = lines_of(page)
    store = re.sub(r"(?i)\s*\d{4} Cash Back Rebates Canada\s*$", "", t).strip()
    if not store:
        return reading("notfound", why="门户上没有这家的详情页")
    if not _mentions([store], m):
        return reading("failed", store=store, why=f"页面上的商家名「{store[:30]}」认不出是 {m.domain}")
    try:
        i = ls.index("Cash Back Rebate from GCR:")
    except ValueError:
        return reading("failed", store=store, why="页面上没认出费率那段")
    rate = rate_of(" ".join(ls[i + 1:i + 3]).split("★")[0])
    conds, excl, cats = [], [], []
    try:
        c = ls.index("Conditions :", i)
        for x in ls[c + 1:c + 20]:
            if re.match(r"(?i)^(shipping|rebate currency|description)\b", x):
                break
            conds.append(x)
            cm = re.match(r"(?i)^(\d+(?:\.\d+)?)?\s*% cash back for\s*:\s*(.+)$", x)
            if cm and cm.group(1) is None:
                if not BOOST_RE.search(cm.group(2)):
                    excl.append(cm.group(2))
            elif cm:
                cats.append({"name": _clean(cm.group(2), 60), "text": f"{cm.group(1)}%", "pct": _num(cm.group(1)), "upto": False})
    except ValueError:
        pass
    joined = " ".join(conds)
    if rate is None:  # rate block unrecognised = not read (never cache as no reward)
        return reading("failed", store=store, why="页面上没认出费率")
    if (rate.get("pct") == 0 or rate.get("amount") == 0) and not any((c.get("pct") or 0) > 0 for c in cats):
        # "0.0%" + "Cash back not available at Amazon" = no reward; a 0 main rate with positive category rates must not be
        # recorded as no reward for the whole merchant
        return reading("none", store=store, conditions=_clean(joined), why="页面写不返(0%)")
    if rate.get("pct") == 0:
        rate = {"text": f"{rate['text']}(条件里部分品类有返利)", "pct": max(c["pct"] for c in cats), "upto": True}
    return reading("ok", rate=rate, cats=cats[:CATS_MAX], excluded=_clean("; ".join(excl)), conditions=_clean(joined),
                   new_user=_new_user(conds), store=store)


def parse_cashbackmonitor(page: str, m: Merchant, url: str = "") -> dict:
    """cashbackmonitor merchant page: the meta description "... by Cash Back Monitor: Top Cashback(2% (9%*)), Mr. Rebates(2%), ..."
    lists the top-paying
    portals (* = highest for some categories); only % / $ values count, not miles / points. No merchant name in the title =
    not this merchant."""
    t, d = title_of(page), meta_desc(page)
    store = re.sub(r"(?i)\s+Cashback\b.*$", "", t).strip()
    if not store or not _mentions([store], m):
        return reading("failed", store=store, why="页面标题认不出是这家")
    body = d.split(":", 1)[1] if ":" in d else ""
    quotes = []
    for qm in re.finditer(r"\s*([^,()]+?)\((.*?\)?)\)(?=,|\s*\.\.\.|$)", body):
        name, raw = qm.group(1).strip(), qm.group(2).strip()
        pcts = [(float(x.group(1)), "*" in raw[x.end():x.end() + 2]) for x in re.finditer(r"(\d+(?:\.\d+)?)%", raw)]
        if not pcts:
            am = AMOUNT_RE.search(raw)  # fixed amounts ("$5") are listed too; $0 doesn't count (never drop the whole entry)
            if am and float(am.group(1)) > 0:
                quotes.append({"portal": name, "text": raw, "amount": float(am.group(1))})
            continue
        base = next((p for p, star in pcts if not star), None)
        top = max(p for p, _ in pcts)
        quotes.append({"portal": name, "text": raw, "pct": base if base is not None else top, "top_pct": top})
    if not body.strip():
        return reading("failed", store=store, why="页面说明读不到")  # never cache as "no cash back listed"
    if not quotes:
        return reading("none", store=store, why="页面说明里没列现金返利")
    return reading("ok", quotes=quotes, store=store)


PARSERS = {"rakuten_ca": parse_rakuten_ca, "rakuten_us": parse_rakuten_us, "c1s": parse_c1s, "gcr": parse_gcr,
           "cashbackmonitor": parse_cashbackmonitor}


# ---------------------------------------------------------------- fetching

def redirect_verdict(host: str, newurl: str) -> str:
    """Redirect handling: follow = follow it (same-site https, not a click / activation link); gone = same-site redirect to a
    "not found" page (Rakuten.com
    302s unknown merchants to http://www.rakuten.com/404), not followed and treated as not listed; otherwise -> the rejection
    reason (never follow to another site / http / activation link)."""
    u = urlparse(newurl)
    path = unquote(u.path or "")  # portals act on the decoded path: "%2Fshop%2Fdeal%2F" is an activation link too
    if u.hostname == host and NOT_FOUND_PATH_RE.match(path):
        return "gone"
    if u.scheme != "https" or u.hostname != host or CLICK_RE.search(path + "/"):
        return f"redirected elsewhere ({u.scheme}://{u.hostname}{path[:40]}), rejected"
    return "follow"


def fetch_real(url: str, *, ua: str, max_kb: int = 2048, timeout: float = 12, clock=time.monotonic) -> tuple[int, bytes, str]:
    """Read-only GET -> (HTTP status, body, final URL). https only, redirects only within the same host, redirect targets may
    not be click / activation links,
    no cookies (the default opener stores none), <= max_kb; the whole page (incl. redirects) <= timeout seconds (socket
    timeouts only cover single reads, so a slow-drip server could hold the thread forever).
    Redirect response bodies are not read (urllib would read them fully before redirecting, unbounded). 404 / 410 return the
    status (empty body);
    other HTTP errors / unreachable / timeout -> ReadError."""
    host = urlparse(url).hostname
    if urlparse(url).scheme != "https" or not host or CLICK_RE.search(unquote(urlparse(url).path) + "/"):
        raise ReadError("not an allowed merchant page URL")

    class _Same(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            v = redirect_verdict(host, newurl)
            if v == "gone":
                raise _Gone()
            if v != "follow":
                raise ReadError(v)
            fp.close()  # never read redirect bodies: after closing, urllib's fp.read() gets nothing
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    socks: list = []

    class _Conn(http.client.HTTPSConnection):
        def connect(self):
            super().connect()
            socks.append(self.sock)  # the watchdog closes it at the deadline (including connections opened for each redirect)

    class _Https(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_Conn, req, context=getattr(self, "_context", None))

    def _kill() -> None:
        expired.append(True)
        for s in list(socks):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    # Whole-page hard deadline: socket timeouts only cover single sends / receives, and a server slowly sending headers (with
    # the timer reset on every redirect) could hold the thread -
    # a watchdog closes the connection at the deadline, so a read stuck at any step fails immediately
    expired: list = []
    dog = threading.Timer(timeout, _kill)
    dog.daemon = True
    op = urllib.request.build_opener(_Https, _Same)
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "text/html, */*", "Accept-Language": "en-CA,en;q=0.9"})
    cap, deadline = max_kb * 1024, clock() + timeout
    dog.start()
    try:
        with op.open(req, timeout=timeout) as r:
            final = r.geturl() if hasattr(r, "geturl") else url
            status = int(getattr(r, "status", None) or r.getcode() or 0)
            want = r.headers.get("Content-Length") if not r.headers.get("Content-Encoding") else None
            chunks, n = [], 0
            while n <= cap:
                b = r.read(65536)
                if not b:
                    break
                chunks.append(b)
                n += len(b)
                if clock() > deadline:
                    raise ReadError(f"page read exceeded {timeout:g} s (timed out)")
            data = b"".join(chunks)
    except _Gone:
        return 404, b"", url
    except urllib.error.HTTPError as e:
        if e.code in GONE:
            return e.code, b"", url
        raise ReadError(f"HTTP {e.code}") from None
    except ReadError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as e:
        if expired:
            raise ReadError(f"page read exceeded {timeout:g} s (timed out)") from None
        raise ReadError(f"{type(e).__name__}: {str(e)[:100]}") from None
    finally:
        dog.cancel()
    if expired:
        raise ReadError(f"page read exceeded {timeout:g} s (timed out)")
    if len(data) > cap:
        raise ReadError(f"page exceeds {max_kb} KB")
    if status != 200:  # only 200 counts (204 / 206 etc. are not a full page)
        raise ReadError(f"HTTP {status}")
    if want and want.isdigit() and int(want) != len(data):  # body incomplete: never rank / cache rates from a truncated page
        raise ReadError(f"page incomplete ({len(data)}/{want} bytes)")
    return 200, data, final or url


# ---------------------------------------------------------------- cache (NAS gideon DB table deals_portal_rate, migration 0027)

@dataclass
class Cache:
    pg: BD.Pg
    schema: str = "gideon"

    def fresh(self, merchant: str, portals: list[str], since: datetime, until: datetime | None = None) -> dict[str, dict]:
        """Latest row for this merchant on these portals within [since, until] (ok / none / notfound only) -> {portal id: row}.
        until = now + a few minutes:
        rows written "in the future" during a clock rollback must not keep overriding later readings."""
        if not portals:
            return {}
        s = self.schema
        until = until or (datetime.now(timezone.utc) + timedelta(minutes=5))
        sql = (f"SELECT coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb) FROM (SELECT DISTINCT ON (portal) id, portal, merchant, "
               f"country, url, state, reading, fetched_at FROM {s}.deals_portal_rate WHERE merchant = {lit(merchant)} "
               f"AND portal IN ({', '.join(lit(p) for p in portals)}) AND state IN ({', '.join(lit(x) for x in CACHED_STATES)}) "
               f"AND fetched_at >= {lit(since.astimezone(timezone.utc).isoformat())}::timestamptz "
               f"AND fetched_at <= {lit(until.astimezone(timezone.utc).isoformat())}::timestamptz "
               f"ORDER BY portal, fetched_at DESC, id DESC) x;")
        rows = json.loads(self.pg.run(sql) or "[]")
        return {r["portal"]: r for r in rows if isinstance(r, dict)}

    def save(self, rows: list[dict]) -> int:
        """Append this live read's readings (failed ones not stored) -> number of rows written (RETURNING row count)."""
        rows = [r for r in rows if r.get("state") in CACHED_STATES]
        if not rows:
            return 0
        s = self.schema
        vals = ", ".join(
            f"({lit(r['portal'])}, {lit(r['merchant'])}, {lit(r['country'])}, {lit(r.get('url') or '')}, {lit(r['state'])}, "
            f"{lit(json.dumps(r.get('reading') or {}, ensure_ascii=False))}::jsonb, {lit(r['fetched_at'])}::timestamptz)"
            for r in rows)
        out = self.pg.run(f"WITH x AS (INSERT INTO {s}.deals_portal_rate (portal, merchant, country, url, state, reading, fetched_at) "
                          f"VALUES {vals} RETURNING id) SELECT count(*) FROM x;")
        try:
            return int((out or "0").strip() or 0)
        except ValueError:
            return 0


def fresh_since(now: datetime, minutes: int) -> datetime:
    return now - timedelta(minutes=minutes)


def warn(msg: str) -> None:
    print(f"deals.portals: {msg}", file=sys.stderr)
