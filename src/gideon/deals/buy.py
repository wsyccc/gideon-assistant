# -*- coding: utf-8 -*-
"""Deals · "I want to buy X" -> the cheapest path actionable now (design docs/design/deals-buy.md).

This module is Elsa's side (decided in code, no model calls):
- `wanted` / `parse` / `missing`: recognise "buying X soon / cheapest way to buy X", extract country / spec / budget / channels,
  and ask for everything missing at once;
- `followup`: answers given later in the thread ("Canada 256G") -> recognise the item from Gideon's question sentence (the
  NEED_MARK sentence, which names the item and known conditions) and merge the conditions;
- `canonical`: build the full query (used by the exit gate's `params_for` and in rejection reasons, so even a terse
  follow-up is looked up correctly);
- `search`: the buy branch of deals.search -> ask when conditions are missing; otherwise start the background job
  (`services/deals_kb/buy.py run`, reusing live search's job records /
  claim / pre-push re-check); the same item + country + spec delivered by DM within 6 hours returns the previous conclusion;
- `problem`: Elsa's reply must cover the key points of the code reply (called by the exit gate `gate.problem`);
- `track_intent` / `track_problem` / `track_fallback`: "watch X daily", "cancel the iPhone tracking", "cancel" in a tracking
  thread, "what am I tracking"
  -> this turn must have called the matching capability and the reply must mention ids and read-back results (exit gate).
Registry `config/deals_buy.toml` (`load`). Keyword regexes, reply templates, RULES and rejection reasons are Chinese by
design (they parse the owner's Chinese or are read by Elsa's Chinese-writing model / the owner); BuyError texts are English.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from . import catalog as C
from . import live as L
from . import sources as S

ROOT = Path(__file__).resolve().parents[3]
PATH = ROOT / "config" / "deals_buy.toml"
COUNTRIES = ("CA", "US", "CN")
CURRENCY = {"CA": "加元", "US": "美元", "CN": "人民币"}
SYMBOL = {"CA": "$", "US": "US$", "CN": "¥"}
ITEM_MAX = 40
HEAD_MAX = 80  # conclusion sentence cap (plainout: conclusion <= 80 chars)
NEED_MARK = "现在最便宜的买法"  # fixed phrase in Gideon's condition question (followup recognises the thread by it)
DONE_TTL_S = L.DONE_TTL_S  # same item + country + spec checked and DM delivered: reuse the conclusion this long
REDO_RE = re.compile(r"重新查|再查一[次遍下]|重查|刷新一下|再算一[次遍下]")
TRACK_CAPS = ("deals.track", "deals.untrack", "deals.tracks")


class BuyError(ValueError):
    """Registry unreadable / malformed."""


@dataclass(frozen=True)
class Product:
    id: str
    name: str
    aliases: tuple[str, ...]
    spec_label: str = ""
    spec_re: re.Pattern | None = None
    spec_examples: str = ""
    merchants: dict = field(default_factory=dict)  # country -> (domains, ...)
    kb_nodes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    products: tuple[Product, ...]
    countries: dict  # country -> (aliases, ...)
    country_names: dict
    any_words: tuple[str, ...]
    channels: dict  # display name -> (aliases, ...)
    track: dict
    stale_days: int
    price_sources: tuple[dict, ...]
    extra_sources: tuple[dict, ...]
    tax: dict
    tax_rates: tuple[dict, ...]
    giftcards: tuple[dict, ...]
    card_offers: tuple[dict, ...]
    wallet: tuple[str, ...]

    def product(self, pid: str) -> Product:
        return next((p for p in self.products if p.id == pid), self.products[-1])


def _strs(v, where: str) -> tuple[str, ...]:
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise BuyError(f"{where} must be a list of non-empty strings")
    return tuple(x.strip() for x in v)


def parse_config(raw: dict) -> Config:
    """Registry dict -> Config (BuyError when malformed; tests feed dicts directly)."""
    ask = raw.get("ask") or {}
    countries = {k: _strs(v, f"[ask].countries.{k}") for k, v in (ask.get("countries") or {}).items()}
    if set(countries) != set(COUNTRIES):
        raise BuyError(f"[ask].countries must be exactly {COUNTRIES}")
    names = dict(ask.get("country_names") or {})
    if set(names) != set(COUNTRIES):
        raise BuyError("[ask].country_names needs every country")
    channels = {k: _strs(v, f"[ask].channels.{k}") for k, v in (ask.get("channels") or {}).items()}
    prods = []
    for i, p in enumerate(raw.get("product") or []):
        w = f"[[product]] #{i + 1}"
        pid = str(p.get("id") or "")
        if not re.fullmatch(r"[a-z0-9-]+", pid):
            raise BuyError(f"{w}: invalid id")
        spec = p.get("spec") or {}
        try:
            rx = re.compile(spec["re"], re.I) if spec.get("re") else None
        except re.error as e:
            raise BuyError(f"{w}: spec.re is not a valid regex ({e})") from None
        merch = {c: tuple(str(d) for d in (p.get("merchants") or {}).get(c) or ()) for c in COUNTRIES}
        prods.append(Product(pid, str(p.get("name") or pid), tuple(str(a).lower() for a in p.get("aliases") or ()),
                             str(spec.get("label") or ""), rx, str(spec.get("examples") or ""), merch,
                             tuple(str(n) for n in p.get("kb_nodes") or ())))
    if not prods or prods[-1].id != "other":
        raise BuyError("the last [[product]] must be id = \"other\" (catch-all for unrecognised items)")
    tax = raw.get("tax") or {}
    rates = tuple(dict(r) for r in tax.get("rate") or ())
    for r in rates:
        if not (isinstance(r.get("rate"), (int, float)) and 0 <= float(r["rate"]) < 1 and r.get("source")):
            raise BuyError("[[tax.rate]] needs a rate in 0~1 and a source")
    for g in raw.get("giftcard") or []:
        if not g.get("sources") or not g.get("checked"):
            raise BuyError(f"[[giftcard]] {g.get('id')}: needs sources and checked")
    for c in raw.get("card_offer") or []:
        if not c.get("sources") or not c.get("where"):
            raise BuyError(f"[[card_offer]] {c.get('id')}: needs where and sources")
    return Config(tuple(prods), countries, names, tuple(ask.get("any_words") or ()), channels, dict(raw.get("track") or {}),
                  int((raw.get("registry") or {}).get("stale_days") or 120), tuple(dict(s) for s in raw.get("price_source") or ()),
                  tuple(dict(s) for s in raw.get("extra_source") or ()), dict(tax), rates,
                  tuple(dict(g) for g in raw.get("giftcard") or ()), tuple(dict(c) for c in raw.get("card_offer") or ()),
                  tuple(str(c) for c in (raw.get("wallet") or {}).get("cards") or ()))


def load(path: Path = PATH) -> Config:
    try:
        raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:  # TOMLDecodeError / non-UTF-8 (UnicodeDecodeError) are both ValueError
        raise BuyError(f"{Path(path).name} unreadable: {type(e).__name__}") from None
    try:
        return parse_config(raw)
    except BuyError:
        raise
    except (TypeError, ValueError, AttributeError, KeyError) as e:  # valid TOML with wrong field types: also unreadable (must not break normal deals lookups)
        raise BuyError(f"{Path(path).name} malformed: {type(e).__name__}") from None


# ---------------------------------------------------------------- recognise the question / extract conditions (Chinese keyword parsers by design)

WANT_RE = re.compile(
    r"(?:最近|打算|准备|计划|正在|这两天|过几天|年底|下个?月)?\s*(?:想要?|要|需要|准备|打算|考虑|计划)\s*(?:在[^\s买,,。]{1,10})?"
    r"\s*(?:买|入手|购入|购买|换)(?![了过到不])\s*(?:一[台部个只块件副]|个|台|部|只|新的?)?\s*(?P<item>[^,，。!！?？;；\n]{1,60})")
CHEAP_RE = re.compile(
    r"(?P<item>[^,，。!！?？;；\n]{1,60}?)\s*(?:要|应该|该)?\s*(?:在哪[里儿]?|去哪[里儿]?|怎么|如何|哪里)\s*(?:买|入手)\s*(?:才|会)?\s*(?:最|比较|更)?\s*(?:便宜|划算|省钱|实惠)"
    r"|(?P<item3>[^,，。!！?？;；\n]{1,60}?)\s*(?:最|比较|更)\s*(?:便宜|划算|省钱|实惠)\s*(?:的)?\s*(?:怎么|如何|在哪[里儿]?|去哪[里儿]?|哪里)\s*(?:买|入手)"
    r"|(?:买|入手)\s*(?P<item2>[^,，。!！?？;；\n]{1,60}?)\s*(?:最|比较|更)\s*(?:便宜|划算|省钱|实惠)")
#: Trailing text cut from the item name ("...cheapest path", "...how to buy cheapest", "..., in Canada")
ITEM_TAIL_RE = re.compile(r"\s*(?:(?<=\s)(?:预算|渠道|容量|规格).*|的?(?:最便宜|最划算|便宜|划算).*|怎么买.*|如何买.*|在哪[里儿]?买.*|去哪[里儿]?买.*|哪里买.*|有什么.*|"
                          r"有没有.*|的?(?:路径|买法|方法|渠道).*|了|吗|呢|啊|吧|哈|呀)\s*$")
NOT_ITEM_RE = re.compile(r"什么|哪个|哪张|哪种|几个|多少|不要|不买|要不要|买不买|礼物给")
#: Asking whether to buy / already bought - not looking for the cheapest way
NOT_ASK_RE = re.compile(r"要不要买|买不买|该不该买|值不值得?买|值得买吗|已经买|买过|买了(?!.{0,6}(?:最便宜|怎么))")


def _hit(text: str, words) -> list[str]:
    return [w for w in words if C.hits(text, (w,))]


#: Emails / links / long numbers (order numbers, phones) inside the item name: never stored in job records or sent to
#: Best Buy as a search term
PRIVATE_RE = re.compile(r"(?i)[\w.+-]+@[\w-]+(?:\.[\w-]+)+|[a-z][a-z0-9+.-]*://\S+|www\.\S+|\d[\d\s-]{6,}\d|\d{2,}(?:[.\s-]\d{2,}){2,}")
STRIP = " ,\uFF0C\u3002.\u3001:\uFF1A"


def _clean_item(s: str, cfg: Config) -> str:
    t = " ".join(PRIVATE_RE.sub(" ", s or "").split())
    for _ in range(3):
        t2 = ITEM_TAIL_RE.sub("", t).strip(STRIP)
        if t2 == t:
            break
        t = t2
    for words in cfg.countries.values():  # drop the country from "iPhone 17 Pro Max in Canada"
        for w in words:
            t = re.sub(r"(?:在|去)\s*" + re.escape(w) + r"(?:买|的|站)?|" + re.escape(w) + r"\s*(?:买|的|站)|\s" + re.escape(w) + r"\s*$",
                       " ", t, flags=re.I) if C.hits(t, (w,)) else t     # also drop a lone country word at the end; keep it mid-name (Canada Goose)
    t = re.sub(r"^(?:一[台部个只块件副]|个|台|部|只|新的?)\s*", "", " ".join(t.split()))
    return t.strip(STRIP)[:ITEM_MAX]


def item_of(text: str, cfg: Config) -> str:
    """Item name in the question ("" if none)."""
    q = text or ""
    if NOT_ASK_RE.search(q):
        return ""
    for rx in (WANT_RE, CHEAP_RE):
        for m in rx.finditer(q):
            raw = m.groupdict().get("item") or m.groupdict().get("item2") or m.groupdict().get("item3") or ""
            it = _clean_item(raw, cfg)
            if it and not NOT_ITEM_RE.search(it) and re.search(r"[A-Za-z0-9一-鿿]", it):
                return it
    return ""


def wanted(question: str, cfg: Config | None = None) -> bool:
    """"Want to buy X / cheapest way to buy X"; unreadable registry -> False (never fail the lookup)."""
    try:
        cfg = cfg or load()
    except BuyError:
        return False
    return bool(item_of(question, cfg))


def product_of(item: str, cfg: Config) -> Product:
    low = (item or "").lower()
    for p in cfg.products:
        if p.id != "other" and any(C.hits(low, (a,)) for a in p.aliases):
            return p
    return cfg.products[-1]


@dataclass(frozen=True)
class Ask:
    item: str
    product: str
    country: str = ""  # CA / US / CN; "" = not stated / two stated
    spec: str = ""
    budget: str = ""  # "不限" (any) / "2000 以内" (under 2000) / ""
    channels: tuple[str, ...] = ()
    asked: bool = False  # conditions already asked once (unstated budget / channels = any)

    def as_dict(self) -> dict:
        return {"item": self.item, "product": self.product, "country": self.country, "spec": self.spec,
                "budget": self.budget, "channels": list(self.channels), "asked": self.asked}


SPEC_NORM_RE = re.compile(r"(\d+)\s*(g|gb|g版|t|tb)\b", re.I)


def _spec(text: str, p: Product) -> str:
    if p.spec_re is None:
        return ""
    m = p.spec_re.search(text or "")
    if not m:
        return ""
    s = m.group(0)
    n = SPEC_NORM_RE.fullmatch(s.strip())
    if n:
        return n.group(1) + ("TB" if n.group(2).lower().startswith("t") else "GB")
    return " ".join(s.split())


BUDGET_RE = re.compile(r"预算\s*(?:是|在|大概|大约|约|差不多)?\s*[$¥]?\s*(\d[\d,]*(?:\.\d+)?)\s*(k|千|w|万)?|"
                       r"[$¥]?\s*(\d[\d,]*(?:\.\d+)?)\s*(k|千|w|万)?\s*(?:刀|加元|加币|美元|美金|块|元)?\s*(?:以内|以下|之内|内)")


def _budget(text: str, cfg: Config) -> str:
    t = text or ""
    m = BUDGET_RE.search(t)
    if m:
        num = (m.group(1) or m.group(3) or "").replace(",", "")
        unit = (m.group(2) or m.group(4) or "").lower()
        try:
            v = float(num) * {"k": 1000, "千": 1000, "w": 10000, "万": 10000}.get(unit, 1)
        except ValueError:
            v = 0
        if v > 0:
            return f"{v:,.0f} 以内"
    if re.search(r"预算[^,,。;;\n]{0,6}?(?:" + "|".join(map(re.escape, cfg.any_words or ("不限",))) + ")", t) \
            or re.search(r"(?:不限|没有?)\s*预算", t):
        return "不限"
    return ""


def _channels(text: str, cfg: Config) -> tuple[str, ...]:
    t = text or ""
    if re.search(r"渠道[^,,。;;\n]{0,6}?(?:" + "|".join(map(re.escape, cfg.any_words or ("不限",))) + ")", t) \
            or re.search(r"(?:哪里|哪儿|什么渠道|渠道)(?:买)?都(?:行|可以)", t):
        return ("不限",)
    return tuple(name for name, als in cfg.channels.items() if any(_accepted(t, a) for a in _hit(t, als)))


NEG_CH_RE = re.compile(r"(?:不要|不用|不考虑|别|不去|除了|排除)\s*$")


def _accepted(text: str, alias: str) -> bool:
    """A channel word right after "don't want / not / except" = excluded, not accepted."""
    low = text.lower()
    for m in re.finditer(re.escape(alias.lower()), low):
        if not NEG_CH_RE.search(text[max(0, m.start() - 6):m.start()]):
            return True
    return False


def _country(text: str, cfg: Config) -> str:
    got = [c for c in COUNTRIES if _hit(text or "", cfg.countries[c])]
    return got[0] if len(got) == 1 else ""


def parse(text: str, cfg: Config, *, item: str = "", asked: bool = False) -> Ask | None:
    """Question (or text assembled from the thread) -> Ask; no item -> None."""
    it = item or item_of(text, cfg)
    if not it:
        return None
    p = product_of(it, cfg)
    spec = _spec(text, p)
    shown = it
    if spec:  # move a spec inside the item name to spec ("iPhone 17 Pro Max 256G")
        shown = " ".join((p.spec_re.sub(" ", it) if p.spec_re else it).split()) or it
    rest = text.replace(it, " ") if it and it in text else text  # country words inside the item name (Canada Goose) are not the place of purchase
    return Ask(shown, p.id, _country(rest, cfg), spec, _budget(text, cfg), _channels(text, cfg), asked)


def merge(base: Ask, more: Ask | None) -> Ask:
    if more is None:
        return base
    return replace(base, country=more.country or base.country, spec=more.spec or base.spec,
                   budget=more.budget or base.budget, channels=more.channels or base.channels)


def missing(ask: Ask, cfg: Config) -> list[tuple[str, str]]:
    """-> [(key, question)]: country and spec (for spec'd products) are always asked; budget / channels only if not
    asked yet."""
    p = cfg.product(ask.product)
    out = []
    if not ask.country:
        out.append(("country", "在哪国买:" + " / ".join(cfg.country_names[c] for c in COUNTRIES)))
    if p.spec_re is not None and not ask.spec:
        out.append(("spec", f"要哪个{p.spec_label}:{p.spec_examples}"))
    if not ask.asked and not ask.budget:
        out.append(("budget", "预算大概多少(不限也行)"))
    if not ask.asked and not ask.channels:
        out.append(("channels", "能接受哪些渠道:官网、Best Buy / Costco 这类商家、运营商合约、开箱 / 翻新(都行也可以)"))
    return out


def settle(ask: Ask) -> Ask:
    """Budget / channels still unanswered after one round = unrestricted (stated in the reply)."""
    return replace(ask, budget=ask.budget or "不限", channels=ask.channels or ("不限",))


def label(ask: Ask, cfg: Config) -> str:
    """e.g. "iPhone 17 Pro Max · <country name> · 256GB"."""
    return " · ".join(x for x in (ask.item, cfg.country_names.get(ask.country, ""), ask.spec) if x)


def canonical(ask: Ask, cfg: Config) -> str:
    """Build the full query (parsing it again yields the same conditions; the exit gate has Elsa / code look it up with it)."""
    p = cfg.product(ask.product)
    parts = [f"我要买 {ask.item}"]
    if ask.country:
        parts.append(f"在{cfg.country_names[ask.country]}买")
    if ask.spec:
        parts.append(f"{p.spec_label or '规格'} {ask.spec}")
    parts.append(f"预算{ask.budget or '不限'}")
    parts.append("渠道" + ("、".join(ask.channels) if ask.channels else "不限"))
    return ",".join(parts) + ",最便宜怎么买"


def key_of(ask: Ask) -> str:
    """Same question: item (whitespace-stripped, lowercased) + country + spec (the exit gate checks the lookup matches the ask)."""
    norm = re.sub(r"[\W_]+", "", ask.item.lower())
    return f"{ask.product}:{norm}:{ask.country}:{ask.spec.lower()}"


def job_key(ask: Ask) -> str:
    """Background-job dedup key: adds budget + channels (changing "refurbished is fine" to "official store only" must not
    be told the old plan was already delivered)."""
    return f"{key_of(ask)}:{ask.budget or '不限'}:{','.join(sorted(ask.channels)) or '不限'}"


# ---------------------------------------------------------------- follow-ups in the thread

MARK_RE = re.compile(r"要帮你找「(?P<item>[^」]{1,60})」(?:[(\uFF08](?P<known>[^)\uFF09]{0,80})[)\uFF09])?" + re.escape(NEED_MARK))
SPEAKER_LINE_RE = re.compile(r"^(?:【|[^\s::【〔]{1,20}[::]\s)")


def _user_text_after(thread: str, pos: int) -> str:
    """Text after pos in the thread that is not Gideon's (a multi-line Gideon reply runs until the next speaker)."""
    out, in_bot = [], True
    for ln in (thread or "")[pos:].splitlines():
        if ln.startswith(("Gideon:", "Gideon:")):
            in_bot = True
            continue
        if SPEAKER_LINE_RE.match(ln):
            in_bot = ln.startswith("【这个话题的根")
            if not in_bot:
                out.append(ln)
            continue
        if not in_bot:
            out.append(ln)
    return "\n".join(out)


def followup(question: str, thread: str, cfg: Config) -> Ask | None:
    """If Gideon asked the NEED_MARK question in the thread and this message (or a later owner message) supplies
    conditions -> the merged Ask; otherwise None."""
    ms = list(MARK_RE.finditer(thread or ""))
    if not ms:
        return None
    m = ms[-1]
    q = question or ""
    if not (_country(q, cfg) or _budget(q, cfg) or _channels(q, cfg) or any(_spec(q, p) for p in cfg.products)
            or any(w in q for w in cfg.any_words)):
        return None  # not supplying conditions (asking something else): never pull it into the buy flow
    item = m.group("item")
    out = parse(m.group("known") or "", cfg, item=item, asked=True)
    if out is None:
        return None
    for ln in [*_user_text_after(thread, m.end()).splitlines(), q]:  # merge message by message in order: later ones override earlier ones
        if ln.strip():
            out = merge(out, parse(ln, cfg, item=item, asked=True))
    return out


def ask_of(question: str, thread: str = "", cfg: Config | None = None) -> Ask | None:
    """For the exit gate: this message is a buy request (including follow-up conditions in the thread) -> Ask; otherwise
    None. Unreadable registry -> None."""
    try:
        cfg = cfg or load()
    except BuyError:
        return None
    q = question or ""
    a = parse(q, cfg) if item_of(q, cfg) else None
    if a is not None:
        f = followup(q, thread, cfg) if thread else None
        if f is not None and key_of(replace(f, country="", spec="")) == key_of(replace(a, country="", spec="")):
            return merge(f, a)
        return a
    return followup(q, thread, cfg) if thread else None


# ---------------------------------------------------------------- start the background job (records reuse live search's Store / claim / begin_push)

def state_root() -> Path:
    """Job record directory (registered as deals-buy-jobs in config/records.toml)."""
    from ..agents.base import state_dir
    return state_dir() / "deals" / "buy"


def log_path() -> Path:
    from ..agents.base import state_dir
    return state_dir() / "deals" / "buy.log"


def job_argv(job: str) -> list[str]:
    return [str(ROOT / "bin" / "gideon-python"), str(ROOT / "services" / "deals_kb" / "buy.py"), "run", "--job", job]


def spawn_real(job: str) -> None:
    """Start the background job with setsid -f (as live.spawn_real: survives a Feishu bot restart); raises OSError on failure."""
    log = log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as out:
        r = subprocess.run(["setsid", "-f", *job_argv(job)], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                           close_fds=True, timeout=10, cwd=str(ROOT))
    if r.returncode != 0:
        raise OSError(f"setsid exit code {r.returncode}")


def default_starter():
    return None if "pytest" in sys.modules else spawn_real


def decide(recs: list[dict], key: str, now: datetime, *, redo: bool = False) -> tuple[str, dict | None]:
    """-> (new / running / done / unsure, record). Same time limits as live.decide, matching the same question by key only;
    redo = "re-check" (a running job is still awaited)."""
    mine = sorted((r for r in recs if r.get("kind") == "buy" and (r.get("job_key") or r.get("key")) == key),
                  key=lambda r: r.get("started_at") or "", reverse=True)
    for r in mine:
        st = r.get("status")
        if st == "running":
            if r.get("claimed_at") and L._age_s(r, "claimed_at", now) < L.RUNNING_MAX_S:
                return "running", r
            if not r.get("claimed_at") and L._age_s(r, "started_at", now) < L.CLAIM_WAIT_S:
                return "running", r
            continue
        if st == "pushing":
            if L._age_s(r, "claimed_at", now) < L.RUNNING_MAX_S:
                return "running", r
            # UNSURE_TTL_S counts after RUNNING_MAX_S has elapsed, from claim time (the shared RUNNING_MAX_S was raised to 30 minutes, and
            # counting UNSURE_TTL_S from start would leave no "unconfirmed" window: a pushed-but-unrecorded one would be restarted and pushed again)
            if L._age_s(r, "claimed_at", now) < L.RUNNING_MAX_S + L.UNSURE_TTL_S:
                return "unsure", r
            continue
        if st in ("done", "failed") and r.get("push") == "unknown" and L._age_s(r, "finished_at", now) < L.UNSURE_TTL_S:
            return "unsure", r
        if redo:
            continue
        if st == "done" and L.delivered(r) and L._age_s(r, "finished_at", now) < DONE_TTL_S:
            return "done", r
    return "new", None


def new_record(ask: Ask, *, actor: str, now: datetime, mode: str = "ask", track: str = "") -> dict:
    key = key_of(ask)
    job = f"{hashlib.sha256(job_key(ask).encode()).hexdigest()[:12]}-{int(now.timestamp())}"
    return {"job": job, "kind": "buy", "key": key, "job_key": job_key(ask), "ask": ask.as_dict(), "status": "running", "actor": actor, "mode": mode,
            "track": track, "started_at": now.isoformat()}


def ask_from(d: dict) -> Ask:
    return Ask(str(d.get("item") or ""), str(d.get("product") or "other"), str(d.get("country") or ""), str(d.get("spec") or ""),
               str(d.get("budget") or ""), tuple(str(x) for x in d.get("channels") or ()), bool(d.get("asked")))


def start(ask: Ask, *, actor: str, principal: str, now: datetime, redo: bool = False, spawn=None, store: L.Store | None = None) -> dict:
    """-> {state: started / running / done / unsure / error / not_owner, job, rec}. Only started from entry points where
    the owner asks directly (as live search)."""
    if actor != L.OWNER or principal.split(":", 1)[0] not in L.PRINCIPAL_KINDS:
        return {"state": "not_owner"}
    store = store or L.Store(state_root())
    spawn = spawn if spawn is not None else default_starter()
    with store.lock():
        store.prune(now)
        st, rec = decide(store.all(), job_key(ask), now, redo=redo)
        if st != "new":
            return {"state": st, "job": rec["job"], "rec": rec}
        rec = new_record(ask, actor=actor, now=now)
        if spawn is None:
            return {"state": "error", "why": "这台机器起不了后台任务"}
        store.save(rec)
    try:
        spawn(rec["job"])
    except Exception as e:  # can't start: record failed, reply honestly (never fail the lookup)
        with store.lock():
            r = store.load(rec["job"]) or rec
            r.update(status="failed", push="none", finished_at=now.isoformat(), why=f"后台任务没起来:{type(e).__name__}")
            store.save(r)
        return {"state": "error", "why": "后台任务没起来"}
    return {"state": "started", "job": rec["job"], "rec": rec}


# ---------------------------------------------------------------- Elsa's reply (code-built; the exit gate checks against it / falls back to it)

def _coverage(cfg: Config, table: S.Table | None) -> tuple[list[str], list[str]]:
    """-> (source names to query, unconnected "name(reason)"): the source table + this feature's extra lookups
    (portal comparison / merchant prices / registry)."""
    on, off = [], []
    for s in (table.sources if table else ()):
        (on if s.connected else off).append(s.name if s.connected else f"{s.name}({s.why})")
    on += [str(x.get("name")) for x in cfg.extra_sources]
    return on, off


def _money(v, country: str) -> str:
    return f"{SYMBOL.get(country, '$')}{float(v):,.2f}"


def render(state: str, ask: Ask, cfg: Config, *, rec: dict | None = None, need: list | None = None, table: S.Table | None = None,
           now: datetime | None = None, why: str = "") -> tuple[str, list[str]]:
    """-> (three-section plain-language reply, key points the exit gate requires in the reply)."""
    lab = _short(label(ask, cfg))
    on, off = _coverage(cfg, table)
    cover = f"按撸毛来源总表和比价逐个查:{'、'.join(on)}" + (f";没查:{'、'.join(off)}" if off else "")
    defaults = [w for w, v in (("预算", ask.budget), ("渠道", ",".join(ask.channels))) if v == "不限"]
    note = f"{'、'.join(defaults)}按不限算。" if defaults else ""  # unanswered after one round also becomes "any", stated in the reply (never decide silently)
    ro = "我只读,不替你下单、不激活 offer、不买礼品卡。"
    if state == "need":
        known = ";".join(x for x in (f"在{cfg.country_names[ask.country]}买" if ask.country else "",
                                      f"{cfg.product(ask.product).spec_label.split('(')[0]} {ask.spec}" if ask.spec else "",
                                      f"预算{ask.budget}" if ask.budget else "",
                                      f"渠道{'、'.join(ask.channels)}" if ask.channels else "") if x)     # record what is known in the follow-up so the later answer can pick it up
        qs = "".join(f"{'①②③④'[i]} {q}?" for i, (_, q) in enumerate(need or []))
        head = f"要帮你找「{ask.item}」" + (f"({known})" if known else "") + NEED_MARK
        head += ",先确认几件事再查,不瞎猜。" if len(head) <= HEAD_MAX - 14 else "。"     # conclusion <= 80 chars; ⛔ never truncate the item name (follow-ups in the thread rely on it)
        text = (f"结论:{head}\n"
                f"发生了什么:还没开始查,缺的条件:{'、'.join(k for k in _need_names(need or []))}。\n"
                f"要你做什么:回我一句就行:{qs}")
        return text, [ask.item] + [n for n in _need_names(need or [])]
    if state == "started":
        return (f"结论:开始查「{lab}」现在最便宜的买法,查完(一般 5–10 分钟)私信你完整路径。\n"
                f"发生了什么:{cover}。{note}\n要你做什么:等私信就行。{ro}"), [ask.item, "私信"]
    if state == "running":
        return (f"结论:「{lab}」正在查,查完私信你完整路径。\n发生了什么:{cover}。\n要你做什么:等私信就行。{ro}"), [ask.item, "在查"]
    if state == "unsure":
        return (f"结论:「{lab}」刚查完,但私信没确认发出去。\n发生了什么:推送结果不明,我没重发(怕重复打扰)。\n"
                "要你做什么:看一眼 Elsa 私信有没有;没有的话过半小时再问我一次。"), [ask.item, "没确认"]
    if state == "done":
        best = ((rec or {}).get("plan") or {}).get("best") or {}
        when = _when((rec or {}).get("finished_at"), now)
        if best.get("final") is not None and not ((rec or {}).get("plan") or {}).get("degraded"):
            price = _money(best["final"], ask.country)
            head = f"结论:「{_short(lab)}」现在最便宜到手约 {price},完整路径{when}已私信你。"
            what = f"最便宜是「{_short(str(best.get('title') or ''))}」" + (f",省 {_money(best['saved'], ask.country)}" if best.get("saved") else "")
            must = [ask.item, price]
        else:
            head = f"结论:「{_short(lab)}」{when}查过,没整理出叠加方案,私信里是能直接算的保底路径。"
            what, must = "保底路径只有标价和返利网两层", [ask.item, "保底"]
        return (head + f"\n发生了什么:{what};{cover}。\n"
                f"要你做什么:照私信里的步骤办;要重查说「重新查」;想每天 / 每周盯着说「每天帮我盯」。{ro}"), must
    if state == "not_owner":
        return ("结论:想买东西找最便宜路径这个只给 Alex 查(查完私信他),这次没起。\n发生了什么:没开始查。\n"
                "要你做什么:让 Alex 来问就行。"), ["Alex"]
    return (f"结论:「{lab}」这次没查成:{why or '后台任务没起来'}。\n发生了什么:没开始查。\n"
            "要你做什么:过几分钟再问我一次。"), [ask.item, "没查成"]


def _short(s: str, cap: int = 36) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= cap else s[:cap - 1] + "…"


def _need_names(need: list) -> list[str]:
    names = {"country": "在哪国买", "spec": "规格", "budget": "预算", "channels": "渠道"}
    return [names.get(k, k) for k, _ in need]


def _when(iso, now: datetime | None) -> str:
    from ..timeutil import home_tz
    t = L._ts(iso)
    if t is None:
        return ""
    tz = home_tz()
    lt, n = t.astimezone(tz), (now or datetime.now(timezone.utc)).astimezone(tz)
    day = "今天" if lt.date() == n.date() else f"{lt.month}月{lt.day}日"
    return f"{day} {lt:%H:%M} "


def search(query: str, *, actor: str, principal: str, now: datetime, spawn=None, store: L.Store | None = None,
           cfg: Config | None = None, table: S.Table | None = None) -> dict:
    """Buy branch of deals.search -> tool result (qtype = buy)."""
    cfg = cfg or load()
    ask = parse(query, cfg)
    if ask is None:
        raise BuyError("问句里没认出要买什么")
    need = missing(ask, cfg)
    if any(k in ("country", "spec") for k, _ in need) or (need and not ask.asked):
        text, must = render("need", ask, cfg, need=need)
        state, rec = "need", None
    else:
        ask = settle(ask)
        r = start(ask, actor=actor, principal=principal, now=now, redo=bool(REDO_RE.search(query or "")), spawn=spawn, store=store)
        state, rec = r["state"], r.get("rec")
        text, must = render(state, ask, cfg, rec=rec, table=table, now=now, why=r.get("why", ""))
    res = {"qtype": "buy", "buy": {"state": state, "ask": ask.as_dict(), "key": key_of(ask), "label": label(ask, cfg),
                                   "canonical": canonical(ask, cfg), "must": must, **({"job": rec["job"]} if rec else {}),
                                   **({"best": (rec.get("plan") or {}).get("best")} if rec and state == "done" else {})},
           "answer": text, "rules": RULES}
    return res


RULES = ("回答规则(想买东西找最便宜路径,出口由代码核):照抄结果里的 answer;缺条件就原样问(国家 / 规格 / 预算 / 渠道),"
         "⛔ 自己猜条件、⛔ 凭印象给价格或手段;已开始查就说查完私信。")


def problem(text: str, res: dict) -> str | None:
    """Elsa's reply must cover the code reply's key points (item, missing conditions / progress / final price); failing ->
    plain-language reason (Chinese, fed back to Elsa)."""
    b = res.get("buy") or {}
    t = text or ""
    miss = [m for m in b.get("must") or [] if m and m not in t]
    if miss:
        return f"回答没说到「{'」「'.join(miss[:3])}」:照抄 deals__search 结果里的 answer"
    if b.get("state") == "need" and (not re.search(r"[?\uFF1F]", t) or NEED_MARK not in t):
        # the NEED_MARK sentence is the fixed phrase follow-ups attach to (followup recognises the thread by it)
        return "条件还没问清:照抄 answer 把缺的条件问出来(那句「要帮你找「…」现在最便宜的买法」要原样保留)"
    if b.get("state") in ("started", "running") and (PRICE_CLAIM_RE.search(t) or G_MONEY_RE.search(t)):
        return "还在查,⛔ 先说价格或路径:照抄 answer"
    return None


#: Quoting a price / path while still searching (the code reply's own "start checking ... NEED_MARK" must not count as a quote)
PRICE_CLAIM_RE = re.compile(r"到手(?:约|价)|最便宜的?是|现在最便宜(?![的]?买法)|最划算的?是")
G_MONEY_RE = re.compile(r"[$¥]\s?\d|\d\s*(?:加元|加币|美元|刀|元)")


def fits(ask: Ask, res: dict, cfg: Config | None = None) -> bool:
    """The lookup matches the ask: item + country + spec agree; if conditions were already asked once and all required
    ones are present but the result is still "ask conditions" -> doesn't count (re-query with the full query)."""
    b = res.get("buy") or {}
    if b.get("key") != key_of(ask):
        return False
    if b.get("state") == "need" and ask.asked:
        try:
            cfg = cfg or load()
        except BuyError:
            return True
        return any(k in ("country", "spec") for k, _ in missing(ask, cfg))
    return True


def query_for(ask: Ask, question: str, cfg: Config | None = None) -> str:
    """Query used when the exit gate looks it up: conditions supplied in the thread (asked) -> the full canonical query
    (unstated = unrestricted); first ask -> the original question (ask everything missing at once)."""
    if not ask.asked:
        return (question or "")[:200]
    try:
        cfg = cfg or load()
    except BuyError:
        return (question or "")[:200]
    return canonical(settle(ask), cfg)


# ---------------------------------------------------------------- tracking intents (used by the exit gate; Chinese keyword parsers by design)

TRACK_REF_RE = re.compile(r"追踪\s*〔\s*T(\d{1,6})\s*〕")
T_ID_RE = re.compile(r"(?<![A-Za-z0-9])[Tt](\d{1,6})(?![A-Za-z0-9])")
CREATE_RE = re.compile(r"(?:每天|每日|天天|每周|每星期|每礼拜|定时|定期|隔天)\s*(?:帮我|给我|替我)?\s*(?:盯|追踪|跟踪|关注|看一?下|看看|推|提醒|查)"
                       r"|(?:帮我|给我)?\s*(?:盯着?|追踪|跟踪)(?:一下|着)?")
#: Creating a tracker must also mention price / path (so "remind me daily to take medicine" isn't pulled into the deals
#: gate), or the thread is a buy DM / condition question
PRICE_RE = re.compile(r"最便宜|便宜|价格|价钱|路径|降价|到手|买法|offer|优惠|撸毛")
CANCEL_RE = re.compile(r"取消[^,，。]{0,20}(?:追踪|盯)|取消\s*[Tt]\d|(?:不用|别|不要)\s*再?\s*(?:盯|追踪)")
SHORT_CANCEL_RE = re.compile(r"^\s*(?:取消|取消吧|取消掉|不要了|不用了|停了?吧?|别推了|别盯了|不用盯了|买到了|已经买了|买了)\s*[。.!！~～]*\s*$")
LIST_RE = re.compile(r"在盯[^,，。]{0,6}(?:哪些|什么|几个)|(?:哪些|什么|几个)[^,，。]{0,6}在盯|追踪[^,，。]{0,6}(?:哪些|几个|列表|清单)")


def track_intent(question: str, thread: str = "") -> tuple[str, dict] | None:
    """-> ("create" | "cancel" | "list", known params) / None. Cancel target: T id in the question > "追踪〔T3〕" (tracking T3) pushed in
    the thread > item words in the question."""
    q = question or ""
    if LIST_RE.search(q) and not CANCEL_RE.search(q):
        return "list", {}
    refs = TRACK_REF_RE.findall(thread or "")
    if CANCEL_RE.search(q) or (refs and SHORT_CANCEL_RE.match(q)):
        m = T_ID_RE.search(q)
        if m:
            return "cancel", {"id": f"T{int(m.group(1))}"}
        rest = re.sub(r"取消|追踪|盯|订阅|那个|这个|的|吧|了|帮我|不用|别|再|[\s,\uFF0C\u3002]", "", q)
        if refs and (SHORT_CANCEL_RE.match(q) or not rest):
            return "cancel", {"id": f"T{int(refs[-1])}"}
        return "cancel", ({"item": rest} if rest else {})
    plan_thread = "追踪用:" in (thread or "") or NEED_MARK in (thread or "")
    if CREATE_RE.search(q) and (PRICE_RE.search(q) or plan_thread):
        return "create", {"every": "weekly" if re.search(r"每周|每星期|每礼拜", q) else "daily"}
    return None


def _track_calls(calls: list[dict], cap: str) -> list[dict]:
    return [c for c in calls or [] if c.get("capability") == cap]


def _receipt(c: dict) -> tuple[str, dict]:
    r = c.get("result") or {}
    res = (r.get("receipt") or {}).get("result")
    return str(r.get("status") or c.get("status") or ""), res if isinstance(res, dict) else {}


TRACK_TOOL_HINT = "(工具里没有就先调 gideon_list_all_capabilities 拿到全部工具)"


def track_problem(text: str, intent: tuple[str, dict], calls: list[dict]) -> str | None:
    """Tracking: this turn must have called the matching capability, and the reply must mention ids and read-back results
    (never claim cancelled / created without the call)."""
    kind, known = intent
    t = text or ""
    cap = {"create": "deals.track", "cancel": "deals.untrack", "list": "deals.tracks"}[kind]
    cs = _wanted_calls(calls, cap, kind, known)
    if not cs:
        how = {"create": "调 deals__track 建追踪(item / country / every,规格看话题里那条私信的「追踪用」一行)",
               "cancel": "调 deals__untrack 取消" + (f"(id={known['id']})" if known.get("id") else "(id 或 item)"),
               "list": "调 deals__tracks 列出现有追踪"}[kind]
        return f"这是要{_kind_word(kind)}:{how},按读回结果答{TRACK_TOOL_HINT}"
    st, res = _receipt(cs[-1])
    if st == "needs_clarification":  # Elsa's write ops on Feishu are held until the owner replies to confirm: never claim it's done
        return f"这次只是挂起待确认,⛔ 说已{_kind_word(kind)}" if DONE_RE.search(t) else None
    if st == "succeeded":
        ids = [str(x) for x in res.get("ids") or ()]
        miss = [i for i in ids if not re.search(rf"(?<![A-Za-z0-9])[Tt]{re.escape(i.lstrip('Tt'))}(?!\d)", t)]  # T10 must not count as mentioning T1
        if miss:
            return f"回答没说到追踪编号 {'、'.join(miss[:3])}:照抄 {cap.replace('.', '__')} 结果里的 answer"
        if kind == "cancel" and not re.search(r"取消|不再|停", t):
            return "取消成了,回答要说已取消:照抄 answer"
        if kind == "cancel" and known.get("item") and _norm(known["item"]) not in _norm(str((res.get("sub") or {}).get("label") or "")):
            return f"取消的是「{(res.get('sub') or {}).get('label')}」,不是你要的「{known['item']}」:再按编号取消"   # wrong subscription cancelled
        return None
    if st == "unknown":
        return None if re.search(r"没确认|不确定|未确认", t) else "结果没确认:如实说「已提交但没确认」,⛔ 说已办好"
    if DONE_RE.search(t):
        return f"{cap} 没做成,⛔ 说已{_kind_word(kind)}:照抄结果原因"
    return None


DONE_RE = re.compile(r"已(?:经)?(?:取消|建好|建了|设好|开始(?:每[天周])?盯|停)|取消成功|成功取消|建好了|取消了")


def _wanted_calls(calls: list[dict], cap: str, kind: str, known: dict) -> list[dict]:
    """The matching calls this turn: cancelling T3 only accepts a cancel of T3 (never a T4 receipt);
    a weekly tracker only accepts every = weekly (a daily one doesn't count)."""
    cs = [c for c in _track_calls(calls, cap) if c.get("status") != "read_card_first"]
    if kind == "cancel" and known.get("id"):
        cs = [c for c in cs if str(_args(c).get("id") or "").upper() == known["id"].upper()]
    if kind == "create" and known.get("every"):
        cs = [c for c in cs if str(_args(c).get("every") or "daily") == known["every"]]
    return cs


def track_hint(intent: tuple[str, dict]) -> dict:
    """deals.search got a tracking question (the bot's code lookup takes this path when the model is unavailable): never
    answer from the offer KB; say honestly that nothing was done and which capability to call."""
    kind, known = intent
    cap = {"create": "deals__track", "cancel": "deals__untrack", "list": "deals__tracks"}[kind]
    text = (f"结论:这轮没{_kind_word(kind)}成。\n发生了什么:{_kind_word(kind)}要用专门的工具({cap}),查撸毛知识库办不了,什么都没改。\n"
            "要你做什么:过一会儿再说一次" + (f"「取消 {known['id']}」" if known.get("id") else "") + "。")
    return {"qtype": "track_hint", "track": {"kind": kind, **known}, "answer": text, "rules": RULES}


def track_query(intent: tuple[str, dict]) -> str:
    """Query for the exit gate's lookup: lets deals.search recognise it as tracking (with the id)."""
    kind, known = intent
    return {"create": "每天帮我盯最便宜路径", "cancel": f"取消追踪 {known.get('id') or ''}".strip(), "list": "我在盯哪些"}[kind]


def _norm(s: str) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def _args(c: dict) -> dict:
    a = c.get("args")
    if isinstance(a, str):
        try:
            a = json.loads(a or "{}")
        except ValueError:
            a = {}
    return a if isinstance(a, dict) else {}


def _kind_word(kind: str) -> str:
    return {"create": "建追踪", "cancel": "取消追踪", "list": "列出追踪"}[kind]


def track_fallback(intent: tuple[str, dict], calls: list[dict]) -> str:
    """Still failing after a rejection: with a receipt, use the capability's own answer; otherwise say honestly it wasn't done."""
    kind, known = intent
    cap = {"create": "deals.track", "cancel": "deals.untrack", "list": "deals.tracks"}[kind]
    cs = _wanted_calls(calls, cap, kind, known)
    if cs:
        st, res = _receipt(cs[-1])
        if st == "succeeded" and res.get("answer"):  # only copy the capability's answer when read-back confirmed (with unknown the answer exists but must not be claimed done)
            return str(res["answer"])
        held = "待确认" in str((cs[-1].get("result") or {}).get("message") or "")
        if st == "needs_clarification" and not held:  # rejected for missing params (nothing held): never ask the owner to confirm
            return f"结论:这次没{_kind_word(kind)}成。\n发生了什么:参数不全,什么都没改。\n要你做什么:再说清楚一次(商品、国家、规格)。"
        if st == "needs_clarification":
            return (f"结论:{_kind_word(kind)}已挂起,等你确认。\n发生了什么:写操作要你回「做」才执行,现在还没改。\n"
                    "要你做什么:回「做」就执行;不要了回别的就作废。")
        why = str((cs[-1].get("result") or {}).get("message") or "")[:120]
        if st == "unknown":
            return f"结论:{_kind_word(kind)}已提交但没确认生效。\n发生了什么:读回没对上,我没重试。\n要你做什么:问我「我在盯哪些」看一眼。"
        return f"结论:这次没{_kind_word(kind)}成。\n发生了什么:{why or '工具没做成'}。\n要你做什么:再说一次就行。"
    again = {"create": "「每天帮我盯 <商品>(加拿大 / 美国 / 中国)」", "cancel": f"「取消 {known.get('id') or '<商品> 那个追踪'}」",
             "list": "「我在盯哪些」"}[kind]
    return f"结论:这轮没{_kind_word(kind)}成。\n发生了什么:我这轮没调成对应的工具,所以什么都没改。\n要你做什么:再回一次{again}。"
