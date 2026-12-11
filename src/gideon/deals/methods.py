# -*- coding: utf-8 -*-
"""Deal-hunting methods / techniques KB (design: docs/design/deals-methods.md; tables: migration 0028_deals_method.sql).

A second knowledge base for reusable plays (gift cards, manufactured spend, retention, points transfers), as opposed to
time-limited offers (those live in kb.py). All judgments are made in code:

- Catalog `load`: two levels in config/deals_methods.toml ("topic -> channel"); a malformed file raises, never guesses.
  `MethodCatalog.match` recognizes method questions (breadth rules in the design doc).
- Status `derive`: superseded -> superseded; latest feedback says dead / cut -> dead; last mention older than the topic's
  review_days -> review; a ban / blacklist report within risk_days -> risky (valid, lower trust); else active. Writes, the
  scheduled sweep and reads all use this one function.
- Write `MethodKB.put(method, sources)`: source conversations for the same method (key or explicit method_id) are merged;
  newer non-empty fields win, old values go to history; sources dedupe on (method, url); optimistic lock + single-statement
  write; read back afterwards — mismatch / error after the write = kb.UnknownWrite (do not retry).
- Sweep `MethodKB.sweep`: re-derive as of today; persist changes (version-checked) with evidence in history (date, quote, link).
- Read `MethodKB.search`: catalog first (route / node / method=M<id> drill-down) -> entries; status re-derived at read time.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import tomllib
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from ..dev import backlogdb as BD
from ..dev.backlogdb import lit
from . import catalog as C
from . import kb as K

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config" / "deals_methods.toml"
STATUSES = ("active", "risky", "review", "dead", "superseded")
VALID = ("active", "risky")                      # may be offered as "usable now" (risky must mention the risk)
VERDICTS = ("mention", "works", "dead", "cut", "ban", "blacklist")
GOOD = frozenset({"works"})
DEAD = frozenset({"dead", "cut"})
RISK = frozenset({"ban", "blacklist"})
FIELDS = ("title", "what", "conditions", "steps", "risks", "gain", "regions")
TEXT_CAPS = {"title": 80, "what": 1500, "conditions": 1500, "risks": 1500, "gain": 300}
STEPS_MAX = 10
STEP_CAP = 300
EVIDENCE_MAX = 300
SOURCES_MAX = 30                 # max source conversations per write
SHOW_SOURCES = 3                 # recent sources per entry in list view (drill-down: up to DETAIL_SOURCES)
DETAIL_SOURCES = 12
INACTIVE_SHOW = 5
VALID_SHOW = 12                  # max valid entries per query (topic-level queries would overflow the tool result)
TRIM = 200                       # fit(): list body text cut to this length when the result is too large
STEP_TRIM = 120
REF_RE = re.compile(r"^\s*[Mm]?(\d{1,12})\s*$")      # capability params accept method=3 as well as M3
# Source-kind names and verdict phrases rendered into replies (Chinese by design; manswer / gate match them).
KIND_NAMES = {"forum": "论坛", "rss": "论坛", "wechat": "微信群", "zsxq": "知识星球", "xhs": "小红书", "web": "网页", "manual": "手工记录",
              "email": "邮件", "official": "官方页"}
SAY = {"works": "有人说有效", "dead": "有人说已失效", "cut": "有人说被砍了", "ban": "有人说被封号", "blacklist": "有人说进了黑名单",
       "mention": "有人提到"}
PUT_RETRIES = K.PUT_RETRIES


class MethodCatalogError(ValueError):
    pass


# ---------------------------------------------------------------- catalog

@dataclass(frozen=True)
class Channel:
    id: str                 # <topic>/<channel>
    title: str              # display title: "<topic title> › <channel title>"
    aliases: tuple[str, ...]
    topic: str


@dataclass(frozen=True)
class Topic:
    id: str
    title: str
    review_days: int
    risk_days: int
    keywords: tuple[str, ...]
    aliases: tuple[str, ...]
    channels: tuple[Channel, ...]


@dataclass(frozen=True)
class MethodCatalog:
    topics: tuple[Topic, ...]
    ask: tuple[str, ...]
    deals_words: tuple[str, ...]
    max_per_run: int = 2
    max_tries: int = 3

    @property
    def nodes(self) -> tuple[Channel, ...]:
        return tuple(c for t in self.topics for c in t.channels)

    def node(self, nid: str) -> Channel | None:
        return next((n for n in self.nodes if n.id == nid), None)

    def topic(self, tid: str) -> Topic | None:
        return next((t for t in self.topics if t.id == tid), None)

    def _topic_of(self, nid: str) -> Topic | None:
        return self.topic(str(nid or "").split("/", 1)[0])

    def review_days(self, nid: str) -> int:
        t = self._topic_of(nid)
        return t.review_days if t else min(x.review_days for x in self.topics)     # topic removed from catalog: shortest (flag for review sooner)

    def risk_days(self, nid: str) -> int:
        t = self._topic_of(nid)
        return t.risk_days if t else max(x.risk_days for x in self.topics)        # topic removed: remember risk longer (conservative)

    def resolve(self, ref: str) -> list[Channel]:
        """node param -> nodes: a node id, or a topic id (whole topic); unknown = []."""
        ref = (ref or "").strip().lower()
        n = self.node(ref)
        if n:
            return [n]
        t = self.topic(ref)
        return list(t.channels) if t else []

    def _topic_hit(self, text: str, t: Topic) -> bool:
        return bool(C.hits(text, t.keywords) or C.hits(text, t.aliases))

    def route(self, text: str) -> list[Channel]:
        """Question -> nodes by catalog routing (never a full-library search). Named channels first (same-named channels whose topic
        words also hit rank higher); topic words alone -> the whole topic."""
        thit = {t.id for t in self.topics if self._topic_hit(text, t)}
        named = [n for n in self.nodes if C.hits(text, n.aliases)]
        topic_nodes = [n for t in self.topics if t.id in thit for n in t.channels]
        if named:
            pref = [n for n in named if n.topic in thit]
            # A named channel outside the hit topics (Amex in a gift-card question is only a retention channel) -> query the hit
            # topics, not same-named channels elsewhere. Several topics hit but only one names a channel -> query the others in full.
            if pref:
                done = {n.topic for n in pref}
                return pref + [n for n in topic_nodes if n.topic not in done]
            return topic_nodes or named
        return topic_nodes

    def match(self, text: str) -> str:
        """How sure this is a method question. strong = topic keyword; or topic alias + ask word / own channel name / deals word;
        or ask word + deals word. weak = ask word + channel name without topic words (yield to the offer KB if its catalog also
        routes it). Otherwise "". A bare "gift card" or "method" word does not count (redeeming a gift, a child's study method)."""
        t = text or ""
        ask, deals = bool(C.hits(t, self.ask)), bool(C.hits(t, self.deals_words))
        for tp in self.topics:
            if C.hits(t, tp.keywords):
                return "strong"
            if C.hits(t, tp.aliases) and (ask or deals or any(C.hits(t, c.aliases) for c in tp.channels)):
                return "strong"
        if ask and deals:
            return "strong"
        if ask and any(C.hits(t, n.aliases) for n in self.nodes):
            return "weak"
        return ""

    def is_question(self, text: str) -> bool:
        return bool(self.match(text))

    def keyword_hit(self, text: str) -> bool:
        """Hits a topic keyword (clearly a play: MS, manufactured spend, retention, transfers) — stronger than a topic alias;
        counts as a method question even alongside offer words."""
        return any(C.hits(text or "", t.keywords) for t in self.topics)

    def alias_words(self) -> set[str]:
        out = set()
        for t in self.topics:
            out |= {a.lower() for a in t.keywords + t.aliases}
            for n in t.channels:
                out |= {a.lower() for a in n.aliases}
        return out

    def mentions(self, text: str) -> bool:
        """Does the material discuss a play (code pre-filter so the model isn't called for nothing): a topic word (keyword /
        alias), or ask word + channel name. A channel name alone does not count (Rogers / Telus are retention channels, so every
        phone-plan forum post would otherwise go to the model)."""
        t = text or ""
        if any(self._topic_hit(t, tp) for tp in self.topics):
            return True
        return bool(C.hits(t, self.ask)) and any(C.hits(t, n.aliases) for n in self.nodes)


def _strs(v, where: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if v is None and allow_empty:
        return ()
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise MethodCatalogError(f"{where} must be a list of non-empty strings")
    return tuple(x.strip() for x in v)


def _pos(v, where: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        raise MethodCatalogError(f"{where} must be a positive integer")
    return v


def load(path: Path | None = None) -> MethodCatalog:
    p = path or CONFIG
    try:
        d = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise MethodCatalogError(f"cannot read method catalog {p.name}: {e}") from e
    ask = d.get("ask") or {}
    ex = d.get("extract") or {}
    tops = d.get("topic", [])
    # Valid TOML with wrong types (ask = "x", topic not an array of tables) must not escape as AttributeError.
    if not isinstance(ask, dict) or not isinstance(ex, dict) or not isinstance(tops, list) or not all(isinstance(t, dict) for t in tops):
        raise MethodCatalogError("[ask] / [extract] must be tables, [[topic]] an array of tables")
    mpr, mtr = ex.get("max_per_run", 2), ex.get("max_tries", 3)
    if not isinstance(mpr, int) or isinstance(mpr, bool) or not 0 <= mpr <= 20:
        raise MethodCatalogError("[extract] max_per_run must be an integer 0–20")
    topics, seen = [], set()
    for t in tops:
        if not isinstance(t.get("channel", []), list) or not all(isinstance(c, dict) for c in t.get("channel", [])):
            raise MethodCatalogError("[[topic.channel]] must be an array of tables")
        tid = str(t.get("id", ""))
        if not C.ID_RE.match(tid) or tid in seen:
            raise MethodCatalogError(f"invalid or duplicate topic id: {tid!r}")
        seen.add(tid)
        title = str(t.get("title", "")).strip()
        if not title:
            raise MethodCatalogError(f"topic {tid} has no title")
        chans, cseen = [], set()
        for c in t.get("channel", []):
            cid = str(c.get("id", ""))
            if not C.ID_RE.match(cid) or cid in cseen:
                raise MethodCatalogError(f"invalid or duplicate channel id under topic {tid}: {cid!r}")
            cseen.add(cid)
            ct = str(c.get("title", "")).strip()
            if not ct:
                raise MethodCatalogError(f"node {tid}/{cid} has no title")
            chans.append(Channel(f"{tid}/{cid}", f"{title} › {ct}", _strs(c.get("aliases", []), f"{tid}/{cid}"), tid))
        if C.OTHER not in cseen:
            raise MethodCatalogError(f"topic {tid} needs a channel with id = \"other\" (catch-all)")
        kw = _strs(t.get("keywords", []), f"topic {tid} keywords")
        topics.append(Topic(tid, title, _pos(t.get("review_days"), f"topic {tid} review_days"),
                            _pos(t.get("risk_days"), f"topic {tid} risk_days"), kw,
                            _strs(t.get("aliases", []), f"topic {tid} aliases"), tuple(chans)))
    if not topics:
        raise MethodCatalogError("method catalog has no topics")
    return MethodCatalog(tuple(topics), _strs(ask.get("keywords", []), "[ask] keywords"),
                         _strs(ask.get("deals_words", []), "[ask] deals_words"), mpr, _pos(mtr, "[extract] max_tries"))


def collisions(mcat: MethodCatalog, cat: C.Catalog) -> list[str]:
    """Topic ids that collide with offer-catalog category ids (deals.search's node param is shared, so a collision is ambiguous)."""
    return sorted({t.id for t in mcat.topics} & {c.id for c in cat.categories})


# ---------------------------------------------------------------- status (decided in code)

def when(s: dict, now: datetime) -> datetime:
    """Time of a source conversation: said_at (else fetched_at), clamped to now (a future time must not mask later feedback)."""
    t = K._ts(s.get("said_at")) or K._ts(s.get("fetched_at")) or now
    return min(t, now)


def _ev(s: dict | None) -> dict | None:
    if not s:
        return None
    return {"url": s.get("url", ""), "verdict": s.get("verdict", ""), "evidence": str(s.get("evidence") or "")[:EVIDENCE_MAX],
            "kind": s.get("kind", "")}


def derive(m: dict, srcs: list[dict], *, now: datetime, review_days: int, risk_days: int) -> tuple[str, str, dict | None]:
    """-> (status, reason, evidence). The reason holds only concrete dates and catalog day counts (never "N days ago": it would
    change daily and the sweep would rewrite it every day). Reasons are user-facing Chinese, matched by the answer gate."""
    if m.get("status") == "superseded":
        return "superseded", m.get("status_reason") or "已被新的方法取代", None
    today = K._today(now)
    timed = [(when(s, now), s) for s in srcs or []]
    if not timed:
        return "review", "没有来源对话,待复核", None
    eff = [x for x in timed if x[1].get("verdict") in GOOD | DEAD]
    if eff:
        t, s = max(eff, key=lambda x: (x[0], x[1].get("verdict") in DEAD))      # same instant, works vs. dead: dead wins
        if s.get("verdict") in DEAD:
            return "dead", f"{K.md(t)}{SAY[s['verdict']]}", _ev(s)
    last = max(x[0] for x in timed)
    if (today - K.local_day(last)).days > review_days:
        return "review", f"最近一次有人提是{K.md(last)},超过 {review_days} 天没人提,待复核", None
    risk = [x for x in timed if x[1].get("verdict") in RISK and (today - K.local_day(x[0])).days <= risk_days]
    if risk:
        t, s = max(risk, key=lambda x: x[0])
        return "risky", f"{K.md(t)}{SAY[s['verdict']]},有风险", _ev(s)
    good = [x for x in timed if x[1].get("verdict") in GOOD]
    if good:
        t, s = max(good, key=lambda x: x[0])
        return "active", f"{K.md(t)}有人说有效", _ev(s)
    return "active", f"{K.md(last)}有人提到", None


def trust(status: str, srcs: list[dict]) -> str:
    """Trust, computed at read time: risky / review / dead / one source with no "works" -> low; "works" from 2+ distinct
    conversations -> high; else medium. Returns user-facing Chinese labels."""
    if status not in VALID or status == "risky":
        return "低"
    works = {s.get("url") for s in srcs if s.get("verdict") in GOOD}
    if len(works) >= 2:
        return "高"
    if len(srcs) <= 1 and not works:
        return "低"
    return "中"


def evidence_note(why: str, ev: dict | None) -> str:
    """History reason for a status change, with evidence (quote + link); user-visible Chinese."""
    if not ev:
        return why
    q = " ".join(str(ev.get("evidence") or "").split())[:120]
    return why + (f"(原话「{q}」" if q else "(") + f",{ev.get('url', '')})"


# ---------------------------------------------------------------- input cleaning

def _text(v, name: str, cap: int) -> str:
    """Text field: over the cap rejects the value (never truncate: "$1000" -> "$100" fabricates a number); strip line
    separators / NUL."""
    if v is None:
        return ""
    if not isinstance(v, str):
        raise K.KBError(f"{name} must be a string")
    t = _clean_str(v.strip())
    if len(t) > cap:
        raise K.KBError(f"{name} exceeds {cap} chars (not truncated)")
    return t


def _clean_str(s: str) -> str:
    """Stored strings: line separators -> spaces (U+2028 breaks JSON read back via Pg.run); drop NUL (PG text / jsonb reject it)."""
    return K._flat(str(s)).replace("\x00", "")


def method_key(node: str, title: str) -> str:
    """Dedupe key when none is given: node + title (lowercased, whitespace / punctuation removed, but $ % kept so "$20 back"
    and "20% back" stay distinct)."""
    return f"m:{node}|" + re.sub(r"[^\w$%¥€£]+", "", (title or "").lower())


def clean_method(raw: dict, cat: MethodCatalog, *, need_title: bool = True) -> dict:
    """need_title=False: merging by method_id may omit the title (keep the stored one; the model can't rename it by restating).
    field_at: per-field evidence time (newest of the conversations that field cites); merges compare per field, not per batch."""
    if not isinstance(raw, dict):
        raise K.KBError("method must be an object")
    node = str(raw.get("node") or "").strip().lower()
    if cat.node(node) is None:
        raise K.KBError(f"node {node!r} is not in the method catalog (config/deals_methods.toml)")
    out = {"node": node}
    for f, cap in TEXT_CAPS.items():
        out[f] = _text(raw.get(f), f, cap)
    if need_title and not out["title"]:
        raise K.KBError("method needs a title")
    steps = raw.get("steps") or []
    if isinstance(steps, str):
        steps = [steps]
    if not isinstance(steps, list) or not all(isinstance(x, str) for x in steps) or len(steps) > STEPS_MAX:
        raise K.KBError(f"steps must be a list of ≤{STEPS_MAX} strings (ordered steps)")
    out["steps"] = [_text(x, "steps", STEP_CAP) for x in steps if x.strip()]
    regions = raw.get("regions") or []
    if not isinstance(regions, list) or not all(isinstance(x, str) for x in regions) or not set(regions) <= {"CA", "US"}:
        raise K.KBError("regions may only be CA / US")
    out["regions"] = sorted(set(regions))
    fs, fa = raw.get("field_src") or {}, raw.get("field_at") or {}
    if not isinstance(fs, dict) or not isinstance(fa, dict):
        raise K.KBError("field_src / field_at must be objects")
    out["field_src"] = {f: _clean_str(v) for f, v in fs.items() if f in FIELDS and isinstance(v, str) and v}
    out["field_at"] = {f: K._ts(v) for f, v in fa.items() if f in FIELDS and v}
    if raw.get("steps_mode", "replace") not in ("replace", "append"):
        raise K.KBError("steps_mode must be replace / append")
    out["steps_mode"] = raw.get("steps_mode", "replace")
    key = raw.get("key") or (method_key(node, out["title"]) if out["title"] else "")
    out["key"] = _clean_str(key)                       # never truncate: keys differing only past the cut would collide
    return out


#: Several writes for the same conversation (URL): at the same instant worse news wins (input order must not turn dead into works).
RANK = {"mention": 0, "works": 1, "ban": 2, "blacklist": 2, "dead": 3, "cut": 3}


def clean_source(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise K.KBError("source must be an object")
    url = _clean_str(str(raw.get("url") or "").strip())
    if not url:
        raise K.KBError("source needs a url (link to that post / message)")
    verdict = str(raw.get("verdict") or "mention")
    if verdict not in VERDICTS:
        raise K.KBError(f"verdict must be one of {'/'.join(VERDICTS)}: {verdict!r}")
    rid = raw.get("raw_id")
    if rid is not None and (isinstance(rid, bool) or not isinstance(rid, int)):
        raise K.KBError("raw_id must be an integer")
    kind = _clean_str(str(raw.get("kind") or "forum"))[:20]
    if not re.fullmatch(r"[a-z0-9_-]+", kind):
        raise K.KBError(f"source kind must be lowercase letters / digits: {kind!r}")
    return {"url": url, "kind": kind, "title": _clean_str(str(raw.get("title") or ""))[:200],
            "said_at": K._ts(raw.get("said_at")), "fetched_at": K._ts(raw.get("fetched_at")), "verdict": verdict,
            "evidence": _clean_str(" ".join(str(raw.get("evidence") or "").split()))[:EVIDENCE_MAX], "raw_id": rid}


def _wins(new: dict, old: dict, now: datetime) -> bool:
    """Two writes for the same conversation: should new replace old? Later wins; same instant, worse news wins. A bare mention
    never replaces existing feedback (a later-fetched mention must not erase a dead / ban report)."""
    nm, om = new["verdict"] == "mention", old.get("verdict") in (None, "mention")
    if nm != om:                                       # feedback vs. mention: feedback wins regardless of time / input order
        return not nm
    return (when(new, now), RANK[new["verdict"]]) >= (when(old, now), RANK.get(old.get("verdict"), 0))


def _empty(v) -> bool:
    return v is None or (isinstance(v, (str, list, dict, tuple)) and not v)


def merge(cur: dict, inc: dict, t: datetime, url: str) -> tuple[dict, dict, dict]:
    """-> (columns to update, before, after). Each field compares by its own evidence time (inc.field_at, default t): newer
    non-empty values overwrite, older ones only fill empty fields, empty never clears; same value with newer evidence only
    advances the timestamp (so a late-arriving older claim can't revert it)."""
    upd, before, after = {}, {}, {}
    fsrc, fat = dict(cur.get("field_src") or {}), dict(cur.get("field_at") or {})
    for f in FIELDS:
        v = inc.get(f)
        if _empty(v):
            continue
        ft = (inc.get("field_at") or {}).get(f) or t
        old = cur.get(f)
        if f == "steps" and inc.get("steps_mode") == "append" and old:
            # New conversation adds steps to an existing method: append (a "finally do D" must not wipe A, B, C).
            v = list(old) + [x for x in v if x not in old]
            if len(v) > STEPS_MAX:
                # Appending would exceed the cap: leave steps (and their time) alone, but keep status feedback from this write.
                continue
        old_at = K._ts(fat.get(f)) if fat.get(f) else None
        if old == v:
            if old_at is None or ft > old_at:
                fat[f] = ft.isoformat()
            continue
        if not _empty(old) and old_at is not None and ft < old_at:
            continue
        upd[f], before[f], after[f] = v, old, v
        fsrc[f] = (inc.get("field_src") or {}).get(f) or url
        fat[f] = ft.isoformat()
    if fsrc != (cur.get("field_src") or {}):
        upd["field_src"] = fsrc
    if fat != (cur.get("field_at") or {}):
        upd["field_at"] = fat
    return upd, before, after


def ref(m: dict) -> str:
    return f"M{int(m['id'])}"


def _col(c: str, v) -> str:
    """Column value -> SQL literal: steps is jsonb (ordered list), regions is text[], others as kb._sv."""
    if c == "steps":
        return f"{lit(json.dumps(v or [], ensure_ascii=False))}::jsonb"
    return K._sv(v)


def _ts_sql(v) -> str:
    return K._sv(v) if v is not None else "NULL::timestamptz"


class WriteConflict(RuntimeError):
    """Consecutive version conflicts, each certainly unwritten (UPDATE 0 rows / INSERT key clash): retry next round; not unknown."""


# ---------------------------------------------------------------- store

@dataclass
class MethodKB:
    pg: BD.Pg
    schema: str = "gideon"
    cat: MethodCatalog | None = None

    def __post_init__(self):
        self.cat = self.cat or load()

    # ---- read
    def _rows(self, sql: str) -> list[dict]:
        return json.loads(self.pg.run(sql) or "[]")

    def ready(self) -> bool:
        """Has migration 0028 run? If not, skip the methods KB entirely (don't call the model for writes that can't land)."""
        return self.pg.run(f"SELECT to_regclass({lit(self.schema + '.deals_method_raw')}) IS NOT NULL;").strip() == "t"

    def methods(self, where: str = "") -> list[dict]:
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(m) ORDER BY m.id), '[]'::jsonb) FROM {self.schema}.deals_method m{where};")

    def method(self, mid: int) -> dict | None:
        got = self.methods(f" WHERE m.id = {int(mid)}")
        return got[0] if got else None

    def by_key(self, key: str) -> dict | None:
        got = self.methods(f" WHERE m.key = {lit(key)}")
        return got[0] if got else None

    def sources(self, ids) -> list[dict]:
        ids = [int(i) for i in ids]
        if not ids:
            return []
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(s) ORDER BY s.method_id, coalesce(s.said_at, s.fetched_at), s.id), "
                          f"'[]'::jsonb) FROM {self.schema}.deals_method_source s WHERE s.method_id IN ({', '.join(map(str, ids))});")

    def history(self, mid: int) -> list[dict]:
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(h) ORDER BY h.id), '[]'::jsonb) FROM {self.schema}.deals_method_history h "
                          f"WHERE h.method_id = {int(mid)};")

    def _derive(self, m: dict, srcs: list[dict], now: datetime) -> tuple[str, str, dict | None]:
        return derive(m, srcs, now=now, review_days=self.cat.review_days(m["node"]), risk_days=self.cat.risk_days(m["node"]))

    # ---- write
    def put(self, method: dict, sources: list[dict], *, method_id: int | None = None, now: datetime | None = None) -> dict:
        """Store a method + its source conversations (merged, deduped). -> {"outcome": created / updated / sourced / same,
        "method": row read back}. A superseded method_id is followed via superseded_by (never write into a hidden entry)."""
        now = K._now(now)
        m = clean_method(method, self.cat, need_title=method_id is None)
        if not isinstance(sources, list) or not sources:
            raise K.KBError("at least one source conversation (sources) is required")
        if len(sources) > SOURCES_MAX:
            raise K.KBError(f"at most {SOURCES_MAX} sources per write (nothing is silently dropped); split the write")
        ss: dict[str, dict] = {}
        for raw in sources:
            s = clean_source(raw)
            s["fetched_at"] = min(s["fetched_at"] or now, now)          # clamp future times to now (as in the offer KB)
            if s["said_at"] is not None and s["said_at"] > s["fetched_at"]:
                s["said_at"] = s["fetched_at"]
            old = ss.get(s["url"])
            if old is None or _wins(s, old, now):
                ss[s["url"]] = s
        srcs = list(ss.values())
        m["field_at"] = {f: min(v, now) for f, v in m["field_at"].items()}   # clamp future field times (else they block later real feedback)
        for _ in range(PUT_RETRIES):
            cur = self.method(method_id) if method_id is not None else self.by_key(m["key"])
            if method_id is not None and cur is None:
                raise K.KBError(f"method M{method_id} does not exist")
            hops = 0
            # Follow superseded_by to the successor (by id or key alike) so new feedback never lands in a hidden entry.
            while cur is not None and cur["status"] == "superseded" and cur.get("superseded_by") and hops < 10:
                cur, hops = self.method(int(cur["superseded_by"])), hops + 1
            if cur is not None and cur["status"] == "superseded":
                raise K.KBError(f"{ref(cur)} is superseded and its successor cannot be found")
            mm = {**m, "title": m["title"] or (cur or {}).get("title", "")}    # refill from the latest stored title on each re-read
            if cur is not None and cur["node"] != mm["node"]:
                raise K.KBError(f"{ref(cur)} is in {cur['node']} but this write targets {mm['node']}: a method stays in one node")
            if cur is None and not mm["title"]:
                raise K.KBError("a new method needs a title")
            out = self._create(mm, srcs, now) if cur is None else self._update(cur, mm, srcs, now)
            if out is not None:
                return out
        raise WriteConflict(f"{m['key'][:80]}: {PUT_RETRIES} consecutive version conflicts, nothing written; retry next round")

    def _src_values(self, srcs: list[dict]) -> str:
        rows = []
        for s in srcs:
            rid = f"{int(s['raw_id'])}::bigint" if s.get("raw_id") is not None else "NULL::bigint"
            rows.append(f"({lit(s['url'])}, {lit(s['kind'])}, {lit(s['title'])}, {_ts_sql(s['said_at'])}, {_ts_sql(s['fetched_at'])}, "
                        f"{lit(s['verdict'])}, {lit(s['evidence'])}, {rid})")
        return ", ".join(rows)

    def _src_insert(self, frm: str, srcs: list[dict]) -> str:
        sc = self.schema
        return (f"INSERT INTO {sc}.deals_method_source (method_id, url, kind, title, said_at, fetched_at, verdict, evidence, raw_id) "
                f"SELECT {frm}.id, v.url, v.kind, v.title, v.said_at, v.fetched_at, v.verdict, v.evidence, v.raw_id FROM {frm}, "
                f"(VALUES {self._src_values(srcs)}) AS v(url, kind, title, said_at, fetched_at, verdict, evidence, raw_id)")

    def _create(self, m: dict, srcs: list[dict], now: datetime) -> dict | None:
        times = [when(s, now) for s in srcs]
        t, t0 = max(times), min(times)
        status, why, ev = derive({"status": ""}, srcs, now=now, review_days=self.cat.review_days(m["node"]),
                                 risk_days=self.cat.risk_days(m["node"]))
        fsrc = {f: m["field_src"].get(f) or srcs[0]["url"] for f in FIELDS if not _empty(m.get(f))}
        fat = {f: (m["field_at"].get(f) or t).isoformat() for f in FIELDS if not _empty(m.get(f))}
        row = {"key": m["key"], "node": m["node"], **{f: m[f] for f in FIELDS}, "status": status, "status_reason": why,
               "field_src": fsrc, "field_at": fat, "first_seen": t0, "last_seen": t}
        after = {k: K._jv(v) for k, v in row.items() if k not in ("first_seen", "last_seen", "field_at", "field_src") and not _empty(v)}
        cols = list(row)
        sc = self.schema
        sql = (f"WITH i AS (INSERT INTO {sc}.deals_method ({', '.join(cols)}) VALUES ({', '.join(_col(c, row[c]) for c in cols)}) "
               f"ON CONFLICT (key) DO NOTHING RETURNING id), "
               f"h AS (INSERT INTO {sc}.deals_method_history (method_id, version, event, after, reason) "
               f"SELECT id, 1, 'created', {K._sv(after)}, {lit(evidence_note(why, ev))} FROM i), "
               f"s AS ({self._src_insert('i', srcs)}) "
               f"SELECT coalesce((SELECT id FROM i), 0);")
        new_id = int(K.KB._write(self, sql, m["key"][:80]) or 0)
        if not new_id:
            return None                                  # concurrent insert of the same key: re-read and merge
        got = self._readback(new_id, srcs, {**{f: m[f] for f in FIELDS}, "status": status, "status_reason": why}, 1)
        return {"outcome": "created", "method": got}

    def _update(self, cur: dict, m: dict, srcs: list[dict], now: datetime) -> dict | None:
        have = {s["url"]: s for s in self.sources([cur["id"]])}
        merged = dict(have)
        fresh, taken = [], []
        for s in srcs:
            old = have.get(s["url"])
            if old is not None and s["said_at"] is None and old.get("said_at"):
                s = {**s, "said_at": K._ts(old["said_at"])}     # like the SQL coalesce: keep the stored said_at
            if old is not None and not _wins(s, old, now):
                continue                                 # stored copy is newer / has feedback: this one changes nothing
            taken.append(s)
            if old is None or any(str(old.get(k) or "") != str(s.get(k) or "") for k in ("verdict", "evidence", "title")) \
                    or K._ts(old.get("said_at")) != s["said_at"] \
                    or (s["said_at"] is None and K._ts(old.get("fetched_at")) != s["fetched_at"]):
                # Undated sources are judged by fetched_at, so a changed fetched_at must be stored too.
                fresh.append(s)
            merged[s["url"]] = s
        if not taken:
            return {"outcome": "same", "method": cur}    # all stale snapshots of stored sources: don't merge old content
        times = [when(s, now) for s in taken]
        t, t0 = max(times), min(times)
        upd, before, after = merge(cur, m, t, taken[0]["url"])
        status, why, ev = self._derive(cur, list(merged.values()), now)
        if status != cur["status"] or why != cur["status_reason"]:
            upd["status"], upd["status_reason"], upd["status_at"] = status, why, now
            before["status"], after["status"] = cur["status"], status
        last_seen, first_seen = max(K._ts(cur["last_seen"]), t), min(K._ts(cur["first_seen"]), t0)
        if last_seen != K._ts(cur["last_seen"]):
            upd["last_seen"] = last_seen
        if first_seen != K._ts(cur["first_seen"]):
            upd["first_seen"] = first_seen
        if not upd and not fresh:
            return {"outcome": "same", "method": cur}    # replay of the same sources: no version bump / history
        sets = ", ".join(f"{k} = {_col(k, v)}" for k, v in upd.items())
        event = "status" if set(after) == {"status"} else "updated"
        reason = evidence_note(why, ev) if "status" in after else f"来源 {taken[0]['url']}"   # "来源 <url>": history data marker
        sc = self.schema
        hist = (f"h AS (INSERT INTO {sc}.deals_method_history (method_id, version, event, before, after, reason) "
                f"SELECT id, version, {lit(event)}, {K._sv({k: K._jv(v) for k, v in before.items()})}, "
                f"{K._sv({k: K._jv(v) for k, v in after.items()})}, {lit(reason)} FROM u), ") if after else ""
        ins = (f"s AS ({self._src_insert('u', fresh)} ON CONFLICT (method_id, url) DO UPDATE SET kind = EXCLUDED.kind, "
               f"title = EXCLUDED.title, said_at = coalesce(EXCLUDED.said_at, {sc}.deals_method_source.said_at), "
               f"fetched_at = EXCLUDED.fetched_at, verdict = EXCLUDED.verdict, evidence = EXCLUDED.evidence, "
               f"raw_id = coalesce(EXCLUDED.raw_id, {sc}.deals_method_source.raw_id)), ") if fresh else ""
        sql = (f"WITH u AS (UPDATE {sc}.deals_method SET {sets + ', ' if sets else ''}version = version + 1, updated_at = now() "
               f"WHERE id = {int(cur['id'])} AND version = {int(cur['version'])} RETURNING id, version), {hist}{ins}"
               f"z AS (SELECT 1) SELECT count(*) FROM u;")
        if K.KB._write(self, sql, ref(cur)) != "1":
            return None                                  # version changed (sweep / another write): re-read and re-merge
        want = {"status": status, "status_reason": why, **{f: {**cur, **upd}[f] for f in FIELDS}}
        got = self._readback(int(cur["id"]), fresh, want, int(cur["version"]) + 1)
        return {"outcome": "updated" if after else "sourced", "method": got}

    def _readback(self, mid: int, srcs: list[dict], want: dict, version: int) -> dict:
        """The write committed; verify by reading back: the version must be exactly the one written and fields / status / sources
        (verdict, quote) must match. Read failure / error / mismatch (incl. later concurrent edits) = unknown result (no retry)."""
        try:
            got = self.method(mid)
            have = {s["url"]: s for s in self.sources([mid])} if srcs else {}
        except BD.DbError as e:
            raise K.UnknownWrite(f"M{mid} written but read-back failed ({type(e).__name__}); result unknown, do not retry — inspect with show") from e
        if got is None or int(got["version"]) != version:
            raise K.UnknownWrite(f"M{mid} read-back version is not the one written (missing or changed since); result unknown, do not retry")
        for k, v in want.items():
            if got.get(k) != v:
                raise K.UnknownWrite(f"M{mid} read back {k}={str(got.get(k))[:60]!r}, expected {str(v)[:60]!r}; result unknown, do not retry")
        for s in srcs:
            h = have.get(s["url"])
            if h is None or h.get("verdict") != s["verdict"] or (h.get("evidence") or "") != s["evidence"]:
                raise K.UnknownWrite(f"M{mid} cannot read back source {s['url'][:80]} ({s['verdict']}); result unknown, do not retry")
        return got

    def set_status(self, m: dict, status: str, why: str, *, note: str, now: datetime, superseded_by: int | None = None) -> bool:
        """Version-checked status change (sweep / supersede); a changed version means someone just wrote -> False (re-judged next
        round; reads re-derive anyway). note = history reason (with evidence). Read-back error / mismatch after commit = UnknownWrite."""
        if status not in STATUSES:
            raise K.KBError(f"unknown status: {status}")
        sc = self.schema
        extra = f", superseded_by = {int(superseded_by)}" if superseded_by is not None else ""
        sql = (f"WITH u AS (UPDATE {sc}.deals_method SET status = {lit(status)}, status_reason = {lit(why)}, status_at = {K._sv(now)}"
               f"{extra}, version = version + 1, updated_at = now() WHERE id = {int(m['id'])} AND version = {int(m['version'])} "
               f"RETURNING id, version), h AS (INSERT INTO {sc}.deals_method_history (method_id, version, event, before, after, reason) "
               f"SELECT id, version, 'status', {K._sv({'status': m['status']})}, {K._sv({'status': status})}, {lit(note)} FROM u) "
               f"SELECT count(*) FROM u;")
        if K.KB._write(self, sql, ref(m)) != "1":
            return False
        try:
            got = self.method(int(m["id"]))
        except BD.DbError as e:
            raise K.UnknownWrite(f"{ref(m)} status -> {status} committed but read-back failed ({type(e).__name__}); result unknown, do not retry — inspect with show") from e
        if got is None or got["status"] != status or got["status_reason"] != why:
            raise K.UnknownWrite(f"{ref(m)} status -> {status}: read-back differs (concurrent edit?); result unknown, do not retry — inspect with show")
        return True

    def supersede(self, old_id: int, new_id: int, *, now: datetime | None = None) -> None:
        """Mark the old entry superseded; refuse if the new one is itself superseded (a cycle would hide both)."""
        now = K._now(now)
        for _ in range(PUT_RETRIES):
            old, new = self.method(old_id), self.method(new_id)
            if old is None or new is None or old_id == new_id:
                raise K.KBError("supersede needs two existing, distinct methods")
            if new["status"] == "superseded":
                raise K.KBError(f"M{new_id} is itself superseded and cannot supersede M{old_id}")
            if old["status"] == "superseded" and old.get("superseded_by") == new_id:
                return
            why = f"已被 M{new_id} 取代"                 # user-facing status reason (Chinese)
            if self.set_status(old, "superseded", why, note=why, now=now, superseded_by=new_id):
                return
        raise K.KBError(f"M{old_id}: {PUT_RETRIES} consecutive version conflicts, not marked superseded; run again later")

    # ---- scheduled sweep
    def sweep(self, *, now: datetime | None = None, dry: bool = False) -> dict:
        """Daily: re-derive every entry as of today (long silence -> review; dead / cut -> dead; ban / blacklist -> risky);
        persist changes with evidence."""
        now = K._now(now)
        rows = self.methods(" WHERE m.status <> 'superseded'")
        srcs = self.sources([m["id"] for m in rows])
        out = {"checked": len(rows), "changed": [], "skipped": [], "unknown_nodes": [], "dry": dry}
        for m in rows:
            mine = [s for s in srcs if int(s["method_id"]) == int(m["id"])]
            st, why, ev = self._derive(m, mine, now)
            if (st, why) == (m["status"], m["status_reason"]):
                continue
            if not dry and not self.set_status(m, st, why, note=evidence_note(why, ev), now=now):
                out["skipped"].append(ref(m))
                continue
            out["changed"].append({"ref": ref(m), "title": m["title"], "from": m["status"], "to": st, "why": evidence_note(why, ev)})
        known = {n.id for n in self.cat.nodes}
        out["unknown_nodes"] = sorted({m["node"] for m in rows} - known)
        return out

    # ---- query (read-only)
    def _split(self, rows: list[dict], srcs: list[dict], now: datetime) -> tuple[list[tuple[dict, list]], list[tuple[dict, list]]]:
        valid, inactive = [], []
        for m in rows:
            mine = [s for s in srcs if int(s["method_id"]) == int(m["id"])]
            st, why, _ = self._derive(m, mine, now)
            m = {**m, "status": st, "status_reason": why}
            (valid if st in VALID else inactive).append((m, mine))
        valid.sort(key=lambda x: (x[0]["status"] != "active", -(when_last(x[1], now) or now).timestamp(), -int(x[0]["id"])))
        inactive.sort(key=lambda x: (x[0]["status"] != "dead", -(when_last(x[1], now) or now).timestamp()))
        return valid, inactive

    def index(self, *, now: datetime | None = None) -> list[dict]:
        now = K._now(now)
        rows = self.methods(" WHERE m.status <> 'superseded'")
        valid, inactive = self._split(rows, self.sources([m["id"] for m in rows]), now)
        return [{"node": n.id, "title": n.title, "valid": sum(m["node"] == n.id for m, _ in valid),
                 "inactive": sum(m["node"] == n.id for m, _ in inactive)} for n in self.cat.nodes]

    def search(self, *, node: str = "", query: str = "", method: str = "", now: datetime | None = None) -> dict:
        """Catalog routing to nodes -> entries; method = single-entry drill-down (what / conditions / steps / risks / sources).
        Never a full-library search."""
        now = K._now(now)
        today = K._today(now)
        base = {"lib": "methods", "today": today.isoformat()}
        if method:
            mm = REF_RE.match(str(method))
            if not mm:
                raise K.KBError(f"method must be an id like M3: {method!r}")
            m = self.method(int(mm.group(1)))
            if m is None:
                raise K.KBError(f"no M{mm.group(1)} in the methods KB")
            srcs = self.sources([m["id"]])
            valid, inactive = self._split([m], srcs, now)
            m, mine = (valid or inactive)[0]
            v = view(m, mine, today=today, now=now, terms=[], detail=True)
            v["history_n"] = len(self.history(int(m["id"])))
            # Only a slim copy in the list (full text is in detail; two full copies would overflow the tool result).
            slim = {k: v[k] for k in ("ref", "lib", "node", "title", "status", "status_note", "status_reason", "trust")}
            return {**base, "routed": "method", "where": v["title"], "mnodes": [], "methods": [slim] if valid else [],
                    "methods_inactive": [] if valid else [slim], "detail": v}
        if node:
            nodes = self.cat.resolve(node)
            if not nodes:
                raise K.KBError(f"node {node!r} is not in the method catalog; call without node to see the catalog (mindex)")
            routed = "node" if len(nodes) == 1 else "topic"
        else:
            nodes = self.cat.route(query)
            routed = "index"
        if not nodes:
            return {**base, "routed": "none", "mindex": self.index(now=now), "mnodes": [], "methods": [], "methods_inactive": [],
                    "note": "No catalog node matched: pick a node from mindex and query again; never answer methods from memory or the web"}
        ids = [n.id for n in nodes]
        rows = self.methods(" WHERE m.status <> 'superseded' AND m.node IN (" + ", ".join(lit(i) for i in ids) + ")")
        srcs = self.sources([m["id"] for m in rows])
        valid, inactive = self._split(rows, srcs, now)
        terms = query_terms(query, self.cat)
        views = [view(m, mine, today=today, now=now, terms=terms) for m, mine in valid]
        if terms and any(v["match"] for v in views):
            views.sort(key=lambda v: not v["match"])
        iviews = [view(m, mine, today=today, now=now, terms=terms) for m, mine in inactive]
        if terms and any(v["match"] for v in iviews):
            iviews = [v for v in iviews if v["match"]]
        shown = [n for n in nodes if n.id in {m["node"] for m in rows} or len(nodes) == 1]
        mnodes = [{"node": n.id, "title": n.title, "valid": sum(m["node"] == n.id for m, _ in valid),
                   "inactive": sum(m["node"] == n.id for m, _ in inactive)} for n in shown]
        # How the (Chinese) answer names the queried scope: nodes with entries, else the topic names.
        tops = sorted({n.topic for n in nodes})
        where = ("、".join(n.title.split(" › ")[-1] for n in shown[:3]) + ("等" if len(shown) > 3 else "")) if shown else \
            "、".join(self.cat.topic(t).title for t in tops[:2])
        return {**base, "routed": routed, "terms": terms, "where": where, "mnodes": mnodes, "methods": views[:VALID_SHOW],
                "methods_inactive": iviews[:INACTIVE_SHOW], "valid_n": len(views), "inactive_n": len(iviews)}


