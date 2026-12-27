# -*- coding: utf-8 -*-
"""Portal comparison: which cashback portal pays most at a merchant right now (design docs/design/deals-portals.md).

Use case: "I'm shopping at walmart.ca - which cashback site pays most, and which one? Mind the Canadian vs. US sites."
All decisions are in code:

- `load()`: registry `config/deals_portals.toml` (portals / merchants / points valuations / stacking hints); failing
  validation -> PortalError (never run with a broken registry).
- `wanted(question)` / `followup(question, thread)`: is this "which portal is highest at merchant X" (including a follow-up
  right after a comparison, e.g. "what about amazon.com").
- `targets(question)`: **country by domain**: walmart.ca and walmart.com are two merchants; just "walmart" with no country
  -> both listed separately; a question naming Canada / US
  -> only that country. Unlisted domains still work (.ca = Canada, else US).
- `compare(question)`: every portal for that country (markets includes it): connected ones read the original page (fresh
  cached rows reused, stale ones re-read, `portalread`);
  via ones only use the aggregator relay (listed separately, never ranked); pending ones are named as not checked. Never use
  another country's rate: portals whose markets exclude the country are skipped, and a page not matching the merchant
  counts as not read.
- Ranking (`rank`): by realised value - cash = page %; points = page % x registry valuation (cents / point), stated in the
  answer; fixed amounts (e.g. $6 for a category)
  are not converted and listed separately. Ties: higher other-category rate first, cash first. Stacking (card offers, gift
  cards) is one separate line, never ranked.
- `render(result)`: code-built answer (passes the plain-language gate: three sections + <= 8 detail lines); each item has
  portal name, cash / points, rate (top / previous / other categories),
  excluded categories verbatim, whether new-user-only is stated, check time; links on the detail line; conclusion "X is best".
- `problem(answer, result)`: exit check (called inside the deals gate): every portal named, numbers only from the result,
  links only to pages read, conclusion names first place,
  never claims to activate / order for the owner, no other-country portal. Failing -> one rejection -> the code answer.
Answer text, keyword regexes, RULES and rejection reasons are Chinese by design (owner-facing / fed to Elsa); PortalError
and log texts are English.
"""
from __future__ import annotations

import re
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..timeutil import home_tz
from . import portalread as R

ROOT = Path(__file__).resolve().parents[3]
PATH = ROOT / "config" / "deals_portals.toml"
COUNTRIES = ("CA", "US")
COUNTRY_NAME = {"CA": "加拿大站", "US": "美国站"}
STATUSES = ("connected", "via", "pending")
KINDS = ("portal", "card")
PAYS = ("cash", "points")
SLUG_RULES = ("label", "domain")
ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DOMAIN_FULL_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$")
NAME_BAD_RE = re.compile(r"[/\\_`]|https?:")
WHY_MAX = 12
NAME_MAX = 30
UA_FALLBACK = "Mozilla/5.0 (X11; Linux x86_64) Gideon-deals/0.1 (personal read-only)"
STACK_HEAD = "叠加另算、不进排名:"
MARK = "返利网比价"  # fixed phrase in code answers: present in the thread = just compared, so "amazon.com 呢" ("and amazon.com?") continues the comparison
NUMS = "①②③④⑤⑥⑦⑧"
MAX_LINES = 8  # plainout.MAX_LINES: three sections + details total at most 8 lines
CONCL_MAX = 80
EXCERPT = 110  # chars of excluded-category text kept per item in the answer

#: Domains in the question: only .ca / .com (the two site types the owner asks about); no adjacent letters or digits (adjacent
#: Chinese is fine, e.g. "walmart.ca现在" = "walmart.ca now");
#: a trailing segment (amazon.com.mx) must not be cut to amazon.com
DOMAIN_RE = re.compile(r"(?i)(?<![A-Za-z0-9@.-])(?:https?://)?(?:www\.)?((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:ca|com))"
                       r"(?![A-Za-z0-9-]|\.[A-Za-z0-9])")
#: Asking "which portal is highest": portal / cashback-site words, or "which / highest" next to a cashback word (Chinese by design)
ASK_RE = re.compile(r"(?i)返利网|返现网|返利网站|返现网站|返利平台|返现平台|返利门户|购物门户|积分商城|cash\s*back\s*(?:sites?|portals?|websites?)"
                    r"|shopping portals?|rebate (?:sites?|portals?)|(?:哪[个家一]|什么网|谁家?).{0,8}(?:返利|返现|返点|cash\s*back)"
                    r"|(?:返利|返现|返点|cash\s*back).{0,8}(?:最高|最多|最划算|哪[个家]|排名|比较|对比|比一比|比价)"
                    r"|(?:最高|最多|最划算).{0,6}(?:返利|返现|返点|cash\s*back)")
REBATE_RE = re.compile(r"(?i)返利|返现|返点|cash\s*back|rebate")
#: Only these particles left = "just named a site" (e.g. "and amazon.com?", "walmart.ca now?")
FILLER_RE = re.compile(r"(?i)呢|吗|嘛|啊|呀|吧|了|的|那|那么|现在|今天|这会儿|那个|这个|去|在|上|买|消费|购物|网购|下单|怎么样|如何|多少|有多少|呢|[\s,，。.?？!！:：、]+")
CA_RE = re.compile(r"(?i)加拿大|加国|加区|加币|canada|canadian|(?<![A-Za-z])CA(?![A-Za-z])|\.ca(?![A-Za-z])")
US_RE = re.compile(r"(?i)美国|美区|美元|(?<![A-Za-z])(?:US|USA)(?![A-Za-z])|america")
#: Claiming to have activated / ordered on the owner's behalf (this is a read-only query)
ACT_RE = re.compile(r"已(?:经)?(?:帮你|替你|给你)?(?:激活|点了?激活|下单|下了单|领取)|帮你(?:激活|点了|下单)|替你(?:激活|下单)|我(?:已|已经)?点了")
NUM_RE = re.compile(r"(?<![A-Za-z0-9.])\d+(?:\.\d+)?")
TIME_RE = re.compile(r"\d{1,2}:\d{2}|\d{1,2}月\d{1,2}日|\d{4}年")
URL_RE = re.compile(r"(?i)https?://[^\s;,，;)）]+")  # uppercase HTTPS too (must not bypass the link allow-list)
#: Anything domain-like (amazon.com.mx, walmart.co.uk): something left after removing known .ca / .com = a different site
ANY_DOMAIN_RE = re.compile(r"(?i)(?<![A-Za-z0-9@.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}(?![A-Za-z0-9-])")


class PortalError(ValueError):
    """Registry broken / failed validation (never run with it: the answer would treat badly registered portals as checked)."""


@dataclass(frozen=True)
class Points:
    id: str
    name: str
    cents: float
    note: str


@dataclass(frozen=True)
class Portal:
    id: str
    name: str
    site: str
    markets: tuple[str, ...]
    pays: str
    url: str
    how: str
    login: str
    status: str
    kind: str = "portal"
    points: str = ""
    parser: str = ""
    page: str = ""
    slug_rule: str = ""
    via: str = ""
    why: str = ""
    ticket: str = ""
    note: str = ""
    aggregate: bool = False
    max_kb: int = 2048

    @property
    def connected(self) -> bool:
        return self.status == "connected"


