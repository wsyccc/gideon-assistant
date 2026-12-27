# -*- coding: utf-8 -*-
"""Live search across sources when the deals knowledge base can't answer (design docs/design/deals-live.md).

Design decision: "nothing recorded in the KB" is not an acceptable answer. If the KB has nothing / everything expired /
nothing valid mentions what was asked -> search the sources live and send the findings to the owner.

This is the `deals.search` side (runs inside Elsa's process, must be fast, never goes to the network here):
- `wanted(res, query)`: did this KB lookup fail to answer (no valid entry / valid ones don't mention the question's words).
  Drill-downs (offer=O<n>) and lookups without a question don't count.
- `terms(query, cat)`: question -> search terms (English words; catalog category words / keywords excluded, merchant names last).
- `Store`: one record per search under the state dir deals/live/. The same question (overlapping terms, `same`) already
  running isn't restarted; one searched and DM-delivered
  isn't searched again within `DONE_TTL_S` (reply: "searched X minutes ago, DM sent"); all sources failing allows a retry
  after `FAILED_RETRY_S`; a failed DM (dev dry-run) doesn't count as searched.
- `start(...)`: owner only (results DMed to the owner; the `deals` category only goes to the owner); decide under the lock
  -> record running -> `spawn` (setsid -f, detached from Elsa's process,
  survives Feishu bot restarts). -> res["live"] = {"state": started / running / done / failed / error, ...}, which
  `gate.render` uses to adjust the reply.
The actual search and DM happen in the background job services/deals_kb/live.py. Chinese word lists below parse the
owner's questions (Chinese by design).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import catalog as C
from . import kb as K
from . import sources as S

ROOT = Path(__file__).resolve().parents[3]
OWNER = "alex"  # recipient of result DMs (the deals category goes only to the owner); others asking don't start a job, reply unchanged
#: Only entry points where someone is asking start a live search: Elsa chat (feishu) and the local CLI (cli). Public MCP /
#: HA / system bots that merely query the KB never do (a read capability's side effect = DMing the asker leads for their question).
PRINCIPAL_KINDS = ("feishu", "cli")
CLAIM_WAIT_S = 90               # started but unclaimed this long (interpreter / script failed; setsid still returns 0) = not started, may restart
RUNNING_MAX_S = 30 * 60         # claimed but still running this long = job died (killed / host restart), may restart;
#                                 KB validity check + live search + summary each walk the four-tier model fallback; 15 minutes was too short for the last two tiers
DONE_TTL_S = 6 * 3600           # searched and DM delivered: no new search for the same question within this
UNSURE_TTL_S = 30 * 60          # DM outcome unknown (unknown / pushed but not recorded): no new search within this (never push again right away)
FAILED_RETRY_S = 10 * 60        # all sources failed: may search again after this
KEEP_S = 7 * 86400              # record retention (older ones are purged)
QUERY_MAX = 200
MAX_TERMS = 6
JOB_RE = re.compile(r"[0-9a-f]{12}-\d{9,11}")
LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9+&]*(?:[-'][A-Za-z0-9+&]+)*")
#: Removed from the question before tokenising (search terms leave the host, so no emails / links / account or card numbers).
#: After `cut` trims to QUERY_MAX,
#: three steps in order (`_scrub`):
#: (1) emails / links (first: digits inside go with the whole token; deleting digits first would split an email and leak the username)
LINK_RE = re.compile(r"(?i)[\w.+-]+@[\w-]+(?:\.[\w-]+)+|[a-z][a-z0-9+.-]*://\S+|www\.\S+")
#: (2) grouped long numbers (ID numbers "123 456 789", card numbers "4111 1111 1111 1111", phones "(416) 555-1234"; matching
#: only 4-digit runs would
#: send 3-3-3 to the cloud model verbatim): digit groups separated by spaces / hyphens / dots / brackets (full-width forms,
#: ideographic full stop, middle dot, NBSP, runs of spaces all count); if the whole run totals
#: >= GROUPED_MIN digits it is removed together with adjacent non-CJK characters (`_latin`: CARD:1234-5678:QX7H,
#: ABC1234-5678XYZ, removed as whole words like (3) - deleting only digits
#: would leave two account fragments; stop at CJK so a space-less Chinese sentence isn't swallowed). Kept only if every word
#: looks like a date / price (VALUE_RE: 11-23, 12.99, 1.5; range
#: dashes split too), e.g. "11-23 12.99", "11-23–12-01"; mixed with plain digit groups the whole run counts (so
#: "+33 6 12.34 56.78" can't slip through on two "prices").
#: Evaluated as a whole run before (3) (never delete "5678" first and then judge the remaining "12 34"). Runs under 6 digits
#: stay: dates 11-23, prices 12.99, thousands 1 500 / 10 000
GROUP_SEP = ".()-\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d\uff08\uff09\uff0e\u3002\u00b7\u30fb"  # dashes / minus / full-width dashes, brackets, dots, middle dots
GROUPED_RE = re.compile(rf"(?<!\d)\d+(?:[\s{re.escape(GROUP_SEP)}]+\d+)+")
WORD_SPLIT_RE = re.compile(r"[\s\u2013\u2014\u2015]+")  # split on whitespace and range dashes when judging "looks like a date / price"
VALUE_RE = re.compile(r"\d{1,2}[-.]\d{1,2}|\d+\.\d{1,2}")
GROUPED_MIN = 6
#: (3) whole words containing 4+ consecutive digits (account / card numbers, years...)
DIGITS_RE = re.compile(r"\S*\d{4,}\S*")
STOP_EN = {"the", "a", "an", "and", "or", "for", "to", "of", "on", "in", "at", "is", "are", "was", "be", "it", "its", "this", "that",
           "what", "which", "any", "how", "can", "do", "does", "now", "me", "my", "i", "you", "your", "there", "with", "still", "get",
           "use", "ok", "pls", "please", "hi", "vs", "via", "by", "from", "about", "new", "good", "best"}
#: English words common in deals questions but too generic as forum tags / filters (e.g. "...or check other sources"): web-search query only
GENERIC_EN = {"source", "sources", "site", "forum", "forums", "post", "posts", "link", "links", "check", "look", "info", "credit",
              "credits", "card", "cards", "bank", "account", "bonus", "points", "point", "reward", "rewards", "benefit", "benefits",
              "perk", "perks", "plan", "app", "online", "store", "ca", "us", "usa", "canada"}


# ---------------------------------------------------------------- whether to search / what to search

def _family() -> set[str]:
    """Family names / forms of address (config/actors.toml), never allowed in outbound queries; unreadable = empty (emails /
    links / long numbers are still removed)."""
    try:
        d = tomllib.loads((ROOT / "config" / "actors.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    out = set()
    for a in d.get("actor") or []:
        for w in [a.get("id"), a.get("name"), *(a.get("aliases") or [])]:
            if isinstance(w, str) and w.strip():
                out.add(w.strip().lower())
    return out


def _latin(c: str) -> bool:
    """Characters forming one word with a number / email / account: non-space and not CJK or full-width punctuation (ASCII,
    Latin letters like é, digits count). CJK doesn't count:
    Chinese questions have no spaces, so including CJK would eat back to the start of the sentence."""
    return not c.isspace() and (ord(c) < 0x2E80 or c.isdecimal())


def _is_number(s: str) -> bool:
    """Is this digit run an identifier: every word looks like a date / price -> no; otherwise yes if it totals >= GROUPED_MIN digits."""
    if all(VALUE_RE.fullmatch(w) for w in (x.strip("()（）") for x in WORD_SPLIT_RE.split(s)) if w):
        return False
    return sum(c.isdecimal() for c in s) >= GROUPED_MIN


def _drop_grouped(t: str) -> str:
    """(2) Replace grouped numbers, together with adjacent non-CJK characters (`_latin`), with a space."""
    out, last = [], 0
    for m in GROUPED_RE.finditer(t):
        if not _is_number(m.group()):
            continue
        a, b = m.span()
        while a > last and _latin(t[a - 1]):
            a -= 1
        while b < len(t) and _latin(t[b]):
            b += 1
        out += [t[last:max(a, last)], " "]
        last = max(b, last)
    return "".join(out) + t[last:]


_EMAIL_TAIL_RE = re.compile(r"[A-Za-z0-9_.+\-]*@\S*\Z")


def cut(text: str, n: int = QUERY_MAX) -> str:
    """Cut to n chars; if actually cut, drop the partial token at the cut (never cut first and scrub later, which leaks half
    a number / email):
    cut mid-word -> drop that half word (email / link / account prefix; an email followed by Chinese, "jdoe@" + a CJK char, goes with the
    username); cut at a word boundary -> never drop a complete word;
    then drop a preceding digit group ("123 456 789" cut to "123 45" has only 5 digits, which (2) misses) along with its
    adjacent account characters (AB12C345 67).
    Both the `deals.search` connector and stored questions use this (separate [:200] cuts would hide the cut from live search)."""
    text = text or ""
    if len(text) <= n:
        return text
    t = text[:n]
    if not text[n].isspace() and not t[-1].isspace():
        i = n
        while i and _latin(t[i - 1]):
            i -= 1
        t = _EMAIL_TAIL_RE.sub("", t[:i], count=1)
    i = j = len(t)
    while j and (t[j - 1].isdecimal() or t[j - 1].isspace() or t[j - 1] in GROUP_SEP):
        j -= 1
    if j < i and t[j].isdecimal():
        while j and _latin(t[j - 1]):
            j -= 1
    return t[:j]


def _scrub(query: str) -> str:
    """Question with emails / links / long numbers removed (everything going to web search or cloud models passes here; steps
    above LINK_RE)."""
    t = LINK_RE.sub(" ", cut(query))
    return DIGITS_RE.sub(" ", _drop_grouped(t))


def _tokens(query: str) -> list[str]:
    """English words from the question that may leave the host: emails / links / long numbers removed first (4+ consecutive
    digits, grouped runs of 6+), then stop words and family names
    (lowercased, deduped, order kept)."""
    fam = _family()
    out: list[str] = []
    for w in LATIN_RE.findall(_scrub(query)):
        lw = w.lower()
        if len(lw) >= 2 and lw not in STOP_EN and lw not in K.STOP_WORDS and lw not in fam and lw not in out:
            out.append(lw)
    return out


def _catalog_hits(query: str, cat: C.Catalog) -> list[str]:
    """Chinese catalog words matched by the question (categories / merchants / keywords, longest first): Chinese questions
    only use these (never send a whole Chinese sentence out,
    nor require the whole sentence to appear verbatim in posts)."""
    q = _scrub(query)
    words = sorted({w for w in cat.alias_words() if w and not w.isascii()}, key=len, reverse=True)
    return [w for w in words if w in q][:MAX_TERMS]


def ask_words(query: str, cat: C.Catalog) -> list[str]:
    """What this question is about (for dedup): English words minus generic words and catalog keywords (offer, deal...);
    category words (iphone, byod) are kept -
    "Rogers iPhone offer" and "Rogers BYOD offer" are different questions; no English words -> matched Chinese catalog words."""
    gate = {k.lower() for k in cat.gate_keywords}
    out = [w for w in _tokens(query) if w not in GENERIC_EN and w not in gate]
    return out[:MAX_TERMS + 2] or _catalog_hits(query, cat)


def terms(query: str, cat: C.Catalog) -> list[str]:
    """Question -> search terms (forum tags / filtering): `ask_words` minus catalog category words (iphone, credit card...),
    merchant names (node aliases like chase)
    last (more specific first: csr, stubhub); no English words -> matched Chinese catalog words. At most MAX_TERMS."""
    node_words = {a.lower() for n in cat.nodes for a in n.aliases}
    generic = cat.alias_words() - node_words
    words = [w for w in ask_words(query, cat) if w.isascii() and w not in generic]
    out = ([w for w in words if w not in node_words] + [w for w in words if w in node_words])[:MAX_TERMS]
    return out or _catalog_hits(query, cat)


def web_query(query: str, cat: C.Catalog) -> str:
    """Web search query words: outbound-safe English words from the question (category words kept, "rogers iphone offer" beats
    "rogers"; of the generic words only credit / bonus / card stay);
    no English -> matched Chinese catalog words; nothing -> empty (no search; never send a whole Chinese sentence)."""
    latin = [w for w in _tokens(query) if w not in GENERIC_EN or w in ("credit", "bonus", "card")][:8]
    return " ".join(latin) if latin else " ".join(_catalog_hits(query, cat))


# ---------------------------------------------------------------- term groups from the question (design deals-live-search.md)

SEARCH_TABLE = ROOT / "config" / "deals_search.toml"
MAX_GROUPS = 8
STAR_WORDS_MAX = 4  # terms searched in the paid group (paid account, low frequency: one request per term)
CHUNK_MAX = 2  # max unrecognised Chinese fragments kept
CJK_RUN_RE = re.compile(r"[㐀-䶿一-鿿]+")
#: Removed when cutting fragments from a Chinese question: source names, question phrasing, function words (longest first;
#: single characters last). Remaining 2-6 char fragments are "words not in the table". Chinese by design.
CHUNK_STOP = sorted({
    "知识星球", "美卡论坛", "美卡101", "美卡", "星球", "论坛", "小红书", "微信群", "撸毛", "羊毛", "攻略", "帖子", "大佬", "请问",
    "怎么样", "怎么办", "怎么", "怎样", "如何", "有没有", "有什么", "什么", "现在", "目前", "最近", "还能", "能不能", "可不可以", "可以",
    "是不是", "哪个", "哪些", "哪里", "为什么", "一下", "帮我", "帮忙", "看看", "查查", "查一下", "搜一下", "其他", "那个", "这个",
    "的话", "出来", "还有", "方法", "办法", "玩法", "具体",
    "了", "的", "地", "得", "上", "在", "和", "跟", "与", "或", "把", "被", "给", "绑", "用", "让", "要", "想", "去", "来", "到", "还",
    "也", "都", "就", "才", "又", "再", "我", "你", "他", "她", "它", "们", "这", "那", "个", "吗", "呢", "吧", "啊", "呀", "嘛", "么",
    "是", "有", "没", "能", "会", "该", "查", "搜", "看", "问", "求"}, key=len, reverse=True)
CHUNK_STOP_RE = re.compile("|".join(re.escape(w) for w in CHUNK_STOP))


def _has_cjk(s: str) -> bool:
    return bool(CJK_RUN_RE.search(s or ""))


def search_table(path: Path | None = None) -> list[dict]:
    """Term table config/deals_search.toml -> [{"kind": name / topic, "zh": [...], "en": [...]}]; unreadable = [] (extraction
    still uses the catalog / slang table /
    English words, only specific names are lost; the table format is locked by tests)."""
    try:
        d = tomllib.loads(Path(path or SEARCH_TABLE).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    out = []
    for w in d.get("word") or []:
        if not isinstance(w, dict):
            continue
        zh = [x.strip() for x in w.get("zh") or [] if isinstance(x, str) and len(x.strip()) >= 2 and _has_cjk(x)]
        en = [x.strip() for x in w.get("en") or [] if isinstance(x, str) and len(x.strip()) >= 3 and x.strip().isascii()]
        if zh or en:
            row = {"kind": "name" if w.get("kind") == "name" else "topic", "zh": zh, "en": en}
            if isinstance(w.get("cat"), str) and w["cat"].strip():
                row["cat"] = w["cat"].strip()
            out.append(row)
    return out


def imply_rules(path: Path | None = None) -> list[dict]:
    """The word table's [[imply]] rules -> [{"cat", "with": [...], "add"}]; unreadable / malformed entries are skipped (only fewer implications)."""
    try:
        d = tomllib.loads(Path(path or SEARCH_TABLE).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    out = []
    rows = d.get("imply")
    for r in rows if isinstance(rows, list) else []:      # valid TOML with wrong types (imply / with not a list) only means fewer implications, ⛔ no raising
        if not isinstance(r, dict):
            continue
        cat, add = str(r.get("cat") or "").strip(), str(r.get("add") or "").strip()
        w = r.get("with")
        with_ = [x.strip() for x in (w if isinstance(w, list) else []) if isinstance(x, str) and len(x.strip()) >= 2]
        if cat and add and with_:
            out.append({"cat": cat, "with": with_, "add": add})
    return out


def _implied(query: str, out: list[dict], rows: list[dict], rules: list[dict]) -> list[dict]:
    """Implied concept groups: the question has a recognized name of some class (cat), also mentions a word in `with`, and the point in `add` isn't recognized yet
    -> add the topic row containing `add` (marked implied). ⛔ Don't build the group from `add` as written: spellings follow the word table (web / English posts need the English one)."""
    got: list[dict] = []
    for r in rules:
        names = [x for row in rows if row.get("cat") == r["cat"] for x in row["zh"] + row["en"]]
        if not any(x in g["zh"] or x in g["en"] for g in out for x in names):
            continue
        if not any((w in query) if _has_cjk(w) else _en_rx(w).search(query) for w in r["with"]):
            continue
        if any(r["add"] in g["zh"] for g in out + got):
            continue
        row = next((x for x in rows if x["kind"] == "topic" and r["add"] in x["zh"]), None)
        if row is not None:
            got.append({"kind": "topic", "zh": list(row["zh"]), "en": list(row["en"]), "implied": True})
    return got


def expand(query: str, cat: C.Catalog | None = None) -> str:
    """Question + implied points (first Chinese spelling), for catalog location / method-library lookup (e.g. "how to get the airline credit out of the Biz Plat card" -> add "航空报销",
    so the method library can locate the airline-credit category). Nothing implied / extraction error -> the original question."""
    try:
        gs = groups(query, cat or C.load())
    except Exception:  # catalog / word table broken: only fewer implications, ⛔ never fail the KB lookup
        return query
    add = [g["zh"][0] for g in gs if g.get("implied") and g.get("zh") and g["zh"][0] not in query]
    return f"{query} {' '.join(add)}" if add else query


def _glossary() -> list:
    """Slang-table entries ("商白" -> Business Platinum); unreadable = [] (the slang table is incidental, never break extraction)."""
    try:
        from . import jargon as J
        return J.default().entries()
    except Exception:  # broken table / unreadable state dir: one fewer alias layer, extraction continues
        return []


def _en_rx(w: str) -> re.Pattern:
    return re.compile(r"(?i)(?<![A-Za-z0-9])" + re.escape(w) + r"(?![A-Za-z0-9])")


def groups(query: str, cat: C.Catalog, *, table: list[dict] | None = None, glossary: list | None = None,
           rules: list[dict] | None = None) -> list[dict]:
    """Question -> concept groups [{"kind", "zh": [...], "en": [...]}] (emails / links / long numbers / family names removed
    first, as `_scrub`). A group = one concept's
    Chinese and English spellings; matched text is blanked before the next layer (so "航空报销" (airline credit) is one
    group and the slang table's "报销" (credit) no longer forms another). Order = search priority:
    name (specific names from the term table: "西南" = Southwest) -> topic (term-table topics: "航空报销"; English words in
    the question: csr, stubhub; slang: "商白" = Amex Business Platinum;
    Chinese catalog words: "开户奖励" = sign-up bonus) -> chunk (unrecognised Chinese fragments, 2-6 chars after removing source names /
    phrasing / function words) -> merchant (catalog node aliases: amex,
    ranked last, not evidence of relevance). Implied groups (`_implied`, marked implied) come before fragments / merchants. At most MAX_GROUPS groups."""
    fam = _family()
    work = _scrub(query)
    for name in sorted(fam, key=len, reverse=True):
        work = _en_rx(name).sub(" ", work) if name.isascii() else work.replace(name, " ")
    out: list[dict] = []

    def stage(cands: list[tuple[str, list[str], list[str]]], need_zh: bool = False) -> None:
        """One layer: every candidate matches against the question as it was at the start of the layer (both "西南" and "航空报销"
        match in "西南航空报销" (Southwest airline credit); no first-come blanking), then all matches are blanked together."""
        nonlocal work

        def where(f: str) -> list[tuple[int, int]]:
            return [m.span() for m in (re.finditer(re.escape(f), work) if _has_cjk(f) else _en_rx(f).finditer(work))]
        found_by: list[tuple[tuple, list[tuple[int, int]]]] = []
        for kind, zh, en in cands:
            found = [f for f in zh if f in work and f not in CHUNK_STOP]
            if not need_zh:
                found += [f for f in en if _en_rx(f).search(work)]
            if found:
                found_by.append(((kind, zh, en), [sp for f in found for sp in where(f)]))
        spans = [sp for _c, sps in found_by for sp in sps]
        for (kind, zh, en), sps in found_by:
            # every match lies inside a longer match of another candidate ("转网" (switch carrier) inside "携号转网" (port number)) = same concept, not a separate group
            if all(any(a <= x and y <= b and (b - a) > (y - x) for a, b in spans) for x, y in sps):
                continue
            out.append({"kind": kind, "zh": list(zh), "en": list(en)})
        work = "".join(" " if any(a <= i < b for a, b in spans) else c for i, c in enumerate(work))
    rows = search_table() if table is None else table
    stage([(r["kind"], r["zh"], r["en"]) for r in rows if r["kind"] == "name"] +
          [(r["kind"], r["zh"], r["en"]) for r in rows if r["kind"] == "topic"])
    node_words = {a.lower() for n in cat.nodes for a in n.aliases}
    gate = {k.lower() for k in cat.gate_keywords}
    entries = _glossary() if glossary is None else glossary
    used: set[int] = set()
    # multi-word English slang expansions (Chase Sapphire Reserve) form one group, not separate sapphire / reserve concepts
    phrases = []
    for k, e in enumerate(entries):
        forms = [e.term, *e.aliases]
        if any(" " in f and f.isascii() and _en_rx(f).search(work) for f in forms):
            used.add(k)
            phrases.append(("topic", [f for f in forms if len(f) >= 2 and _has_cjk(f)],
                            sorted((f for f in forms if f.isascii() and len(f) >= 3), key=len, reverse=True)))
    n0 = len(out)
    stage(phrases)
    for g in out[n0:]:
        g["own"] = True
    merch: list[str] = []
    for w in LATIN_RE.findall(work):
        lw = w.lower()
        if len(lw) < 2 or lw in STOP_EN or lw in K.STOP_WORDS or lw in fam or lw in GENERIC_EN or lw in gate:
            continue
        if lw in node_words:
            merch += [lw] if lw not in merch else []
        elif not any(lw in (x.lower() for x in g["en"]) for g in out):
            # abbreviation in the slang table -> add the expansion (csr -> Chase Sapphire Reserve: official pages / English
            # posts use the full name; lacking the abbreviation must not mark them irrelevant)
            i = next((k for k, e in enumerate(entries) if lw in (f.casefold() for f in (e.term, *e.aliases))), None)
            forms = [] if i is None else [f for f in (entries[i].term, *entries[i].aliases) if f.casefold() != lw]
            used |= {i} if i is not None else set()
            out.append({"kind": "topic", "own": True, "zh": [f for f in forms if len(f) >= 2 and _has_cjk(f)],
                        "en": [lw] + sorted((f for f in forms if f.isascii() and len(f) >= 3), key=len, reverse=True)})
    gl = []
    for k, e in enumerate(entries):
        if k in used:
            continue
        forms = [e.term, *e.aliases]
        zh = [f for f in forms if len(f) >= 2 and _has_cjk(f)]
        if zh:
            # longer English spellings first (web search for "Amex Business Platinum" beats "ABP")
            gl.append(("topic", zh, sorted((f for f in forms if f.isascii() and len(f) >= 3), key=len, reverse=True)))
    stage(gl, need_zh=True)
    stage([("topic", [w], []) for w in sorted({w for w in cat.alias_words() if w and _has_cjk(w) and w.lower() not in node_words},
                                              key=len, reverse=True)])
    # implication: Biz Plat + Southwest -> add "航空报销"; without rules, read the word table's [[imply]] (tests injecting a table don't)
    out += _implied(_scrub(query), out, rows, rules if rules is not None else (imply_rules() if table is None else []))
    chunks: list[str] = []
    for run in CJK_RUN_RE.findall(work):
        for piece in CHUNK_STOP_RE.split(run):
            if 2 <= len(piece) <= 6 and piece not in chunks:
                chunks.append(piece)
    out += [{"kind": "chunk", "zh": [c], "en": []} for c in chunks[:CHUNK_MAX]]
    out += [{"kind": "merchant", "zh": [], "en": [m]} for m in merch]
    return out[:MAX_GROUPS]


def _head(g: dict) -> str:
    return (g.get("zh") or g.get("en") or [""])[0]


def star_words(gs: list[dict]) -> list[str]:
    """Terms for the paid-group search (2-4 terms, one request each): the first spelling of the first 3 concept groups (Chinese
    first: group posts are mostly Chinese), plus the English spelling
    of the first specific name (posts / titles written "Southwest"); no concept groups -> merchant name (amex). Never the whole
    sentence; unrecognised Chinese fragments never leave the host
    (could be passwords / private matters) and are only used for local filtering."""
    core = [g for g in gs if g["kind"] not in ("merchant", "chunk")]
    out: list[str] = []
    for g in core:
        if _head(g) and _head(g) not in out and len(out) < STAR_WORDS_MAX - 1:
            out.append(_head(g))
    name = next((g for g in core if g["kind"] == "name" and g["en"]), None) or (core[0] if len(core) == 1 and core[0]["en"] else None)
    if name and name["en"][0] not in out:
        out.append(name["en"][0])
    if not out:
        out = [_head(g) for g in gs if g["kind"] == "merchant" and _head(g)][:1]
    return out[:STAR_WORDS_MAX]


def forum_query(gs: list[dict]) -> str:
    """One forum full-text search (Discourse /search.json) query: the first spelling of the first two concept groups (searched
    once: the forum often challenges, never fire repeatedly);
    Chinese fragments never leave the host, as in `star_words`."""
    core = [_head(g) for g in gs if g["kind"] not in ("merchant", "chunk") and _head(g)]
    return " ".join((core or [_head(g) for g in gs if g["kind"] == "merchant" and _head(g)])[:2])


def relevance(blob: str, gs: list[dict]) -> tuple[int, bool]:
    """How relevant a lead is to the question: -> (number of concept groups mentioned (merchants excluded), mentions a specific name?)."""
    hit = [g for g in gs if g["kind"] != "merchant" and C.hits(blob, g["zh"] + g["en"])]
    return len(hit), any(g["kind"] == "name" for g in hit)


def relevant(blob: str, gs: list[dict], *, strict: bool = False) -> bool:
    """Relevant = mentions a specific name from the question ("西南" = Southwest), or enough concept groups: with 2+ recognised concepts
    (excluding fragments / merchants) 2 must be mentioned
    (a post only about the CSR annual fee doesn't answer "CSR StubHub"); with 1, that one - only these concepts count
    (fragments not in the table
    only add ranking score: for "商白实体卡" (Biz Plat metal card), other cards' "实体卡" (metal card) posts don't count); no concepts -> a fragment; only
    merchants -> a merchant.
    strict (used by `wanted` to judge whether the KB answered) = a specific name also needs enough concepts (one KB entry about
    an airline sign-up must not block a live search for an airline-credit question).
    Leads unrelated to the question's subject (only touching amex) never reach the DM."""
    core = [g for g in gs if g["kind"] not in ("merchant", "chunk")]
    hit = [g for g in core if C.hits(blob, g["zh"] + g["en"])]
    if core:
        return (not strict and any(g["kind"] == "name" for g in hit)) or len(hit) >= min(2, len(core))
    chunks = [g for g in gs if g["kind"] == "chunk"]
    return bool(C.hits(blob, [w for g in (chunks or gs) for w in g["zh"] + g["en"]]))


def wanted(res: dict, query: str, cat: C.Catalog | None = None) -> bool:
    """Whether to live-search now: only question lookups (not drill-downs / node-only calls), and
    (1) a "is there a method / how to do it now" question (`sources.qtype` = method: the latest workable approach is wanted,
    live sources first, the KB only for background
       - searched even when the KB has a matching valid entry); or
    (2) no valid entry (empty / all expired / catalog didn't locate it), or no valid entry mentions the question's specific
       words (the KB has a Chase sign-up bonus, the question is about
       a card's StubHub credit). Never judge by the KB ranking's match (it counts "credit", so any sign-up entry mentioning
       credit card would block live search)."""
    if not (query or "").strip() or res.get("routed") == "offer" or res.get("detail"):
        return False
    cat = cat or C.load()
    from . import owncard as OC                         # owncard recognizes cards with this module's groups
    # the opened-card criterion comes before "how to get it now" (else "I opened an Amex, how do I get the sign-up bonus" with an unrecognized card would still start a live search)
    if res.get("intent") == OC.INTENT or OC.asks(query):
        # asking about the spend task of one's own opened card: search if the KB has no validity-verified entry for this card (unverified ⛔ doesn't count as answered; unrecognized card: no search)
        return OC.need_live(res, query, cat)
    if S.qtype(query) == "method":
        return True
    offers = [v for v in res.get("offers") or [] if isinstance(v, dict)]
    if not offers:
        return True
    gs = groups(query, cat)
    ident = OC.identity(query, cat, gs) if OC.card_question(query, gs) else []
    if ident:
        # asking about a card's sign-up bonus: answered only by a validity-verified entry for this card (every card-name group mentioned, business / personal matching)
        # otherwise entries about the brand's point sales / discounts and an unverified personal card would block the live search
        return OC.need_live(res, query, cat)
    blobs = [" ".join(str(v.get(k) or "") for k in ("title", "reward", "conditions", "merchant")) for v in offers]
    if any(g["kind"] not in ("merchant", "chunk") for g in gs):
        # judge by concept groups (looking only at English words let any Amex sign-up entry "answer" an Amex airline-credit question)
        return not any(relevant(b, gs, strict=True) for b in blobs)
    ask = ask_words(query, cat)
    spec = [w for w in ask if w.isascii() and w not in merchants(ask, cat)]  # category words count: for a carrier iPhone question, a KB with only BYOD doesn't answer it
    if not spec:
        return False
    return not any(C.hits(b, spec) for b in blobs)


def merchants(words: list[str], cat: C.Catalog) -> list[str]:
    """Merchant names (node aliases) among the search terms."""
    node_words = {a.lower() for n in cat.nodes for a in n.aliases}
    return [w for w in words if w in node_words]


def key_of(words: list[str]) -> str:
    return hashlib.sha256("|".join(sorted(words)).encode("utf-8")).hexdigest()[:12]


def same(a: list[str], b: list[str]) -> bool:
    """Two searches are the same question (comparing `ask_words`): one contains the other (Elsa's own rewrite "Chase CSR
    StubHub credit" and the original question
    are both looked up in one turn - never start two jobs and DM twice). Mere overlap doesn't count:
    two questions sharing a card name (StubHub vs. DoorDash credits) merged would never answer the second; better one extra DM."""
    sa, sb = set(a), set(b)
    return bool(sa and sb) and (sa <= sb or sb <= sa)


# ---------------------------------------------------------------- records

def state_root() -> Path:
    """Job record directory (registered as deals-live-jobs in config/records.toml)."""
    from ..agents.base import state_dir
    return state_dir() / "deals" / "live"


def log_path() -> Path:
    """Background job log (registered as deals-live-log in config/records.toml)."""
    from ..agents.base import state_dir
    return state_dir() / "deals" / "live.log"


def _ts(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v)) if v else None
    except ValueError:
        return None


