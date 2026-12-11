# -*- coding: utf-8 -*-
"""VTIMEZONE generation, evaluation, comparison and replacement. Pure functions, no network, no dependencies
(icalendar is not pulled in: these few functions are all that is needed).

Background: the old VTIMEZONE (America/Vancouver) embedded in calendar resources ends with the rule "fall back to
-0800 on the first Sunday of November every year", while tzdata has the zone at -0700 year-round after 2026-03.
HA evaluates the embedded VTIMEZONE, so recurring events show up 1 hour late from November on. Fix = replace only
that VTIMEZONE component with one generated from current tzdata; VEVENTs stay byte-identical.

- `generate(tzid)`: scan zoneinfo for UTC-offset changes over 2000..2050 and emit one single-shot observance per
  change (RDATE, not RRULE, so subscribers need not interpret rules). Only **offset** changes are tracked (a name
  change with the same offset, e.g. PDT->MST, is not written); TZNAME is the abbreviation at the time of change.
- `onsets(comp)` / `offset_at`: offset of any VTIMEZONE at a given UTC instant; supports RDATE and
  YEARLY+BYMONTH+BYDAY(n)X (+UNTIL). Unrecognized forms raise ValueError (callers treat it as "cannot judge"; never guess).
- `first_divergence(a, b, start, end)`: first UTC instant in [start, end] where two VTIMEZONEs differ (both are step
  functions, so comparing all breakpoints suffices).
- `replace_vtimezone(text, tzid, new_block)`: text-level replacement; VEVENTs and all other bytes are preserved and
  the line-ending style follows the original.
"""
from __future__ import annotations

import calendar
import re
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from . import ics as I

SCAN_START = datetime(2000, 1, 1, tzinfo=timezone.utc)
SCAN_END = datetime(2050, 1, 1, tzinfo=timezone.utc)
_WD = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def fmt_offset(td: timedelta) -> str:
    s = int(td.total_seconds())
    sign = "-" if s < 0 else "+"
    s = abs(s)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{sign}{h:02d}{m:02d}" + (f"{sec:02d}" if sec else "")


def parse_offset(v: str) -> timedelta:
    m = re.fullmatch(r"([+-])(\d{2})(\d{2})(\d{2})?", v.strip())
    if not m:
        raise ValueError(f"Unrecognized UTC offset {v!r}")
    sec = int(m[2]) * 3600 + int(m[3]) * 60 + int(m[4] or 0)
    return timedelta(seconds=-sec if m[1] == "-" else sec)


def _off(z: ZoneInfo, t: datetime) -> timedelta:
    return t.astimezone(z).utcoffset()


@lru_cache(maxsize=8)
def _transitions(key: str) -> tuple:
    """((utc instant, offset before, offset after, abbreviation after, is_dst after), ...), ascending by time."""
    z = ZoneInfo(key)
    out = []
    t = SCAN_START
    prev = _off(z, t)
    while t < SCAN_END:
        nxt = t + timedelta(days=1)
        cur = _off(z, nxt)
        if cur != prev:
            lo, hi = t, nxt                      # bisect to the second: lo has prev, hi has cur
            while (hi - lo).total_seconds() > 1:
                mid = lo + (hi - lo) / 2
                mid = mid.replace(microsecond=0)
                if mid <= lo:
                    break
                if _off(z, mid) == prev:
                    lo = mid
                else:
                    hi = mid
            at = hi.astimezone(z)
            out.append((hi, prev, cur, at.tzname() or "", bool(at.dst())))
            prev = cur
        t = nxt
    return tuple(out)


def generate(tzid: str) -> I.Component:
    """Generate a VTIMEZONE component from current tzdata (SCAN_START..SCAN_END)."""
    z = ZoneInfo(tzid)                                   # unknown TZID -> ZoneInfoNotFoundError
    tr = _transitions(tzid)
    comp = I.Component("VTIMEZONE", [I.Prop("TZID", {}, tzid)])
    base = _off(z, SCAN_START)
    comp.children.append(_observance("STANDARD", "20000101T000000", None, base, base, SCAN_START.astimezone(z).tzname() or ""))
    for utc, frm, to, name, dst in tr:
        wall = (utc + frm).replace(tzinfo=None)         # local wall clock at the change, under the pre-change offset
        comp.children.append(_observance("DAYLIGHT" if dst else "STANDARD", wall.strftime("%Y%m%dT%H%M%S"),
                                         wall.strftime("%Y%m%dT%H%M%S"), frm, to, name))
    return comp


def _observance(kind: str, dtstart: str, rdate: str | None, frm: timedelta, to: timedelta, name: str) -> I.Component:
    c = I.Component(kind)
    c.props.append(I.Prop("DTSTART", {}, dtstart))
    if rdate:
        c.props.append(I.Prop("RDATE", {}, rdate))
    c.props.append(I.Prop("TZNAME", {}, name))
    c.props.append(I.Prop("TZOFFSETFROM", {}, fmt_offset(frm)))
    c.props.append(I.Prop("TZOFFSETTO", {}, fmt_offset(to)))
    return c


def _naive(v: str) -> datetime:
    return datetime.strptime(v.strip().rstrip("Z"), "%Y%m%dT%H%M%S")


def _nth_weekday(year: int, month: int, spec: str) -> int:
    m = re.fullmatch(r"([+-]?\d)(MO|TU|WE|TH|FR|SA|SU)", spec)
    if not m:
        raise ValueError(f"Unrecognized BYDAY {spec!r}")
    n, wd = int(m[1]), _WD[m[2]]
    first_wd, ndays = calendar.monthrange(year, month)
    if n > 0:
        day = 1 + (wd - first_wd) % 7 + (n - 1) * 7
    elif n < 0:
        last = ndays - ((first_wd + ndays - 1) - wd) % 7
        day = last + (n + 1) * 7
    else:
        raise ValueError("BYDAY ordinal cannot be 0")
    if not 1 <= day <= ndays:
        raise ValueError(f"{year}-{month} has no {spec}")
    return day


