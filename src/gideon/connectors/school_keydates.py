# -*- coding: utf-8 -*-
"""EXS parent-portal newsletter "Upcoming Key Dates" -> events shaped like school-calendar events
(design: docs/design/school-day.md).

The official EXS calendar subscribed in HA only publishes about one month ahead, so winter break and similar
events are often missing. The campus newsletter ("EC News - Nov 10, 2026", school_cache rows with source=exs)
lists upcoming key dates at the top of every issue:

    Upcoming Key Dates❗
    Remembrance Day - Wed, November 11th (no school)
    EC Book Fair - Mon to Fri, October 26th to 30th (3:00–4:00pm)
    Christmas Break - Wed, December 16th to January 5th

Parsing is pure code (never an LLM): parseable lines after the header are kept; an unrecognized line that still
looks like a date is skipped and the issue is marked "incomplete source" (that issue is then not used to widen
bounds, and reconciliation freezes withdrawals). The year is inferred from the publish date (more than 60 days
before publication = next year).
Multiple issues: a newer issue owns the date range it lists; an older one only fills entries outside that range
whose title the newer issue did not list (e.g. an older issue says break ends 01-04, the newer one says 01-05 ->
use 01-05). Early Learning (preschool) entries are skipped.

Output has the same shape as HA calendar events ({summary, start, end (all-day, exclusive), description, uid,
source}); summary is prefixed with the campus ("EC: "). Closure detection still goes through
school.closure_basis (do not duplicate it).
"""
from __future__ import annotations

import re
from datetime import date, timedelta

MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_WD = r"(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?"
_MON = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
LINE_RE = re.compile(
    rf"^(?P<title>.+?)\s+[-–—]\s+(?:{_WD}(?:\s*(?:to|-|–)\s*{_WD})?,?\s+)?"
    rf"(?P<m1>{_MON})\s+(?P<d1>{_DAY})"
    rf"(?:\s*(?:to|through|until|-|–|—)\s*(?:{_WD},?\s+)?(?:(?P<m2>{_MON})\s+)?(?P<d2>{_DAY}))?"
    rf"\s*(?P<notes>(?:\([^)]*\)\s*)*)$", re.IGNORECASE)
HEADER_RE = re.compile(r"key dates|upcoming dates|important dates", re.IGNORECASE)
EL_RE = re.compile(r"\bearly learning\b|\bEL\b", re.IGNORECASE)
LOOKBACK_DAYS = 120            # only newsletters published within this many days
STALE_DAYS = 60                # a listed date this far before publication is actually next year


def _num(s: str) -> int:
    return int(re.match(r"\d+", s).group())


def _ymd(published: date, month: int, day: int) -> date:
    d = date(published.year, month, day)
    return date(published.year + 1, month, day) if d < published - timedelta(days=STALE_DAYS) else d


# "Looks like a date line": month + day / day + month / weekday + number / 3/15 / 2026-12-15. After the header, an
# unparseable date-like line is skipped and counted as unrecognized; only a non-date line (next subheading such as
# "Why We Remember", or body text) ends the list. Rationale: stopping at the first odd line silently dropped later closures.
DATEISH_RE = re.compile(
    rf"\b{_MON}\s+\d|\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MON}(?![a-z])"
    rf"|\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\b.*\d|\b\d{{1,2}}/\d{{1,2}}\b|\b\d{{4}}-\d{{1,2}}-\d{{1,2}}\b", re.IGNORECASE)


def _parse(body: str, published: date) -> tuple[list[dict], list[tuple[str, int]]]:
    """Implementation of parse_section; each unrecognized line carries how many items were parsed before it
    (used to bound its date range, see _bad_range)."""
    out: list[dict] = []
    bad: list[tuple[str, int]] = []
    lines = (body or "").splitlines()
    i = next((k for k, x in enumerate(lines) if HEADER_RE.search(x)), None)
    if i is None:
        return out, bad
    for raw in lines[i + 1:]:
        line = raw.strip().replace("\u00a0", " ")
        if not line:
            continue
        m = LINE_RE.match(line)
        item = None
        if m:
            try:
                m1 = MONTHS[m["m1"][:3].lower()]
                start = _ymd(published, m1, _num(m["d1"]))
                end = start
                if m["d2"]:
                    m2 = MONTHS[m["m2"][:3].lower()] if m["m2"] else m1
                    end = _ymd(published, m2, _num(m["d2"]))
                    if end < start:
                        end = date(end.year + 1, end.month, end.day)
                notes = " ".join(re.findall(r"\(([^)]*)\)", m["notes"] or ""))
                item = {"title": m["title"].strip(), "start": start, "end": end, "note": notes}
            except (ValueError, KeyError):
                item = None                     # e.g. "February 30th": date-like but not a real day -> unrecognized
        if item is not None:
            out.append(item)
        elif DATEISH_RE.search(line):
            bad.append((line, len(out)))
        else:
            break
    return out, bad