def fit(res: dict, limit: int) -> dict:
    """Before handing results to Elsa: if the serialized size exceeds limit (the gateway would cut top-level keys evenly and lose
    answer / detail), trim source quotes and keep one source per entry, then trim drill-down sources; never drop entries (cited
    ids would break). The caller builds the answer afterwards."""
    def size() -> int:
        return len(json.dumps(res, ensure_ascii=False, default=str))
    if size() <= limit:
        return res
    for v in list(res.get("methods") or []) + list(res.get("methods_inactive") or []):
        if isinstance(v.get("sources"), list):
            v["sources"] = v["sources"][:1]           # the first source is the one that set the status (_shown)
            for s in v["sources"]:
                s["evidence"] = _cut(s.get("evidence"), 60)
        if "evidence" in v:
            v["evidence"] = _cut(v["evidence"], 80)
    d = res.get("detail")
    if size() > limit and isinstance(d, dict):
        d["sources"] = (d.get("sources") or [])[:4]
        for s in d["sources"]:
            s["evidence"] = _cut(s.get("evidence"), 60)
        d["evidence"] = _cut(d.get("evidence"), 80)
    if size() > limit:
        res.pop("mindex", None)
    # Still too big: cut list body / conditions / risks to TRIM (the answer uses only title and status), drill-down steps to STEP_TRIM.
    if size() > limit:
        for v in list(res.get("methods") or []) + list(res.get("methods_inactive") or []):
            for k in ("content", "conditions", "risks"):
                if len(str(v.get(k) or "")) > TRIM:
                    v[k] = _cut(v[k], TRIM)
    if size() > limit and isinstance(d, dict):
        for k in ("content", "conditions", "risks"):
            if len(str(d.get(k) or "")) > TRIM:
                d[k] = _cut(d[k], TRIM)
        for x in (d.get("steps") or {}).values():
            if isinstance(x, dict) and len(str(x.get("text") or "")) > STEP_TRIM:
                x["text"] = _cut(x["text"], STEP_TRIM)
    return res


