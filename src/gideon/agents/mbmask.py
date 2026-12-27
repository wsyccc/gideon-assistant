# -*- coding: utf-8 -*-
"""Third-party privacy placeholders for the mistake book: person names / LAN IPs / schools / classes, one placeholder per person within a record.

Credentials, emails, phones and addresses are handled first by `mistakebook.redact_text`; this covers what that misses:
- names do not rely on a fixed list: recognized from context (titles / greeting and sign-off / "给 X 发" / "X 老师" / "name <email>"…), recorded in the mistake book dir's
  `names.json` (local, 0600) and masked wherever they appear later; what code cannot recognize is rescanned by the local model before export (`mbquality.local_names`).
- `residue()` is the pre-export recheck: reports the categories still recognizable (⛔ never the values).
"""
from __future__ import annotations

import fcntl
import json
import os
import re
from pathlib import Path
from typing import Iterable

_NAME = r"[A-Z][a-z]+(?:['-][A-Z]?[a-z]+)?"
_FULL = rf"{_NAME}(?:[ \t]+{_NAME}){{0,2}}"
_SURNAMES = ("王李张刘陈杨赵黄周吴徐孙胡朱高林何郭马罗梁宋郑谢韩唐冯董萧程曹袁邓许傅沈曾彭吕苏卢蒋蔡贾丁魏薛叶阎余潘杜戴夏钟汪田"
             "姜范姚谭廖邹熊陆郝崔邱秦侯邵孟龙段雷钱汤尹黎乔贺赖龚")
_CN_TITLE = r"(?:老师|阿姨|叔叔|医生|经理|先生|太太|女士|小姐|教练|校长)"

# split words by ASCII only: `\b` misses `EXS` / `Ms` right next to Chinese; a newline escaped into two characters in tool results (`\\nJamie`) also separates
_B = r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
_E = r"(?![A-Za-z0-9_])"

#: strong evidence (group 1 = name): once seen, added to the list and masked everywhere afterwards
STRONG_PATTERNS: tuple[re.Pattern, ...] = tuple(re.compile(p, f) for p, f in (
    (rf"{_B}(?:Mr|Mrs|Ms|Miss|Dr|Coach|Pastor|Principal|Teacher){_E}\.?[ \t]+({_FULL})", 0),
    (rf"{_B}(?:Hi|Hello|Dear|Hey)[ \t]+({_FULL})(?=[ \t]*(?:[,,!!::\n]|$))", re.M),
    (rf"({_NAME}[ \t]+{_NAME}),[ \t]*(?:Senior |Junior )?(?:Strata |Property )?(?:Agent|Manager|Teacher|Principal|Director|Administrator){_E}", 0),
    (rf"(?:发信人|联系人)[ \t]*[::][ \t]*({_NAME}[ \t]+{_NAME})", 0),
    (rf"({_FULL})[ \t]*(?:{_CN_TITLE}|妈妈|爸爸)", 0),
    (rf"((?<![关下本上每这那几])[{_SURNAMES}]){_CN_TITLE}", 0),
))
#: weak clues: may be a business, mask only within this record, ⛔ do not add to the list
WEAK_PATTERNS: tuple[re.Pattern, ...] = tuple(re.compile(p, f) for p, f in (
    (rf"(?:Thanks|Thank you|Best|Best regards|Kind regards|Warm regards|Regards|Sincerely|Cheers|Blessings)[,,!!]?[ \t]*\n+[ \t]*({_FULL})[ \t]*$", re.M),
    (rf"(?:给|跟|和|问|找|约|帮|回复|报给|发给|回给)[ \t]*({_FULL})(?=[ \t]*(?:说|发|回|打电话|聊|约|确认|的(?:微信|回信|短信|对话|聊天|课|回复)))", 0),
    (rf"({_FULL})[ \t]*(?:回信|回了|来信|的(?:微信|回信|短信))", 0),
))
#: "name <email>": a person only if the local part carries the name, the domain does not, and it is not a support-style address
_FROM_RE = re.compile(rf"({_FULL})[ \t]*<([\w.+-]+)@([\w.-]+)>")
#: contact position: "发件人: First Last" / "对方(First Last" or "First Last <email>"; elsewhere "name + capitalized word" is usually a course / business, ⛔ not a surname
_HEADER = r"(?:(?:发件人|收件人|发信人|联系人)[ \t]*[::]?[ \t]*|对方[((][ \t]*|(?:From|To|Cc)[ \t]*:[ \t]*)"
_ANGLE = r"[ \t]*<(?:<EMAIL>|[\w.+-]+@)"
_ROLE_LOCAL = re.compile(r"^(?:no-?reply|do-?not-?reply|info|news|newsletter|support|service|hello|team|admin|office|rewards?|offers?|"
                         r"deals?|marketing|promo|billing|alerts?|notifications?|updates?|sales|contact|help|mail|email)(?![a-z])", re.I)