@dataclass(frozen=True)
class Shop:
    domain: str
    name: str
    country: str
    aliases: tuple[str, ...] = ()
    slugs: dict = field(default_factory=dict)

    def merchant(self) -> R.Merchant:
        return R.Merchant(self.domain, self.name, self.country, self.aliases)


@dataclass
class Registry:
    portals: list[Portal]
    shops: list[Shop]
    points: dict[str, Points]
    stack: dict[str, str]
    fresh_minutes: int = 120
    fetch_timeout_s: int = 12
    total_timeout_s: int = 20

    def portal(self, pid: str) -> Portal:
        return next(p for p in self.portals if p.id == pid)

    def for_country(self, country: str) -> list[Portal]:
        """Cashback portals to check for merchants in this country (card-linked offers are stacking, not included)."""
        return [p for p in self.portals if p.kind == "portal" and country in p.markets]

    def shop(self, domain: str) -> Shop | None:
        return next((s for s in self.shops if s.domain == domain), None)

    def merchant(self, domain: str) -> R.Merchant:
        s = self.shop(domain)
        if s is not None:
            return s.merchant()
        return R.Merchant(domain, domain, "CA" if domain.endswith(".ca") else "US", ())

    def page_url(self, p: Portal, m: R.Merchant) -> str:
        s = self.shop(m.domain)
        slug = (s.slugs.get(p.id) if s else None) or (m.label if p.slug_rule == "label" else m.domain)
        return p.page.replace("{slug}", slug)


# ---------------------------------------------------------------- registry

def _str(d: dict, k: str, where: str, *, need: bool = True) -> str:
    v = d.get(k, "")
    if not isinstance(v, str) or (need and not v.strip()):
        raise PortalError(f"{where}: {k} must be a non-empty string")
    return v.strip()


def parse(raw: dict) -> Registry:
    """Registry dict -> Registry; any invalid item raises PortalError (naming the entry and field). Type errors (max_kb =
    "large", markets as a string)
    are PortalError too (raw ValueError / TypeError must not leak into the connector and the deals gate and break normal
    offer lookups and Elsa's replies)."""
    try:
        return _parse(raw)
    except PortalError:
        raise
    except (TypeError, ValueError, AttributeError, KeyError, OverflowError) as e:      # max_kb = inf → OverflowError
        raise PortalError(f"portal registry malformed: {type(e).__name__}: {str(e)[:80]}") from None


def _parse(raw: dict) -> Registry:
    pts = {}
    for i, x in enumerate(raw.get("points") or []):
        w = f"[[points]] #{i + 1}"
        pid = _str(x, "id", w)
        c = x.get("cents")
        if not isinstance(c, (int, float)) or isinstance(c, bool) or not 0 < c < 100:
            raise PortalError(f"{w}: cents must be a number between 0 and 100 (cents per point)")
        pts[pid] = Points(pid, _str(x, "name", w), float(c), _str(x, "note", w))
    portals, ids, names = [], set(), set()
    for i, x in enumerate(raw.get("portal") or []):
        w = f"[[portal]] #{i + 1}"
        pid = _str(x, "id", w)
        if not ID_RE.match(pid) or pid in ids:
            raise PortalError(f"{w}: id {pid!r} must be unique, lowercase letters, digits and hyphens only")
        w = f"portal {pid}"
        name = _str(x, "name", w)
        if NAME_BAD_RE.search(name) or len(name) > NAME_MAX or name.lower() in names:
            raise PortalError(f"{w}: name must be unique, <= {NAME_MAX} chars, no paths / underscores / links (named in answers)")
        site = _str(x, "site", w)
        markets = tuple(x.get("markets") or [site])
        if site not in COUNTRIES or not markets or any(c not in COUNTRIES for c in markets):
            raise PortalError(f"{w}: site / markets must be in {COUNTRIES}")
        pays, kind, status = _str(x, "pays", w), str(x.get("kind") or "portal"), _str(x, "status", w)
        if pays not in PAYS or kind not in KINDS or status not in STATUSES:
            raise PortalError(f"{w}:pays ∈ {PAYS}、kind ∈ {KINDS}、status ∈ {STATUSES}")
        points = str(x.get("points") or "")
        if pays == "points" and points not in pts:
            raise PortalError(f"{w}: points portals need points = an id from [[points]] above")
        url = _str(x, "url", w)
        if not url.startswith("https://"):
            raise PortalError(f"{w}: url must be https://")
        p = Portal(pid, name, site, markets, pays, url, _str(x, "how", w), _str(x, "login", w), status, kind=kind, points=points,
                   parser=str(x.get("parser") or ""), page=str(x.get("page") or ""), slug_rule=str(x.get("slug_rule") or ""),
                   via=str(x.get("via") or ""), why=str(x.get("why") or "").strip(), ticket=str(x.get("ticket") or ""),
                   note=str(x.get("note") or "").strip(), aggregate=bool(x.get("aggregate", False)),
                   max_kb=int(x.get("max_kb") or 2048))
        if status == "connected":
            if p.parser not in R.PARSERS:
                raise PortalError(f"{w}: connected needs parser = one of {sorted(R.PARSERS)}")
            if not p.page.startswith("https://") or p.page.count("{slug}") != 1 or R.CLICK_RE.search(p.page + "/"):
                raise PortalError(f"{w}: page must be an https merchant-page template with one {{slug}}; no redirect / activation links")
            if p.slug_rule not in SLUG_RULES:
                raise PortalError(f"{w}: slug_rule must be one of {SLUG_RULES}")
        else:
            if not p.why or len(p.why) > WHY_MAX or NAME_BAD_RE.search(p.why):
                raise PortalError(f"{w}: not connected (status = {status}) needs a why (plain text, <= {WHY_MAX} chars)")
            if p.aggregate:
                raise PortalError(f"{w}: an aggregator must be directly readable (status = connected)")
        if NAME_BAD_RE.search(p.note):
            raise PortalError(f"{w}: note is plain answer text; no paths / underscores / links")
        if not 64 <= p.max_kb <= 8192:
            raise PortalError(f"{w}: max_kb must be within 64~8192")
        ids.add(pid)
        names.add(name.lower())
        portals.append(p)
    by = {p.id: p for p in portals}
    for p in portals:
        if p.status == "via" and not (p.via in by and by[p.via].aggregate and by[p.via].connected and p.site in by[p.via].markets):
            raise PortalError(f"portal {p.id}: via must point to a connected aggregator in the same country (aggregate = true)")
    shops, doms = [], set()
    for i, x in enumerate(raw.get("merchant") or []):
        w = f"[[merchant]] #{i + 1}"
        d = _str(x, "domain", w).lower()
        if not DOMAIN_FULL_RE.match(d) or d in doms:
            raise PortalError(f"{w}: domain {d!r} must be a unique domain (e.g. walmart.ca)")
        c = _str(x, "country", w)
        if c not in COUNTRIES:
            raise PortalError(f"{w}: country must be in {COUNTRIES}")
        slugs = x.get("slugs") or {}
        if not isinstance(slugs, dict) or any(k not in by or not isinstance(v, str) or not v or "/" in v for k, v in slugs.items()):
            raise PortalError(f"{w}: slugs keys must be registered portal ids and values page names (no slashes)")
        al = x.get("aliases") or []
        if not isinstance(al, list) or any(not isinstance(a, str) or not a.strip() for a in al):
            raise PortalError(f"{w}: aliases must be a list of strings")
        doms.add(d)
        shops.append(Shop(d, _str(x, "name", w), c, tuple(a.strip().lower() for a in al), dict(slugs)))
    stack = raw.get("stack") or {}
    if not isinstance(stack, dict) or any(c not in stack or not str(stack[c]).strip() or NAME_BAD_RE.search(str(stack[c]))
                                          for c in COUNTRIES):
        raise PortalError(f"[stack] needs one plain-language stacking hint for each of {COUNTRIES} (no paths / links)")
    cache = raw.get("cache") or {}
    reg = Registry(portals, shops, pts, {c: str(stack[c]).strip() for c in COUNTRIES})
    for k in ("fresh_minutes", "fetch_timeout_s", "total_timeout_s"):
        v = cache.get(k, getattr(reg, k))
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 1440:
            raise PortalError(f"[cache] {k} must be an integer in 1~1440")
        setattr(reg, k, v)
    if reg.fetch_timeout_s > reg.total_timeout_s:
        raise PortalError("[cache] fetch_timeout_s must not exceed total_timeout_s")
    for c in COUNTRIES:
        if not [p for p in reg.for_country(c) if p.connected and not p.aggregate]:
            raise PortalError(f"{c}: no directly readable portal registered")
    return reg