class Store:
    """deals/live/<job id>.json: one record per search; the start decision and the pre-start write happen under the `.lock`
    file lock (Elsa may look up several times concurrently in one turn)."""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else state_root()

    @contextmanager
    def lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)

    def path(self, job: str) -> Path:
        if not JOB_RE.fullmatch(job or ""):
            raise ValueError(f"bad job id: {job!r}")
        return self.root / f"{job}.json"

    def load(self, job: str) -> dict | None:
        try:
            r = json.loads(self.path(job).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return r if isinstance(r, dict) else None

    def save(self, rec: dict) -> None:
        p = self.path(rec["job"])
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)

    def all(self) -> list[dict]:
        out = []
        for p in sorted(self.root.glob("*.json")) if self.root.exists() else []:
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # treat a corrupt file as absent (worst case one extra search); never fail Elsa's lookup
            if isinstance(r, dict) and JOB_RE.fullmatch(str(r.get("job") or "")):
                out.append(r)
        return out

    def prune(self, now: datetime) -> None:
        for r in self.all():
            t = _ts(r.get("started_at"))
            if t is not None and (now - t).total_seconds() > KEEP_S:
                try:
                    self.path(r["job"]).unlink()
                except (OSError, ValueError):
                    pass


def _age_s(rec: dict, field: str, now: datetime) -> float:
    t = _ts(rec.get(field))
    return (now - t).total_seconds() if t else float("inf")