#: capitalized but not a person: businesses / products / common words. ⛔ never mask brands as people (deals content depends on them)
NOT_NAMES = frozenset(w.lower() for w in """
Amex Hilton Marriott Hyatt Chase Citi Southwest United Delta Alaska Acme Court Gmail Google Apple Amazon Costco Walmart Ikea
Klasso Elsa Gideon Muse Meta Lark Feishu Claude Codex Qwen Gemini Python Home Assistant Tesla Nest Unraid Docker GitHub
Rogers Telus Bell Fido Koodo Examplebroker Scotiabank Visa Mastercard Honors Business Aspire Surpass Explorer Bonus Offer Sale
Strata Team All Everyone Parents Parent Families Family Sir Madam Friend Friends Guest Member Customer Management Office
Monday Tuesday Wednesday Thursday Friday Saturday Sunday January February March July September
October November December Christmas Thanksgiving Halloween Easter Boxing Day New Year Example City Vancouver Canada China
School Elementary Secondary Academy Kindergarten Grade Division Principal Teacher Coach Mr Mrs Ms Miss Dr Pro
Thanks Thank Best Regards Sincerely Cheers Hi Hello Dear Hey Re Fwd Subject From To Date The This That Your Our My
Please Note Update Reminder Notice Report Portal Email Link App Card Credit Points Miles Week Today Tomorrow Server Mac
Valued Cardholder Traveller Traveler Shopper Subscriber Neighbour Neighbor Resident Owner Community Staff Volunteer Client
User Applicant There Eats Rewards Cardmember Fellow Future Current Sent Support Service Conference Night Terms Campus
Agent Kindergarten These Those Santa Movie Doubt
Is It We So No In On At Of Or If Be Do Go Up Us He Me An As By Am Id Ok TV PC AI Conferences Agentic Engineer Kinder Santa's Splash Lover Doubtfire Queen
Last
""".split())

_PLACEHOLDER_RE = re.compile(r"<[A-Z_]+(?:_\d+)?>")
_IP_RE = re.compile(
    r"(?<![\d.])(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2}|169\.254(?:\.\d{1,3}){2})(?!\d)")
_MAC_RE = re.compile(r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:])")
#: private IPv6 (ULA fc00::/7, link-local fe80::/10; Tailscale's fd7a:… included)
_IP6_RE = re.compile(r"(?<![A-Za-z0-9_:])(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):(?:[0-9a-f]{0,4}:){0,6}[0-9a-f]{0,4}(?:%[A-Za-z0-9]+)?(?![A-Za-z0-9_:])", re.I)
_HOST_RE = re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.(?:ts\.net|local|lan)(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9])", re.I)
_SCHOOL_RE = re.compile(
    rf"{_B}(?:Example Christian(?: School)?{_E}|EXS(?=Elementary|Secondary|School|[^A-Za-z0-9_]|$))"
    rf"|{_B}(?:[A-Z][A-Za-z.'-]+[ \t]+){{1,4}}(?:Elementary(?:[ \t]+School)?|Secondary(?:[ \t]+School)?|Middle School|High School|School|Academy|Montessori|Preschool){_E}"
    r"|(?<![这那个我们的在去上所])[\u4e00-\u9fff]{2,6}(?:小学|中学|幼儿园)")
_CLASS_RE = re.compile(
    rf"{_B}(?:Div(?:ision|\.)?[ \t]*\d{{1,2}}{_E}|Grade[ \t]*(?:\d{{1,2}}|K){_E}|(?:Pre-?)?K[ \t]?\d[A-Z]?{_E}|Pre-?K[ \t]*\d?[A-Z]?{_E})"
    r"|[一二三四五六七八九\d]年级[\d一二三四五六七八九]+班")
_SCHOOL_WORDS = {"Elementary", "Secondary", "School", "Academy", "Our", "The", "Your", "This", "New"}


def is_name(name: str) -> bool:
    """Looks like a maskable name: not a placeholder, not a business / common word, long enough (two-letter names like Li / Jo count)."""
    n = str(name or "").strip()
    if not n or "<" in n or len(n) > 60:
        return False
    if re.fullmatch(r"[\u4e00-\u9fff]{1,4}", n):
        return True
    return (len(n) >= 3 or bool(re.fullmatch(r"[A-Z][a-z]", n))) and not is_common(n)


def is_common(name: str) -> bool:
    """Entirely a business / common words (for when the local model reports a brand as a name)."""
    words = str(name or "").split()
    return not words or all(w.lower() in NOT_NAMES for w in words)