def load(path: Path = PATH) -> Registry:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise PortalError(f"portal registry unreadable: {type(e).__name__}") from None
    return parse(raw)


def user_agent() -> str:
    """Page-fetch User-Agent, same as deals-watch (config/deals.toml user_agent, which declares personal read-only use);
    falls back to a default."""
    try:
        ua = tomllib.loads((ROOT / "config" / "deals.toml").read_text(encoding="utf-8")).get("user_agent")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        ua = None
    return ua if isinstance(ua, str) and ua.strip() else UA_FALLBACK


# ---------------------------------------------------------------- question recognition

@dataclass
class Ask:
    merchants: list[R.Merchant]
    both: bool = False  # only a name, no country -> list both countries separately
    named: str = ""  # what was recognised in the question (domain / name), echoed in the answer


def _alias_hit(q: str, alias: str) -> int:
    """Position of an alias in the question (English whole word case-insensitive, Chinese substring); none -> -1."""
    if re.search(r"[A-Za-z]", alias):
        m = re.search(rf"(?i)(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])", q)
    else:
        m = re.search(re.escape(alias), q)
    return m.start() if m else -1


def domains_in(q: str) -> list[str]:
    return list(dict.fromkeys(m.group(1).lower() for m in DOMAIN_RE.finditer(q or "")))


def targets(question: str, reg: Registry) -> Ask:
    """Question -> merchants to query. Domains given -> those domains; only a name -> pick by country words in the question,
    or both countries if none."""
    q = question or ""
    hosts = {re.sub(r"^www\.", "", (re.match(r"https://([^/]+)", p.url) or [None, ""])[1].lower()) for p in reg.portals}
    doms = [d for d in domains_in(q) if d not in hosts]  # portals named in the question (rakuten.ca) are not merchants
    if doms:
        return Ask([reg.merchant(d) for d in doms[:2]], named="、".join(doms[:2]))
    if ANY_DOMAIN_RE.search(DOMAIN_RE.sub(" ", q)) and not domains_in(q):
        return Ask([])  # a site other than .ca / .com (amazon.com.mx): never fall back to querying both countries by name
    hits = []
    for s in reg.shops:
        pos = min((x for x in (_alias_hit(q, a) for a in s.aliases) if x >= 0), default=-1)
        if pos >= 0:
            hits.append((pos, s))
    if not hits:
        return Ask([])
    first = min(hits, key=lambda h: h[0])[1]
    same = [s for _, s in hits if set(s.aliases) & set(first.aliases)]  # the same name's sites in each country
    q_wo = DOMAIN_RE.sub(" ", q)
    ca, us = bool(CA_RE.search(q_wo)), bool(US_RE.search(q_wo))
    pick = [s for s in same if (s.country == "CA" and ca) or (s.country == "US" and us)] if ca != us else same
    if not pick:  # country given but merchant not registered there: never substitute the other country's site
        return Ask([], named=first.aliases[0] if first.aliases else first.domain)
    pick = sorted(pick, key=lambda s: COUNTRIES.index(s.country))[:2]
    name = next((a for a in first.aliases if _alias_hit(q, a) >= 0), first.domain)
    return Ask([s.merchant() for s in pick], both=len({s.country for s in pick}) > 1, named=name)


def _bare(q: str, ask: Ask) -> bool:
    """Nothing left after removing domains / merchant names / particles (e.g. "amazon.com 呢" = "and amazon.com?")."""
    t = DOMAIN_RE.sub(" ", q or "")
    for m in ask.merchants:
        for a in m.aliases:
            t = re.sub(rf"(?i){re.escape(a)}", " ", t)
    return not FILLER_RE.sub("", t).strip()


def wanted(question: str, reg: Registry | None = None) -> bool:
    """Is this "which portal is highest at merchant X": asks about portals / highest cashback (ASK_RE); or a domain plus a
    cashback word; or just a domain ("and amazon.com?").
    A merchant name + cashback word alone ("walmart cashback") doesn't count (probably asking about KB offers)."""
    q = question or ""
    if not q.strip():
        return False
    reg = reg or load()
    ask = targets(q, reg)
    if ASK_RE.search(q):
        return True
    if domains_in(q):
        return bool(REBATE_RE.search(q)) or _bare(q, ask)
    return False


def followup(question: str, thread: str, reg: Registry | None = None) -> bool:
    """Right after a comparison (the code answer carries MARK), this message names a merchant / domain and nothing else
    ("and amazon.com?", "then walmart's US site?") -> continue comparing."""
    if MARK not in (thread or "") or not (question or "").strip():
        return False
    reg = reg or load()
    ask = targets(question, reg)
    if not ask.merchants:
        return False
    t = DOMAIN_RE.sub(" ", question)
    for m in ask.merchants:
        for a in m.aliases:
            t = re.sub(rf"(?i){re.escape(a)}", " ", t)
    t = CA_RE.sub(" ", US_RE.sub(" ", t))
    # only particles / "站" (site) left ("then walmart's US site?"); anything else ("how long does amazon take to deliver")
    # is not a follow-up comparison
    return len(FILLER_RE.sub("", t).replace("站", "").replace("边", "")) == 0 or bool(ASK_RE.search(question) or REBATE_RE.search(question))


def query_for(question: str, thread: str, reg: Registry | None = None) -> str:
    """Expand a follow-up ("and amazon.com?") into a full question for deals.search (used for code-side lookups)."""
    return f"{question.strip()} 现在哪个返利网最高" if followup(question, thread, reg) and not wanted(question, reg) else question


# ---------------------------------------------------------------- read + rank

def _why_read(e: Exception) -> str:
    s = str(e)
    if "HTTP 403" in s or "HTTP 429" in s:
        return "网站拦了自动读取"
    if "timed out" in s.lower() or "timeout" in s.lower():
        return "这次读页超时"
    return "这次没读成"