def delivered(rec: dict) -> bool:
    """DM confirmed delivered. unknown (push raised / pushed but not recorded) is not delivered, and also never re-pushed
    right away (`decide`'s unsure);
    failed = not delivered (also dev dry-runs); the next ask searches again."""
    return rec.get("push") == "succeeded"


def _words(rec: dict) -> list[str]:
    return list(rec.get("ask") or rec.get("terms") or [])


def decide(recs: list[dict], words: list[str], now: datetime, method: bool | None = None,
           card: str = "") -> tuple[str, dict | None]:
    """-> (new / running / done / unsure / failed, that record). Among records of the same question (`ask_words` overlap), the newest still-valid one decides.
    If method is given, the question type must match too (after "still valid?" got leads, a "how to" ask searches anew instead of reusing the 6-hour result).
    running: claimed and within RUNNING_MAX_S, or just started and within CLAIM_WAIT_S (setsid returning 0 doesn't mean the interpreter started);
    unsure: DM outcome unknown (unknown / exited before recording) within UNSURE_TTL_S - the reply says "not confirmed delivered", ⛔ never "DM sent" and never re-pushes right away."""
    # card = card-name key when asking a card's sign-up bonus (`card_key`): the same card also counts as the same question (in one round the model may search with a rewritten
    # "<card> sign-up bonus spend task" and code then with the original "I opened ... spend task", neither word set containing the other: ⛔ no two jobs and two DMs)
    # matching card names ignore the question type (a broad search goes to list, the original "how to get the bonus" to method: ⛔ not one DM each)
    mine = sorted((r for r in recs if _same_card(card, str(r.get("card") or ""))
                   or (same(_words(r), words) and (method is None or (r.get("qtype") == "method") == method))),
                  key=lambda r: r.get("started_at") or "", reverse=True)
    for r in mine:
        st = r.get("status")
        if st == "running":
            if r.get("claimed_at") and _age_s(r, "claimed_at", now) < RUNNING_MAX_S:
                return "running", r
            if not r.get("claimed_at") and _age_s(r, "started_at", now) < CLAIM_WAIT_S:
                return "running", r
            continue
        if st == "pushing":
            if _age_s(r, "claimed_at", now) < RUNNING_MAX_S:
                return "running", r
            # pushed halfway without recording: UNSURE_TTL_S counts after RUNNING_MAX_S has elapsed (counting from start would leave no "unconfirmed" window)
            if _age_s(r, "claimed_at", now) < RUNNING_MAX_S + UNSURE_TTL_S:     # counted from claim, like the running branch
                return "unsure", r
            continue
        if st == "done" and delivered(r) and _age_s(r, "finished_at", now) < DONE_TTL_S:
            return "done", r
        if st in ("done", "failed") and r.get("push") == "unknown" and _age_s(r, "finished_at", now) < UNSURE_TTL_S:
            return "unsure", r
        if st == "failed" and delivered(r) and _age_s(r, "finished_at", now) < FAILED_RETRY_S:
            return "failed", r
    return "new", None


