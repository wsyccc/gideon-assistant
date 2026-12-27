# -*- coding: utf-8 -*-
"""Deals knowledge base: offer store (design doc docs/design/deals-kb.md; tables in migration 0024_deals_kb.sql).

Goal: a shared, continuously updated KB where offers expire on schedule, so the assistant never serves expired or
wrong offers. All rules are in code:

- Write `KB.put(offer, source)`: the same offer (by key, or explicit offer_id) is merged across sources. A **newer
  source** (posted / fetched at >= the field's last update) overwrites with non-empty values, old values go to
  `deals_history`; older sources only fill empty fields; each source gets a `deals_source` row (link + fetch time +
  credibility). Optimistic locking (version) + single-statement writes, re-read and re-merge on conflict; read back
  after writing, mismatch = UnknownWrite (do not re-run).
- Status `derive`: superseded -> superseded; newest source says ended / cut -> expired; end date passed -> expired;
  has end date -> active; no end date -> unverified, and with no corroborating source for the category's stale_days
  -> stale. YMMV is only flagged, never treated as expired.
- Daily `KB.sweep`: persist active / unverified entries that should now be expired / stale (with reason and history),
  and rewrite node summaries.
- Read `KB.search`: **catalog first** (catalog.route / node arg) to locate nodes -> node summary -> entries. Status is
  re-derived for today at read time (`effective`, downgrade only), so a missed sweep never serves expired offers as
  valid. Valid ones (active / unverified) go to offers, the rest to inactive.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ..dev import backlogdb as BD
from ..dev.backlogdb import lit
from ..timeutil import home_tz
from . import catalog as C

ROOT = Path(__file__).resolve().parents[3]
STATUSES = ("active", "unverified", "expired", "stale", "superseded")
VALID = ("active", "unverified")                     # statuses that may be answered as currently valid
# User-facing labels (Chinese by design: shown in replies to the family).
NOT_FOUND = "未找到"
STEP_KEYS = ("apply", "link", "requirement", "time_limit", "payout", "caveats")
STEP_NAMES = {"apply": "怎么申请", "link": "链接 / 推荐码", "requirement": "要满足的消费 / 存款条件", "time_limit": "时限",
              "payout": "奖励怎么到账、多久到", "caveats": "注意事项与常见坑"}
MERGE_FIELDS = ("merchant", "title", "content", "conditions", "reward", "reward_cad", "start_day", "end_day")
SOURCE_CRED = {"official": 5, "email": 4, "manual": 3, "forum": 2, "rss": 2, "web": 2, "wechat": 2, "zsxq": 2, "xhs": 1}
PUT_RETRIES = 3
TEXT_MAX = 4000
EXCERPT_MAX = 1500
INACTIVE_SHOW = 5
DIGEST_NODES_MAX = 3                 # max nodes per query that get the model-written summary (the rest get the code summary)

# Source says the offer ended / was cut: English whole words, Chinese substrings (word lists match Chinese forum text);
# an immediately preceding negation (not dead / "没失效" = not expired) does not count.
# YMMV ("your mileage may vary") is only flagged, never treated as expired: it would drop offers that still work.
ENDED_RE = re.compile(r"(?i)(?<![a-z])(?:dead|expired|ended|discontinued|no longer (?:available|valid|offered|working|active))(?![a-z])"
                      r"|已失效|失效了|已经失效|已结束|结束了|已经结束|已过期|过期了|已经过期|被砍|已下架|下架了|已取消|活动取消|停止发放")
NEG_BEFORE_RE = re.compile(r"(?i)(?:\bnot|n't|\bnever|\bno|还没有?|没有|并没有?|并未|未|不是|不会|没)\s*(?:yet\s+|已经?|经)?$")
YMMV_RE = re.compile(r"(?i)(?<![a-z])ymmv(?![a-z])|因人而异|看脸|不一定成")
REF_RE = re.compile(r"^\s*[Oo]?(\d{1,12})\s*$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class KBError(ValueError):
    """Invalid input / catalog mismatch: nothing was written (caller treats as failed)."""


class UnknownWrite(RuntimeError):
    """Write was sent but the readback does not match: outcome unknown, do not re-run."""


# ---------------------------------------------------------------- helpers

def _day(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()[:10]
    if not DAY_RE.match(s):
        raise KBError(f"date must be YYYY-MM-DD: {v!r}")
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise KBError(f"invalid date: {v!r}") from e


def _ts(v) -> datetime | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        d = v
    else:
        try:
            d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        except ValueError as e:
            raise KBError(f"time must be ISO8601: {v!r}") from e
    return d if d.tzinfo else d.replace(tzinfo=home_tz())


def local_day(v) -> date | None:
    """Timestamp -> date in the home time zone."""
    t = _ts(v)
    return t.astimezone(home_tz()).date() if t else None


def md(d) -> str:
    """Date -> Chinese month/day label for replies (Chinese by design)."""
    d = d if isinstance(d, date) and not isinstance(d, datetime) else local_day(d) if isinstance(d, datetime) else _day(d)
    return f"{d.month}月{d.day}日" if d else ""


def ref(o: dict) -> str:
    return f"O{int(o['id'])}"


def _empty(v) -> bool:
    return v is None or (isinstance(v, (str, list, dict, tuple)) and not v)


def _norm(s: str) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def auto_key(node: str, merchant: str, title: str) -> str:
    """Dedup key when none is given: node + merchant + title (punctuation / whitespace stripped, lowercased). The
    extraction pipeline should pass key / offer_id explicitly when it can identify the same offer."""
    return f"{node}|{_norm(merchant)}|{_norm(title)}"


def says_ended(text: str) -> bool:
    t = text or ""
    for m in ENDED_RE.finditer(t):
        if NEG_BEFORE_RE.search(t[max(0, m.start() - 12):m.start()]):
            continue
        return True
    return False


def says_ymmv(text: str) -> bool:
    return bool(YMMV_RE.search(text or ""))


def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _today(now: datetime) -> date:
    return now.astimezone(home_tz()).date()


# ---------------------------------------------------------------- status
# Status reasons / notes below are Chinese by design: they are shown in replies and node summaries, and
# status_note matches the "来源说已结束" (source says it ended) marker.

def not_started(o: dict, today: date) -> bool:
    """Start date is in the future: still listed as valid (so the user sees when it starts), but answers must state the
    start date and must not say it can be done now."""
    s = _day(o.get("start_day"))
    return s is not None and s > today


def derive(o: dict, *, today: date, now: datetime, stale_days: int, ended: tuple[str, datetime] | None = None) -> tuple[str, str]:
    """-> (status, reason). o needs status / status_reason / start_day / end_day / last_seen; ended = (link, time) when the
    newest source says it ended. A future start date keeps the status (active / unverified; it is not invalid) and the
    reason says when it starts, so it is not presented as available now."""
    if o.get("status") == "superseded":
        return "superseded", o.get("status_reason") or "已被新的 offer 取代"
    if ended:
        return "expired", f"来源说已结束({md(ended[1])}:{ended[0]})"
    up = f"{md(o.get('start_day'))}才开始" if not_started(o, today) else ""
    end, start = _day(o.get("end_day")), _day(o.get("start_day"))
    if end is not None:
        if end < today:
            return "expired", f"截止日 {md(end)} 已过"
        if start is not None and start > end:      # contradictory dates merged by older versions (now rejected on write): never answer as valid
            return "stale", f"开始日 {md(start)} 晚于截止日 {md(end)},日期对不上"
        return "active", up
    seen = _ts(o.get("last_seen"))
    if seen is not None and now - seen > timedelta(days=stale_days):
        return "stale", f"没写截止日期,{stale_days} 天没有新来源佐证(最近 {md(seen)})"
    return "unverified", "没写截止日期" + (f";{up}" if up else "")


def effective(o: dict, *, today: date, now: datetime, stale_days: int) -> tuple[str, str]:
    """Re-derive at read time: only stored-valid entries are re-judged for today (downgrade only: expired / stale);
    inactive ones are returned as is (never revived on read)."""
    if o.get("status") not in VALID:
        return o.get("status", ""), o.get("status_reason", "")
    return derive(o, today=today, now=now, stale_days=stale_days)


def src_when(s: dict, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Source ordering key: (posted time, else fetch time; fetch time). Used when the same link is re-fetched so an older
    fetch never overwrites a newer one. Fetch time is clamped to now and posted time to fetch time, so legacy rows with
    future timestamps cannot make every later real re-fetch look older."""
    lo = datetime.min.replace(tzinfo=timezone.utc)
    f = _ts(s.get("fetched_at"))
    if f is not None and now is not None:
        f = min(f, now)
    p = _ts(s.get("posted_at")) or f
    return (min(p, f) if p and f else p or lo, f or lo)


