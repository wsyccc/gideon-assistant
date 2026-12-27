# -*- coding: utf-8 -*-
"""Pure criteria for backlog dedup and word search (design doc docs/design/backlog-dedup.md). Reads and writes no DB.

The single filing entry `gideon.coord.filing.file` uses `find`; capability `backlog.search` / `backlog search` use `search`.
Only open items (open / doing / blocked) are compared. Rather miss a merge than merge ⛔ wrongly: a wrong merge turns a thing to do into a note. Match grounds (strong to weak):
(1) source id (a marker unique to the caller: gap id / correction case…); (2) same title without boilerplate; (3) highly similar title; (4) same original quote from Alex + related content;
(5) same topic + similar content. (2)-(5) are subject to veto: version numbers / ids / machine names disagree, or one side is an ops item and the other isn't → not the same thing.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

from .backlog import ACTIVE, OPS_KIND

TITLE_HIGH = 0.75          # weighted title Jaccard: high enough to accept outright (measured on the DB: items differing in version / machine name are stopped by the veto)
TITLE_TOPIC = 0.40         # same topic: title reaches this …
BODY_TOPIC = 0.25          # … or weighted containment of title + acceptance reaches this
BODY_QUOTE = 0.15          # same quoted words: content must at least be related (separates different things split out of one sentence)
QUOTE_MIN = 16             # quotes counted as consecutive characters without punctuation; shorter ones ("写排期", "确认执行") are no evidence
RELATED_TITLE, RELATED_BODY = 0.40, 0.35
BODY_MAX = 1500

#: machine names: two items naming different machines = two things (upgrading server ≠ upgrading rusty)
HOSTS = frozenset({"server", "rusty", "friday", "mac", "macbook", "ubuntu4", "nas", "rtx", "sam"})
#: source labels filing paths put before the title ([doctor] / [cg-xxxx] / [系统通知]…)
_PREFIX_RE = re.compile(r"^\s*(?:\[[^\]]{1,20}\]\s*)+")
#: boilerplate parentheticals in review-leftover titles: "(bl-xxxxxxxx dev-review 第 3 轮 high)"
_PAREN_RE = re.compile("[(\uff08][^()\uff08\uff09]*(?:bl-[0-9a-f]{8}|dev-review|复审|审稿)[^()\uff08\uff09]*[)\uff09]")
#: acceptance boilerplate any item may carry (⛔ not compared as content)
_BOILER_RE = re.compile(r"^(实测|有测试|有回放测试|done 时|回归测试)|findings add")
#: only quotes labelled "原话" (original words): example sentences in review-leftover titles / notes also use 「」, ⛔ not Alex's words
_SAID_RE = re.compile(r"(?<!审稿)原话(?:\s*[::]\s*((?:「[^「」]*」\s*)+|[^。\n「]+)|\s*((?:「[^「」]*」\s*)+))")
TOPIC_RE = re.compile(r"om_[A-Za-z0-9_\-]{6,80}")
#: source id of one batch of proposals (the coordinator splits several at once: "协调方案 <topic>#<plan>#<n>"): items of one batch are different things Alex confirmed together
BATCH_RE = re.compile(r"协调方案 [^#\s]+#[0-9a-f]{8}#")


def core_title(title: str) -> str:
    return " ".join(_PAREN_RE.sub(" ", _PREFIX_RE.sub("", title or "")).split())


def norm(s: str) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9](?:[a-z0-9_.\-]*[a-z0-9])?", s)


def tokens(s: str) -> set[str]:
    """English / digits by word (whole words with . _ - and their parts both count), Chinese by adjacent pairs."""
    s = (s or "").lower()
    out: set[str] = set()
    for w in _words(s):
        if len(w) > 1:
            out.add(w)
            out.update(p for p in re.split(r"[_.\-]", w) if len(p) > 1)
    for run in re.findall("[\u3400-\u9fff]+", s):
        out.update([run] if len(run) == 1 else (run[i:i + 2] for i in range(len(run) - 1)))
    return out


def _hard(title: str) -> set[str]:
    m = _PREFIX_RE.match(title or "")          # "[server] upgrade kernel": a machine in the prefix label also counts as named
    tagged_hosts = {w for w in _words(m.group(0).lower()) if w in HOSTS} if m else set()
    return tagged_hosts | {w for w in _words(core_title(title).lower()) if any(c.isdigit() for c in w) or w in HOSTS}


def _signed(title: str) -> list[str]:
    """Signed numbers ("-5°C", "+5°C" and "5" differ; hyphens inside ids don't count)."""
    return sorted(re.findall("(?<![A-Za-z0-9])[+\\-\u2212]\\d+(?:\\.\\d+)?", core_title(title)))


def _hard_seq(title: str) -> list[str]:
    return [w for w in _words(core_title(title).lower()) if w in _hard(title)]


def experts_clash(a: str, b: str, kind: str) -> bool:
    """Different owning expert = different assignee: ops items never merge; code items with two different domain experts don't either (generic gideon-dev excepted).
    External repo developers (working in another repo, names ending in -dev) merge with nobody."""
    if not (a and b) or a == b:
        return False
    other_repo = any(x.endswith("-dev") and x != "gideon-dev" for x in (a, b))
    return kind == OPS_KIND or other_repo or "gideon-dev" not in (a, b)


def _reordered(a_title: str, b_title: str) -> bool:
    """Same letters / characters, only reordered ("turn A on, B off" vs "turn B on, A off")."""
    a, b = norm(core_title(a_title)), norm(core_title(b_title))
    return a != b and Counter(a) == Counter(b)


def conflicts(a_title: str, b_title: str, a_kind: str = "", b_kind: str = "") -> bool:
    """Veto: each side has a version / id / machine name the other lacks, signed numbers differ, or one is ops and the other not."""
    if _signed(a_title) != _signed(b_title) or _reordered(a_title, b_title):
        return True
    a, b = _hard(a_title), _hard(b_title)
    if a == b and len(a) > 1 and _hard_seq(a_title) != _hard_seq(b_title):     # "from A to B" vs "from B to A"
        return True
    if a - b and b - a:
        return True
    return bool(a_kind and b_kind) and (a_kind == OPS_KIND) != (b_kind == OPS_KIND)


def said(text: str) -> list[str]:
    """Quotes labelled "原话" in the text (punctuation removed, lowercased, long enough)."""
    out = []
    for m in _SAID_RE.finditer(text or ""):
        seg = m.group(1) or m.group(2)
        for q in re.findall(r"「([^「」]*)」", seg) or [seg]:
            if len(n := norm(q)) >= QUOTE_MIN:
                out.append(n)
    return out


def shares_quote(a: list[str], b: list[str]) -> bool:
    grams = {q[i:i + QUOTE_MIN] for q in b for i in range(len(q) - QUOTE_MIN + 1)}
    return any(q[i:i + QUOTE_MIN] in grams for q in a for i in range(len(q) - QUOTE_MIN + 1))


def history(item) -> str:
    """All text on an item that identifies its source: notes + appended notes."""
    log = getattr(item, "log", None) or ()
    return "\n".join([item.notes or "", *(str(e.get("text", "")) for e in log if str(e.get("text", "")).startswith("note:"))])


#: head of notes merged in by code dedup (the source item's done receipt follows it to the target item)
MERGE_HEAD = "查重命中"


def merged_notes(item) -> str:
    """Notes / reopen text merged in by dedup."""
    heads = (f"note:{MERGE_HEAD}", f"reopen:{MERGE_HEAD}")
    return "\n".join(t for e in (getattr(item, "log", None) or ()) if (t := str(e.get("text", ""))).startswith(heads))


def unseen_merges(item) -> list[tuple[str, str]]:
    """Requirements merged in this cycle (since the last done) into an item that has started → [(fingerprint, full text)]. Both before and after start count: the dispatch prompt is a
    snapshot read before claiming, so splitting by start time would miss what came in between."""
    texts = [str(e.get("text", "")) for e in (getattr(item, "log", None) or ())]
    done = max((i for i, t in enumerate(texts) if t.startswith("done")), default=-1)
    cycle = texts[done + 1:]
    if not any(t.startswith("start") for t in cycle):
        return []
    return [(m.group(1), t[len("note:"):]) for t in cycle
            if t.startswith(f"note:{MERGE_HEAD}") and (m := re.search(r"查重指纹 ([0-9a-f]{8})", t))]


def unseen_problem(item, evidence: str) -> str:
    """Before done: a merged requirement not addressed in evidence → rejection reason (with the text, so the session reads it); none → ""."""
    left = [(fp, t) for fp, t in unseen_merges(item) if f"追加:{fp}" not in (evidence or "").replace(":", ":")]
    if not left:
        return ""
    body = "\n\n".join(t[:1500] for _, t in left)
    marks = ";".join(f"追加:{fp}(<how it was handled>)" for fp, _ in left)
    return f"{len(left)} more similar requirements were merged into this item; read and handle each, and write \"{marks}\" in evidence:\n{body}"


def prompt_log(item, keep: int = 5) -> list[dict]:
    """Records included in the dispatch prompt: the last few + earlier merged requirements (⛔ not pushed out by later status records)."""
    log = list(getattr(item, "log", None) or ())
    heads = (f"note:{MERGE_HEAD}", f"reopen:{MERGE_HEAD}")
    return [e for e in log[:-keep] if str(e.get("text", "")).startswith(heads)] + log[-keep:]


def has_tag(text: str, tag: str) -> bool:
    """The source id appears whole ("缺口 cg-1" ⛔ must not match "缺口 cg-12")."""
    return bool(tag) and re.search(re.escape(tag) + r"(?![A-Za-z0-9_\-#])", text or "") is not None


def _body(title: str, acceptance) -> set[str]:
    return tokens(core_title(title) + " " + " ".join(a for a in acceptance if not _BOILER_RE.search(a))[:BODY_MAX])


class Scorer:
    """Word rarity over open items (words everywhere like "修" / "遗留" barely count)."""

    def __init__(self, items):
        self.n = len(items)
        self.df = Counter(t for it in items for t in tokens(core_title(it.title)))

    def _w(self, ts) -> float:
        return sum(math.log((self.n + 2) / (self.df.get(t, 0) + 1)) + 0.1 for t in ts)

    def jaccard(self, a: set, b: set) -> float:
        if not a or not b:
            return 0.0
        inter = self._w(a & b)
        return inter / (self._w(a) + self._w(b) - inter)

    def containment(self, a: set, b: set) -> float:
        return self._w(a & b) / min(self._w(a), self._w(b)) if a and b else 0.0


@dataclass
class Found:
    item: object = None         # matched item (None = nothing for the same thing)
    why: str = ""               # match ground, one plain sentence
    related: tuple = ()         # similar but not enough to accept (at most 3), mentioned in the reply


def find(items, *, title: str, notes: str = "", acceptance=(), kind: str = "", topic: str = "", source: str = "",
         exclude=(), expert: str = "") -> Found:
    """Is the thing to be filed already in the DB. items = all backlog items; exclude = ⛔ ids not to merge into (just created in the same batch / confirmed to be different)."""
    skip = set(exclude)
    batch = BATCH_RE.findall(notes or "")
    act = [it for it in items if it.status in ACTIVE and it.id not in skip and not any(b in history(it) for b in batch)]
    if not act:
        return Found()
    for it in act:                   # same source again (finished items don't count: reappearing = recurrence, file anew; same-source replays are recognized by each caller)
        if has_tag(history(it), source):
            return Found(it, "同一个来源")
    sc = Scorer(act)
    head, mine = norm(core_title(title)), tokens(core_title(title))
    body, quotes = _body(title, acceptance), said(notes)
    best: tuple = ()
    near: list[tuple] = []
    for it in act:
        t = sc.jaccard(mine, tokens(core_title(it.title)))
        b = sc.containment(body, _body(it.title, it.acceptance))
        text = history(it)
        same_topic = bool(topic) and topic in text
        rank, why = 0, ""
        if not (conflicts(title, it.title, kind, it.kind) or experts_clash(expert, getattr(it, "expert", ""), kind)):
            if head and head == norm(core_title(it.title)):
                rank, why = 4, "标题一样"
            elif t >= TITLE_HIGH:
                rank, why = 3, "标题几乎一样"
            elif quotes and b >= BODY_QUOTE and shares_quote(quotes, said(text)):
                rank, why = 2, "同一段原话、内容相近"
            elif same_topic and (t >= TITLE_TOPIC or b >= BODY_TOPIC):
                rank, why = 1, "同一个话题里建过、内容相近"
        if rank:
            cand = (rank, t + b, it.status != "blocked", it.created, it.id, it, why)
            best = max(best, cand) if best else cand
        elif same_topic or t >= RELATED_TITLE or b >= RELATED_BODY:
            near.append((same_topic, t + b, it.id, it))
    related = tuple(x[-1] for x in sorted(near, reverse=True)[:3])
    return Found(best[5], best[6], related) if best else Found(related=related)


def keywords(query: str) -> list[str]:
    return [w for w in re.split(r"[\s,,、;;]+", (query or "").lower()) if w]


def search(items, query: str, *, done_since: str = "") -> list:
    """Search open items by keyword / id / topic id (with done_since, also those finished after it).
    Title, notes, acceptance and appended notes are searched; all-words matches first; if none matches all, fall back to any (ranked by count)."""
    words = keywords(query)
    if not words:
        return []
    rows = []
    for it in items:
        closed = next((e["at"] for e in reversed(getattr(it, "log", None) or ()) if str(e.get("text", "")).startswith("done")),
                      it.updated)          # by finish time: a note added after closing ⛔ doesn't make it "recently done" again
        if it.status not in ACTIVE and not (done_since and it.status == "done" and closed >= done_since):
            continue
        title = it.title.lower()
        hay = "\n".join([it.id, title, history(it).lower(), " ".join(it.acceptance).lower()])
        hit = sum(w in hay for w in words)
        if hit:
            rows.append((hit == len(words), sum(w in title for w in words), hit, it.status in ACTIVE, it.updated, it.id, it))
    if any(r[0] for r in rows):
        rows = [r for r in rows if r[0]]
    return [r[-1] for r in sorted(rows, reverse=True)]