def _trim(name: str) -> str:
    """Strip common words stuck to either end ("Hi Strata Management", "Dear Ms")."""
    words = name.split()
    while words and words[0].lower() in NOT_NAMES:
        words = words[1:]
    while words and words[-1].lower() in NOT_NAMES:
        words = words[:-1]
    return " ".join(words)


def find_names(text: str, *, strong: bool = False) -> list[str]:
    """Names recognized from context (in order, deduplicated); words in school names are not people. `strong` = only strong evidence that may enter the list."""
    s = str(text or "")
    if not s:
        return []
    s = _SCHOOL_RE.sub("<SCHOOL>", re.sub(r"\\+[nrt]", "\n", s))
    hits: list[tuple[int, str]] = []
    for pat in STRONG_PATTERNS if strong else (*STRONG_PATTERNS, *WEAK_PATTERNS):
        for m in pat.finditer(s):
            name = m.group(1).strip()
            if not re.fullmatch(r"[\u4e00-\u9fff]+", name):
                name = _trim(name)
            if is_name(name):
                hits.append((m.start(1), name))
    for m in _FROM_RE.finditer(s):
        name, local, domain = _trim(m.group(1).strip()), m.group(2).lower(), m.group(3).lower()
        words = [w.lower() for w in name.split() if len(w) >= 3]
        if (is_name(name) and not _ROLE_LOCAL.match(local) and any(w in local for w in words)
                and not any(w in domain for w in words)):
            hits.append((m.start(1), name))
    out: list[str] = []
    for _, n in sorted(hits):
        # a single English word also used in lowercase in the same text as an ordinary word (night / terms) = not a name
        common = re.fullmatch(r"[A-Za-z]+", n) and re.search(rf"(?<=[ \t]){n.lower()}(?=[ \t,.!?])", s)
        if n not in out and not common:
            out.append(n)
    return out


def find_surnames(text: str, known: Iterable[str] = ()) -> list[tuple[str, str]]:
    """Surnames following an accepted name (or the `<PERSON_n>` it became) in a contact position. → [(name or placeholder, surname)]."""
    s = re.sub(r"\\+[nrt]", "\n", str(text or ""))
    firsts = [rf"{_B}{re.escape(n)}" for n in dict.fromkeys(known) if re.fullmatch(_NAME, n)]
    first = "|".join([r"<PERSON(?:_\d+)?>", *firsts])
    out: list[tuple[str, str]] = []
    for pat in (rf"{_HEADER}({first})[ \t]+({_NAME}){_E}", rf"({first})[ \t]+({_NAME})(?={_ANGLE})"):
        for m in re.finditer(pat, s):
            pair = (m.group(1), m.group(2))
            if is_name(pair[1]) and pair not in out:
                out.append(pair)
    return out


def _occurs(name: str, *, fold: bool = False) -> re.Pattern:
    if name.isascii():
        body = r"(?:\s|\\[nrt])+".join(map(re.escape, name.split()))       # recognition collapses whitespace into one space; replacement must accept all forms
        return re.compile(rf"{_B}{body}{_E}", re.I if fold else 0)
    if len(name) == 1:                      # a one-character surname is masked only before titles like "王老师", ⛔ not every "王" in the text
        return re.compile(rf"(?<![关下本上每这那几]){re.escape(name)}(?={_CN_TITLE})")
    return re.compile(re.escape(name))


