# -*- coding: utf-8 -*-
"""Pure-code part of recurring events: RRULE validation / expansion and school-holiday shifting.

No model guessing: which occurrence shifts, and to which day, is computed from school.day_status `open`.
Only DAILY / WEEKLY / MONTHLY / YEARLY (INTERVAL, BYDAY, BYMONTHDAY, COUNT, UNTIL) are supported; any other
RRULE part is rejected, otherwise the dates expanded here would disagree with iCloud's expansion.
"""
from __future__ import annotations

import calendar as _cal
import re
from datetime import date, datetime, time, timedelta, timezone

from ..core.executor import BeforeEffectError
from . import ics as I

WD = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
FREQS = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
ALLOWED = {"FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "COUNT", "UNTIL"}
_BYDAY_RE = re.compile(r"^([+-]?\d)?(MO|TU|WE|TH|FR|SA|SU)$")
MAX_OCC = 2000            # expansion cap, guards against unbounded DAILY


def parse_rrule(text: str, start: date, *, until: date | None, tz) -> dict[str, str]:
    """Validate and normalize an RRULE (strip the RRULE: prefix, upper-case); the `until` param (local date, inclusive) becomes a UTC UNTIL."""
    s = text.strip()
    if s.upper().startswith("RRULE:"):
        s = s[6:]
    if "DTSTART" in s.upper():
        raise BeforeEffectError("Do not put DTSTART in the RRULE (use the date / start params)")
    parts: dict[str, str] = {}
    for seg in s.split(";"):
        if not seg.strip():
            continue
        if "=" not in seg:
            raise BeforeEffectError(f"Invalid RRULE segment: {seg!r}")
        k, v = seg.split("=", 1)
        k, v = k.strip().upper(), v.strip().upper()
        if k in parts:
            raise BeforeEffectError(f"Duplicate RRULE part {k}")
        parts[k] = v
    bad = set(parts) - ALLOWED
    if bad:
        raise BeforeEffectError(f"RRULE part not supported: {sorted(bad)} (supported: {sorted(ALLOWED)}); split complex rules into several series")
    if parts.get("FREQ") not in FREQS:
        raise BeforeEffectError(f"RRULE must have a FREQ that is one of {FREQS}")
    for k in ("INTERVAL", "COUNT"):
        if k in parts and not (parts[k].isdigit() and int(parts[k]) >= 1):
            raise BeforeEffectError(f"RRULE {k} must be a positive integer")
    if "BYMONTHDAY" in parts:
        if parts["FREQ"] != "MONTHLY":
            raise BeforeEffectError("BYMONTHDAY is only valid with FREQ=MONTHLY")
        for x in parts["BYMONTHDAY"].split(","):
            if not re.fullmatch(r"-?\d{1,2}", x) or not (1 <= abs(int(x)) <= 31):
                raise BeforeEffectError(f"Invalid BYMONTHDAY: {x}")
    if "BYDAY" in parts:
        if parts["FREQ"] in ("DAILY", "YEARLY"):
            raise BeforeEffectError("BYDAY is only valid with WEEKLY / MONTHLY")
        for x in parts["BYDAY"].split(","):
            m = _BYDAY_RE.match(x)
            if not m:
                raise BeforeEffectError(f"Invalid BYDAY: {x}")
            if m.group(1) and parts["FREQ"] != "MONTHLY":
                raise BeforeEffectError("Ordinal BYDAY (e.g. 1MO) is only valid with FREQ=MONTHLY")
    if until is not None:
        if "UNTIL" in parts or "COUNT" in parts:
            raise BeforeEffectError("RRULE already has UNTIL / COUNT; do not also pass the until param")
        parts["UNTIL"] = I.utc_stamp(datetime.combine(until, time(23, 59, 59), tzinfo=tz))
    elif "UNTIL" in parts:
        if "COUNT" in parts:
            raise BeforeEffectError("UNTIL and COUNT cannot both be present")
        u = parts["UNTIL"]
        if re.fullmatch(r"\d{8}", u):        # bare date -> that day's local 23:59:59 in UTC (UNTIL must be UTC, see ics.until_value)
            d = date(int(u[:4]), int(u[4:6]), int(u[6:]))
            parts["UNTIL"] = I.utc_stamp(datetime.combine(d, time(23, 59, 59), tzinfo=tz))
        elif not re.fullmatch(r"\d{8}T\d{6}Z", u):
            raise BeforeEffectError("UNTIL must be YYYYMMDD or UTC YYYYMMDDTHHMMSSZ")
    if parts["FREQ"] == "WEEKLY" and "BYDAY" in parts and WD[start.weekday()] not in parts["BYDAY"].split(","):
        raise BeforeEffectError(f"Start date {start} is {WD[start.weekday()]}, not in BYDAY={parts['BYDAY']}")
    return parts


def rrule_text(parts: dict[str, str]) -> str:
    order = ["FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "COUNT", "UNTIL"]
    return ";".join(f"{k}={parts[k]}" for k in order if k in parts)


def _until_date(parts: dict, tz) -> date | None:
    u = parts.get("UNTIL")
    if not u:
        return None
    dt = datetime.strptime(u, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).date()


def _nth_weekday(y: int, m: int, wd: int, n: int) -> date | None:
    days = [date(y, m, d) for d in range(1, _cal.monthrange(y, m)[1] + 1) if date(y, m, d).weekday() == wd]
    try:
        return days[n - 1] if n > 0 else days[n]
    except IndexError:
        return None


def expand(parts: dict[str, str], start: date, tz, *, horizon_end: date) -> list[date]:
    """Expand from start through horizon_end (inclusive); stop at whichever of COUNT / UNTIL comes first. If start itself is not an occurrence it is absent from the result (the caller rejects on that)."""
    freq = parts["FREQ"]
    interval = int(parts.get("INTERVAL", "1"))
    count = int(parts["COUNT"]) if "COUNT" in parts else None
    until = _until_date(parts, tz)
    end = min(horizon_end, until) if until else horizon_end
    byday = parts["BYDAY"].split(",") if parts.get("BYDAY") else []
    out: list[date] = []

    def emit(d: date) -> bool:
        """Add one occurrence; returns False when expansion should stop."""
        if d < start:
            return True
        if d > end or len(out) >= MAX_OCC:
            return False
        out.append(d)
        return not (count is not None and len(out) >= count)

    if freq == "DAILY":
        d = start
        while emit(d):
            d += timedelta(days=interval)
    elif freq == "WEEKLY":
        days = byday or [WD[start.weekday()]]
        w = start - timedelta(days=start.weekday())
        while w <= end:
            for tag in sorted(days, key=WD.index):
                if not emit(w + timedelta(days=WD.index(tag))):
                    return out
            w += timedelta(weeks=interval)
    elif freq == "MONTHLY":
        y, m = start.year, start.month
        while date(y, m, 1) <= end:
            cands: list[date] = []
            if byday:
                for tag in byday:
                    mm = _BYDAY_RE.match(tag)
                    n = int(mm.group(1)) if mm.group(1) else 0
                    wd = WD.index(mm.group(2))
                    if n:
                        c = _nth_weekday(y, m, wd, n)
                        if c:
                            cands.append(c)
                    else:
                        cands += [date(y, m, d) for d in range(1, _cal.monthrange(y, m)[1] + 1)
                                  if date(y, m, d).weekday() == wd]
            else:
                last = _cal.monthrange(y, m)[1]
                for x in (parts.get("BYMONTHDAY") or str(start.day)).split(","):
                    n = int(x)
                    dd = n if n > 0 else last + 1 + n
                    if 1 <= dd <= last:                 # day 31 in a short month: skip that month (per RFC)
                        cands.append(date(y, m, dd))
            for c in sorted(set(cands)):
                if not emit(c):
                    return out
            m += interval
            y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    else:  # YEARLY
        y = start.year
        while y <= end.year:
            try:
                d = date(y, start.month, start.day)
            except ValueError:
                d = None
            if d and not emit(d):
                break
            y += interval
    return out


def compute_shifts(dates: list[date], is_open) -> tuple[list[dict], list[dict]]:
    """School-holiday shifting: `is_open(d)` is school.day_status `open`.

    A weekday occurrence d with no school -> moved to the first school day after d in the same week (Mon-Fri);
    if no later school day exists that week, the occurrence is only cancelled (unplaced).
    Weekend occurrences never shift (there is never school on weekends; the owner picked that day deliberately).
    Returns (shifts[{from,to}], unplaced[{date}]).
    """
    cache: dict[date, bool] = {}

    def op(d: date) -> bool:
        if d not in cache:
            cache[d] = bool(is_open(d))
        return cache[d]

    shifts, unplaced = [], []
    for d in dates:
        if d.weekday() >= 5 or op(d):
            continue
        week_end = d + timedelta(days=4 - d.weekday())
        nxt = d + timedelta(days=1)
        while nxt <= week_end and not op(nxt):
            nxt += timedelta(days=1)
        if nxt <= week_end:
            shifts.append({"from": d.isoformat(), "to": nxt.isoformat()})
        else:
            unplaced.append({"date": d.isoformat()})
    return shifts, unplaced