def claim(store: Store, job: str, now: datetime, pid: int) -> dict | None:
    """The background job claims its record (under the lock: still running and unclaimed -> record claimed_at / pid). ->
    record; cannot claim (missing / not running /
    already claimed) -> None (otherwise two processes running one job could overwrite a delivered result)."""
    with store.lock():
        rec = store.load(job)
        if rec is None or rec.get("status") != "running" or rec.get("claimed_at"):
            return None
        rec.update(claimed_at=now.isoformat(), pid=pid)
        store.save(rec)
        return rec


def begin_push(store: Store, job: str, pid: int, now: datetime, update: dict) -> dict | None:
    """Re-check under the lock right before pushing: the record is still our claimed running one and not past RUNNING_MAX_S
    since claiming (past it, `decide` may have started a replacement,
    so a late old process must not DM again) -> record pushing + update, return the record; otherwise -> None (don't push)."""
    with store.lock():
        rec = store.load(job)
        if (rec is None or rec.get("status") != "running" or rec.get("pid") != pid
                or _age_s(rec, "claimed_at", now) >= RUNNING_MAX_S):
            return None
        rec.update(status="pushing", **update)
        store.save(rec)
        return rec


# ---------------------------------------------------------------- start the background job

def job_argv(job: str) -> list[str]:
    return [str(ROOT / "bin" / "gideon-python"), str(ROOT / "services" / "deals_kb" / "live.py"), "run", "--job", job]