def ended_of(sources: list[dict], now: datetime | None = None) -> tuple[str, datetime] | None:
    """Newest source says ended (time >= every source that does not) -> (link, time); ties count as ended (conservative).
    Times are clamped via `src_when` so a source with a bogus future time cannot outrank a later real ending notice
    (writes clamp too; this covers legacy rows)."""
    def when(s):
        return src_when(s, now)[0]
    dead = [s for s in sources if s.get("says_ended")]
    if not dead:
        return None
    d = max(dead, key=when)
    live = [when(s) for s in sources if not s.get("says_ended")]
    if live and max(live) > when(d):
        return None
    return d["url"], when(d)


# ---------------------------------------------------------------- input normalization

def _text(v, name: str, cap: int = TEXT_MAX) -> str:
    if v is None:
        return ""
    if not isinstance(v, (str, int, float)) or isinstance(v, bool):
        raise KBError(f"{name} must be text")
    return str(v).strip()[:cap]


def clean_offer(raw: dict, cat: C.Catalog) -> dict:
    """Extracted / manual offer -> normalized fields (KBError if invalid). Missing fields stay empty (no guessing);
    missing steps are shown as NOT_FOUND on read."""
    if not isinstance(raw, dict):
        raise KBError("offer must be an object")
    node = _text(raw.get("node"), "node").lower()
    if cat.node(node) is None:
        raise KBError(f"node {node!r} is not in catalog config/deals_kb.toml (format <category>/<item>; use <category>/other if nothing fits)")
    title = _text(raw.get("title"), "title", 300)
    if not title:
        raise KBError("title is required")
    o = {"node": node, "title": title, "merchant": _text(raw.get("merchant"), "merchant", 120),
         "content": _text(raw.get("content"), "content"), "conditions": _text(raw.get("conditions"), "conditions"),
         "reward": _text(raw.get("reward"), "reward", 300)}
    rc = raw.get("reward_cad")
    if rc in (None, ""):
        o["reward_cad"] = None
    else:
        try:
            o["reward_cad"] = round(float(str(rc).replace(",", "").replace("$", "")), 2)
        except ValueError as e:
            raise KBError(f"reward_cad must be a number: {rc!r}") from e
        if not 0 <= o["reward_cad"] < 1e9:
            raise KBError(f"reward_cad out of range: {rc!r}")
    o["start_day"], o["end_day"] = _day(raw.get("start_day")), _day(raw.get("end_day"))
    if o["start_day"] and o["end_day"] and o["end_day"] < o["start_day"]:
        raise KBError("end_day is before start_day")
    regions = raw.get("regions") or []
    if isinstance(regions, str):
        regions = [x for x in re.split(r"[,\s/]+", regions) if x]
    regions = sorted({str(x).strip().upper() for x in regions})
    if not set(regions) <= {"CA", "US"}:
        raise KBError(f"regions must be CA / US: {regions}")
    o["regions"] = regions
    steps = raw.get("steps") or {}
    if not isinstance(steps, dict) or not set(steps) <= set(STEP_KEYS):
        raise KBError(f"steps keys must be among {', '.join(STEP_KEYS)}")
    o["steps"] = {k: _text(v, f"steps.{k}", 1500) for k, v in steps.items() if _text(v, f"steps.{k}", 1500)}
    fs = raw.get("field_src") or {}
    if not isinstance(fs, dict):
        raise KBError("field_src must be an object (field -> source link / NOT_FOUND)")
    o["field_src"] = {str(k): _text(v, f"field_src.{k}", 500) for k, v in fs.items() if _text(v, f"field_src.{k}", 500)}
    key = _text(raw.get("key"), "key", 300)
    o["key"] = key or auto_key(node, o["merchant"], title)
    return o


