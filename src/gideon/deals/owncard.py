# -*- coding: utf-8 -*-
"""Spend task / progress of an already-opened card (design: docs/design/deals-owncard.md).

A question about one's own newly opened card must not be answered with the brand's point sales / discount lists, and a hotel promo
containing the card's brand words must not count as an answer that blocks the live search. The criteria here are all code:

- `asks`: the question asks the "spend task / progress of this card I already opened" (⛔ not to be treated as deal hunting and answered with a promo list).
- `identity`: concept groups that tell "which card" in the question (specific name + card type, business spellings merged into one group; intent words like
  sign-up bonus / credit card and program filler words like Honors / Rewards don't count). Unrecognized = unknown which card.
- `matches`: is a KB entry the sign-up bonus of this card: a card entry (sign-up bonus category / text says card) mentioning every card-name group;
  if the question says business card the entry must too; if not, business-card entries don't count (personal card ≠ business card).
- `need_live`: the target card has no validity-verified (active) entry -> live search is mandatory (unverified ⛔ doesn't count as answered).
- `progress`: where to check sign-up bonus progress (by issuer; generic wording if unrecognized)."""
from __future__ import annotations

import re
from datetime import date

from . import catalog as C
from . import kb as K

#: the sign-up bonus category ([[category]] id in config/deals_kb.toml): asking about an opened card's spend task searches the whole category (⛔ not the hotel node located by merchant name)
CATEGORY = "card-bonus"
INTENT = "owncard"
#: "I already opened / got approved / received the card"
OWNED_RE = re.compile(
    r"我(?:已经?|刚刚?|才|上个?月|之前|前几天|今年|去年)?\s*(?:开了|开的|办了|办的|批了|批的|申了|申的|申请了|下卡了?|拿到了?|拿的|有一?张)"
    r"|(?:已经|刚刚?)\s*(?:开了|批了|下卡|办了|申请了)|(?:卡|它)\s*(?:已经|刚)?\s*批了", re.I)
#: asking about the spend task / threshold / progress
TASK_RE = re.compile(
    r"开卡\s*(?:任务|奖励|礼|要求|门槛|进度|bonus)|(?:消费|刷卡)?任务|进度|门槛|还差|刷多少|花多少|消费多少|要刷|要花"
    r"|(?<![A-Za-z])(?:sub|welcome\s*(?:offer|bonus)|sign[- ]?up\s*bonus|bonus)(?![A-Za-z])", re.I)
#: asking about one's own card even without "I opened": "开卡任务", "开卡进度", "SUB 进度" (spend task / progress)
STRONG_RE = re.compile(r"开卡\s*(?:任务|进度)|(?:开卡奖励|welcome\s*offer|welcome\s*bonus|sub)\s*的?\s*进度", re.I)
#: intent words: they don't say which card (⛔ not used to identify the card)
INTENT_WORDS = {"开卡", "开卡奖励", "开卡礼", "开卡任务", "信用卡", "卡", "任务", "消费任务", "进度", "门槛", "要求", "奖励",
                "sign-up bonus", "sign up bonus", "signup bonus", "welcome bonus", "welcome offer", "sub", "credit card", "bonus",
                "offer", "card"}
#: intent phrases asking about a sign-up bonus (not necessarily of an opened card)
CARD_INTENT = {"开卡奖励", "开卡礼", "开卡", "开卡任务", "welcome bonus", "welcome offer", "sub", "sign-up bonus", "signup bonus",
               "sign up bonus"}
#: program names / filler words in card names: they don't say which card (e.g. Honors in "Hilton Honors"; KB entries often just write "希尔顿运通商务卡")
FILLER_WORDS = {"honors", "honours", "rewards", "reward", "card", "cards", "credit", "american", "express", "visa", "mastercard",
                "member", "membership"}