def spawn_real(job: str) -> None:
    """setsid -f: forks a new session and returns at once; the job's parent becomes init (a pm2 restart of the Feishu bot
    killing its process tree can't reach it).
    Output goes to deals/live.log; failure to start (no setsid / non-zero) raises OSError."""
    log = log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as out:
        r = subprocess.run(["setsid", "-f", *job_argv(job)], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                           close_fds=True, timeout=10, cwd=str(ROOT))
    if r.returncode != 0:
        raise OSError(f"setsid exit code {r.returncode}")


def default_starter():
    """The host's job starter: under pytest -> None (tests never start real processes; inject a fake to test)."""
    if "pytest" in sys.modules:
        return None
    return spawn_real


#: A whole "name(...<month>月<day>日...)" parenthetical (deleting only the inside would leave "name()", which the plain-language gate
#: reads as a function name)
NOTE_DAY_RE = re.compile(r"\([^()]*\d{1,2}\s*月\s*\d{1,2}\s*日[^()]*\)")
#: Source keys of old records (before the source table existed) -> table ids
LEGACY_KEYS = {"forum": "uscardforum", "web": "web"}


def coverage(rec: dict | None, table: S.Table | None = None, *, plan: bool = False) -> dict:
    """Source coverage named in replies: {"did": [checked], "missed": [unchecked "name(reason)"], "plan": True / False}.
    plan=True (job not finished) -> per the source table, "will check these / these aren't connected"; otherwise per each
    source's result in the record - connected sources missing from the record are
    "not checked this time" (never claim checked without evidence); old records' source keys (forum / web) map to table ids.
    Unreadable table -> {} (reply unchanged, exit gate skips coverage; never fail the lookup)."""
    try:
        table = table or S.load()
    except S.SourceError:
        return {}
    if not plan:
        raw = (rec or {}).get("sources")
        raw = raw if isinstance(raw, dict) else {}
        # old records' reasons are raw error text ("RuntimeError: busy"), never put in a reply: keep only the status, use the default reason
        if "forum" in raw:  # old format (new records key by table id, no forum)
            raw = {LEGACY_KEYS.get(k, k): ({"status": v.get("status")} if isinstance(v, dict) else v) for k, v in raw.items()}
        srcs = raw
        srcs = S.results_of(table, srcs)
        for s in table.sources:  # deals.search just queried the KB before this reply: never call it unchecked just because the record lacks it
            if s.kind == "kb" and s.connected and srcs[s.id].get("status") != "ok":
                srcs[s.id] = {"status": "ok"}
        did, missed = S.split(table, srcs)
        # dated "what was checked" notes (stored group posts "N posts since <date>") keep only the name in Elsa's reply: the deals
        # exit gate treats dates on lines without an [O<n>] tag
        # as unsourced offers (the DM body doesn't pass that gate and keeps them)
        did = [NOTE_DAY_RE.sub("", x) for x in did]
        return {"did": did, "missed": missed, "plan": False, "results": S.clean_results(table, srcs)}
    plan = {s.id: ({"status": "ok"} if s.connected else {"status": "pending", "why": s.why}) for s in table.sources}
    did, missed = S.split(table, plan)
    return {"did": did, "missed": missed, "plan": True, "results": plan}