def clean_source(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise KBError("source must be an object")
    url = _text(raw.get("url"), "source.url", 1000)
    if not url:
        raise KBError("source.url is required (original link; for chat sources use <kind>:<group or channel>:<message id>)")
    kind = _text(raw.get("kind"), "source.kind", 20).lower() or "web"
    cred = raw.get("credibility")
    if cred in (None, ""):
        cred = SOURCE_CRED.get(kind, 2)
    if isinstance(cred, bool) or not isinstance(cred, int) or not 1 <= cred <= 5:
        raise KBError("source.credibility must be an integer 1-5")
    text = " ".join(x for x in (_text(raw.get("title"), "source.title", 300), _text(raw.get("excerpt"), "source.excerpt", EXCERPT_MAX)) if x)
    # judged = the extraction model already decided ended-or-not in context: trust it rather than keyword-scanning the
    # excerpt ("old referral link expired, still apply on the official site" would match ENDED_RE and expire a live offer)
    ended = bool(raw.get("says_ended")) if raw.get("judged") else bool(raw.get("says_ended")) or says_ended(text)
    return {"url": url, "kind": kind, "title": _text(raw.get("title"), "source.title", 300),
            "excerpt": _text(raw.get("excerpt"), "source.excerpt", EXCERPT_MAX),
            "posted_at": _ts(raw.get("posted_at")), "fetched_at": _ts(raw.get("fetched_at")),
            "credibility": cred, "says_ended": ended, "ymmv": says_ymmv(text)}


def merge(cur: dict, inc: dict, t: datetime, src_url: str, *, older: bool = False) -> tuple[dict, dict, dict]:
    """-> (fields to update, before, after). Times are compared **per field** (field_at[field], steps as steps.<key>):
    a source not older than the field's last source overwrites with non-empty values; older ones only fill empty fields;
    same value from a newer source only advances that field's time (a shared timestamp would let a newer source that
    lacks the field block a later one that actually updates it). older = the same link already has a newer fetch, so
    only fill empties. NOT_FOUND never overwrites an existing step; regions are unioned; field_src records the source
    (the one the input gives, else the source link)."""
    fat = dict(cur.get("field_at") or {})
    ts = t.isoformat()

    def newer(key: str) -> bool:
        prev = _ts(fat.get(key))
        return not older and (prev is None or t >= prev)
    upd, before, after = {}, {}, {}
    for f in MERGE_FIELDS:
        v, old = inc.get(f), cur.get(f)
        if _empty(v):
            continue
        if f in ("start_day", "end_day"):
            old = _day(old)
        elif f == "reward_cad" and old is not None:
            old = round(float(old), 2)
        nw = newer(f)
        if v == old:
            if nw:
                fat[f] = ts
            continue
        if not _empty(old) and not nw:
            continue
        upd[f], before[f], after[f] = v, old, v
        fat[f] = ts
    regs = sorted(set(cur.get("regions") or []) | set(inc.get("regions") or []))
    if regs != sorted(cur.get("regions") or []):
        upd["regions"], before["regions"], after["regions"] = regs, cur.get("regions") or [], regs
    steps = dict(cur.get("steps") or {})
    for k, v in (inc.get("steps") or {}).items():
        have, key = steps.get(k), f"steps.{k}"
        if v == NOT_FOUND:
            if not have:
                steps[k] = v
            continue
        nw = newer(key)
        if have == v:
            if nw:
                fat[key] = ts
            continue
        if have and have != NOT_FOUND and not nw:
            continue
        steps[k] = v
        fat[key] = ts
    if steps != (cur.get("steps") or {}):
        upd["steps"], before["steps"], after["steps"] = steps, cur.get("steps") or {}, steps
    fsrc = dict(cur.get("field_src") or {})
    for f in after:
        if f == "steps":
            for k in steps:
                if steps[k] != (before["steps"] or {}).get(k):
                    fsrc[f"steps.{k}"] = inc["field_src"].get(f"steps.{k}") or src_url
        elif f != "regions":
            fsrc[f] = inc["field_src"].get(f) or src_url
    if fsrc != (cur.get("field_src") or {}):
        upd["field_src"] = fsrc
    if fat != (cur.get("field_at") or {}):
        upd["field_at"] = fat
    return upd, before, after


# ---------------------------------------------------------------- SQL literals

def _sv(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, datetime):
        return f"{lit(v.isoformat())}::timestamptz"
    if isinstance(v, date):
        return f"{lit(v.isoformat())}::date"
    if isinstance(v, dict):
        return f"{lit(json.dumps(v, ensure_ascii=False, sort_keys=True))}::jsonb"
    if isinstance(v, (list, tuple)):
        return "ARRAY[" + ", ".join(lit(str(x)) for x in v) + "]::text[]" if v else "'{}'::text[]"
    return lit(str(v))


#: Line separators that str.splitlines breaks on but JSON does not escape (backlogdb.Pg.run scans output by line, so
#: a stored U+2028 breaks the whole readback)
_LINE_SEPS = dict.fromkeys(map(ord, "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"), " ")


def _flat(v):
    """Replace line separators in model output before storing (one U+2028 in a model page / raw JSON makes
    node_rows / node_pages raise JSONDecodeError and breaks KB.put's summary refresh). Lone UTF-16 surrogates
    (\\ud800 in JSON) become ? (otherwise UTF-8 encoding for psql raises UnicodeEncodeError)."""
    if isinstance(v, str):
        return v.encode("utf-8", "replace").decode("utf-8").translate(_LINE_SEPS)
    if isinstance(v, dict):
        return {_flat(k): _flat(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_flat(x) for x in v]
    return v


def _jv(v):
    """JSON value for history before / after."""
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


# ---------------------------------------------------------------- store

@dataclass
class KB:
    pg: BD.Pg
    schema: str = "gideon"
    cat: C.Catalog | None = None

    def __post_init__(self):
        self.cat = self.cat or C.load()

    # ---- read
    def _rows(self, sql: str) -> list[dict]:
        return json.loads(self.pg.run(sql) or "[]")

    def offers(self, where: str = "") -> list[dict]:
        s = self.schema
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(o) ORDER BY o.id), '[]'::jsonb) FROM {s}.deals_offer o{where};")

    def offer(self, oid: int) -> dict | None:
        got = self.offers(f" WHERE o.id = {int(oid)}")
        return got[0] if got else None

    def by_key(self, key: str) -> dict | None:
        got = self.offers(f" WHERE o.key = {lit(key)}")
        return got[0] if got else None

    def sources(self, ids) -> list[dict]:
        ids = [int(i) for i in ids]
        if not ids:
            return []
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(s) ORDER BY s.offer_id, s.fetched_at, s.id), '[]'::jsonb) "
                          f"FROM {self.schema}.deals_source s WHERE s.offer_id IN ({', '.join(map(str, ids))});")

    def history(self, oid: int) -> list[dict]:
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(h) ORDER BY h.id), '[]'::jsonb) FROM {self.schema}.deals_history h "
                          f"WHERE h.offer_id = {int(oid)};")

    def node_rows(self) -> dict[str, dict]:
        rows = self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(n) ORDER BY n.node), '[]'::jsonb) FROM {self.schema}.deals_node n;")
        return {r["node"]: r for r in rows}

    def stale_days(self, node: str) -> int:
        try:
            return self.cat.stale_days(node)
        except C.CatalogError:          # category removed from the catalog: use the shortest (conservative, stale sooner)
            return min(c.stale_days for c in self.cat.categories)

    # ---- write
    def put(self, offer: dict, source: dict, *, offer_id: int | None = None, now: datetime | None = None) -> dict:
        """Store one offer + one source (merged / deduped). -> {"outcome": created / updated / same, "offer": read-back row}."""
        now = _now(now)
        o, s = clean_offer(offer, self.cat), clean_source(source)
        s["fetched_at"] = min(s["fetched_at"] or now, now)            # clamp future fetch / post times to now (see ended_of)
        if s["posted_at"] is not None and s["posted_at"] > s["fetched_at"]:
            s["posted_at"] = s["fetched_at"]
        for _ in range(PUT_RETRIES):
            cur = self.offer(offer_id) if offer_id is not None else self.by_key(o["key"])
            if offer_id is not None and cur is None:
                raise KBError(f"offer O{offer_id} does not exist")
            out = self._create(o, s, now) if cur is None else self._update(cur, o, dict(s), now)
            if out is not None:
                return out
        raise UnknownWrite(f"{o['key']}: {PUT_RETRIES} concurrent conflicts in a row; may be unwritten or half written, outcome unknown, ⛔ do not re-run, check with show first")

    def _create(self, o: dict, s: dict, now: datetime) -> dict | None:
        today = _today(now)
        t = min(s["posted_at"] or s["fetched_at"], now)
        status, why = derive({"start_day": o["start_day"], "end_day": o["end_day"], "last_seen": t, "status": ""}, today=today, now=now,
                             stale_days=self.stale_days(o["node"]), ended=(s["url"], t) if s["says_ended"] else None)
        fsrc = {**{f: s["url"] for f in MERGE_FIELDS if not _empty(o.get(f))},
                **{f"steps.{k}": s["url"] for k in o["steps"]}, **o["field_src"]}
        fat = {**{f: t.isoformat() for f in MERGE_FIELDS if not _empty(o.get(f))}, **{f"steps.{k}": t.isoformat() for k in o["steps"]}}
        flags = ["ymmv"] if s["ymmv"] else []
        row = {**{k: o[k] for k in ("key", "node", *MERGE_FIELDS, "regions", "steps")}, "status": status, "status_reason": why,
               "credibility": s["credibility"], "flags": flags, "field_src": fsrc, "field_at": fat, "first_seen": t, "last_seen": t}
        after = {k: _jv(v) for k, v in row.items() if k not in ("first_seen", "last_seen", "field_at") and not _empty(v)}
        cols = list(row)
        sc = self.schema
        sql = (f"WITH i AS (INSERT INTO {sc}.deals_offer ({', '.join(cols)}) VALUES ({', '.join(_sv(row[c]) for c in cols)}) "
               f"ON CONFLICT (key) DO NOTHING RETURNING id), "
               f"h AS (INSERT INTO {sc}.deals_history (offer_id, version, event, after, reason) "
               f"SELECT id, 1, 'created', {_sv(after)}, {_sv(why)} FROM i), "
               f"s AS (INSERT INTO {sc}.deals_source (offer_id, url, kind, title, excerpt, posted_at, fetched_at, credibility, says_ended) "
               f"SELECT id, {_sv(s['url'])}, {_sv(s['kind'])}, {_sv(s['title'])}, {_sv(s['excerpt'])}, {_sv(s['posted_at'])}, "
               f"{_sv(s['fetched_at'])}, {s['credibility']}, {_sv(s['says_ended'])} FROM i) "
               f"SELECT coalesce((SELECT id FROM i), 0);")
        new_id = int(self._write(sql, o["key"][:80]) or 0)
        if not new_id:
            return None                                  # concurrent create of the same key: re-read and merge
        got = self._after_write(new_id, s["url"], {"title": o["title"], "status": status, "end_day": o["end_day"]}, 1, o["node"], now)
        return {"outcome": "created", "offer": got}

    def _update(self, cur: dict, o: dict, s: dict, now: datetime) -> dict | None:
        have = self.sources([cur["id"]])
        same = next((x for x in have if x["url"] == s["url"]), None)
        if same is not None and s["posted_at"] is None and same.get("posted_at"):
            # Same source without a posted time this round: reuse the stored one (SQL coalesces too) so both sides agree on
            # ordering. Clamp a bogus future value to the stored fetch time, not this fetch, or an old post would look new
            # and outrank other sources' ending notices.
            s["posted_at"] = src_when(same, now)[0]
        t = min(s["posted_at"] or s["fetched_at"], now)
        older = same is not None and src_when(same, now) > src_when(s, now)    # newer fetch of this link exists: only fill empty fields, never change conclusions
        upd, before, after = merge(cur, o, t, s["url"], older=older)
        sd, ed = _day({**cur, **upd}.get("start_day")), _day({**cur, **upd}.get("end_day"))
        if sd and ed and ed < sd and {"start_day", "end_day"} & set(upd):
            # Re-check after per-field merge (e.g. stored end date before a new source's start date); do not guess which
            # is right. Writes that do not touch dates still go through, so ending notices can still expire legacy
            # contradictory entries (derive marks those stale).
            raise KBError(f"after merge start date {sd} is after end date {ed} ({ref(cur)} conflicts with this source): supply both start and end dates for this run and retry; nothing written")
        srcs = have if older else [x for x in have if x["url"] != s["url"]] + [s]
        ended = ended_of(srcs, now)
        last_seen = max(_ts(cur["last_seen"]), t)
        merged = {**cur, **upd, "last_seen": last_seen}
        status, why = derive(merged, today=_today(now), now=now, stale_days=self.stale_days(cur["node"]), ended=ended)
        if status != cur["status"] or why != cur["status_reason"]:
            upd["status"], upd["status_reason"], upd["status_at"] = status, why, now
            before["status"], after["status"] = cur["status"], status
        flags = sorted(set(cur.get("flags") or []) | ({"ymmv"} if s["ymmv"] else set()))
        if flags != sorted(cur.get("flags") or []):
            upd["flags"] = flags
        if s["credibility"] > int(cur["credibility"]):
            upd["credibility"] = s["credibility"]
        upd["last_seen"] = last_seen
        upd["first_seen"] = min(_ts(cur["first_seen"]), t)
        sets = ", ".join(f"{k} = {_sv(v)}" for k, v in upd.items())
        event = "status" if set(after) == {"status"} else "updated"
        reason = why if "status" in after else f"来源 {s['url']}"      # history reason, Chinese like other status text
        sc = self.schema
        hist = (f"h AS (INSERT INTO {sc}.deals_history (offer_id, version, event, before, after, reason) "
                f"SELECT id, version, {_sv(event)}, {_sv({k: _jv(v) for k, v in before.items()})}, "
                f"{_sv({k: _jv(v) for k, v in after.items()})}, {_sv(reason)} FROM u), ") if after else ""
        sql = (f"WITH u AS (UPDATE {sc}.deals_offer SET {sets}, version = version + 1, updated_at = now() "
               f"WHERE id = {int(cur['id'])} AND version = {int(cur['version'])} RETURNING id, version), {hist}"
               f"s AS (INSERT INTO {sc}.deals_source (offer_id, url, kind, title, excerpt, posted_at, fetched_at, credibility, says_ended) "
               f"SELECT id, {_sv(s['url'])}, {_sv(s['kind'])}, {_sv(s['title'])}, {_sv(s['excerpt'])}, {_sv(s['posted_at'])}, "
               f"{_sv(s['fetched_at'])}, {s['credibility']}, {_sv(s['says_ended'])} FROM u "
               f"ON CONFLICT (offer_id, url) DO UPDATE SET fetched_at = EXCLUDED.fetched_at, "
               f"says_ended = EXCLUDED.says_ended, title = EXCLUDED.title, excerpt = EXCLUDED.excerpt, "
               f"posted_at = coalesce(EXCLUDED.posted_at, {sc}.deals_source.posted_at), credibility = EXCLUDED.credibility "
               f"WHERE (LEAST(coalesce(EXCLUDED.posted_at, EXCLUDED.fetched_at), EXCLUDED.fetched_at), EXCLUDED.fetched_at) >= "
               f"(LEAST(coalesce({sc}.deals_source.posted_at, {sc}.deals_source.fetched_at), {sc}.deals_source.fetched_at, {_sv(now)}), "
               f"LEAST({sc}.deals_source.fetched_at, {_sv(now)}))) "     # clamp stored times like src_when (legacy future values)
               f"SELECT count(*) FROM u;")
        if self._write(sql, ref(cur)) != "1":
            return None                                  # version changed (sweep / another source just wrote): re-read and re-merge
        want = {"status": status, **{k: v for k, v in upd.items() if k in ("title", "end_day")}}
        got = self._after_write(int(cur["id"]), s["url"], want, int(cur["version"]) + 1, cur["node"], now)
        return {"outcome": "updated" if after else "same", "offer": got}

    def _write(self, sql: str, what: str) -> str:
        """Run one write statement -> stripped output. Sent with no reply (UnknownOutcome) = outcome unknown -> UnknownWrite;
        over ssh, rc 255 (Unreachable) may also be a drop after commit, so it is treated as unknown too (backlogdb maps
        every ssh 255 to unreachable). An explicit DB rejection (SqlError) = not written, re-raised as is."""
        try:
            return (self.pg.run(sql) or "").strip()
        except BD.UnknownOutcome as e:
            raise UnknownWrite(f"{what}: no reply from DB after the write was sent, outcome unknown, ⛔ do not re-run, check with show first") from e
        except BD.Unreachable as e:
            if getattr(self.pg, "via_ssh", False):
                raise UnknownWrite(f"{what}: ssh dropped mid-write ({str(e)[:80]}), may have committed, outcome unknown, ⛔ do not re-run, check with show first") from e
            raise

    def _after_write(self, oid: int, url: str, want: dict, min_version: int, node: str, now: datetime) -> dict:
        """Write committed: verify by readback; readback unreachable / failing = outcome unknown (likely written, do not
        re-run). A failed node-summary refresh does not fail the write (summaries are rebuilt at read time and on the next
        sweep); it only warns."""
        try:
            got = self._readback(oid, url, want, min_version=min_version)
        except BD.DbError as e:
            raise UnknownWrite(f"O{oid} written but readback failed ({type(e).__name__}), outcome unknown, ⛔ do not re-run, check with show first") from e
        try:
            self.refresh_node(node, now=now)
        except (BD.DbError, UnknownWrite) as e:
            print(f"deals-kb: node {node} summary not refreshed ({type(e).__name__}); next sweep rewrites it", file=sys.stderr)
        return got

    def _readback(self, oid: int, url: str, want: dict, min_version: int = 1) -> dict:
        got = self.offer(oid)
        if got is None or int(got["version"]) < min_version:
            raise UnknownWrite(f"O{oid} not readable after write, outcome unknown, ⛔ do not re-run")
        for k, v in want.items():
            gv = _day(got.get(k)) if k == "end_day" else got.get(k)
            if gv != v:
                raise UnknownWrite(f"O{oid} readback {k}={gv!r}, expected {v!r}, outcome unknown, ⛔ do not re-run")
        if not any(x["url"] == url for x in self.sources([oid])):
            raise UnknownWrite(f"O{oid} source {url} not readable after write, outcome unknown, ⛔ do not re-run")
        return got

    def set_status(self, o: dict, status: str, why: str, *, now: datetime, superseded_by: int | None = None) -> bool:
        """Version-checked status change (sweep / supersede); version changed = someone just wrote, return False (judged
        again next round; reads re-derive for today anyway)."""
        if status not in STATUSES:
            raise KBError(f"unknown status: {status}")
        sc = self.schema
        extra = f", superseded_by = {int(superseded_by)}" if superseded_by is not None else ""
        sql = (f"WITH u AS (UPDATE {sc}.deals_offer SET status = {_sv(status)}, status_reason = {_sv(why)}, status_at = {_sv(now)}"
               f"{extra}, version = version + 1, updated_at = now() WHERE id = {int(o['id'])} AND version = {int(o['version'])} "
               f"RETURNING id, version), h AS (INSERT INTO {sc}.deals_history (offer_id, version, event, before, after, reason) "
               f"SELECT id, version, 'status', {_sv({'status': o['status']})}, {_sv({'status': status})}, {_sv(why)} FROM u) "
               f"SELECT count(*) FROM u;")
        if self._write(sql, ref(o)) != "1":
            return False
        # Write committed: readback unreachable / failing = outcome unknown (a plain DB error would make callers re-run).
        # For supersede also verify the target, so a concurrent supersede to another entry is not mistaken for ours.
        try:
            got = self.offer(int(o["id"]))
        except BD.DbError as e:
            raise UnknownWrite(f"{ref(o)} status -> {status} committed but readback failed ({type(e).__name__}), outcome unknown, ⛔ do not re-run, check with show first") from e
        if got is None or got["status"] != status or (superseded_by is not None and got.get("superseded_by") != int(superseded_by)):
            raise UnknownWrite(f"{ref(o)} status -> {status} not confirmed on readback (possibly changed concurrently), outcome unknown, ⛔ do not re-run, check with show first")
        return True

    def supersede(self, old_id: int, new_id: int, *, now: datetime | None = None) -> None:
        """Mark the old entry superseded; retry on version conflicts, then raise KBError (not written) rather than
        reporting success."""
        now = _now(now)
        for _ in range(PUT_RETRIES):
            old, new = self.offer(old_id), self.offer(new_id)
            if old is None or new is None or old_id == new_id:
                raise KBError("supersede needs two existing, distinct offers")
            if old["status"] == "superseded" and old.get("superseded_by") == new_id:
                return
            if self.set_status(old, "superseded", f"已被 O{new_id} 取代", now=now, superseded_by=new_id):   # user-facing reason
                try:                      # supersede written and verified: a failed summary refresh is not a failure
                    self.refresh_node(old["node"], now=now)
                except (BD.DbError, UnknownWrite) as e:
                    print(f"deals-kb: node {old['node']} summary not refreshed ({type(e).__name__}); next sweep rewrites it", file=sys.stderr)
                return
        raise KBError(f"O{old_id}: {PUT_RETRIES} version conflicts in a row, supersede not marked; run supersede again later")

    # ---- scheduled job
    def sweep(self, *, now: datetime | None = None, dry: bool = False) -> dict:
        """Daily: active / unverified past their end date -> expired; no end date and no new source for stale_days ->
        stale; rewrite node summaries."""
        now = _now(now)
        today = _today(now)
        rows = self.offers(" WHERE o.status IN ('active', 'unverified')")
        out = {"checked": len(rows), "expired": [], "stale": [], "skipped": [], "nodes": [], "unknown_nodes": [], "dry": dry}
        touched = set()
        for o in rows:
            st, why = derive(o, today=today, now=now, stale_days=self.stale_days(o["node"]))
            if st == o["status"]:
                continue
            if st not in ("expired", "stale"):
                continue                                  # downgrade only (changes between valid states come from new sources)
            if not dry and not self.set_status(o, st, why, now=now):
                out["skipped"].append(ref(o))
                continue
            out[st].append({"ref": ref(o), "title": o["title"], "why": why})
            touched.add(o["node"])
        known = {n.id for n in self.cat.nodes}
        in_db = {r["node"] for r in self._rows(f"SELECT coalesce(jsonb_agg(DISTINCT jsonb_build_object('node', node)), '[]'::jsonb) "
                                                f"FROM {self.schema}.deals_offer;")}
        out["unknown_nodes"] = sorted(in_db - known)
        if not dry:
            out["nodes"] = [n for n in sorted(known | in_db) if self.refresh_node(n, now=now)]
        return out

    # ---- node summaries
    def node_view(self, node: str, *, now: datetime) -> tuple[list[dict], list[dict]]:
        """-> (valid entries, inactive entries) with read-time status."""
        rows = self.offers(f" WHERE o.node = {lit(node)}")
        return self._split(rows, now)

    def _split(self, rows: list[dict], now: datetime) -> tuple[list[dict], list[dict]]:
        today = _today(now)
        valid, inactive = [], []
        for o in rows:
            st, why = effective(o, today=today, now=now, stale_days=self.stale_days(o["node"]))
            o = {**o, "status": st, "status_reason": why}
            (valid if st in VALID else inactive).append(o)
        valid.sort(key=lambda o: (not_started(o, today), o["status"] != "active", o.get("end_day") or "9999", -int(o["id"])))
        inactive.sort(key=lambda o: o.get("status_at") or "", reverse=True)
        return valid, inactive

    def render_summary(self, node: str, valid: list[dict], inactive: list[dict], now: datetime) -> str:
        # Code-built node summary (Chinese by design: shown to the family).
        n = self.cat.node(node)
        title = n.title if n else node
        up = sum(not_started(o, _today(now)) for o in valid)
        lines = [f"{title}:有效 {sum(o['status'] == 'active' for o in valid)} 条,没写截止日期 "
                 f"{sum(o['status'] == 'unverified' for o in valid)} 条" + (f"(其中 {up} 条还没开始)" if up else "")
                 + f"(更新于 {md(_today(now))})"]
        for o in valid[:8]:
            lines.append(f"〔{ref(o)}〕{o['title']}" + (f":{o['reward']}" if o.get("reward") else "") + f";{status_note(o, _today(now))}")
        if len(valid) > 8:
            lines.append(f"……还有 {len(valid) - 8} 条有效")
        if inactive:
            lines.append("最近失效:" + ";".join(f"〔{ref(o)}〕{o['title']}({status_note(o, _today(now))})" for o in inactive[:3]))
        return "\n".join(lines)

    def refresh_node(self, node: str, *, now: datetime | None = None) -> bool:
        """Rewrite the summary only when entries changed (hash of id + version + read-time status); True if written.
        The hash is verified on readback."""
        now = _now(now)
        wrote = False
        for _ in range(PUT_RETRIES):
            valid, inactive = self.node_view(node, now=now)
            h = self._items_hash(valid, inactive)
            cur = self.node_rows().get(node)
            if cur and cur["items_hash"] == h:
                return wrote
            summary = self.render_summary(node, valid, inactive, now)
            a = sum(o["status"] == "active" for o in valid)
            sc = self.schema
            self.pg.run(f"INSERT INTO {sc}.deals_node (node, summary, active_n, unverified_n, inactive_n, items_hash, updated_at) "
                        f"VALUES ({lit(node)}, {lit(summary)}, {a}, {len(valid) - a}, {len(inactive)}, {lit(h)}, {_sv(now)}) "
                        f"ON CONFLICT (node) DO UPDATE SET summary = EXCLUDED.summary, active_n = EXCLUDED.active_n, "
                        f"unverified_n = EXCLUDED.unverified_n, inactive_n = EXCLUDED.inactive_n, items_hash = EXCLUDED.items_hash, "
                        f"updated_at = EXCLUDED.updated_at;")
            wrote = True
            got = self.node_rows().get(node)
            if not got or got["items_hash"] != h:
                raise UnknownWrite(f"node {node} summary readback mismatch")
            # Concurrency: another write may have changed entries after our read and we overwrote its newer summary -> recompute if the hash moved
            if self._items_hash(*self.node_view(node, now=now)) == h:
                return True
        raise UnknownWrite(f"node {node} summary changed concurrently {PUT_RETRIES} times in a row; next sweep rewrites it")

    @staticmethod
    def _items_hash(valid: list[dict], inactive: list[dict]) -> str:
        """Includes the read-time reason: when a start date arrives only the reason changes (status / version do not),
        and without it the summary would keep saying "not started yet"."""
        return hashlib.sha256(json.dumps([[o["id"], o["version"], o["status"], o.get("status_reason") or ""]
                                          for o in valid + inactive], ensure_ascii=False).encode()).hexdigest()[:16]

    # ---- model-written summaries (generated and checked by nodepage.py; columns from migration 0026; docs/design/deals-node-page.md)
    def histories(self, ids) -> list[dict]:
        ids = [int(i) for i in ids]
        if not ids:
            return []
        return self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(h) ORDER BY h.offer_id, h.id), '[]'::jsonb) FROM {self.schema}.deals_history h "
                          f"WHERE h.offer_id IN ({', '.join(map(str, ids))});")

    def page_ready(self) -> bool:
        """Has migration 0026 run? If not, skip model summaries entirely (no point calling a model we cannot store)."""
        return self.pg.run(f"SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = {lit(self.schema)} "
                           f"AND table_name = 'deals_node' AND column_name = 'page_hash');").strip() == "t"

    def node_pages(self, ids) -> dict[str, dict]:
        """deals_node rows for these nodes (with page columns; absent before migration 0026, treated as no model summary)."""
        ids = [str(i) for i in ids]
        if not ids:
            return {}
        rows = self._rows(f"SELECT coalesce(jsonb_agg(to_jsonb(n) ORDER BY n.node), '[]'::jsonb) FROM {self.schema}.deals_node n "
                          f"WHERE n.node IN ({', '.join(lit(i) for i in ids)});")
        return {r["node"]: r for r in rows}

    def write_page(self, node: str, page: str, items_hash: str, *, by: str, raw: dict, input_hash: str, now: datetime) -> dict:
        """Store a checked model summary (page columns only; the code summary is untouched); verify hash and text on
        readback, mismatch / readback error = UnknownWrite. Explicit DB rejection (SqlError) = not written, re-raised.
        No external side effects: an unknown outcome just means the page is not used (hash mismatch -> code summary)."""
        sc = self.schema
        page, raw = _flat(page), _flat(raw)
        self._write(f"INSERT INTO {sc}.deals_node (node, page, page_hash, page_input, page_raw, page_by, page_at, "
                    f"page_try_hash, page_tries, page_note) VALUES ({lit(node)}, {_sv(page)}, {_sv(items_hash)}, {_sv(input_hash)}, "
                    f"{_sv(raw)}, {_sv(by)}, {_sv(now)}, '', 0, '') ON CONFLICT (node) DO UPDATE SET page = EXCLUDED.page, "
                    f"page_hash = EXCLUDED.page_hash, page_input = EXCLUDED.page_input, page_raw = EXCLUDED.page_raw, "
                    f"page_by = EXCLUDED.page_by, page_at = EXCLUDED.page_at, page_try_hash = '', page_tries = 0, "
                    f"page_note = '';", f"node {node} model summary")
        try:
            got = self.node_pages([node]).get(node)
        except BD.DbError as e:
            raise UnknownWrite(f"node {node} model summary readback failed ({type(e).__name__}), outcome unknown") from e
        if not got or got.get("page_hash") != items_hash or got.get("page") != page:
            raise UnknownWrite(f"node {node} model summary readback mismatch (possibly changed concurrently), outcome unknown")
        return got

    def page_failed(self, node: str, items_hash: str, note: str) -> int:
        """Model summary failed for this entry set (hash): record count and reason (reset to 1 when entries change)
        -> cumulative failures for this set."""
        sc = self.schema
        out = self._write(f"WITH x AS (INSERT INTO {sc}.deals_node (node, page_try_hash, page_tries, page_note) VALUES ({lit(node)}, "
                          f"{_sv(items_hash)}, 1, {_sv(_flat(note)[:500])}) ON CONFLICT (node) DO UPDATE SET page_tries = CASE WHEN "
                          f"{sc}.deals_node.page_try_hash = EXCLUDED.page_try_hash THEN {sc}.deals_node.page_tries + 1 ELSE 1 END, "
                          f"page_try_hash = EXCLUDED.page_try_hash, page_note = EXCLUDED.page_note RETURNING page_tries) "
                          f"SELECT page_tries FROM x;",
                          f"node {node} summary failure record")
        return int(out) if out.isdigit() else 0

    def summary_view(self, node: str, valid: list[dict], inactive: list[dict], row: dict | None, now: datetime) -> dict:
        """Node summary for this query: the stored model summary only if it was written for exactly these entries (hash of
        read-time status), otherwise build one in code (entries may have changed or expired since). Nodes with no valid
        entries always get the code summary."""
        row = row or {}
        code = self.render_summary(node, valid, inactive, now)
        if valid and row.get("page") and row.get("page_hash") == self._items_hash(valid, inactive):
            # code_summary: fallback when the whole result does not fit (fit_pages); removed before reaching the assistant
            return {"summary": row["page"], "summary_by": "model", "summary_at": row.get("page_at"), "code_summary": code}
        return {"summary": code, "summary_by": "code", "summary_at": now.isoformat()}

    # ---- query (read only)
    def index(self, *, now: datetime | None = None) -> list[dict]:
        """Index: per node counts of active / no-end-date / inactive entries (read-time status)."""
        now = _now(now)
        valid, inactive = self._split(self.offers(), now)
        out = []
        for c in self.cat.categories:
            for n in c.nodes:
                v = [o for o in valid if o["node"] == n.id]
                out.append({"node": n.id, "title": n.title, "active": sum(o["status"] == "active" for o in v),
                            "unverified": sum(o["status"] == "unverified" for o in v),
                            "inactive": sum(o["node"] == n.id for o in inactive)})
        return out

    def search(self, *, node: str = "", query: str = "", offer: str = "", now: datetime | None = None, content: bool = False) -> dict:
        """Catalog first to locate nodes -> node summary -> entries; offer = drill into one entry (steps / field sources /
        sources). Never a full-table search."""
        now = _now(now)
        if offer:
            m = REF_RE.match(str(offer))
            if not m:
                raise KBError(f"offer must be an id, e.g. O12: {offer!r}")
            o = self.offer(int(m.group(1)))
            if o is None:
                raise KBError(f"no O{m.group(1)} in the DB")
            valid, inactive = self._split([o], now)
            o = (valid or inactive)[0]
            v = self.view(o, self.sources([o["id"]]), detail=True, terms=[], today=_today(now))
            v["history_n"] = len(self.history(int(o["id"])))
            return {"routed": "offer", "nodes": [], "offers": [v] if valid else [], "inactive": [] if valid else [v],
                    "detail": v, "today": _today(now).isoformat()}
        if node:
            nodes = self.cat.resolve(node)
            if not nodes:
                raise KBError(f"node {node!r} is not in the catalog; call without node to see the index")
            routed = "node" if len(nodes) == 1 else "category"
        else:
            nodes = self.cat.route(query)
            routed = "index"
        if not nodes:
            return {"routed": "none", "index": self.index(now=now), "nodes": [], "offers": [], "inactive": [],
                    "today": _today(now).isoformat(),
                    "note": "No matching node in the catalog: pick a node from index and query again; ⛔ do not answer offers from memory or hearsay"}
        ids = [n.id for n in nodes]
        rows = self.offers(" WHERE o.node IN (" + ", ".join(lit(i) for i in ids) + ")")
        valid, inactive = self._split(rows, now)
        terms = query_terms(query, self.cat)
        srcs = self.sources([o["id"] for o in valid + inactive[:INACTIVE_SHOW * 4]])
        views = [self.view(o, srcs, terms=terms, today=_today(now)) for o in valid]
        if content:                          # asking about opened cards: matching a card needs the body text; the caller filters before handing it out
            for v, o in zip(views, valid):
                v["content"] = o.get("content", "")
        if terms and any(v["match"] for v in views):
            views.sort(key=lambda v: not v["match"])
        iviews = [self.view(o, srcs, terms=terms, today=_today(now)) for o in inactive]
        if content:
            for v, o in zip(iviews, inactive):
                v["content"] = o.get("content", "")
        if terms and any(v["match"] for v in iviews):
            iviews = [v for v in iviews if v["match"]]
        # Node summaries follow read-time status (a stored code summary may predate the sweep and call expired offers valid).
        # Model summaries are used only when written for exactly these entries, else built in code; at most
        # DIGEST_NODES_MAX nodes get one (category queries span many nodes and would overflow the assistant's context),
        # chosen by most valid entries.
        shown = [n for n in nodes if n.id in {o["node"] for o in rows} or len(nodes) == 1]
        split = {n.id: ([o for o in valid if o["node"] == n.id], [o for o in inactive if o["node"] == n.id]) for n in shown}
        rich = sorted((n.id for n in shown if split[n.id][0]), key=lambda i: -len(split[i][0]))[:DIGEST_NODES_MAX]
        try:
            pages = self.node_pages(rich)
        except BD.DbError as e:              # optional read: fall back to code summaries instead of failing the query
            print(f"deals-kb: node model summaries unreadable ({type(e).__name__}); using code summaries", file=sys.stderr)
            pages = {}
        return {"routed": routed, "today": _today(now).isoformat(), "terms": terms,
                "nodes": [{"node": n.id, "title": n.title, **self.summary_view(n.id, *split[n.id], pages.get(n.id), now)} for n in shown],
                "offers": views, "inactive": iviews[:INACTIVE_SHOW]}

    def view(self, o: dict, srcs: list[dict], *, terms: list[str], today: date, detail: bool = False) -> dict:
        """Query view of one entry; today = this query's "today" (status note and not-started use it, not the machine clock)."""
        mine = [s for s in srcs if int(s["offer_id"]) == int(o["id"])]
        blob = " ".join(str(o.get(k) or "") for k in ("title", "merchant", "content", "conditions", "reward")).lower()
        v = {"ref": ref(o), "node": o["node"], "title": o["title"], "merchant": o.get("merchant", ""), "reward": o.get("reward", ""),
             "status": o["status"], "status_note": status_note(o, today), "status_reason": o.get("status_reason", ""),
             "start_day": o.get("start_day"), "end_day": o.get("end_day"),
             "not_started": o["status"] in VALID and not_started(o, today),
             "seen_day": (local_day(o.get("last_seen")) or today).isoformat(),
             "first_day": (local_day(o.get("first_seen")) or today).isoformat(),
             "regions": o.get("regions") or [], "conditions": o.get("conditions", ""), "ymmv": "ymmv" in (o.get("flags") or []),
             "credibility": o.get("credibility"), "match": bool(terms) and any(t in blob for t in terms),
             "sources": [{"url": s["url"], "title": s.get("title", ""), "kind": s.get("kind", ""),
                          "day": (local_day(s.get("posted_at")) or local_day(s.get("fetched_at"))).isoformat(),
                          "says_ended": bool(s.get("says_ended"))} for s in mine]}
        if detail:
            steps = o.get("steps") or {}
            v["content"] = o.get("content", "")
            v["steps"] = {k: {"name": STEP_NAMES[k], "text": steps.get(k) or NOT_FOUND,
                              "from": (o.get("field_src") or {}).get(f"steps.{k}", "") if steps.get(k) else ""} for k in STEP_KEYS}
            v["field_src"] = o.get("field_src") or {}
        return v


