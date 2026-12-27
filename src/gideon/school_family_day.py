# -*- coding: utf-8 -*-
"""Automatically write school family days into the family travel calendar.

Design goal: when a school family day is detected, add it to the calendar automatically. Only school family days
(Family Day / Family Morning / Family Fun Day / 家庭日 and similar) qualify; other dates remain suggestions.

- Detection is code: the source text (Klasso message + PDF text / EXS notice / school email) contains a family-day
  keyword, and the date right next to it (same line, separated by a colon / dash / connectors like
  "is on Thursday,") is parsed by code. The model only assists: if the source has the keyword but no parsable
  date nearby, look at the date next to the keyword in the model summary (a family day the model invents is
  ignored: no keyword in the source = nothing written).
- BC's statutory Family Day (third Monday of February; school is closed anyway) is not a school family day.
- Write: via the executor's `calendar.create_event` (all_day=true); params depend only on school + date, and
  request_id = `school-familyday-<school>-<YYYYMMDD>`, so the same day seen by Klasso / Gmail / EXS is written once
  (later sources replay, `replayed`); read-back lives in the capability. Failure before any side effect (failed)
  retries with `-r2` / `-r3` when the next source sees it; unknown is never retried. A "same day already exists"
  rejection older than EXISTS_RECHECK moves to the next id to re-check the calendar (so it can be recreated after
  the original event is deleted / moved).
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

SCHOOL = "exs"                                   # the child's school: Example Christian School (config/proper_nouns.toml)
SCHOOL_NAME = "EXS"
# Calendar title / notes and the result lines below are read by the family (Chinese by design).
TITLE = f"Mia 学校家庭日({SCHOOL_NAME})"
NOTES = "Example Christian School 家庭日(Family Day / Family Morning),Gideon 从学校通知自动添加"
WINDOW_DAYS = 400                                # only write days within this many days from today (same as gmail-watch CAL_DAYS)
MAX_ATTEMPTS = 3                                 # max request_ids to try after failures before any side effect
EXISTS_RECHECK = timedelta(hours=20)             # after this long, a "same day exists" rejection moves to a new id to re-check (once per daily cron)
MAX_RECHECKS = 2 * WINDOW_DAYS                   # max re-check ids (once a day covers the 400-day window; bounds the receipt scan)
#: Callers catch these so a family-day calendar error never blocks the push (the executor turns handler errors into
#: receipts; only config / receipt store / parameter errors can leak out)
ERRORS = (OSError, ValueError, LookupError, RuntimeError, TypeError, sqlite3.Error)
WRITTEN = ("succeeded", "replayed", "exists", "unknown")   # "in the calendar / maybe in it": never create a second one (failed / dry-run excluded)

# Family-day keyword and date parsers (English + Chinese source text, by design).
KEYWORD = re.compile(r"family[\s-]+(?:fun[\s-]+)?(?:day|morning|wednesday)|家庭日|家庭晨会|亲子日", re.I)

_MON = {m: i for i, ms in enumerate((("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
                                        ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
                                        ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
                                        ("dec", "december")), 1) for m in ms}
_WD = r"(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\.?,?\s*|周[一二三四五六日天]\s*|星期[一二三四五六日天]\s*"
_MONTH = r"(?P<mon>" + "|".join(sorted(_MON, key=len, reverse=True)) + r")\.?"
_DATE = re.compile(
    r"(?P<iso>(?P<iy>20\d{2})-(?P<im>\d{1,2})-(?P<id>\d{1,2}))"
    r"|(?:(?:" + _WD + r"))?(?:" + _MONTH + r"\s*(?P<md>\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(?P<my>20\d{2}))?)"
    r"|(?P<cn>(?P<cm>\d{1,2})\s*月\s*(?P<cd>\d{1,2})\s*[日号]?)"
    r"|(?P<num>(?<![\d:])(?P<nm>\d{1,2})[/-](?P<nd>\d{1,2})(?:/(?P<ny>20\d{2}))?(?![\d:]))",
    re.I)
#: Allowed glue between the keyword and the following date (colon / dash / time in parentheses / "will be on Thursday,"); never crosses lines
_GLUE_AFTER = re.compile(r"[\s:：\-–—|]*(?:\([^)\n]{0,30}\)\s*)?(?:(?:will\s+)?(?:be\s+)?(?:is\s+)?(?:held\s+)?(?:on\s+)?(?:this\s+|next\s+)?)?"
                         r"(?:在|于|是)?\s*", re.I)
_GLUE_BEFORE = re.compile(r"^[\s:：\-–—|,()]*$")
#: Same line says cancelled / postponed without a new date -> don't write ("Family Day on Nov 25 is cancelled")
_CANCEL = re.compile(r"cancel+ed|cancel+ation|\bcancel\b|no longer|postponed(?!\s+(?:to|until))|取消|延期(?!到)", re.I)


def _mk(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _resolve(m: re.Match, today: date) -> date | None:
    """Date match -> concrete date. Without a year, take the nearest upcoming occurrence (within 60 days before today
    counts as this year; past family days are filtered out by the window later)."""
    if m.group("iso"):
        return _mk(int(m.group("iy")), int(m.group("im")), int(m.group("id")))
    if m.group("mon"):
        mo, dd, yy = _MON[m.group("mon").lower().rstrip(".")], int(m.group("md")), m.group("my")
    elif m.group("cn"):
        mo, dd, yy = int(m.group("cm")), int(m.group("cd")), None
    else:
        mo, dd, yy = int(m.group("nm")), int(m.group("nd")), m.group("ny")
    if yy:
        return _mk(int(yy), mo, dd)
    d = _mk(today.year, mo, dd)
    if d and d < today - timedelta(days=60):
        d = _mk(today.year + 1, mo, dd)
    return d


def bc_family_day(year: int) -> date:
    """BC statutory Family Day: third Monday of February (no school anyway; not a school family day)."""
    first = date(year, 2, 1)
    return first + timedelta(days=(0 - first.weekday()) % 7 + 14)


def _norm(text: str) -> str:
    # PDF text extraction often wraps "Nov.\n25th" / "November 27\nand 30 th": rejoin a date wrapped inside one entry (only a newline right after a month name before a digit)
    t = re.sub(r"(?i)\b(" + "|".join(_MON) + r")\.?\s*\n\s*(?=\d)", lambda m: m.group(0).replace("\n", " "), text or "")
    return t.replace("\r", "")


_MOVED = re.compile(r"[^\n]{0,40}?(?:moved|postponed|rescheduled|changed)\s+(?:to|until)\s+(?:" + _WD + r")?|[^\n]{0,20}?改(?:到|为|期到)\s*", re.I)


def _line(t: str, i: int) -> str:
    j = t.find("\n", i)
    return t[i: (j if j >= 0 else len(t))]


def find_dates(text: str, today: date) -> list[date]:
    """Dates right next to a family-day keyword in the source (deduplicated, ascending). Same line only: the first date
    after the keyword past connector words, or a date before the keyword separated only by punctuation
    ("Nov 25 – Family Morning")."""
    t = _norm(text)
    out: list[date] = []
    for k in KEYWORD.finditer(t):
        after = _line(t, k.end())
        if not after.strip(" \t:：-–—|"):                    # "Family Morning:" at line end, date on the next line
            nxt = k.end() + len(after) + 1
            after = after + " " + _line(t, nxt) if nxt <= len(t) else after
        g = _GLUE_AFTER.match(after)
        m = _DATE.match(after, g.end() if g else 0)
        if m and (mv := _MOVED.match(after, m.end())):       # "... on Oct 28th will be moved to Thursday, Oct 29th": take the new date
            m = _DATE.match(after, mv.end()) or m
        d = _resolve(m, today) if m else None
        if d is None:
            line_start = t.rfind("\n", 0, k.start()) + 1
            before = t[line_start: k.start()]
            for m in _DATE.finditer(before):
                if _GLUE_BEFORE.match(before[m.end():]):
                    d = _resolve(m, today)
        line_all = t[t.rfind("\n", 0, k.start()) + 1: k.end()] + after
        if d is not None and _CANCEL.search(line_all):       # cancelled / postponed without a new date: skip ("postponed to <date>" is not a cancellation)
            d = None
        if d is not None and d not in out:
            out.append(d)
    return sorted(out)


def cancelled(text: str) -> bool:
    """A line with a family-day keyword says cancelled / postponed (without a new date)."""
    t = _norm(text)
    for k in KEYWORD.finditer(t):
        if _CANCEL.search(t[t.rfind("\n", 0, k.start()) + 1: k.end()] + _line(t, k.end())):
            return True
    return False


def has_keyword(text: str) -> bool:
    return bool(KEYWORD.search(text or ""))


def detect(raw: str, today: date, *, model_text: str = "") -> list[date]:
    """-> family days to write (within WINDOW_DAYS from today, BC statutory Family Day removed). No keyword in the
    source = nothing (model claims are ignored); keyword but no date -> use the date next to the keyword in the
    model summary."""
    if not has_keyword(raw):
        return []
    ds = find_dates(raw, today)
    if not ds and model_text and not cancelled(raw):          # source says cancelled / postponed: ignore model dates even if the model missed it
        ds = find_dates(model_text, today)
    return [d for d in ds if today <= d <= today + timedelta(days=WINDOW_DAYS) and d != bc_family_day(d.year)]


def days_from_events(events: list[dict], today: date, applies=lambda e: True) -> list[date]:
    """School calendar (school.calendar_snapshot) entries whose title has a family-day keyword and applies(e) (relevant to
    the child's campus) -> that day (date part of start)."""
    out: list[date] = []
    for e in events:
        if not has_keyword(str(e.get("summary") or "")) or not applies(e):
            continue
        try:
            d = date.fromisoformat(str(e.get("start") or "")[:10])
        except ValueError:
            continue
        if today <= d <= today + timedelta(days=WINDOW_DAYS) and d != bc_family_day(d.year) and d not in out:
            out.append(d)
    return sorted(out)


def params_for(d: date) -> dict:
    """Depends only on the date (school is fixed): identical params across sources, so the executor replays by
    request_id instead of rejecting."""
    return {"title": TITLE, "date": d.isoformat(), "start": "00:00", "all_day": True, "notes": NOTES,
            "dup_scope": "same_day_all_day"}     # only a same-day same-name all-day event counts as existing; adjacent days / pre-reschedule dates don't block


def request_id(d: date, attempt: int = 1) -> str:
    base = f"school-familyday-{SCHOOL}-{d:%Y%m%d}"
    return base if attempt <= 1 else f"{base}-r{attempt}"


@dataclass
class Result:
    day: date
    status: str          # succeeded / replayed (another source wrote it) / unknown / failed / dry-run
    message: str = ""

    def line(self) -> str:
        d = f"{self.day:%Y-%m-%d}"
        if self.status in ("succeeded", "replayed"):
            return f"{d} {TITLE}(全天)"
        if self.status == "dry-run":
            return f"{d} {TITLE}(全天,dry-run 未写)"
        if self.status == "unknown":
            return f"{d} {TITLE}(已提交写入但没读回确认,去日历看一眼)"
        return f"{d} {TITLE}(没写成:{self.message[:60]})"


def _same_day_exists(text) -> bool:
    """Only the dup_scope=same_day_all_day rejection text counts; legacy receipts (which also blocked similar names on
    adjacent days) / other failures don't mean "already in calendar"."""
    from .connectors.calendar_write import SAME_DAY_ALL_DAY_MARK
    return SAME_DAY_ALL_DAY_MARK in str(text or "")


def _age(rec, now: datetime) -> timedelta | None:
    try:
        t = datetime.fromisoformat(str(getattr(rec, "updated_at", "") or getattr(rec, "created_at", "")))
    except ValueError:
        return None
    return now - (t if t.tzinfo else t.replace(tzinfo=timezone.utc))


def _pick_rid(d: date, get, now: datetime | None = None) -> str:
    """First request_id that is unused or not failed (succeeded / unknown / running are replayed, never rerun).
    A "same-day same-name all-day exists" rejection is replayed within EXISTS_RECHECK; after that, move to the next
    id so the capability re-checks the calendar (recreate if the original was deleted / moved, otherwise record
    "exists" again). These don't count against MAX_ATTEMPTS."""
    now = now or datetime.now(timezone.utc)
    rid, fails = request_id(d), 0
    for n in range(1, MAX_ATTEMPTS + MAX_RECHECKS + 1):
        rid = request_id(d, n)
        rec = get(rid) if get else None
        if rec is None or getattr(rec, "status", "") != "failed":
            return rid
        if _same_day_exists(getattr(rec, "error", "")):
            age = _age(rec, now)
            if age is None or age < EXISTS_RECHECK:           # just checked: same-name all-day exists that day; don't keep hitting it
                return rid
            continue
        fails += 1
        if fails >= MAX_ATTEMPTS:                              # real failures (e.g. iCloud rejects) use at most MAX_ATTEMPTS ids
            return rid
    return rid


def next_rid(d: date, get) -> str:
    """The request_id this round should use to write d (callers decide "is this a new write" before writing, then pass it via `write(rids=…)`)."""
    return _pick_rid(d, get)


def _params_for_rid(d: date, rid: str, get) -> dict:
    """If this request_id has a receipt written before dup_scope existed -> replay with the old params (no dup_scope);
    otherwise the params hash changes and the executor rejects it."""
    p = params_for(d)
    rec = get(rid) if get else None
    if rec is not None and "dup_scope" not in (getattr(rec, "params", None) or {}):
        p.pop("dup_scope")
    return p


def write(days: list[date], execute, *, get=None, real: bool = True, now: datetime | None = None,
          rids: dict[date, str] | None = None) -> list[Result]:
    """execute(cap, params, rid) -> Outcome(status, message, receipt.replayed); get(rid) -> receipt or None (for picking retry ids)."""
    out = []
    for d in days:
        if not real:
            out.append(Result(d, "dry-run"))
            continue
        rid = (rids or {}).get(d) or _pick_rid(d, get, now)
        o = execute("calendar.create_event", _params_for_rid(d, rid, get), rid)
        st = str(getattr(o, "status", "failed"))
        rec = getattr(o, "receipt", None)
        if st == "succeeded" and rec is not None and getattr(rec, "replayed", False):
            st = "replayed"
        msg = str(getattr(o, "message", "") or "")
        if st == "failed" and _same_day_exists(msg + str(getattr(rec, "error", "") or "")):
            st, msg = "exists", "日历里这天已有同名安排"
        out.append(Result(d, st, msg))
    return out


def lines(results: list[Result]) -> tuple[str, str]:
    """-> (the "added to calendar" line, the "family day not written" line); empty string when none. exists counts as added."""
    ok = [r for r in results if r.status in ("succeeded", "replayed", "exists", "dry-run")]
    bad = [r for r in results if r not in ok]
    a = "已加日历:" + ";".join(r.line() if r.status != "exists" else f"{r.day:%Y-%m-%d} {TITLE}(日历里已有)" for r in ok) if ok else ""
    b = "家庭日日历:" + ";".join(r.line() for r in bad) if bad else ""
    return a, b


def drop_from_suggestion(suggestion: str) -> str:
    """Drop the family-day item from the model's "add to calendar" suggestion (already written automatically); leave
    the text unchanged if it can't be split."""
    parts = re.split(r"([;;。\n])", suggestion or "")
    kept = "".join(p for i, p in enumerate(parts) if i % 2 == 1 or not has_keyword(p))
    kept = re.sub(r"([;;。\n])\1+", r"\1", kept).strip(" ;;。\n")
    return "" if re.fullmatch(r"(?:[^;;。\n::]{0,12}[::])?\s*", kept) else kept     # only a lead-in like "建议加日历:" (suggest adding to calendar:) left = nothing remains


def executor_execute():
    """Production: executor singleton (duplicate check + read-back live in calendar.create_event) -> (execute, get)."""
    import getpass
    from . import config as C
    from .core.executor import Executor
    from .core.store import Store
    store = Store()
    ex = Executor(C.load(), store)

    def execute(cap, params, rid):
        return ex.execute(cap, params, principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)
    return execute, store.get


def apply(raw: str, today: date, *, model_text: str = "", real: bool = True, execute=None, get=None,
          now: datetime | None = None) -> list[Result]:
    """detect + write in one step; no family day -> executor untouched. execute=None -> production executor."""
    days = detect(raw, today, model_text=model_text)
    if not days:
        return []
    if execute is None and real:
        execute, get = executor_execute()
    return write(days, execute, get=get, real=real, now=now)
