# -*- coding: utf-8 -*-
"""`gmail.course_notices` (read-only, Alex only): lists a course provider's class cancellation / holiday notices in one go.
Docs docs/design/course-notices.md; providers and sender addresses are in config/gmail_watch.toml [[course_mail]].

Why: a local model can only call `gmail.read_thread` one mail at a time, and a few whole threads overflow its context. Here code
searches the provider's sender addresses, reads each body, and returns only the sentences about cancellations / holidays, their holiday category, and a code-built conclusion.

- Sender test: the provider's domain (exact or subdomain), or a scheduling platform's domain + exact sender display name (platform alone lets in other providers, name alone can be spoofed).
- "No Christmas closure notice" is only said after **reading everything**: over the scan limit / a mail unread -> say "none in what was read".
- IMAP is always readonly + PEEK (reuses gmail.py); ⛔ no model calls.
"""
from __future__ import annotations

import imaplib
import re
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parseaddr
from pathlib import Path

from ..core.executor import BeforeEffectError
from ..timeutil import home_tz
from . import gmail as G
from . import gmail_find as GF

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config" / "gmail_watch.toml"
DAYS = 120                  # default look-back in days (one term)
DAYS_MAX = 730
MAX_SCAN = 40               # read at most this many newest mails
MAX_NOTICES = 12
MAX_LINES = 4               # max sentences quoted per mail
LINE_CHARS = 220
BODY_CHARS = 8000

#: cancellation / holiday wording (only matching sentences count as a notice)
CLOSE_RE = re.compile(r"(?i)\bno\s+(?:\w+\s+){0,2}(?:class|classes|lesson|lessons)\b|\bclos(?:ed|ure)\b|"
                      r"\b(?:winter|spring|fall|summer|holiday|thanksgiving|christmas|december|mid-?term)\s+break\b(?!\s+(?:camps?|intensives?|registration|programs?|workshops?))|"
                      r"\b(?:class|classes|lesson|lessons)\s+(?:will\s+)?(?:resume|return)|\b(?:class|classes|lesson|lessons)\b.{0,30}\bcancell?ed\b|"
                      r"停课|不上课|放假|休息一周")
#: opening-hours table in footers ("Fri | CLOSED, by appointment only"), present in every mail, ⛔ not a closure notice
HOURS_RE = re.compile(r"(?i)^\W*(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\s*[|｜]|\bby appointment only\b")
#: negated sentences ("We will not be closed on Dec 24", "classes as usual") ⛔ are not closures
NOT_CLOSED_RE = re.compile(r"(?i)(?:\b(?:not|never)\s+|n['’]t\s+)(?:be\s+)?(?:closed|closing|cancell?ed|cancell?ing)\b|不停课|不放假|照常上课")
#: sentences with a date (quoted first, ⛔ not just a heading like "Winter Break")
DATED_RE = re.compile(r"(?i)\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*\d|\d{1,2}\s*月\s*\d|(?<!\d)\d{1,2}/\d{1,2}(?!\d)")
#: ⛔ the abbreviation dot in "Dec. 24" is not a sentence break
ABBR_RE = re.compile(r"(?i)\b(jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec|mon|tue|wed|thu|fri|sat|sun)\.(?=\s*\d)")
#: (key, plain name, regex): which holiday a closure sentence belongs to
TOPICS = (
    ("winter", "圣诞 / 寒假", r"christmas|xmas|winter\s+(?:break|holidays?|closure)|holiday\s+break|new\s+year|圣诞|寒假|"
                             r"\b(?:dec(?:ember)?\.?\s*(?:1[89]|2\d|3[01])|jan(?:uary)?\.?\s*0?[1-5])(?:st|nd|rd|th)?\b"),
    ("thanksgiving", "感恩节", r"thanksgiving|感恩节"),
    ("fall", "秋假", r"fall\s+break|autumn\s+break|remembrance|秋假"),
    ("spring", "春假", r"spring\s+break|easter|good\s+friday|春假|复活节"),
    ("summer", "暑假", r"summer\s+break|暑假"),
)
LABELS = {k: label for k, label, _ in TOPICS}
WINTER_HINT_RE = re.compile(r"(?i)christmas|xmas|winter\s+(?:break|holiday|closure)|holiday\s+break|圣诞|寒假")