def read_rates(m: R.Merchant, portals: list[Portal], reg: Registry, *, now: datetime, fetch=None, cache: R.Cache | None = None,
               live: bool = True, budget_s: float | None = None) -> dict[str, dict]:
    """Readings for this merchant on these (connected) portals -> {portal id: {"state", reading..., "url", "fetched_at", "cached"}}.
    Fresh cached rows (within fresh_minutes) are reused; others are read live concurrently (at most total_timeout_s in
    total) and appended to the DB (write failures only warn).
    live = False (not an entry point where the owner asks directly) uses only cached rows; missing ones are recorded as
    "this entry point only uses cached data"."""
    now = now.astimezone(timezone.utc)
    out: dict[str, dict] = {}
    ids = [p.id for p in portals]
    if cache is not None and ids:
        try:
            got = cache.fresh(m.domain, ids, R.fresh_since(now, reg.fresh_minutes), now + timedelta(minutes=5))
            for pid, row in got.items():
                if row.get("url") != reg.page_url(reg.portal(pid), m):
                    continue  # registry changed this merchant's page name: never reuse readings from the old URL (likely 404)
                rd = row.get("reading") if isinstance(row.get("reading"), dict) else {}
                out[pid] = {**R.reading(str(row.get("state") or "failed")), **rd, "state": row.get("state"),
                            "url": row.get("url") or "", "fetched_at": str(row.get("fetched_at") or ""), "cached": True}
        except Exception as e:  # the cache is incidental: DB unreachable / table missing still reads live
            R.warn(f"cache read failed ({type(e).__name__}: {str(e)[:100]}), reading everything live")
    todo = [p for p in portals if p.id not in out]
    if not todo:
        return out
    if live and budget_s is not None and budget_s <= 0:  # comparison time budget used up (second merchant with two countries): no new requests
        for p in todo:
            out[p.id] = {**R.reading("failed", why="这次读页超时"), "url": reg.page_url(p, m), "fetched_at": now.isoformat(),
                         "cached": False}
        return out
    if not live:
        for p in todo:
            out[p.id] = {**R.reading("failed", why="这个入口只查库里已有的"), "url": reg.page_url(p, m), "fetched_at": "", "cached": False}
        return out
    fetch = fetch or (lambda url, max_kb, timeout: R.fetch_real(url, ua=user_agent(), max_kb=max_kb, timeout=timeout))

    def one(p: Portal) -> dict:
        url = reg.page_url(p, m)
        at = now.isoformat()  # this comparison's timestamp (shared by all portals in one comparison)
        try:
            code, data, final = fetch(url, p.max_kb, reg.fetch_timeout_s)
        except R.ReadError as e:
            return {**R.reading("failed", why=_why_read(e)), "url": url, "fetched_at": at, "cached": False}
        if code in R.GONE:
            return {**R.reading("notfound", why="门户上没有这家的页面"), "url": url, "fetched_at": at, "cached": False}
        try:
            rd = R.PARSERS[p.parser](data.decode("utf-8", "replace"), m, final or url)
        except Exception as e:  # parser crash = this portal not read this time (never break the whole comparison)
            R.warn(f"{p.id} parser error ({type(e).__name__}: {str(e)[:100]})")
            rd = R.reading("failed", why="页面上没认出费率")
        return {**rd, "url": url, "fetched_at": at, "cached": False}

    ex = ThreadPoolExecutor(max_workers=max(1, len(todo)))
    futs = {ex.submit(one, p): p for p in todo}
    done, _ = wait(futs, timeout=reg.total_timeout_s if budget_s is None else max(1.0, budget_s))
    ex.shutdown(wait=False, cancel_futures=True)
    fresh = []
    for f, p in futs.items():
        if f in done and f.exception() is None:
            out[p.id] = f.result()
            fresh.append(p.id)
        else:
            out[p.id] = {**R.reading("failed", why="这次读页超时"), "url": reg.page_url(p, m), "fetched_at": now.isoformat(),
                         "cached": False}
    if cache is not None and fresh:
        rows = [{"portal": pid, "merchant": m.domain, "country": m.country, "url": out[pid]["url"], "state": out[pid]["state"],
                 "fetched_at": out[pid]["fetched_at"], "reading": {k: v for k, v in out[pid].items() if k not in ("url", "fetched_at", "cached")}}
                for pid in fresh]
        try:
            n = cache.save(rows)
            if n != len([r for r in rows if r["state"] in R.CACHED_STATES]):
                R.warn(f"cache wrote {n} rows, not matching the expected count (next time reads live again)")
        except Exception as e:  # cache write failure only warns: the answer is unaffected, next time reads live again
            R.warn(f"cache write failed ({type(e).__name__}: {str(e)[:100]})")
    return out


def _fmt(x: float | None) -> str:
    if x is None:
        return ""
    s = f"{x:.2f}".rstrip("0").rstrip(".")
    return s or "0"


def _row(p: Portal, rd: dict | None, reg: Registry) -> dict:
    """One portal -> one row for the answer / exit check (only needed fields, so the result fits the tool limit)."""
    row = {"portal": p.id, "name": p.name, "pays": p.pays, "status": p.status, "note": p.note, "why": p.why, "ticket": p.ticket,
           "aggregate": p.aggregate}
    if p.pays == "points":
        pt = reg.points[p.points]
        row.update(points=pt.name, cents=pt.cents, valuation=f"按 {_fmt(pt.cents)} 分 / 点折", valuation_note=pt.note)
    if not p.connected:
        row["state"] = p.status
        return row
    rd = rd or R.reading("failed", why="这次没读成")
    row.update(state=rd.get("state"), url=rd.get("url") or "", fetched_at=rd.get("fetched_at") or "", cached=bool(rd.get("cached")))
    if rd.get("why"):
        row["why"] = rd["why"]
    if rd.get("state") != "ok":
        return row
    if p.aggregate:
        row["quotes"] = list(rd.get("quotes") or [])
        return row
    rate, was = rd.get("rate") or {}, rd.get("was") or {}
    cats = [c for c in rd.get("cats") or [] if isinstance(c, dict)]
    pcts = [c["pct"] for c in cats if isinstance(c.get("pct"), (int, float))]
    top = rate.get("pct")
    if (top is None or top == 0) and pcts and max(pcts) > 0:
        top = max(pcts)  # main rate 0 / missing but categories pay: use the top category (never mark the merchant as no reward)
        rate = {**rate, "upto": True}
    base = min(pcts) if pcts else (top if top is not None and not rate.get("upto") else None)
    mult = reg.points[p.points].cents if p.pays == "points" else 1.0
    tops = [c["name"] for c in cats if c.get("pct") == top] if top is not None and base != top else []
    row.update(rate=rate.get("text", ""), pct=top, upto=bool(rate.get("upto")), base_pct=base,
               was=was.get("text", ""), was_pct=was.get("pct"),
               value_pct=round(top * mult, 4) if top is not None else None,
               base_value_pct=round(base * mult, 4) if base is not None else None,
               cats_top=tops[:3], cats_top_n=len(tops),  # there may be more than 3 top-tier categories (answer says "等 N 个" (N in all), never implying unlisted ones are lowest)
               fixed=[f"{c['name']} ${_fmt(c['amount'])}" for c in cats if isinstance(c.get("amount"), (int, float))][:2],
               excluded=rd.get("excluded") or "", new_user=rd.get("new_user"))
    if top is None and isinstance(rate.get("amount"), (int, float)) and rate["amount"] > 0:
        # main rate is a fixed amount ("$5 Cash Back"): rewarded, but not converted to %, not ranked, listed separately
        # (never treated as no reward)
        row["fixed_main"] = f"${_fmt(rate['amount'])}"
    elif not top:
        row["state"] = "none"
    return row