def _cut(s, n: int) -> str:
    """Shorten without cutting inside a number / word ("$1000" -> "$100" would let the output gate accept a fabricated amount):
    every amount (with unit) left after cutting must appear in the original, otherwise back off further."""
    from . import gate as G
    s = str(s or "")
    if len(s) <= n:
        return s
    t = s[:n]
    if re.match(r"[\w$¥€£.,%％]", s[n]):
        t = re.sub(r"[\w$¥€£.,%％]+$", "", t)
    full = G.money(s)
    while t and any(not any(x == fx and u & fu for _, fx, fu in full) for _, x, u in G.money(t)):
        t = t[:-1]
    return t.rstrip() + "…"


def when_last(srcs: list[dict], now: datetime) -> datetime | None:
    return max((when(s, now) for s in srcs), default=None)


def _day_of(srcs: list[dict], now: datetime, verdicts=None) -> date | None:
    ts = [when(s, now) for s in srcs if verdicts is None or s.get("verdict") in verdicts]
    return K.local_day(max(ts)) if ts else None


def status_note(v: dict) -> str:
    """Status sentence each method line must carry (the output gate checks its date / risk / dead wording). User-facing Chinese."""
    st, why = v["status"], v.get("status_reason") or ""
    first = f",首次 {K.md(v['first_day'])}提到" if v.get("first_day") and v.get("first_day") != v.get("status_day") else ""
    if st == "active":
        return f"最近 {why}{first}"
    if st == "risky":
        ok = f";{K.md(v['ok_day'])}有人说有效" if v.get("ok_day") else ""
        return f"{why}{ok}"
    if st == "review":
        return why.replace(",待复核", ",待复核,可能已失效")
    if st == "dead":
        return why if why.endswith("已失效") else f"{why},已失效"
    return "已被新的方法取代"