class Mask:
    """One per record: the same person (full name and its first / last name) gets the same `<PERSON_n>`. `scan` every string of the record first, then `apply` each."""

    def __init__(self, known: Iterable[str] = (), family: Iterable[str] = (), ignore: Iterable[str] = ()):
        self.ignore = frozenset(ignore)                    # manually judged not to be names: neither masked nor recorded even if recognized
        self.family = tuple(n for n in family if n)        # family names from actors.toml: case-insensitive
        self.known = tuple(n for n in known if is_name(n))
        self.index: dict[str, int] = {}
        self.learned: list[str] = []                       # recognized by strong evidence this time (written to names.json)
        self._n = 0
        self._full: set[int] = set()                       # numbers already matched to a full name
        self._ips: dict[str, int] = {}                     # shared across the record: different IPs cannot share a number
        self._ip_base = 0

    def _add(self, name: str) -> None:
        if name in self.index or name in self.ignore:
            return
        words = name.split()
        parts = [p for p in words if len(p) >= 3 and p.lower() not in NOT_NAMES] if len(words) > 1 else []
        # merge numbers only with a first / last name "seen alone and not yet matched to another full name": ⛔ never merge two people with the same surname
        num = next((self.index[p] for p in parts if p in self.index and self.index[p] not in self._full), 0)
        if not num:
            self._n += 1
            num = self._n
        self.index[name] = num
        if parts:
            self._full.add(num)
        for p in parts:
            self.index.setdefault(p, num)

    def scan(self, *texts: str) -> "Mask":
        blob = "\n".join(str(t or "") for t in texts)
        self._n = max([self._n, *map(int, re.findall(r"<PERSON_(\d+)>", blob))])     # re-masking already masked text: ⛔ no clash with old numbers
        self._ip_base = max([self._ip_base, *map(int, re.findall(r"<IP_(\d+)>", blob))])
        found: list[tuple[int, str]] = []
        strong = find_names(blob, strong=True)
        self.learned += [n for n in strong if n not in self.learned and n not in self.ignore]
        here = find_names(blob)
        for first, sur in find_surnames(blob, (*self.learned, *here, *self.known, *self.family)):
            if sur in self.ignore:
                continue
            if sur not in self.learned:                     # surname goes into the list alone: masked later even when written alone
                self.learned.append(sur)
            num = re.fullmatch(r"<PERSON_(\d+)>", first)
            if num:
                self.index.setdefault(sur, int(num.group(1)))
            elif not first.startswith("<"):
                here.append(f"{first} {sur}")
        for name, fold in [*((n, False) for n in (*self.learned, *here, *self.known)), *((n, True) for n in self.family)]:
            m = _occurs(name, fold=fold).search(blob)
            if m:
                found.append((m.start(), name))
        for _, name in sorted(found, key=lambda x: (x[0], -len(x[1]))):
            self._add(name)
        return self

    def apply(self, text: str) -> str:
        s = str(text or "")
        if not s:
            return ""
        s = _SCHOOL_RE.sub(_school_sub, s)
        s = _CLASS_RE.sub("<CLASS>", s)
        for name in sorted(self.index, key=len, reverse=True):
            s = _occurs(name, fold=name in self.family).sub(f"<PERSON_{self.index[name]}>", s)
        def ip(m: re.Match) -> str:
            return f"<IP_{self._ips.setdefault(m.group(0).lower(), self._ip_base + len(self._ips) + 1)}>"

        s = _MAC_RE.sub("<MAC>", s)                        # MAC first, so ones starting fd: are not taken as IPv6
        s = _IP6_RE.sub(ip, _IP_RE.sub(ip, s))
        return _HOST_RE.sub("<HOSTNAME>", s)


def _school_sub(m: re.Match) -> str:
    """Generic names like "Our Elementary School" are not masked (all generic words)."""
    words = m.group(0).split()
    if len(words) > 1 and all(w in _SCHOOL_WORDS for w in words):
        return m.group(0)
    return "<SCHOOL>"


def residue(text: str, *, known: Iterable[str] = (), family: Iterable[str] = (), ignore: Iterable[str] = ()) -> list[str]:
    """Categories still recognizable in masked text (empty = clean). Returns category names only, ⛔ never values. `ignore` = manually judged not names (family names are not affected)."""
    s = str(text or "")
    hits: list[str] = []
    skip = set(ignore)
    bare = _PLACEHOLDER_RE.sub(" ", s)
    if _IP_RE.search(s) or _IP6_RE.search(s) or _MAC_RE.search(s) or _HOST_RE.search(s):
        hits.append("ip")
    if _SCHOOL_RE.sub(_school_sub, s) != s or _CLASS_RE.search(s):
        hits.append("school")
    if (any(n not in skip for n in find_names(s)) or any(n not in skip and is_name(n) and _occurs(n).search(bare) for n in known)
            or any(n and _occurs(n, fold=True).search(bare) for n in family)
            or any(sur not in skip for _, sur in find_surnames(s, (*known, *family)))):
        hits.append("person")
    return hits


# ---------------------------------------------------------------- learned names (local, 0600)

def load_names(path: Path) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("names") if isinstance(data, dict) else None
    return [str(x) for x in rows if isinstance(x, str) and is_name(x)] if isinstance(rows, list) else []


def save_names(path: Path, names: Iterable[str]) -> None:
    """Merge into the existing list; no write without new names. The read-modify-write is locked (bot sampling and manual additions happen concurrently)."""
    add = [n for n in dict.fromkeys(names) if is_name(n)]
    if not add:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lfd = os.open(path.with_name(path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        old = load_names(path)
        if not old and path.exists():
            try:                                            # unreadable old list ≠ empty list: ⛔ do not overwrite
                data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as e:
                raise OSError(f"name list is corrupted, check it first: {path}") from e
            if not isinstance(data, dict) or not isinstance(data.get("names"), list):
                raise OSError(f"name list has the wrong format: {path}")
        new = [n for n in add if n not in old]
        if not new:
            return
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:          # a full disk must raise, ⛔ never replace the old list with a half file
            fh.write(json.dumps({"names": old + new}, ensure_ascii=False, indent=1))
        os.replace(tmp, path)
    finally:
        os.close(lfd)