def onsets(vtz: I.Component) -> tuple[list[tuple[datetime, timedelta]], timedelta]:
    """(ascending [(UTC onset, offset after)], offset before the first breakpoint). Unrecognized RRULE/RDATE forms raise ValueError."""
    pts: list[tuple[datetime, timedelta, timedelta]] = []
    for ob in vtz.children:
        if ob.name not in ("STANDARD", "DAYLIGHT"):
            continue
        try:
            frm = parse_offset(ob.get("TZOFFSETFROM").value)
            to = parse_offset(ob.get("TZOFFSETTO").value)
            first = _naive(ob.get("DTSTART").value)
        except (AttributeError, ValueError) as e:
            raise ValueError(f"VTIMEZONE observance has a missing or unrecognized field: {e}") from e
        walls = [first]
        for r in ob.all("RDATE"):
            if r.params.get("VALUE", "DATE-TIME") != "DATE-TIME":
                raise ValueError("RDATE VALUE is not DATE-TIME")
            walls += [_naive(x) for x in r.value.split(",")]
        rr = ob.get("RRULE")
        if rr is not None:
            walls += _expand_rrule(rr.value, first, frm)
        for w in set(walls):
            pts.append(((w - frm).replace(tzinfo=timezone.utc), frm, to))
    if not pts:
        raise ValueError("VTIMEZONE has no observance")
    pts.sort(key=lambda p: p[0])
    return [(t, to) for t, _f, to in pts], pts[0][1]


def _expand_rrule(value: str, first: datetime, frm: timedelta) -> list[datetime]:
    rule = dict(p.split("=", 1) for p in value.split(";") if "=" in p)
    if rule.get("FREQ") != "YEARLY" or "COUNT" in rule or set(rule) - {"FREQ", "BYMONTH", "BYDAY", "UNTIL", "INTERVAL"} \
            or rule.get("INTERVAL", "1") != "1":
        raise ValueError(f"Unrecognized VTIMEZONE RRULE {value!r}")
    if "," in rule.get("BYMONTH", ",") or "," in rule.get("BYDAY", ","):
        raise ValueError(f"Unrecognized VTIMEZONE RRULE {value!r}")
    month, byday = int(rule["BYMONTH"]), rule["BYDAY"]
    until = None
    if "UNTIL" in rule:
        u = rule["UNTIL"]
        until = _naive(u).replace(tzinfo=timezone.utc) if u.endswith("Z") else (_naive(u) - frm).replace(tzinfo=timezone.utc)
    out = []
    for y in range(first.year, SCAN_END.year + 1):
        w = datetime(y, month, _nth_weekday(y, month, byday), first.hour, first.minute, first.second)
        if w < first:
            continue
        if until is not None and (w - frm).replace(tzinfo=timezone.utc) > until:
            break
        out.append(w)
    return out


def offset_at(vtz: I.Component, t: datetime) -> timedelta:
    pts, initial = onsets(vtz)
    i = bisect_right([p[0] for p in pts], t)
    return pts[i - 1][1] if i else initial


def first_divergence(a: I.Component, b: I.Component, start: datetime, end: datetime) -> datetime | None:
    """First UTC instant in [start, end] where a and b have different offsets; None if none. Unrecognized forms raise ValueError."""
    pa, ia = onsets(a)
    pb, ib = onsets(b)
    ta, tb = [p[0] for p in pa], [p[0] for p in pb]

    def at(pts, ts, init, t):
        i = bisect_right(ts, t)
        return pts[i - 1][1] if i else init
    cands = sorted({start, *[t for t in ta + tb if start < t <= end]})
    for t in cands:
        if at(pa, ta, ia, t) != at(pb, tb, ib, t):
            return t
    return None


def render(vtz: I.Component, eol: str = "\r\n") -> str:
    return I.serialize(vtz).replace("\r\n", eol)


_BLOCK = re.compile(r"BEGIN:VTIMEZONE\r?\n.*?END:VTIMEZONE\r?\n?", re.DOTALL)


def blocks(text: str) -> list[tuple[re.Match, I.Component]]:
    """Every VTIMEZONE block in the resource (text span + parsed component)."""
    out = []
    for m in _BLOCK.finditer(text):
        wrapped = "BEGIN:VCALENDAR\n" + m.group(0).replace("\r\n", "\n") + "END:VCALENDAR\n"
        out.append((m, I.parse(wrapped).children[0]))
    return out


def tzid_of(vtz: I.Component) -> str:
    p = vtz.get("TZID")
    return p.value.strip().strip('"') if p else ""


def replace_vtimezone(text: str, tzid: str, new: I.Component) -> str:
    """Replace the VTIMEZONE block with TZID==tzid by new; all other bytes unchanged. ValueError if the block is absent."""
    eol = "\r\n" if "\r\n" in text else "\n"
    hit = [(m, c) for m, c in blocks(text) if tzid_of(c) == tzid]
    if not hit:
        raise ValueError(f"Resource has no VTIMEZONE with TZID={tzid}")
    out, pos = [], 0
    for i, (m, _c) in enumerate(hit):
        out.append(text[pos:m.start()])
        if i == 0:
            out.append(render(new, eol))                 # duplicate same-TZID blocks: keep only the first position
        pos = m.end()
    out.append(text[pos:])
    return "".join(out)