def rank(rows: list[dict]) -> list[dict]:
    """Ranking: rows with a rate (ok, realised value > 0), high to low; ties: higher other-category rate first, cash first.
    Aggregator relays are never ranked."""
    ok = [r for r in rows if r.get("state") == "ok" and (r.get("value_pct") or 0) > 0 and r.get("status") == "connected"]
    return sorted(ok, key=lambda r: (-(r["value_pct"] or 0), -(r.get("base_value_pct") or 0), r["pays"] != "cash"))


def _via_rows(rows: list[dict]) -> list[dict]:
    """Aggregator relay: list each portal shown on the aggregator page; ones matching a registered portal (alphanumerics only:
    "Top Cashback" = "TopCashback")
    use the registered name (named in the answer, matched by the exit check); unregistered ones are listed as shown."""
    out, names = [], [r["name"] for r in rows]
    for agg in (r for r in rows if r.get("quotes")):
        for q in agg["quotes"]:
            name = next((n for n in names if _same(n, q["portal"])), q["portal"])
            out.append({"name": name, "text": q["text"], "pct": q.get("pct"), "top_pct": q.get("top_pct"), "amount": q.get("amount"),
                        "from": agg["name"], "url": agg.get("url", "")})
    return out


def compare(question: str, reg: Registry | None = None, *, now: datetime | None = None, fetch=None, cache: R.Cache | None = None,
            live: bool = True) -> dict:
    """Question -> comparison result (the `portal` section of the tool result; `render` and `problem` only look at it)."""
    reg = reg or load()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    t0 = time.monotonic()
    ask = targets(question, reg)
    countries = {m.country for m in ask.merchants}
    out = {"mark": MARK, "question": (question or "")[:200], "asked_at": now.isoformat(), "both": ask.both, "named": ask.named,
           "targets": [],
           # portals / card offers not for these countries (exit check: must not appear; "walmart.ca via Rakuten.com" is quoting the US site)
           "others": sorted(p.name for p in reg.portals if countries and not countries & set(p.markets))}
    for m in ask.merchants:
        portals = reg.for_country(m.country)
        # with both countries listed, the two merchants share one comparison time budget (not total_timeout_s each, which would double it)
        left = reg.total_timeout_s - (time.monotonic() - t0)
        rds = read_rates(m, [p for p in portals if p.connected], reg, now=now, fetch=fetch, cache=cache, live=live, budget_s=left)
        rows = [_row(p, rds.get(p.id), reg) for p in portals]
        ranked = rank(rows)
        cash = [r for r in ranked if r["pays"] == "cash"]
        sib = sorted({s.domain for s in reg.shops if s.domain != m.domain and s.domain.split(".")[0] == m.label})
        out["targets"].append({"domain": m.domain, "name": m.name, "country": m.country, "rows": rows,
                               "ranked": [r["portal"] for r in ranked], "best": ranked[0]["portal"] if ranked else "",
                               "best_cash": cash[0]["portal"] if cash else "", "via": _via_rows(rows), "sibling": sib[:1],
                               "stack": reg.stack[m.country],
                               "cards": [p.name for p in reg.portals if p.kind == "card" and m.country in p.markets]})
    return out


# ---------------------------------------------------------------- answer (owner-facing, Chinese by design)

def _local(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso).astimezone(home_tz())
    except (TypeError, ValueError):
        return None