def view(m: dict, srcs: list[dict], *, today: date, now: datetime, terms: list[str], detail: bool = False) -> dict:
    """Query view of one method. Keys mirror the offer view (title / reward / conditions / content / sources[].day) so the
    output gate's date / amount / unsupported-claim checks are shared; lib = method selects the method rules in the gate."""
    recent = sorted(srcs, key=lambda s: when(s, now), reverse=True)
    st = m["status"]
    ok_day, bad_day, seen = _day_of(srcs, now, GOOD), _day_of(srcs, now, DEAD | RISK), _day_of(srcs, now)
    if st == "dead":
        status_day = _day_of(srcs, now, DEAD)
    elif st == "risky":
        status_day = _day_of(srcs, now, RISK)
    elif st == "active":
        status_day = ok_day or seen
    else:
        status_day = seen
    steps = list(m.get("steps") or [])
    blob = " ".join(str(m.get(k) or "") for k in ("title", "what", "conditions", "gain", "risks")) + " " + " ".join(steps)
    first = min((K.local_day(when(s, now)) for s in srcs), default=today)
    v = {"ref": ref(m), "lib": "method", "node": m["node"], "title": m["title"], "reward": m.get("gain") or "",
         "content": m.get("what") or "", "conditions": m.get("conditions") or "", "risks": m.get("risks") or "",
         "status": st, "status_reason": m.get("status_reason") or "", "regions": m.get("regions") or [],
         "trust": trust(st, srcs), "status_day": status_day.isoformat() if status_day else None,
         "seen_day": (seen or today).isoformat(), "first_day": first.isoformat(),
         "ok_day": ok_day.isoformat() if ok_day else None, "bad_day": bad_day.isoformat() if bad_day else None,
         "match": bool(terms) and any(t in blob.lower() for t in terms), "steps_n": len(steps),
         "sources": [_src_view(s, now) for s in _shown(recent, st, now, DETAIL_SOURCES if detail else SHOW_SOURCES)]}
    v["evidence"] = " ".join(s["evidence"] for s in v["sources"] if s.get("evidence"))
    v["status_note"] = status_note(v)
    if detail:
        v["steps"] = {str(i): {"name": f"第{i}步", "text": t} for i, t in enumerate(steps, 1)}   # user-facing step label
        v["field_src"] = m.get("field_src") or {}
        v["sources_n"] = len(srcs)
    return v