def parse_section(body: str, published: date) -> tuple[list[dict], list[str]]:
    """Newsletter body -> ([{title, start, end (inclusive), note}], unrecognized lines). After the header: blank lines
    are skipped, parseable lines kept, unparseable date-like lines recorded as unrecognized and scanning continues;
    a non-date line (next subheading / body text) ends the list. Any unrecognized line = this issue is incomplete."""
    out, bad = _parse(body, published)
    return out, [x for x, _k in bad]


# An unrecognized line may be a range ("Mon to Fri", "Dec 16 – Jan 5", "15/3 to 26/3", or two dates): a break that
# runs past the next parsed item's start has its tail outside that bound -> no upper bound. Err toward treating
# lines as ranges (freeze more), never fewer.
_ONE_DATE_RE = re.compile(r"\b\d{4}-\d{1,2}-\d{1,2}\b|\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b")     # 2026-12-15 / 13/11 = one day
_TIME_RE = re.compile(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|\b\d{1,2}:\d{2}\b", re.IGNORECASE)   # 1:00pm / 3:00 are times, not days
_RANGEISH_RE = re.compile(
    rf"(?:\d(?:st|nd|rd|th)?|\bD\b|\b{_WD}|\b{_MON})\s*,?\s*(?:\bto\b|\bthrough\b|\bthru\b|\buntil\b|\btill\b|[-–—])\s*"
    rf"(?:\d|\bD\b|\b{_WD}|\b{_MON})", re.IGNORECASE)
# Open-ended ranges / multi-day events with a single date ("closed from November 20 onwards", "Spirit Week ~ 13/11"):
# any of these words makes the line a range.
_OPEN_RANGE_RE = re.compile(r"\b(?:from|onwards?|starting|starts?|beginning|begins?|ongoing|through|thru|until|till|"
                            r"further notice|weeks?|days|ends?|ending|resum\w*|reopen\w*|re-open\w*|returns?|back on|"
                            r"break|holidays?|vacation)\b", re.IGNORECASE)
_MD_RE = re.compile(rf"\b(?P<m>{_MON})\s+(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\b|\b(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?"
                    rf"(?P<m2>{_MON})(?![a-z])", re.IGNORECASE)
_SLASH_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?\b")
_ISO_DAY_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")


def _line_dates(line: str, published: date) -> list[date]:
    """Days readable from an unrecognized line itself (month + day, both readings of 13/11, ISO); others skipped.
    They are merged into the line's possible range (e.g. "Closure on December 30" between two November items would
    otherwise be assumed to be in November)."""
    out: list[date] = []

    def add(y: int | None, m: int, d: int) -> None:
        for yy in ([y] if y else [None, published.year + 1]):
            try:                            # no year: infer from publish date; if that year lacks the day (Feb 29), try next year
                out.append(date(yy, m, d) if yy else _ymd(published, m, d))
                return
            except ValueError:
                continue
    s = _ISO_DAY_RE.sub(lambda x: add(int(x[1]), int(x[2]), int(x[3])) or " ", line)
    for x in _MD_RE.finditer(s):
        add(None, MONTHS[(x["m"] or x["m2"])[:3].lower()], int(x["d"] or x["d2"]))
    for x in _SLASH_RE.finditer(s):
        a, b = int(x[1]), int(x[2])
        y = (int(x[3]) + (2000 if len(x[3]) == 2 else 0)) if x[3] else None     # 13/01/2028: use the explicit year
        add(y, b, a)                        # 13/11 = Nov 13 (day-first)
        add(y, a, b)                     # could also be 3/15 = Mar 15: include both readings, err wide
    return out


def _rangeish(line: str) -> bool:
    """An unrecognized line looks like a range: to / through / until / dash between days, weekdays or months, or two
    or more days (13/11 and ISO dates count as one each; clock times do not)."""
    s = _ONE_DATE_RE.sub(" D ", _TIME_RE.sub(" T ", line))
    return bool(_RANGEISH_RE.search(s) or _OPEN_RANGE_RE.search(s)) or len(re.findall(r"\d+|\bD\b", s)) >= 2


def _bad_range(items: list[dict], k: int, line: str, published: date) -> tuple[date, date | None]:
    """Possible days [lo, hi] of an unrecognized line. Key Dates are sorted by date, so lo = start of the last parsed
    item before it (or the publish date) and hi = start of the first parsed item after it. If nothing parsed follows,
    or the line looks like a range (its tail may pass the next start), hi is None."""
    lo = items[k - 1]["start"] if k > 0 else published
    hi = items[k]["start"] if k < len(items) and not _rangeish(line) else None
    if hi is not None and hi < lo:
        return lo, None                     # sort assumption broken (previous item is later): undecidable
    own = _line_dates(line, published)      # days readable from the line itself are merged directly
    if own:
        lo = min([lo] + own)
        hi = max([hi] + own) if hi is not None else None
    return lo, hi


def _covered(rng: tuple[date, date | None], spans: list[tuple[date, date]], today: date | None) -> bool:
    """Whether the possible days [lo, hi] of an unrecognized line lie entirely within the coverage of newer complete
    issues (union of spans, contiguous by date) — both start and end are checked. With today given, past days are
    ignored (reconciliation only withdraws from today on); a line entirely in the past needs no handling."""
    lo, hi = rng
    if hi is None or hi < lo:
        return False                        # no upper bound / broken sort assumption: undecidable, treat as not covered
    if today is not None:
        if hi < today:
            return True
        lo = max(lo, today)
    return not _subtract((lo, hi), spans)


def parse_key_dates(body: str, published: date) -> list[dict]:
    """Same as parse_section, parsed items only."""
    return parse_section(body, published)[0]


def _subtract(rng: tuple[date, date], spans: list[tuple[date, date]]) -> list[tuple[date, date]]:
    """Closed interval rng minus each closed interval in spans -> remaining segments."""
    parts = [rng]
    for a, b in spans:
        nxt = []
        for x, y in parts:
            if y < a or x > b:
                nxt.append((x, y))
                continue
            if x < a:
                nxt.append((x, a - timedelta(days=1)))
            if y > b:
                nxt.append((b + timedelta(days=1), y))
        parts = nxt
    return parts


def _key(title: str) -> str:
    t = re.sub(r"[^a-z0-9 ]", " ", title.lower())
    t = re.sub(r"^\s*ec\s+", "", t)
    return " ".join(t.split())


def is_campus_newsletter(title: str, campus: str) -> bool:
    return bool(re.search(rf"\b{campus}\b", title or "")) and "news" in (title or "").lower()


def newsletter_events(rows: list[dict], campus: str, today: date | None = None) -> tuple[list[dict], list[dict]]:
    """rows = [{title, body, published_day, ext_id}] (current school_cache rows) -> (calendar-shaped events,
    incomplete newsletters). Pure function.
    Incomplete = Key Dates contain an unrecognized line: that issue's events get partial=True, and its date range and
    titles do NOT trim or override older issues (the unrecognized line may be a closure an older issue listed). It is
    returned as [{title, published, ext_id, lines}] so reconciliation freezes withdrawals and the newsletter is not
    used to widen bounds. If an older issue's unrecognized line's possible days [lo, hi] (see _bad_range) are fully
    covered by newer complete issues (see _covered), the newer issue wins and it does not count (otherwise one old
    newsletter could freeze withdrawals for months). With today given, past days are ignored."""
    issues = []
    for r in rows:
        if not is_campus_newsletter(r.get("title") or "", campus):
            continue
        try:
            pub = date.fromisoformat(str(r.get("published_day"))[:10])
        except ValueError:
            continue
        found, bad = _parse(r.get("body") or "", pub)
        bounds = [_bad_range(found, k, x, pub) for x, k in bad]
        items = [x for x in found if not EL_RE.search(x["title"])]
        if items or bad:
            issues.append((pub, r, items, [x for x, _k in bad], bounds))
    issues.sort(key=lambda x: (x[0], str(x[1].get("ext_id"))), reverse=True)
    spans: list[tuple[date, date]] = []
    seen: set[str] = set()
    out: list[dict] = []
    incomplete: list[dict] = []
    for pub, r, items, bad, bounds in issues:
        # spans here = date ranges of parsed items from newer, fully parsed issues
        partial = bool(bad) and not all(_covered(x, spans, today) for x in bounds)
        if partial:
            incomplete.append({"title": r.get("title"), "published": pub.isoformat(), "ext_id": r.get("ext_id"),
                               "lines": bad})
        if not items:
            continue
        lo, hi = min(x["start"] for x in items), max(x["end"] for x in items)
        for n, x in enumerate(items):
            if _key(x["title"]) in seen:
                continue                    # same title already given by a newer issue (newer dates win)
            title = re.sub(rf"^{campus}\s+", "", x["title"])
            summary = f"{campus}: {title}" + (f" ({x['note']})" if x["note"] else "")
            # Within a newer issue's range the newer wins: trim only overlapping days and keep the rest (dropping the
            # whole entry would turn a break's tail into school days).
            for m, (a, b) in enumerate(_subtract((x["start"], x["end"]), spans)):
                ev = {"summary": summary, "start": a.isoformat(), "end": (b + timedelta(days=1)).isoformat(),
                      "description": f"来源:EXS 家长门户「{r.get('title')}」({pub.isoformat()})Upcoming Key Dates",  # family-visible (Chinese by design)
                      "uid": f"newsletter-{r.get('ext_id')}-{n}" + (f"-{m}" if m else ""), "source": "newsletter",
                      "published": pub.isoformat()}       # lets activity-day logic tell "aged out of LOOKBACK" from "withdrawn"
                if partial:
                    ev["partial"] = True
                out.append(ev)
        if not bad:
            seen |= {_key(x["title"]) for x in items}
            spans.append((lo, hi))
    return out, incomplete


def events_from_newsletters(rows: list[dict], campus: str) -> list[dict]:
    """Same as newsletter_events, events only."""
    return newsletter_events(rows, campus)[0]


class Unavailable(RuntimeError):
    """Newsletter store not configured / unreachable / read failed: "unknown", NOT "no closures in the newsletter"."""


def fetch_issues(today: date, campus: str, *, cache=None) -> tuple[list[dict], list[dict]]:
    """Campus newsletters from the last LOOKBACK_DAYS in school_cache -> (events, incomplete newsletters); raises
    Unavailable when unreadable. School-day reconciliation freezes withdrawals on Unavailable (otherwise two days of
    store failure would look like a closure "missing two days in a row" and withdraw it)."""
    from . import school_cache as SC
    try:
        c = cache if cache is not None else SC.default_cache(embed=False)
        if c is None:
            raise Unavailable("school_cache store not configured")
        # Filter by title in the store, no row cap, full body (a capped search once missed valid newsletters among many
        # ordinary announcements while reporting success).
        rows = c.titled("exs", [campus, "news"], since=today - timedelta(days=LOOKBACK_DAYS))
        full = [{**r, "body": r.get("body") or ""} for r in rows if is_campus_newsletter(r.get("title") or "", campus)]
    except Unavailable:
        raise
    except Exception as e:     # any store / network error means "unknown"
        raise Unavailable(f"school_cache read failed: {type(e).__name__}") from e
    return newsletter_events(full, campus, today)


def fetch(today: date, campus: str, *, cache=None) -> list[dict]:
    """Same as fetch_issues, events only."""
    return fetch_issues(today, campus, cache=cache)[0]


def load(today: date, campus: str, *, cache=None) -> list[dict]:
    """Same as fetch, but unreadable -> [] (for day_status: one missing source must not break the calendar verdict)."""
    try:
        return fetch(today, campus, cache=cache)
    except Unavailable:
        return []
