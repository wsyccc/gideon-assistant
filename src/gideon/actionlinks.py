# -*- coding: utf-8 -*-
"""Action links in notifications ("links you need to click"). Requirement: if a notification refers to a link, include it.

Code extracts links from the source mail / message (HTML <a href> + bare URLs in plain text); all rules are code:
- tracking redirects are unwrapped to the real URL (`unwrap`): path style such as awstrack.me `/L0/<urlencoded>`, and
  query style such as Google / Outlook safelinks / Facebook;
- dropped: mailto / tel / non-http, unsubscribe / subscription preferences / view in browser, image-only logo links,
  social-network home pages, privacy / terms;
- `action`: the anchor text looks like something to do (sign up / pay / form / view details …);
- `private`: credential-bearing personal links (token / signature / email params, invoice-like paths + long random
  strings) → sent to Alex only, ⛔ never to a group.
`attach` hooks links into the model summary: model links are kept only if present in the source (compared after
unwrapping; invented / corrupted ones dropped); a to-do that needs a click gets the URL appended; other action links
go into the "links" section. Used by gmail-watch; Klasso / exs-watch integration is described in their feature cards.
Chinese word lists in the regexes match Chinese anchor / to-do text, and the "(个人链接…)" (personal link) placeholders are
family-facing; both are Chinese by design.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urlsplit

MAX_LINKS = 3                 # max entries in the "links" section (action links first)
MAX_URL = 600                 # longer ones (usually an unresolved tracking string) are not sent

#: Query-style redirects: only on these redirect hosts (plus google.com/url), and only if the param value is an
#: http(s) URL; ⛔ never by path alone (/r, /out) — on ordinary sites those are real pages
_REDIRECT_HOST = re.compile(r"(^|\.)(safelinks\.protection\.outlook\.com|l\.facebook\.com|lm\.facebook\.com|l\.instagram\.com|"
                            r"t\.co|out\.reddit\.com|clicks?\.|click\.|track\.|tracking\.|links?\.|lnk\.|redirect\.|r\.)", re.I)
_REDIRECT_KEYS = ("url", "u", "q", "target", "dest", "destination", "redirect", "redirect_url", "redirect_uri", "link", "to")
_L0 = re.compile(r"^/L\d+/(https?(?::|%3A)[^/]+)", re.I)                # awstrack.me: /L0/https:%2F%2Fwww.x.com%2Fgo/1/<id>/<sig>; only at the start of the path

_SKIP_TEXT = re.compile(r"unsubscribe|opt[\s-]?out|manage (your )?(email |subscription|preference)|email preferences|update (your )?preferences|"
                        r"view (this )?(email |message )?(in|on) (a |your )?(web )?browser|view online version|"
                        r"privacy( policy)?|terms (of|and)|退订|取消订阅|订阅设置|隐私|在浏览器", re.I)
_SKIP_URL = re.compile(r"unsubscribe|optout|opt-out|/preferences|email-preferences|manage[-_]?subscription|privacy|/terms", re.I)
_SOCIAL = re.compile(r"(^|\.)(facebook\.com|instagram\.com|twitter\.com|x\.com|linkedin\.com|youtube\.com|tiktok\.com|pinterest\.com)$", re.I)
_SOCIAL_TEXT = re.compile(r"^(facebook|instagram|twitter|x|linkedin|youtube|tiktok|pinterest|follow us.*|like us.*)?$", re.I)

#: anchor text that looks like an action
ACTION_WORDS = re.compile(r"\b(sign[\s-]?up|regist|rsvp|enrol|apply|book|reserve|pay|checkout|donat|order|purchase|buy|tickets?\b|"
                          r"forms?\b|survey|consent|permission|submit|complete|confirm|accept|join|attend|"
                          r"view|details?\b|read more|learn more|more info|click here|open|access|log ?in|sign ?in|download|schedule)|"
                          r"报名|登记|注册|付款|缴费|支付|捐|订|购|表|问卷|同意书|确认|提交|预约|查看|详情|了解|点击|登录|下载|加入", re.I)

#: personal credentials: parameter names / invoice paths
_PRIVATE_KEYS = re.compile(r"^(token|access_?token|auth|authtoken|key|apikey|api_key|sig|signature|session|sid|otp|code|hash|"
                           r"invite|invitation|ticket|secret|jwt|login_?token|magic|email|e|user(id)?|uid)$", re.I)
_PAY_PATH = re.compile(r"invoice|/pay|payment|checkout|billing|receipt|statement|/bill", re.I)
_RANDOM = re.compile(r"[A-Za-z0-9_-]{16,}")
_EMAIL = re.compile(r"[\w.+-]+(@|%40)[\w-]+\.[\w.-]+")


@dataclass(frozen=True)
class Link:
    text: str
    url: str
    action: bool = False
    private: bool = False


def _is_http(u: str) -> bool:
    return bool(re.match(r"https?://[^\s/]+\.[^\s/]+", u or "", re.I))


def unwrap(url: str, depth: int = 3) -> str:
    """Tracking redirect → real URL (up to depth levels); unrecognized / malformed (urlsplit raises ValueError) → as-is,
    ⛔ never raises (one bad href would block the whole run)."""
    u = (url or "").strip()
    try:
        return _unwrap(u, depth)
    except ValueError:
        return u


def _unwrap(u: str, depth: int) -> str:
    for _ in range(depth):
        m = _L0.search(urlsplit(u).path)
        if m:
            nxt = unquote(m.group(1))
            if _is_http(nxt):
                u = nxt
                continue
        p = urlsplit(u)
        host = (p.hostname or "").lower()
        if _REDIRECT_HOST.search(host) or ((host == "google.com" or host.endswith(".google.com")) and p.path == "/url"):
            nxt = next((v for k, v in parse_qsl(p.query) if k.lower() in _REDIRECT_KEYS and _is_http(v)), "")
            if nxt:
                u = nxt
                continue
        break
    return u


def _norm(u: str) -> str:
    """For comparison: lowercase scheme + host only, drop a trailing / on an empty path; path and query case matter
    (different signups / invoices ⛔ must not merge)."""
    try:
        p = urlsplit(u)
    except ValueError:
        return u
    path = p.path if p.path not in ("", "/") else ""
    return f"{p.scheme.lower()}://{p.netloc.lower()}{path}" + (f"?{p.query}" if p.query else "") + (f"#{p.fragment}" if p.fragment else "")


def is_private(url: str) -> bool:
    """A credential-bearing link (usable by whoever has it): token / signature / session / email params, or an invoice-like path with a long random string."""
    try:
        p = urlsplit(url)
    except ValueError:
        return True                                              # unparsable → treat as private: better kept out of groups
    if p.username or p.password:                                 # https://user:pw@host
        return True
    frag = p.fragment.split("?", 1)[-1]                         # #access_token=… / SPA route #/login?sig=… are credentials too
    q = parse_qsl(p.query, keep_blank_values=True) + parse_qsl(frag, keep_blank_values=True)
    if any(_PRIVATE_KEYS.match(k) and v for k, v in q) or any(_EMAIL.search(x or "") for x in (p.query, p.path, p.fragment)):
        return True
    return bool(_PAY_PATH.search(p.path or "")) and bool(_RANDOM.search(f"{p.path}?{p.query}#{p.fragment}"))


def _keep(text: str, url: str, img_only: bool) -> bool:
    if not _is_http(url) or len(url) > MAX_URL:
        return False
    if _SKIP_TEXT.search(text) or _SKIP_URL.search(url):
        return False
    if img_only and not text:                                   # wraps only an image (logo / banner)
        return False
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    return not (_SOCIAL.search(host) and _SOCIAL_TEXT.match(text.strip()))


_MD = re.compile(r"[\[\]()<>*_`|#~]")


def clean_text(text: str) -> str:
    """Before anchor text enters Feishu Markdown: strip URLs and Markdown syntax (anchor text could smuggle another
    clickable link past the URL check)."""
    t = re.sub(r"(?:https?|ftp)://\S+|www\.\S+", " ", text or "")
    return " ".join(_MD.sub(" ", t).split())[:120]


def make(text: str, href: str, img_only: bool = False) -> Link | None:
    text = clean_text(text)
    url = unwrap(href)
    if not _keep(text, url, img_only) or _SKIP_URL.search(href or ""):
        return None
    return Link(text, url, bool(text and ACTION_WORDS.search(text)), is_private(url))


class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[tuple[str, str, bool]] = []
        self.cur: list | None = None                            # [href, text fragments, has image]
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif tag == "a":
            self.cur = [a.get("href") or "", [], False]
        elif tag == "img" and self.cur is not None:
            self.cur[2] = True
            if (a.get("alt") or "").strip():                    # image buttons (alt="Register now") count as text; logo alts are usually org names, told apart by ACTION_WORDS
                self.cur[1].append(a["alt"])

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self.skip:
            self.skip -= 1
        elif tag == "a" and self.cur is not None:
            href, parts, img = self.cur
            self.out.append((href, "".join(parts), img and not "".join(parts).strip()))
            self.cur = None

    def handle_data(self, data):
        if self.cur is not None and not self.skip:
            self.cur[1].append(data)


_BARE = re.compile(r"https?://[^\s<>\"'\[\]{}\u3000-\u9fff\uff00-\uffef]+", re.I)   # ASCII parentheses are part of URLs (reset(v2)?sig=…); CJK / full-width chars are not
_TAIL = ".,;:!?"


def _trim(u: str) -> str:
    """Strip trailing punctuation and an unmatched closing parenthesis from a bare URL ("(see https://x.org/a)")."""
    u = u.rstrip(_TAIL)
    while u.endswith(")") and u.count("(") < u.count(")"):
        u = u[:-1].rstrip(_TAIL)
    return u


def bare_urls(text: str) -> list[str]:
    return [_trim(u) for u in _BARE.findall(text or "")]


def _context(plain: str, u: str) -> str:
    """The "anchor text" of a bare URL in plain text = the words before it on the same line ("Pay here: https://…" →
    Pay here), so actions can be recognized and matched with to-dos."""
    i = plain.find(u)
    line = plain[:i].rsplit("\n", 1)[-1] if i >= 0 else ""
    return line.strip(" :\uff1a-\u2014>\u2192")[-60:]


def collect(html: str = "", plain: str = "") -> list[Link]:
    """All sendable links in the source (in order, deduped by real URL, keeping the copy that has text)."""
    p = _Anchors()
    try:
        p.feed(html or "")
    except (AssertionError, ValueError):                         # malformed HTML: extract what we can
        pass
    raw = [(t, h, img) for h, t, img in p.out]
    raw += [(_context(plain, u), u, False) for u in bare_urls(plain)]
    out: dict[str, Link] = {}
    for text, href, img in raw:
        ln = make(text, href, img)
        if ln is None:
            continue
        k = _norm(ln.url)
        old = out.get(k)
        if old is None or (not old.text and ln.text):
            out[k] = Link(ln.text or (old.text if old else ""), ln.url, ln.action or bool(old and old.action), ln.private)
    return list(out.values())


# ------------------------------------------------------------------ attach to the summary

_CLICKY = re.compile(r"点|click|链接|link|网址|网站|网页|online|线上|在线|邮件里|邮件中|原邮件", re.I)
_VERBS = {  # Chinese verbs in to-dos → English words in anchor text (for matching)
    "报名": ("sign", "regist", "rsvp", "enrol"), "登记": ("sign", "regist"), "注册": ("regist", "sign"),
    "付款": ("pay", "checkout"), "缴费": ("pay", "fee"), "支付": ("pay",), "捐": ("donat", "give"),
    "表": ("form", "survey"), "问卷": ("survey", "form"), "同意书": ("consent", "permission", "form"),
    "预约": ("book", "reserve", "schedule"), "订": ("order", "book"), "购": ("order", "buy", "purchase", "ticket"),
    "查看": ("view", "detail", "read"), "详情": ("detail", "view", "more"), "确认": ("confirm", "accept"), "登录": ("log", "sign in"),
}
_MAIL_REF = re.compile(r"(在)?(原)?邮件(里|中|内)的?")


def _score(item: str, ln: Link) -> int:
    low, t = item.lower(), ln.text.lower()
    if not t:
        return 0
    words = {w for w in re.findall(r"[a-z][a-z-]{2,}", t) if w not in ("for", "the", "and", "our", "your", "here", "you", "with")}
    s = sum(2 for w in words if w in low)
    s += sum(1 for zh, ens in _VERBS.items() if zh in item and any(e in t for e in ens))
    return s


def _best(item: str, links: list[Link]) -> Link | None:
    scored = sorted(((_score(item, ln), i, ln) for i, ln in enumerate(links)), key=lambda x: (-x[0], x[1]))
    if scored and scored[0][0] > 0:
        top = {_norm(x[2].url) for x in scored if x[0] == scored[0][0]}
        return scored[0][2] if len(top) == 1 else None           # tie between different URLs (two "Pay invoice" links): uncertain, ⛔ never pick the first
    acts = [ln for ln in links if ln.action]
    if len(acts) == 1 and _CLICKY.search(item):                  # exactly one action link and the to-do says to click a link → that one
        return acts[0]
    return None


def attach(s: dict, links: list[Link], *, allow_private: bool = True) -> tuple[dict, list[Link]]:
    """→ (fixed summary, private links not sent).
    s["links"] keeps only links present in the source (compared after unwrapping). For each to-do: URLs are
    unwrapped, ones not in the source removed, and a to-do that needs a click but has no URL gets the best match.
    s["_link_rows"] = [(text, url)] for the "links" section: model picks + action links, minus those already in to-dos,
    at most MAX_LINKS.
    allow_private=False (group push): credential links never enter the body — copies the model repeated in summary /
    key points / image captions are scrubbed too; all private action links in the source + private links named by
    the model / to-dos are returned to the caller, for Alex only."""
    by = {_norm(ln.url): ln for ln in links}
    ok = [ln for ln in links if allow_private or not ln.private]
    ok_keys = {_norm(ln.url) for ln in ok}
    held: dict[str, Link] = {} if allow_private else {_norm(ln.url): ln for ln in links if ln.private and ln.action}

    def resolve(u: str) -> Link | None:
        ln = by.get(_norm(unwrap(u)))
        if ln is not None and _norm(ln.url) not in ok_keys:
            held[_norm(ln.url)] = ln
            return None
        return ln

    used: set[str] = set()
    todo = []
    for item in [str(x) for x in (s.get("todo") or []) if str(x).strip()]:
        fixed, pulled = item, False
        for u in bare_urls(item):
            ln = resolve(u)
            pulled = pulled or (ln is None and _norm(unwrap(u)) in by)   # the named link is private (returned): ⛔ do not substitute a guessed public one
            fixed = fixed.replace(u, ln.url if ln else "").strip()
            if ln:
                used.add(_norm(ln.url))
        if not pulled and not _BARE.search(fixed) and (_CLICKY.search(fixed) or any(zh in fixed for zh in _VERBS)):
            ln = _best(fixed, links)                             # pick among all links (incl. private): a private pick that cannot be sent → returned to the caller, ⛔ no fallback to another
            if ln is not None and _norm(ln.url) in ok_keys:
                fixed = f"{_MAIL_REF.sub('', fixed).rstrip(':\uff1a ')} {ln.url}"
                used.add(_norm(ln.url))
            elif ln is not None:
                held[_norm(ln.url)] = ln
        todo.append(_spaced(fixed))
    rows: list[tuple[str, str]] = []
    picked = [resolve(str(u)) for u in (s.get("links") or []) if str(u).startswith("http")]
    for ln in [x for x in picked if x is not None] + [x for x in ok if x.action]:
        k = _norm(ln.url)
        if k in used or any(_norm(u) == k for _, u in rows):
            continue
        rows.append((ln.text, ln.url))
        if len(rows) >= MAX_LINKS:
            break
    out = {**s, "todo": todo, "links": [u for _, u in rows], "_link_rows": rows}
    if not allow_private:
        def scrub(v):
            if isinstance(v, str):
                for u2 in bare_urls(v):
                    ln = by.get(_norm(unwrap(u2)))
                    if (ln is not None and ln.private) or is_private(u2) or is_private(unwrap(u2)):   # a tracking URL that itself carries a signature counts too
                        if ln is not None:
                            held[_norm(ln.url)] = ln
                        v = v.replace(u2, "(个人链接,只发 Alex)")
                return v
            if isinstance(v, list):
                return [scrub(x) for x in v]
            if isinstance(v, dict):
                return {k: scrub(x) for k, x in v.items()}
            return v
        out = {k: (v if k.startswith("_") else scrub(v)) for k, v in out.items()}
    return out, list(held.values())


def mask_private(text: str) -> str:
    """Replace credential-bearing bare URLs in text with "(个人链接)" (personal link) before handing text to the model chain (which may
    fall back to the cloud); code re-adds the URL by anchor text."""
    def one(m):
        u = _trim(m.group(0))
        return m.group(0).replace(u, "(个人链接)") if is_private(u) or is_private(unwrap(u)) else m.group(0)
    return _BARE.sub(one, text or "")


def _spaced(text: str) -> str:
    """Pad URLs with spaces: the model often writes "登记:https://…。" (register: ...) with full-width punctuation touching the URL, which
    Feishu / Lark may absorb into the link or fail to linkify."""
    text = re.sub(r"(?<=[^\x00-\x7f])(https?://)", r" \1", text)      # only after CJK / full-width chars; ⛔ never split an embedded ?u=https://…
    text = re.sub(r"(https?://[^\s<>\"'()\[\]{}]*?)([\u3002\uff0c\uff1b\uff1a\uff01\uff1f\u3001\uff09\u3011\u300d]|$)",   # full-width punctuation only (ASCII : , are valid inside URLs)
                  lambda m: m.group(1) + (" " + m.group(2) if m.group(2) else ""), text)
    return re.sub(r"\s{2,}", " ", text).strip()


def rows_text(rows) -> str:
    """The "links" section: one "· text:url" line each (URL padded with spaces so Feishu / Lark linkify it)."""
    return "\n".join(f"· {t}: {u}" if t else f"· {u}" for t, u in rows)