#: Headroom for what accompanies the query result through gateway.slim.TOOL_LIMIT: the executor envelope
#: (status / capability / message / receipt) and the first-call usage card (<= usagecards.CARD_MAX)
TOOL_WRAP_MARGIN = 2000


def fit_pages(res: dict, tool_limit: int) -> dict:
    """Before returning a query result to the assistant: if the serialized result exceeds tool_limit - TOOL_WRAP_MARGIN
    (gateway.slim.TOOL_LIMIT truncates evenly across top-level keys, which would cut the receipt and lose offers /
    answer), swap model summaries back to code summaries, longest first, until it fits or none remain; code_summary
    keys are always removed."""
    limit = tool_limit - TOOL_WRAP_MARGIN
    nodes = [n for n in res.get("nodes") or [] if isinstance(n, dict)]
    alt = {id(n): n.pop("code_summary") for n in nodes if "code_summary" in n}

    def size() -> int:
        return len(json.dumps(res, ensure_ascii=False, default=str))
    for n in sorted((n for n in nodes if id(n) in alt), key=lambda n: -len(n.get("summary") or "")):
        if size() <= limit:
            break
        n["summary"], n["summary_by"] = alt[id(n)], "code"
    return res


def status_note(o: dict, today: date | None = None) -> str:
    """Validity sentence every answer must include for an offer (Chinese by design: shown to the family). Valid entries
    that have not started yet lead with their start date (the output gate requires it on that line)."""
    st = o["status"]
    up = f"{md(o.get('start_day'))}才开始," if st in VALID and not_started(o, today or _today(_now(None))) else ""
    if st == "active":
        return f"{up}截止 {md(o.get('end_day'))}"
    if st == "unverified":
        return f"{up}没写截止日期,{md(local_day(o.get('last_seen')))}看到的"
    if st == "expired":
        e = _day(o.get("end_day"))
        if "来源说已结束" in (o.get("status_reason") or ""):
            return "来源说已结束,已失效"
        return f"{md(e)}已过期" if e else "已过期"
    if st == "stale":
        return f"可能已失效(最近 {md(local_day(o.get('last_seen')))}有人提过)"
    return "已被新的 offer 取代"