@dataclass(frozen=True)
class Org:
    key: str
    org: str
    aliases: tuple[str, ...]
    domains: tuple[str, ...]
    platform: tuple[tuple[str, str], ...]      # (platform domain, sender display name)


def load_orgs(path: Path | None = None) -> tuple[Org, ...]:
    raw = tomllib.loads((path or CONFIG).read_text(encoding="utf-8")).get("course_mail", [])
    return tuple(Org(r["key"], r["org"], tuple(r.get("aliases", ())), tuple(d.lower() for d in r.get("domains", ())),
                     tuple((p["domain"].lower(), p["name"]) for p in r.get("platform", ()))) for r in raw)


def alias_hit(text: str, alias: str) -> bool:
    """English aliases match on word boundaries (⛔ not inside another word), Chinese ones as substrings."""
    if re.fullmatch(r"[\x00-\x7f]+", alias):
        return re.search(rf"(?i)(?<![a-z]){re.escape(alias)}(?![a-z])", text or "") is not None
    return alias in (text or "")


def match_org(course: str, orgs: tuple[Org, ...] | None = None) -> Org | None:
    """Course name / course key / provider alias ("芭蕾", "ballet", "芭蕾课圣诞放假吗") -> provider; unrecognised = None."""
    from .course_find import parse_question
    orgs = load_orgs() if orgs is None else orgs
    text = str(course or "")
    keys = {g.key for g in parse_question(text).groups} | {text.strip().lower()}
    return next((o for o in orgs if o.key in keys or any(alias_hit(text, a) for a in (o.org, *o.aliases))), None)


def _under(domain: str, parent: str) -> bool:
    return domain == parent or domain.endswith("." + parent)


def from_org(addr: str, name: str, org: Org) -> bool:
    domain = (addr or "").rsplit("@", 1)[-1].lower()
    if any(_under(domain, d) for d in org.domains):
        return True
    said = " ".join(str(name or "").split()).lower()
    return any(_under(domain, d) and said == " ".join(n.split()).lower() for d, n in org.platform)


def sentences(text: str) -> list[str]:
    out = []
    for part in re.split(r"(?<=[.!?])\s+|(?<=[。！？])|\n+", ABBR_RE.sub(r"\1", text or "")):
        s = " ".join(part.split())
        if s:
            out.append(s[:LINE_CHARS])
    return out


def classify(subject: str, text: str) -> dict:
    """One mail -> {lines: original closure / holiday sentences, topics: [holiday keys], mentions: sentences mentioning Christmas without a closure}."""
    lines, mentions = [], []
    for s in [" ".join((subject or "").split()), *sentences(text)]:
        if not s or HOURS_RE.search(s):
            continue
        if CLOSE_RE.search(s) and not NOT_CLOSED_RE.search(s):
            if s not in lines:
                lines.append(s)
        elif WINTER_HINT_RE.search(s) and s not in mentions:
            mentions.append(s)
    topics = [k for k, _, rx in TOPICS if any(re.search(rx, s, re.I) for s in lines)]
    # holiday sentences first: ⛔ keep a footer "closed on Sundays" from crowding them out of MAX_LINES
    lines.sort(key=lambda s: (not any(re.search(rx, s, re.I) for _, _, rx in TOPICS), not DATED_RE.search(s)))
    return {"lines": lines[:MAX_LINES], "topics": topics, "mentions": mentions[:2]}


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, home_tz()).strftime("%Y-%m-%d") if ts else ""