#: spellings of business card (any in the question = asking a business card; any in an entry = it is a business card)
BUSINESS = ("business", "biz", "商务卡", "商务", "商卡", "商业卡")
#: evidence for entries outside the sign-up bonus category (e.g. a co-branded card under a travel node) to count as sign-up bonus: must mention the bonus, a lone "卡" (card) doesn't count
#(e.g. "co-branded cardholders get 20% off rooms" ⛔ doesn't count)
CARD_WORDS = ("开卡", "welcome bonus", "welcome offer", "sub", "sign-up bonus", "signup bonus", "sign up bonus")
#: where to check progress: (words hit in the question / target entry, wording). Only verified ones; unknown issuer uses PROGRESS_DEFAULT.
#: the code answer / exit gate require the word "进度" (progress) in the reply (PROGRESS_RE), so the wording must contain it
PROGRESS = (
    (("amex", "american express", "运通", "hilton", "希尔顿", "delta", "达美"),
     "Amex App 里点这张卡,页面上有 Welcome Offer 进度(还差多少消费、到哪天);找不到就打卡背面的客服电话问"),
)
PROGRESS_DEFAULT = "登录发卡行 App / 网站看这张卡的开卡奖励进度;找不到就打卡背面的客服电话问"
#: the reply must say where to check progress: "进度" next to a place (app / website / support phone ...); just "progress unknown" doesn't count
PROGRESS_RE = re.compile(r"(?i)(?:app|网站|官网|客服|电话|账户|网银|邮件)[^。\n]{0,40}进度|进度[^。\n]{0,40}(?:app|网站|官网|客服|电话|账户|网银)")
#: a public offer's deadline ≠ the owner's own spending window (fixed sentence of the code answer; the exit gate treats it as fixed wording)
PERSONAL = "截止日是公开 offer 的申请截止日;你那份的消费期限从批卡算起,门槛以申请时页面和批卡邮件写的为准。"
LATIN_RUN_RE = re.compile(r"[A-Za-z][A-Za-z0-9&'+.-]*(?:\s+[A-Za-z][A-Za-z0-9&'+.-]*)*")
LABEL_MAX = 40


#: the question has card words (required when generic words "进度 / 任务 / 门槛" hit; ⛔ "I applied for a passport, how to check progress" doesn't count)
CARD_CTX_RE = re.compile(r"卡|运通|(?<![A-Za-z])(?:card|amex|visa|mastercard|mc|bonus|sub|offer|business|biz)(?![A-Za-z])", re.I)


def asks(question: str | None) -> bool:
    """Is it asking the "spend task / progress of a card I already opened"."""
    q = question or ""
    return bool(STRONG_RE.search(q) or (OWNED_RE.search(q) and TASK_RE.search(q) and CARD_CTX_RE.search(q)))


def _forms(g: dict) -> list[str]:
    return [str(f) for f in list(g.get("zh") or []) + list(g.get("en") or []) if str(f).strip()]


def _is_business(g: dict) -> bool:
    """This group means business card: a spelling is a business-card word, or contains one (the slang table's "商白" = Amex Business Platinum)."""
    return any(f.lower() in BUSINESS or C.hits(f, BUSINESS) for f in _forms(g))


def _only_business(g: dict) -> bool:
    return all(f.lower() in BUSINESS or f.lower() == "business card" for f in _forms(g))


def identity(query: str, cat: C.Catalog, gs: list[dict] | None = None) -> list[dict]:
    """Concept groups telling "which card" in the question (see module doc); business-card spellings merge into one group (kind = business, spellings = BUSINESS)."""
    if gs is None:
        from . import live as L                               # live in turn uses this module when deciding on a live search
        gs = L.groups(query, cat)
    out: list[dict] = []
    biz = False
    banks = {a.lower() for n in cat.nodes if n.category == CATEGORY for a in n.aliases}
    for g in gs:
        forms = {f.lower() for f in _forms(g)}
        if g.get("kind") == "merchant" and forms and not forms & banks:
            # catalog aliases that aren't issuers (Aeroplan / Bonvoy) = the co-brand party, also a word that identifies the card ("TD Aeroplan" ≠ "TD")
            out.append({"kind": "name", "zh": list(g.get("zh") or []), "en": list(g.get("en") or [])})
            continue
        if g.get("kind") not in ("name", "topic"):
            continue
        if not forms:
            continue
        if _is_business(g):
            biz = True
            if _only_business(g):           # "business / biz / 商务卡" alone only says the type; "商白" etc. also says which card, keep it for identification
                continue
        if forms & INTENT_WORDS or forms <= FILLER_WORDS:
            continue
        out.append({"kind": g["kind"], "zh": list(g.get("zh") or []), "en": list(g.get("en") or [])})
    if biz:
        out.append({"kind": "business", "zh": [w for w in BUSINESS if not w.isascii()], "en": [w for w in BUSINESS if w.isascii()]})
    if not any(g["kind"] != "business" for g in out):
        return []                           # only card type / issuer ("I opened an Amex Business card") = can't tell which card
    issuers = [n for n in cat.nodes if n.category == CATEGORY and not n.id.endswith("/" + C.OTHER) and C.hits(query or "", n.aliases)]
    if out and issuers:
        # the question names an issuer (both TD / CIBC have Aeroplan cards): the entry must be that issuer's (node or text); issuer only = card unrecognized
        al = [a for n in issuers for a in n.aliases]
        out.append({"kind": "issuer", "zh": [a for a in al if not a.isascii()], "en": [a for a in al if a.isascii()],
                    "nodes": [n.id for n in issuers]})
    return out