def error_view() -> dict:
    """Live search failed to start: the KB was checked by this lookup, other connected sources weren't (reason "实时搜没启动成" = live search failed to start),
    unconnected ones are named with their table reasons."""
    try:
        table = S.load()
    except S.SourceError:
        return {"state": "error"}
    res = {s.id: ({"status": "pending", "why": s.why} if not s.connected
                  else {"status": "ok"} if s.kind == "kb" else {"status": "failed", "why": "实时搜没启动成"}) for s in table.sources}
    did, missed = S.split(table, res)
    return {"state": "error", "coverage": {"did": did, "missed": missed, "plan": False, "results": res}}


def where_to(state: str, rec: dict | None, origin) -> str:
    """Where the result goes: here = the thread of this ask / other = another thread asked earlier (job already pushing / pushed) / dm = direct message
    (no thread recorded, or the reply was rejected and fell back to DM `delivered_via = dm`)."""
    from .. import replyto as RT
    rt = (rec or {}).get("reply_to")
    if not rt or (rec or {}).get("delivered_via") == "dm":
        return "dm"
    return "here" if (state == "started" or RT.same_topic(origin, rt)) else "other"


def _view(state: str, rec: dict | None, now: datetime, origin=None) -> dict:
    v: dict = {"state": state}
    if rec:
        t = (_ts(rec.get("finished_at")) if state in ("done", "failed", "unsure") else None) or _ts(rec.get("started_at"))
        v["minutes_ago"] = max(0, int((now - t).total_seconds() // 60)) if t else 0
        v["leads"] = int(rec.get("leads_n") or 0)
        v["job"] = rec.get("job", "")
        v["analysis"] = bool(rec.get("analysis"))
        v["kb_only"] = rec.get("path") == "kb"     # the valid KB entries were enough, no live search: the reply ⛔ must not say "just searched live"
        where = where_to(state, rec, origin)       # result is posted in the thread: the reply says "posted in this thread", ⛔ not "DM"
        if where == "here":
            v["in_thread"] = True
        elif where == "other":
            v["other_topic"] = True
    cov = coverage(rec, plan=state in ("started", "running"))
    if cov:
        v["coverage"] = cov
    return v


KB_BRIEF_MAX = 6
KB_LINK_MAX = 1000                  # max length of a KB source URL (same as the KB stores); longer ones are omitted


def kb_brief(res: dict) -> dict:
    """What this KB lookup found, passed to live search as background (live sources first, KB only for background; the
    background job no longer connects to the DB):
    the first KB_BRIEF_MAX valid entries (id / title / reward / deadline / status) + the count of inactive ones."""
    def one(v: dict) -> dict:
        out = {k: str(v.get(k) or "")[:120] for k in ("ref", "title", "reward", "start_day", "end_day", "status", "status_note", "seen_day")}
        # the KB-first step feeds KB entries to the model as leads and the DM carries the original post link: first https source
        link = next((str(x.get("url")) for x in v.get("sources") or [] if isinstance(x, dict)
                     and str(x.get("url") or "").startswith("https://")), "")
        out["link"] = link if len(link) <= KB_LINK_MAX else ""     # ⛔ no truncation: a cut URL still looks like a link and opens the wrong page
        return out
    offers = [v for v in res.get("offers") or [] if isinstance(v, dict)]
    out = {"valid": [one(v) for v in offers][:KB_BRIEF_MAX], "valid_n": len(offers),
           # validity-verified / no end date are counted separately (no end date = unverified, ⛔ never handed to the model as "valid" together with verified ones)
           # not yet started is counted separately (consistent with the front end, ⛔ not counted as currently valid)
           "active_n": len([v for v in offers if _started_active(v, res.get("today"))]),
           "upcoming_n": len([v for v in offers if v.get("status") == "active" and not _started_active(v, res.get("today"))]),
           "unverified_n": len([v for v in offers if v.get("status") == "unverified"]),
           "inactive_n": len([v for v in res.get("inactive") or [] if isinstance(v, dict)]),
           "routed": str(res.get("routed") or "")}
    card = res.get("card") if isinstance(res.get("card"), dict) else None
    if res.get("intent") and card:          # asking the spend task of an opened card: the summary answers with this card's threshold / deadline / progress
        out.update(intent=str(res["intent"]), card=str(card.get("label") or "")[:60], progress=str(card.get("progress") or "")[:120])
    return out


def new_record(query: str, cat: C.Catalog, *, actor: str, now: datetime, nodes=(), kb: dict | None = None) -> dict | None:
    """A running record (job id = search-term hash + seconds); no searchable words in the question -> None. qtype = question
    type (decides query order);
    kb = what the KB lookup found (`kb_brief`; background for the job and also the "撸毛知识库" (deals KB) source's result)."""
    gs = groups(query, cat)
    words, ask = with_groups(terms(query, cat), ask_words(query, cat), gs)
    if not words:
        return None
    qt = S.qtype(query)                 # job id includes the question type: "still valid?" and "how to" in the same second ⛔ must not collide
    from . import owncard as OC
    intent = OC.INTENT if OC.asks(query) or (kb or {}).get("intent") == OC.INTENT else ""   # asking about an opened card's spend task
    tag = (['?method'] if qt == 'method' else []) + ([f"?{intent}"] if intent else [])
    return {"job": f"{key_of((ask or words) + tag)}-{int(now.timestamp())}",
            "status": "running", "query": cut(query),
            "terms": words, "ask": ask or words, "web": web_with_groups(web_query(query, cat), gs),
            "merchants": merchants(words, cat), "groups": gs, "actor": actor,
            "started_at": now.isoformat(), "push": "", "nodes": list(nodes), "qtype": S.qtype(query), "intent": intent,
            "card": card_key(query, cat, gs), "kb": kb}


def card_key(query: str, cat: C.Catalog, gs: list[dict] | None = None) -> str:
    """Asking a card's sign-up bonus (own opened card / question with sign-up bonus words) -> card-name key (first spelling of the card concept groups, sorted and joined); not / unrecognized card -> ""."""
    from . import owncard as OC
    gs = groups(query, cat) if gs is None else gs
    return OC.key(query, cat, gs) if OC.card_question(query, gs) else ""


def with_groups(words: list[str], ask: list[str], gs: list[dict]) -> tuple[list[str], list[str]]:
    """Add Chinese concept groups to search / dedup words: a Chinese question about an Amex card's airline credit routed to a
    specific airline used to reduce to just "amex", so
    the conclusion only said "you asked about amex" and dedup treated every Amex question as one. Add each group's first
    spelling (unrecognised fragments go into search words only when no concept was recognised; dedup words always get them:
    Biz Plat metal card vs virtual card are different questions); search words stay <= MAX_TERMS."""
    core = [g for g in gs if g["kind"] not in ("merchant", "chunk")] or [g for g in gs if g["kind"] == "chunk"]
    heads = [_head(g).lower() for g in core if _head(g)]
    every = [_head(g).lower() for g in gs if g["kind"] != "merchant" and _head(g)]
    words = list(words) + [h for h in heads if h not in words]
    ask = list(ask) + [h for h in every if h not in ask]
    return words[:MAX_TERMS], ask[:MAX_TERMS + 2]


def web_with_groups(q: str, gs: list[dict]) -> str:
    """Add English spellings for web search: when the question has no English words besides merchant names (a Chinese
    question), add the English of specific names / topics (Southwest, airline fee credit,
    Business Platinum); questions with their own English words are left as is. <= 8 words."""
    have = q.split()
    if any(g.get("own") for g in gs):  # the question has its own English words (csr, stubhub)
        return q
    extra = [g["en"][0] for g in gs if g["kind"] in ("name", "topic") and g["en"]]
    words = have + [w for e in extra for w in e.split() if w.lower() not in (x.lower() for x in have)]
    return " ".join(words[:8])


def start(query: str, res: dict, *, actor: str, now: datetime, principal: str = "", cat: C.Catalog | None = None,
          store: Store | None = None, spawn=None, reply_to: dict | None = None) -> dict | None:
    """KB didn't answer -> start (or recognise an existing) live search. -> the view for res["live"]; not started (not the owner / not a direct-ask entry point / no search words /
    no way to start jobs on this host) -> None. Failure to start -> {"state": "error"} (the reply says honestly it didn't start, never pretends to be searching).
    reply_to = this turn's source thread (executor ctx.origin): stored in the job record `reply_to`, the result is posted back there;
    if a job for the same question is still running (not yet pushing) -> switch to this ask's thread (reply where they last asked); absent / malformed = not stored (falls back to DM)."""
    from .. import replyto as RT
    origin = RT.clean(reply_to) if reply_to else None
    to_dm = RT.is_dm(reply_to)          # this message explicitly says "DM me": a still-running job for the same question switches back to DM too
    ts = RT.when(reply_to)
    spawn = spawn if spawn is not None else default_starter()
    if spawn is None or actor != OWNER or (principal or "").split(":", 1)[0] not in PRINCIPAL_KINDS:
        return None
    cat = cat or C.load()
    if not wanted(res, query, cat):
        return None
    now = now.astimezone(timezone.utc)
    rec = new_record(query, cat, actor=actor, now=now,
                     nodes=[n.get("node") for n in res.get("nodes") or [] if isinstance(n, dict) and n.get("node")],
                     kb=kb_brief(res))
    if rec is None:
        return None
    st = store or Store()
    with st.lock():
        st.prune(now)
        state, old = decide(st.all(), rec["ask"], now, method=rec["qtype"] == "method", card=rec.get("card") or "")
        if state == "running" and old is not None and rec.get("intent") and old.get("intent") != rec["intent"]:
            # a broad search was first started for the same card from a rewrite, then the original asks about the opened card: hand the intent and this KB snapshot
            # (with "what this ask is") to the still-running job, which re-reads the record before summarizing (services/deals_kb/live.py)
            old.update(intent=rec["intent"], kb=rec["kb"])
            st.save(old)
        if state == "running" and old is not None and old.get("status") == "running" and (origin or to_dm) \
                and _newer(ts, old.get("reply_ts")):
            # not pushing yet: the result goes back to the thread of this ask / to DM if they said so (begin_push re-reads the record under lock and gets this one);
            # only the later-said message wins (⛔ a replayed / delayed old message must not override their later choice)
            old.pop("reply_to", None)
            if origin:
                old["reply_to"] = origin
            old["reply_ts"] = ts
            st.save(old)
        if state != "new":
            return _view(state, old, now, origin)
        job = rec["job"]
        if origin:
            rec["reply_to"] = origin
        if origin or to_dm:              # a new job started by "DM me" records the time too (⛔ an earlier thread message arriving late must not switch back to the thread)
            rec["reply_ts"] = ts
        st.save(rec)
        try:
            spawn(job)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            rec.update(status="error", error=f"{type(e).__name__}: {str(e)[:200]}", finished_at=now.isoformat())
            st.save(rec)
            return error_view()
    return _view("started", rec, now)


def _newer(ts, old_ts) -> bool:
    """Was this message said later than the one that set the target (neither has a receive time = can't tell, processing order)."""
    if ts is None:
        return old_ts is None
    return old_ts is None or float(ts) >= float(old_ts)


def _same_card(want: str, got: str) -> bool:
    from . import owncard as OC                         # owncard imports this module (groups), so import late here
    return OC.same_card(want, got)


def _started_active(v: dict, today) -> bool:
    from . import kb as K, owncard as OC
    return OC.active(v, K._day(str(today)) if today else None)