def _when(row: dict, now: datetime) -> str:
    t = _local(row.get("fetched_at") or "")
    if t is None:
        return ""
    if row.get("cached"):
        mins = max(1, int((now - t).total_seconds() // 60))
        return f"{mins} 分钟前查的" if mins < 120 else f"{t.month}月{t.day}日 {t:%H:%M} 查的"
    return f"{t:%H:%M} 查"


def _cut(text: str, cap: int) -> str:
    t = " ".join((text or "").split())
    if len(t) <= cap:
        return t
    cut = t[:cap]
    sp = max(cut.rfind(" "), cut.rfind(","), cut.rfind(";"))
    return (cut[:sp] if sp > cap // 2 else cut).rstrip(" ,;") + "…"


def _rate_desc(r: dict, *, short: bool = False) -> str:
    """e.g. "现金,最高 10%,原来 1%;10% 的品类 …,其余 1%" (cash, up to 10%, was 1%; 10% categories …, others 1%) /
    "积分(按 1 分 / 点折)3%" (points (valued at 1 cent / point) 3%)."""
    kind = "现金" if r["pays"] == "cash" else f"积分,{r['valuation']}"
    top = _fmt(r.get("pct"))
    s = f"{kind}:{'最高 ' if r.get('upto') or (r.get('base_pct') is not None and r['base_pct'] != r['pct']) else ''}{top}%"
    if r["pays"] == "points" and r.get("value_pct") is not None and r["value_pct"] != r.get("pct"):
        s += f"(折约 {_fmt(r['value_pct'])}%)"
    if r.get("was") and r.get("was_pct") is not None and r["was_pct"] != r.get("pct"):
        s += f",原来 {_fmt(r['was_pct'])}%"
    if r.get("base_pct") is not None and r["base_pct"] != r.get("pct"):
        if short:
            s += f"(部分品类,最低 {_fmt(r['base_pct'])}%)"
        else:
            names = "、".join(r.get("cats_top") or []) or "页面上列的部分品类"
            more = f" 等 {r['cats_top_n']} 个" if (r.get("cats_top_n") or 0) > len(r.get("cats_top") or []) else ""
            s += f";{top}% 的品类:{names}{more},最低 {_fmt(r['base_pct'])}%"  # "最低" (lowest) not "其余" (others): unlisted categories may also be top tier
    elif r.get("upto") and r.get("base_pct") is None:
        s += "(部分品类,其余没写)" if short else ";页面写的是最高,其余品类没写"
    cap = EXCERPT // 2 if short else EXCERPT  # with two countries, still include conditions (shorter) rather than rates only
    if r.get("fixed"):
        s += ";固定额:" + "、".join(r["fixed"][:1] if short else r["fixed"])
    if r.get("excluded"):
        s += f";不返:{_cut(r['excluded'], cap)}"
    s += ";写了新用户专享" if r.get("new_user") else ("" if short else ";没写新用户专享")
    return s


def _not_read(t: dict) -> list[str]:
    """Portals not read directly: "没查:A(reason)、B(reason)" (not checked); read but failed ones are listed separately as
    "没读成" (could not read)."""
    pend = [r for r in t["rows"] if r["status"] == "pending"]
    bad = [r for r in t["rows"] if r["status"] == "connected" and r.get("state") == "failed"]
    out = []
    if pend:
        out.append("没查:" + "、".join(f"{r['name']}({r['why']}" + (f";{r['note']}" if r.get("note") else "") + ")" for r in pend))
    if bad:
        out.append("没读成:" + "、".join(f"{r['name']}({r['why']})" for r in bad))
    return out


def _none_line(t: dict) -> str:
    rows = [r for r in t["rows"] if r["status"] == "connected" and not r.get("quotes") and r.get("state") in ("none", "notfound")]
    if not rows:
        return ""
    return "不返 / 没这家:" + "、".join(f"{r['name']}({'页面上没有这家' if r['state'] == 'notfound' else (r.get('why') or '页面写不返')})"
                                        for r in rows)


def _via_line(t: dict) -> str:
    """Aggregator relay line (never ranked): portals and rates listed by the aggregator; via portals it didn't list are named;
    aggregator unread -> say the relay wasn't obtained either."""
    via = t.get("via") or []
    named = [r for r in t["rows"] if r["status"] == "via"]
    if not via and not named:
        return ""
    agg = next((r for r in t["rows"] if r.get("aggregate")), None)
    if via:
        items = "、".join((f"{v['name']} ${_fmt(v['amount'])}" if v.get("pct") is None and v.get("amount") else f"{v['name']} {_fmt(v['pct'])}%")
                         + (f"(部分品类最高 {_fmt(v['top_pct'])}%)" if v.get("top_pct") and v["top_pct"] != v.get("pct") else "")
                         for v in via)
        missing = [r["name"] for r in named if not any(_same(r["name"], v["name"]) for v in via)]
        tail = f";{'、'.join(missing)} 它没列" if missing else ""
        return f"聚合站 {via[0]['from']} 转述(没到原页核,不进排名):{items}{tail}"
    why = (agg or {}).get("why") or "这次没读成"
    return (f"转述也没拿到:{'、'.join(r['name'] for r in named)}(原页{named[0]['why']};"
            f"聚合站 {(agg or {}).get('name') or '没登记'}:{why})")


def _same(a: str, b: str) -> bool:
    return R._key(a) == R._key(b)


def _concl(t: dict, by: dict) -> str:
    best = by.get(t["best"])
    fixed = [r for r in t["rows"] if r.get("fixed_main")]
    if best is None and fixed:  # only fixed-amount rewards: never say "no portal pays"
        return f"{t['domain']} 这次没读到按比例的返利,只有固定额:{'、'.join(r['name'] for r in fixed)}(不折 %,见下)"
    if best is None:
        return f"{t['domain']} 这次查到的返利网都没给出返利(或没读成),不凭印象编"
    s = f"{t['domain']} 现在去 {best['name']} 最划算:{_headline(best)}"
    if best["pays"] == "points" and t.get("best_cash") and t["best_cash"] != best["portal"]:
        c = by[t["best_cash"]]
        s += f";现金最高是 {c['name']} {_fmt(c['pct'])}%"  # separate points and cash: if first place is points, also give the best cash rate
    return s


def _headline(r: dict) -> str:
    """The rate phrase in the conclusion: cash "最高 10%(部分品类,其余 1%)" (up to 10% (some categories, others 1%));
    points "积分折约 15%(按 20 分 / 点折)" (points worth ~15%, at the stated point value)."""
    if r["pays"] == "points":
        return f"积分折约 {_fmt(r.get('value_pct'))}%({r['valuation']})"
    upto = r.get("upto") or (r.get("base_pct") is not None and r["base_pct"] != r["pct"])
    s = f"现金{'最高 ' if upto else ''}{_fmt(r.get('pct'))}%"
    if r.get("base_pct") is not None and r["base_pct"] != r.get("pct"):
        s += f"(部分品类,最低 {_fmt(r['base_pct'])}%)"
    return s


def _fixed_line(t: dict) -> str:
    """Fixed-amount main rate ("$5 Cash Back"): rewarded, not converted to %, not ranked; one separate line (never mixed into
    "no reward")."""
    rows = [r for r in t["rows"] if r.get("fixed_main")]
    if not rows:
        return ""
    return "固定额(不折 %,不进排名):" + "、".join(f"{r['name']}「{r.get('rate') or r['fixed_main']}」" for r in rows)   # verbatim from the page ("up to $5" ⛔ never rewritten as "$5 per order")


def render(res: dict) -> str:
    """Comparison result -> answer (copied by Elsa / exit-gate fallback); three sections + <= 8 detail lines; must itself pass
    the plain-language gate and `problem`."""
    now = _local(res.get("asked_at") or "") or datetime.now(home_tz())
    ts = res.get("targets") or []
    if not ts:
        return ("结论:没认出你说的是哪个网站(或这家没登记你说的那个国家站),这次没法比返利网。\n"
                f"发生了什么:{MARK}按网站算,加拿大站和美国站(比如 walmart.ca 和 walmart.com)各个返利网给的不一样,要先知道是哪个。\n"
                "要你做什么:再问一次带上网址,比如「walmart.ca 现在哪个返利网最高」。")
    when = f"{now.month}月{now.day}日 {now:%H:%M}"
    if len(ts) == 1:
        lines = _render_one(ts[0], now, when)
    else:
        lines = _render_many(ts, now, when, res.get("both"))
    links = []
    for t in ts:
        for r in t["rows"]:
            if r.get("url") and r["status"] == "connected" and r.get("state") in ("ok", "none", "notfound"):
                links.append(f"{r['name']}({t['domain']}){r['url']}" if len(ts) > 1 else f"{r['name']} {r['url']}")
    if links:
        lines.append("细节:" + " ;".join(links))
    return "\n".join(_pack(lines))


def _render_one(t: dict, now: datetime, when: str) -> list[str]:
    by = {r["portal"]: r for r in t["rows"]}
    ranked = [by[x] for x in t["ranked"]]
    got = [r for r in t["rows"] if r["status"] == "connected" and not r.get("aggregate") and r.get("state") in ("ok", "none", "notfound")]
    live_n, cached_n = len([r for r in got if not r.get("cached")]), len([r for r in got if r.get("cached")])
    # only count pages actually read (never say "read 3" when only cache lookups were attempted and all missed)
    read = (f"实时读了 {live_n} 个返利网的页面" if live_n else "") + ("、" if live_n and cached_n else "") + \
           (f"{cached_n} 个用库里刚查过的记录" if cached_n else "")
    sib = f",不拿 {t['sibling'][0]} 的" if t.get("sibling") else ""
    head = (f"发生了什么:{when} {MARK}:{COUNTRY_NAME[t['country']]} {t['domain']} {read or '一个返利网的页面都没读到'}"
            f"(只用各家给 {t['domain']} 的费率{sib}),按到手价值排:")
    items = [f"{NUMS[i]} {r['name']}({_rate_desc(r)};{_when(r, now)})" for i, r in enumerate(ranked[:len(NUMS)])]
    if not items:
        items = ["没有一个返利网读到这家的返利"]
    mid = [head + items[0]] + items[1:]
    for extra in (_fixed_line(t), _none_line(t), _via_line(t), *_not_read(t)):
        if extra:
            mid.append(extra)
    by_best = by.get(t["best"])
    if by_best is not None:
        todo = f"要你做什么:去 {by_best['name']} 登录后从它的入口点进 {t['domain']} 再下单(我只查不替你点激活);{STACK_HEAD}{t['stack']}。"
    else:
        todo = f"要你做什么:不用你做;{STACK_HEAD}{t['stack']}。"
    return [f"结论:{_cap_concl(_concl(t, by))}。"] + mid + [todo]


def _render_many(ts: list[dict], now: datetime, when: str, both: bool) -> list[str]:
    parts, mid = [], []
    for t in ts:
        by = {r["portal"]: r for r in t["rows"]}
        best = by.get(t["best"])
        # the conclusion's rate follows the ranking wording (top / points conversion); never turn "最高 10%" (up to 10%) into an unconditional 10%
        parts.append(f"{t['domain']} 去 {best['name']}({_headline(best)})" if best else f"{t['domain']} 都没读到返利")
        ranked = [by[x] for x in t["ranked"]]
        items = ";".join(f"{NUMS[i]} {r['name']}({_rate_desc(r, short=True)};{_when(r, now)})" for i, r in enumerate(ranked[:5]))
        extra = ";".join(x for x in (_fixed_line(t), _none_line(t), _via_line(t), *_not_read(t)) if x)
        mid.append(f"{COUNTRY_NAME[t['country']]} {t['domain']}:" + (items or "没有一个返利网读到这家的返利") + (f";{extra}" if extra else ""))
    lead = "你没说哪国,两国分开列:" if both else ""
    head = f"发生了什么:{when} 实时{MARK},两国站分开查、分开排(各自只用给那个站的费率),按到手价值排:"
    stacks = ";".join(f"{COUNTRY_NAME[c]}{x}" for c, x in dict.fromkeys((t["country"], t["stack"]) for t in ts))
    if any(t["best"] for t in ts):
        todo = f"要你做什么:按你要去的那个站,去排第一的返利网登录后从它的入口点进去再下单(我只查不替你点激活);{STACK_HEAD}{stacks}。"
    else:  # neither site has a winner: never point to "the first one"
        todo = f"要你做什么:不用你做;{STACK_HEAD}{stacks}。"
    # two-country conclusion: never drop the second site's winner; if too long, drop bracketed rates first, then the lead-in
    concl = lead + ",".join(parts)
    for cand in (concl, _no_parens(concl), _no_parens(",".join(parts))):
        if len(cand) + 3 <= CONCL_MAX:
            concl = cand
            break
    else:
        concl = ",".join(f"{t['domain']} 去 {(next((r for r in t['rows'] if r['portal'] == t['best']), {}) or {}).get('name', '没读到')}"
                         for t in ts)
    return [f"结论:{concl}。", head] + mid + [todo]


def _no_parens(s: str) -> str:
    """Strip bracketed additions (nested ones peeled layer by layer)."""
    while True:
        s2 = re.sub(r"\([^()]*\)", "", s)
        if s2 == s:
            return s
        s = s2


def _cap_concl(s: str) -> str:
    """Conclusion <= 80 chars (plain-language gate): strip bracketed additions first, then cut at punctuation."""
    if len(s) + 3 <= CONCL_MAX:
        return s
    s2 = _no_parens(s)
    if len(s2) + 3 <= CONCL_MAX:
        return s2
    cut = s2[:CONCL_MAX - 4]
    p = max(cut.rfind(","), cut.rfind(";"))
    return cut[:p] if p > 20 else cut


def _pack(lines: list[str]) -> list[str]:
    """Total lines <= MAX_LINES: merge middle lines (items / not checked) pairwise if over (never truncate text; Feishu splits
    long replies)."""
    while len(lines) > MAX_LINES and len(lines) > 4:
        # keep the conclusion and "what happened" (line 2); merge backwards from the third-to-last line (action and details last)
        tail = 2 if lines[-1].startswith("细节:") else 1
        i = len(lines) - tail - 2
        if i < 1:
            break
        lines[i:i + 2] = [lines[i] + ";" + lines[i + 1]]
    return lines


# ---------------------------------------------------------------- exit check (RULES and reasons are fed to Elsa, Chinese by design)

RULES = ("返利网比价回答规则(出口由代码核,不合格打回):① 最省事:直接照抄 answer 字段原文;② 费率 / 数字只能用这次结果里的,"
         "⛔ 凭记忆补别的返利网或费率;③ 只用这国站的费率(walmart.ca 和 walmart.com 是两家),⛔ 提别国站的返利网;"
         "④ 每个返利网都要点名(读到的写费率,没接通 / 没读成的写原因);⑤ 链接只能放结果里读过的页面,放最后一行「细节:」;"
         "⑥ 结论点名排第一的返利网;⑦ ⛔ 说替他激活 / 下单(只查不点)。")


def _numbers(text: str) -> set[str]:
    t = URL_RE.sub(" ", text or "")
    t = TIME_RE.sub(" ", t)
    return {_fmt(float(x)) for x in NUM_RE.findall(t)}


def problem(text: str, res: dict) -> str | None:
    """OK -> None; failing -> plain reason (fed to the rejection / plain-language rewrite). Rules in the module docstring; the
    code answer `render(res)` must itself pass."""
    t = text or ""
    if ACT_RE.search(t):
        return f"回答里说「{ACT_RE.search(t).group(0)}」:这是只读查询,⛔ 说替他激活 / 下单"
    ts = res.get("targets") or []
    code = res.get("answer") or render(res)  # the copy the connector stored in the result (checked against it even after slimming)
    if not ts:
        if _numbers(t) - _numbers(code) or URL_RE.search(t):  # site not recognised: never quote rates or links
            return "没认出是哪个网站,⛔ 报任何费率 / 链接,先问他是 .ca 还是 .com"
        return None
    for tg in ts:
        if tg["domain"].lower() not in t.lower():
            return f"回答里没提 {tg['domain']}:要说清查的是哪国站的哪个网站"
        for r in tg["rows"]:
            if r["name"].lower() not in t.lower():
                return f"返利网「{r['name']}」没点名:每个返利网都要写到(读到的写费率,没查 / 没读成的写原因)"
    inscope = {r["name"].lower() for tg in ts for r in tg["rows"]} | {v["name"].lower() for tg in ts for v in tg.get("via") or []}
    low = t.lower()
    for tg in ts:                                        # remove stacking-hint text first (the US hint itself mentions Rakuten.com / Chase Offers)
        low = low.replace(tg["stack"].lower(), " ")
    for n in sorted(inscope, key=len, reverse=True):     # then this country's portal names (longest first, so "Swagbucks" inside "Swagbucks Canada" isn't foreign)
        low = low.replace(n, " ")
    for n in sorted({x.lower() for x in res.get("others") or []} - inscope, key=len, reverse=True):
        if n in low:
            return f"「{n}」不是给这国站的返利网,⛔ 拿别国站的说"
    allowed = _numbers(code)
    for tg in ts:
        for r in tg["rows"]:
            allowed |= _numbers(" ".join(str(r.get(k) or "") for k in ("rate", "was", "excluded", "valuation_note")))
    bad = sorted(_numbers(t) - allowed)
    if bad:
        return f"回答里的「{bad[0]}」不是这次查到的数(费率只能用结果里的),⛔ 自己补数"
    # lines naming exactly one portal (items): numbers must be that portal's own (never swap Rakuten.ca's 10% with GCR's 0.5%)
    own = _own_numbers(code, ts)
    for ln in t.splitlines():
        if ln.lstrip().startswith(("结论", "细节")):
            continue
        hit = _portals_in(ln, ts)
        if len(hit) == 1 and hit[0] in own:
            extra = sorted(_numbers(ln) - own[hit[0]])
            if extra:
                return f"「{hit[0]}」那行的「{extra[0]}」不是它自己的费率 / 条件里的数,⛔ 把别的返利网的数写给它"
    # links only for pages actually read (ok / none / notfound); failed / cache-miss rows hold a derived template URL, not evidence
    urls = {r.get("url") for tg in ts for r in tg["rows"] if r.get("url") and r.get("state") in ("ok", "none", "notfound")}
    for u in URL_RE.findall(t):
        if u.rstrip(".。") not in urls:
            return f"链接 {u[:60]} 不是这次读过的返利网页面"
    concl = next((ln for ln in t.splitlines() if ln.strip().startswith("结论")), "").lower()
    if not concl:       # Q&A-outlet drafts have no "结论:" (conclusion) line: title + first summary paragraph are the conclusion (bl-091f913a, ⛔ without the section names a correct reply would always be bounced)
        body = [ln.strip() for ln in t.splitlines() if ln.strip()]
        concl = " ".join(ln for ln in body[:2] if not ln.startswith(("##", "- ", "来源", "链接"))).lower()
    # split the conclusion by domain and check each part against its own site (with two countries, swapping winners must not pass)
    pos = sorted((concl.find(tg["domain"].lower()), i) for i, tg in enumerate(ts) if tg["domain"].lower() in concl)
    seg = {i: concl[p:(pos[k + 1][0] if k + 1 < len(pos) else len(concl))] for k, (p, i) in enumerate(pos)}
    for i, tg in enumerate(ts):
        by = {r["portal"]: r for r in tg["rows"]}
        best = by.get(tg["best"])
        part = seg.get(i, concl if len(ts) == 1 else "")
        if best is not None and best["name"].lower() not in part:
            return f"结论要点名 {tg['domain']} 排第一的返利网 {best['name']}(写在 {tg['domain']} 后面)"
        if best is None and re.search(r"最划算|最高", part) and part:
            return f"{tg['domain']} 这次一个返利都没读到,结论 ⛔ 说哪家最划算 / 最高"
        if best is not None:
            for other in (r for r in tg["rows"] if r["portal"] != best["portal"]):
                nm = other["name"].lower()
                if nm in part and nm not in best["name"].lower() and part.find(nm) < part.find(best["name"].lower()):
                    return f"结论里 {tg['domain']} 先点了 {other['name']}:排第一的是 {best['name']}"
    return None


# ---------------------------------------------------------------- for the connector / gate

#: Fields dropped per row, in this order, when the result exceeds the tool limit (all already in answer; finally the relay
#: details too - never leave it oversized for the gateway to cut the answer)
FIT_DROP = ("valuation_note", "excluded", "ticket", "note", "how", "rate", "was", "cats_top", "fixed", "quotes", "via")
FIT_KEEP = ("portal", "name", "status", "state", "url", "pays", "value_pct", "cached")


def fit(res: dict, limit: int) -> dict:
    """Serialized tool result over limit -> drop per-row condition text etc. in order (answer / ranking / links / rates are kept);
    the exit check uses the answer text
    and the remaining fields; dropped text is already in the answer (the answer itself is the allowed set for numbers)."""
    import json

    def size() -> int:
        return len(json.dumps(res, ensure_ascii=False, default=str))
    for k in FIT_DROP:
        if size() <= limit:
            break
        for tg in (res.get("portal") or {}).get("targets") or []:
            tg.pop(k, None) if k == "via" else None  # relay details live at the comparison-section level
            for r in tg.get("rows") or []:
                r.pop(k, None)
    if size() > limit:              # still over: keep only the keys the exit check needs (answer kept; never leave it oversized for the gateway to cut the answer)
        for tg in (res.get("portal") or {}).get("targets") or []:
            tg["rows"] = [{k: r[k] for k in FIT_KEEP if k in r} for r in tg.get("rows") or []]
    return res


def _portals_in(line: str, ts: list[dict]) -> list[str]:
    """Which portals this line names (longest first, so "Swagbucks" in "Swagbucks Canada" isn't counted twice)."""
    low, out = line.lower(), []
    for n in sorted({r["name"] for tg in ts for r in tg["rows"]}, key=len, reverse=True):
        if n.lower() in low:
            out.append(n)
            low = low.replace(n.lower(), " ")
    return out


def _own_numbers(code: str, ts: list[dict]) -> dict[str, set[str]]:
    """Each portal's "own numbers": its code-answer lines (item lines naming only it) + its reading fields + numbers in times."""
    own: dict[str, set[str]] = {}
    for tg in ts:
        for r in tg["rows"]:
            own.setdefault(r["name"], set()).update(_numbers(" ".join(str(r.get(k) or "") for k in
                                                                      ("rate", "was", "excluded", "valuation_note", "fixed_main"))))
    for ln in (code or "").splitlines():
        hit = _portals_in(ln, ts)
        if len(hit) == 1:
            own.setdefault(hit[0], set()).update(_numbers(ln))
    return own


#: Deals-gate fallback: the question is a comparison but the result is for a different site (model queried the wrong site /
#: the offer KB) -> say honestly it wasn't compared (never substitute a wrong answer). Owner-facing Chinese.
FAIL_TEXT = ("结论:这次没比成返利网,先不答。\n"
             f"发生了什么:{MARK}要按你问的那个网站实时读各返利网的页面,这次查到的不是你问的网站,不凭印象编。\n"
             "要你做什么:再问一次带上网址,比如「walmart.ca 现在哪个返利网最高」。")


def mismatch(question: str, res: dict, reg: Registry | None = None) -> str | None:
    """Result is not for the site in the question -> plain reason; site not recognised / matching -> None (asking walmart.ca
    while the model compared walmart.com must not pass)."""
    try:
        reg = reg or load()
    except PortalError:
        return None
    want = {m.domain for m in targets(question or "", reg).merchants}
    got = {t["domain"] for t in res.get("targets") or []}
    if not want and got and wanted(question or "", reg):  # site not recognised in the question: never substitute another site's result
        return f"问句里没认出要比哪个网站,查到的 {'、'.join(sorted(got))} 不一定是他问的:回答先问他带上网址(.ca / .com)"
    if want and want != got:
        return (f"问的是 {'、'.join(sorted(want))},查到的却是 {'、'.join(sorted(got)) or '没认出的网站'} 的比价:"
                "用 deals__search 按原问句(带网址)重查")
    return None


def talks(text: str, res: dict) -> bool:
    """Is the answer about portal comparison (names a found portal / carries MARK / cashback words): if a small-talk reply
    didn't touch these, skip the comparison checks."""
    t = (text or "").lower()
    names = [r["name"].lower() for tg in res.get("targets") or [] for r in tg.get("rows") or []]
    return MARK in (text or "") or bool(REBATE_RE.search(text or "")) or any(n in t for n in names)


def live_ok(actor: str, principal: str) -> bool:
    """Live portal reads only for entry points where the owner asks directly (as live search `live.PRINCIPAL_KINDS`); others
    use cached data only."""
    from . import live as L
    return actor == L.OWNER and (principal or "").split(":", 1)[0] in L.PRINCIPAL_KINDS


def is_question(question: str, thread: str = "") -> bool:
    """For the deals gate: is this a portal comparison (incl. follow-ups); unreadable registry -> False (never break the gate)."""
    try:
        reg = load()
    except PortalError:
        return False
    return wanted(question, reg) or followup(question, thread, reg)