def _shown(recent: list[dict], st: str, now: datetime, cap: int) -> list[dict]:
    """Sources to show: the one that set the status (latest dead / risk / works feedback) first, then newest-first (newer
    mentions must not push out the decisive quote and link)."""
    want = {"dead": DEAD, "risky": RISK, "active": GOOD}.get(st)
    key = next((s for s in recent if want and s.get("verdict") in want), None)
    out = ([key] if key else []) + [s for s in recent if s is not key]
    return out[:cap]


def _src_view(s: dict, now: datetime) -> dict:
    return {"url": s["url"], "kind": s.get("kind", ""), "where": KIND_NAMES.get(s.get("kind") or "", "来源"),
            "day": K.local_day(when(s, now)).isoformat(), "verdict": s.get("verdict", "mention"), "say": SAY.get(s.get("verdict"), ""),
            "evidence": str(s.get("evidence") or "")[:160]}


def query_terms(query: str, cat: MethodCatalog) -> list[str]:
    """Ranking terms (as kb.query_terms, minus words already used for catalog routing)."""
    node_words = cat.alias_words() | {k.lower() for k in cat.ask}
    out = []
    q = query or ""
    for w in sorted(node_words, key=len, reverse=True):   # strip catalog words (multi-word or Chinese aliases) before tokenizing
        q = re.sub(re.escape(w), " ", q, flags=re.I)
    q = ASK_WORD_RE.sub(" ", q)
    for w in re.findall(r"[A-Za-z][A-Za-z0-9+\-]+|[㐀-鿿]{2,}", q):
        lw = w.lower()
        if lw in K.STOP_WORDS or lw in node_words or lw in out or ASK_WORD_RE.fullmatch(lw):
            continue
        out.append(lw)
    return out[:8]


#: Question phrasing is not a search term ("how do I get ..." must not search for "how"). Chinese word list by design.
ASK_WORD_RE = re.compile(r"(?:怎么|如何|怎样|能不能|还能|现在|那个|这个)[㐀-鿿]{0,4}|[㐀-鿿]{0,2}(?:吗|呢|么)")


def raw_key(source_id: str, item_key: str, idx: int) -> str:
    """New method per the model (no same_as): key on (raw message, index) — stable and idempotent; same-titled distinct
    methods don't overwrite each other."""
    h = hashlib.sha256(f"{source_id}\n{item_key}\n{idx}".encode()).hexdigest()[:20]
    return f"mx:{str(source_id or '')[:60]}:{h}"


def default_mkb() -> MethodKB | None:
    """This host's methods KB (same config as the offer KB); file mode / pytest -> None (tests never touch a real DB)."""
    kb = K.default_kb()
    if kb is None:
        return None
    try:
        return MethodKB(kb.pg, kb.schema)
    except MethodCatalogError as e:
        print(f"deals-methods: cannot read method catalog ({e})", file=sys.stderr)
        return None