# Query stop words (matched against Chinese / English user queries).
STOP_WORDS = {"有什么", "有啥", "哪些", "什么", "现在", "最近", "目前", "还有", "有没有", "吗", "呢", "的", "我", "能", "可以", "好的",
              "what", "which", "any", "the", "for", "and", "now", "are", "there", "is", "a", "an", "of", "on", "to", "me"}


def query_terms(query: str, cat: C.Catalog) -> list[str]:
    """Ranking terms: English words (>= 2 letters) + Chinese runs, minus stop words; node aliases (already used for
    routing) are excluded, category aliases (e.g. iPhone) kept."""
    node_words = {a.lower() for n in cat.nodes for a in n.aliases} | {k.lower() for k in cat.gate_keywords}
    out = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9+\-]+|[㐀-鿿]{2,}", query or ""):
        lw = w.lower()
        if lw in STOP_WORDS or lw in node_words or lw in out:
            continue
        out.append(lw)
    return out[:8]


def default_kb() -> KB | None:
    """KB connection for this host; file mode / pytest -> None (tests never touch the real DB)."""
    from ..hostid import host_id
    if "pytest" in sys.modules:
        return None
    conf = BD.load_conf(ROOT)
    if conf is None:
        return None
    return KB(BD.pg_for(conf, host_id(), appname="gideon-deals-kb"), conf.schema)