def hint(res: dict) -> str:
    """Code-built conclusion (the model repeats it)."""
    head = f"{res['org']} {res['since']} 以来发来 {res['matched']} 封邮件"
    if not res["matched"]:
        return f"{res['org']} {res['since']} 以来没有来信" + ("(没扫全,不能说一定没有)" if not res["complete"] else "") + "。"
    by_topic = []
    for key, label, _ in TOPICS:
        got = [n for n in res["notices"] if key in n["topics"]]
        if got:
            by_topic.append(f"{label}({got[0]['date']} 发)")
    body = ",停课 / 放假通知提到:" + "、".join(by_topic) if by_topic else \
        (",有停课字样但没点明哪个假" if res["notices"] else ",里面没有停课 / 放假通知")
    if res["winter_notice"]:
        got = [x for x in res["notices"] if "winter" in x["topics"]]        # newest first; prefer quoting a dated mail
        n = next((x for x in got if DATED_RE.search(x["lines"][0])), got[0])
        winter = f";圣诞 / 寒假的通知是 {n['date']}「{n['subject']}」:{n['lines'][0].rstrip('.。!！')}"
    else:
        winter = ";没有圣诞 / 寒假的停课通知" if res["complete"] else ";读到的里面没有圣诞 / 寒假停课通知(没读全,不能说一定没有)"
    return head + body + winter + "。"


def _scan(c, org: Org, days: int) -> tuple[list[dict], int, bool]:
    """-> (this provider's mails [{ts, subject, from, text, read}] newest first, matched count, whether all were scanned and read)."""
    G._select(c, G.ALL)
    domains = [*org.domains, *(d for d, _ in org.platform)]
    uids = GF._raw_search(c, f"from:({' OR '.join(domains)}) newer_than:{int(days)}d -in:drafts")
    heads = [GF._head(c, u) for u in reversed(uids[-MAX_SCAN * 3:])]
    mine = [h for h in heads if from_org(h["from"][1], h["from"][0], org)]
    out, complete = [], len(uids) <= MAX_SCAN * 3 and len(mine) <= MAX_SCAN
    for h in mine[:MAX_SCAN]:
        m = G._message(c, h["uid"], BODY_CHARS)
        complete = complete and m["read"] and not m["cut"]
        out.append({"ts": h["ts"], "subject": h["subject"], "from": parseaddr(h["from"][1])[1], "text": m["text"] if m["read"] else ""})
    return out, len(mine), complete


def notices(params: dict, ctx) -> dict:
    """Handler of capability gmail.course_notices."""
    if ctx.actor != G.OWNER_ACTOR:
        raise BeforeEffectError("读课程机构邮件只给 Alex(这是他的邮箱)")
    orgs = load_orgs()
    org = match_org(params.get("course"), orgs)
    if org is None:
        raise BeforeEffectError("这门课没登记机构发件地址(config/gmail_watch.toml 的 [[course_mail]]);已登记:"
                                + "、".join(f"{o.key}({o.org})" for o in orgs))
    days = min(max(int(params.get("days") or DAYS), 1), DAYS_MAX)
    now = ctx.now().astimezone(home_tz())
    c = G._imap(G.load_password())
    try:
        try:
            mails, matched, complete = _scan(c, org, days)
        except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError) as e:
            raise BeforeEffectError(f"搜课程机构邮件这一步失败:{type(e).__name__} {str(e)[:120]}") from None
    finally:
        G._logout(c)
    found, mentions = [], []
    for m in mails:
        got = classify(m["subject"], m["text"])
        if got["lines"]:
            found.append({"date": _day(m["ts"]), "subject": m["subject"], "from": m["from"],
                          "topics": got["topics"], "lines": got["lines"]})
        mentions += [f"{_day(m['ts'])} {s}" for s in got["mentions"]]
    res = {"ok": True, "org": org.org, "since": (now - timedelta(days=days)).date().isoformat(), "matched": matched,
           "complete": complete, "notices": found,
           "winter_notice": any("winter" in n["topics"] for n in found),
           "mentions_winter": mentions[:4]}
    res["hint"] = hint(res)            # computed over all notices, then truncate
    res["notices"] = sorted(found, key=lambda n: "winter" not in n["topics"])[:MAX_NOTICES]     # ⛔ never truncate winter notices away
    return res