def key(query: str, cat: C.Catalog, gs: list[dict] | None = None) -> str:
    """Card-name key: first spellings of the identifying groups + named issuer nodes, sorted and joined (TD / CIBC Aeroplan cards ⛔ not the same key);
    unrecognized -> "". Used by live-search dedup (`live.card_key`) and by the exit gate to check "was the asked card searched"."""
    out = set()
    for g in identity(query, cat, gs):
        out |= set(g.get("nodes") or ()) if g.get("kind") == "issuer" else {(g["en"] or g["zh"])[0].lower()}
    return "|".join(sorted(out))


def same_card(want: str, got: str, covers: bool = False) -> bool:
    """Are two card-name keys (`key`) the same card: same card-name part, and issuer part equal or one side names no issuer ("Hilton Honors Business" and
    "amex 的 Hilton business" are the same); covers = got must name at least the issuers want names (exit gate: asked TD Aeroplan, searching only the issuer-less
    Aeroplan would mix in the CIBC one, ⛔ not accepted). Either side unrecognized -> False."""
    if not want or not got:
        return False
    def split(k: str) -> tuple[set[str], set[str]]:
        parts = set(k.split("|"))
        banks = {p for p in parts if p.startswith(CATEGORY + "/")}
        return parts - banks, banks
    (wn, wb), (gn, gb) = split(want), split(got)
    if wn != gn:
        return False
    if covers:
        return wb <= gb
    return wb == gb or not wb or not gb


def business(ident: list[dict]) -> bool:
    return any(g.get("kind") == "business" for g in ident)


def blob(v: dict) -> str:
    return " ".join(str(v.get(k) or "") for k in ("title", "merchant", "reward", "conditions", "content"))


def matches(v: dict, ident: list[dict]) -> bool:
    """Is this the sign-up bonus of the asked card (see module doc); empty ident (card unrecognized) = no."""
    if not ident or not isinstance(v, dict):
        return False
    b, node = blob(v), str(v.get("node") or "")
    if not (node.startswith(CATEGORY + "/") or C.hits(b, CARD_WORDS)):
        return False
    if not all((g.get("kind") == "issuer" and node in g.get("nodes", ())) or C.hits(b, g["zh"] + g["en"]) for g in ident):
        return False
    return business(ident) or not C.hits(b, BUSINESS)


def label(query: str, ident: list[dict]) -> str:
    """How to name this card in the reply: the English stretch of the question mentioning the specific name ("Hilton Honors Business"), keeping only identifying / filler / type words
    (⛔ never carry application numbers etc. verbatim: the label goes into the cloud prompt of the background summary); none -> first spellings of the groups joined."""
    names = [f for g in ident if g.get("kind") not in ("business", "issuer") for f in g["en"] + g["zh"]]
    ok = {w.lower() for g in ident for f in g["en"] for w in f.split()} | FILLER_WORDS | set(BUSINESS)
    runs = [" ".join(w for w in r.split() if w.lower().strip(".-'") in ok) for r in LATIN_RUN_RE.findall(query or "")]
    hit = [r for r in runs if r and C.hits(r, names)]
    out = max(hit, key=len) if hit else " ".join((g["zh"] or g["en"])[0] for g in ident if g.get("kind") not in ("business", "issuer"))
    if business(ident) and not C.hits(out, BUSINESS):
        out = (out + " 商务卡").strip()
    return out[:LABEL_MAX].strip() or "这张卡"


def progress(text: str) -> str:
    """Where to check sign-up bonus progress (text = question + target entry's merchant / title)."""
    return next((how for words, how in PROGRESS if C.hits(text or "", words)), PROGRESS_DEFAULT)


def active(v: dict, today: date | None) -> bool:
    """Validity-verified and already started (unverified ⛔ doesn't count: no end date means unverified)."""
    if not isinstance(v, dict) or v.get("status") != "active":
        return False
    start = K._day(v.get("start_day")) if v.get("start_day") else None
    return not (start and today and start > today)


def _no_content(v: dict) -> dict:
    return {k: x for k, x in v.items() if k != "content"}


def narrow(res: dict, query: str, cat: C.Catalog) -> dict:
    """KB lookup result -> keep only the target card's entries (other cards / promos are only counted, ⛔ not handed to Elsa to list), with intent / card (label, recognized or not, progress wording)."""
    ident = identity(query, cat)
    offers = [v for v in res.get("offers") or [] if isinstance(v, dict)]
    inactive = [v for v in res.get("inactive") or [] if isinstance(v, dict)]
    today = K._day(res.get("today")) if res.get("today") else None
    # order: started with a threshold → started → verified (not yet started) → unverified; the connector's drill-down and the reply both use the first one
    mine = sorted((v for v in offers if matches(v, ident)),
                  key=lambda v: (not (active(v, today) and has_terms(v)), not active(v, today), v.get("status") != "active"))
    mine_i = [v for v in inactive if matches(v, ident)]
    # body text is only for identifying the card (full names often appear only there), ⛔ not kept in the tool result: a few long bodies make the gateway cut off the trailing answer
    mine, mine_i = [_no_content(v) for v in mine], [_no_content(v) for v in mine_i]
    text = " ".join([query] + [f"{v.get('merchant', '')} {v.get('title', '')}" for v in mine + mine_i])
    # the node overview holds terms of other cards of the whole category (⛔ not handed to Elsa, nor crowding the tool output): keep only the node name
    nodes = [{"node": n.get("node"), "title": n.get("title")} for n in res.get("nodes") or [] if isinstance(n, dict)]
    res.update(intent=INTENT, offers=mine, inactive=mine_i, others_n=len(offers) + len(inactive) - len(mine) - len(mine_i), nodes=nodes,
               card={"label": label(query, ident) if ident else "", "known": bool(ident), "business": business(ident),
                     "key": key(query, cat), "progress": progress(text)})
    return res


def need_live(res: dict, query: str, cat: C.Catalog) -> bool:
    """Does the target card need a live search: card recognized and the KB has no validity-verified entry for it (unverified ones still get searched)."""
    ident = identity(query, cat)
    if not ident:
        return False
    today = K._day(res.get("today")) if res.get("today") else None
    return not any(matches(v, ident) and active(v, today) and has_terms(v) for v in res.get("offers") or [])


#: wording of thresholds / time limits: spend, 消费 / 刷, amounts, months / days
TERMS_RE = re.compile(r"(?:消费|刷|(?<![A-Za-z])spend(?![A-Za-z]))[^。;;,,，；\n]{0,12}\d|\d[^。;;,,，；\n]{0,12}(?:消费|刷)|[$¥]\s?\d|\d[\d,.]*\s*[kK]?\s*(?:刀|美元|加元|元|usd|cad)"
                      r"|\d+\s*(?:个?月|天|(?<![A-Za-z])months?|days?)", re.I)
ANNUAL_FEE_RE = re.compile(r"(?:年费|annual\s*fee)[^,;,;。\n]*", re.I)


def has_terms(v: dict) -> bool:
    """The entry states a threshold (condition text, or the drilled-down "requirement" step): title and deadline alone can't answer the spend task."""
    st = (v.get("steps") or {}).get("requirement")
    text = st.get("text") if isinstance(st, dict) else st
    text = "" if not text or str(text).strip() == K.NOT_FOUND else str(text)
    # only annual fee / deadline ⛔ doesn't count: after removing the annual fee part there must still be a spend amount or time limit
    return any(TERMS_RE.search(ANNUAL_FEE_RE.sub(" ", str(part))) for part in (v.get("conditions") or "", text))


def card_question(query: str, gs: list[dict]) -> bool:
    """Is it asking a card's sign-up bonus (own opened card, or a sign-up bonus intent phrase in the question)."""
    return asks(query) or any({f.lower() for f in _forms(g)} & CARD_INTENT for g in gs)
