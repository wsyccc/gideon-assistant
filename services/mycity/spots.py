# -*- coding: utf-8 -*-
"""MyCity community course spot alerts: Alex subscribes to a full course and is told via Elsa when a spot opens; can unsubscribe.
Feature card docs/features/mycity.md, design doc docs/design/mycity.md.

Source of truth = the public PerfectMind course page (no login, no OTP; verified against the live page):
`https://examplecitycity.perfectmind.com/Customers/BookMe4LandingPages/CoursesLandingPage?courseId=<EventId>` embeds a course JSON
(the argument of a one-line JS call): CourseId (course number), EventId, EventName, SpotsLeft, IsFull, Spots ("FULL - Waitlist Available"),
IsRegistrationClosed, RegistrationEndDateUtc, EndDateWithOffset, Location, EventTimeDescription.
- Only GETs this one page on this one host (https, no redirects); never clicks register / waitlist (needs login and is out of scope).
- Rule: previously full (SpotsLeft = 0 or IsFull) -> now SpotsLeft > 0 and not closed = spot open, alert once; re-arm when full again.
  Registration closed / course ended -> auto-unsubscribe and say so. Page unreadable FAIL_ALERT times in a row -> one ops alert.
SpotError messages and over() reasons are Chinese by design: they are relayed to the family in replies / pushes.
"""
from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlparse

PM_HOST = "examplecitycity.perfectmind.com"
LANDING = f"https://{PM_HOST}/Customers/BookMe4LandingPages/CoursesLandingPage"
GUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
NO_RE = re.compile(r"\d{5,12}")
UA = "Mozilla/5.0 (Gideon-mycity personal spot check)"
TIMEOUT_S = 30
PAGE_MAX = 3_000_000
SUBS_MAX = 10              # max concurrent subscriptions (guards against subscribing to a whole page by mistake)
FAIL_ALERT = 3


class SpotError(Exception):
    """kind: input (not a course page URL / EventId / known course number) / http / format (no course JSON found in the page)."""

    def __init__(self, msg: str, kind: str):
        super().__init__(msg)
        self.kind = kind


def event_id_of(text: str, known: dict | None = None) -> str:
    """Subscription input -> EventId (lowercase GUID). Accepts: PerfectMind course page URL (courseId=...), a bare GUID,
    or the course number of one of Mia's enrolled courses (known = {course number: EventId}, from the MyCity snapshot)."""
    t = str(text or "").strip()
    if t.startswith("https://"):
        try:
            u = urlparse(t)
            host = u.hostname
        except ValueError:                               # malformed URL (e.g. unclosed bracket): treat as bad input, never raise a traceback
            raise SpotError("链接认不出", "input") from None
        if host != PM_HOST:
            raise SpotError(f"不是 {PM_HOST} 的课程页链接", "input")
        ids = [v for k, vs in parse_qs(u.query).items() if k.lower() in ("courseid", "eventid") for v in vs]
        if len(ids) == 1 and GUID_RE.fullmatch(ids[0]):
            return ids[0].lower()
        raise SpotError("链接里没有课程编号(courseId)", "input")
    if GUID_RE.fullmatch(t):
        return t.lower()
    if NO_RE.fullmatch(t):
        eid = (known or {}).get(t)
        if eid and GUID_RE.fullmatch(eid):
            return eid.lower()
        raise SpotError(f"课号 {t} 不是 Mia 已报名的课,发课程页链接给我", "input")
    raise SpotError("认不出是哪门课:发 PerfectMind 课程页链接", "input")


def url_of(eid: str) -> str:
    return f"{LANDING}?{urlencode({'courseId': eid})}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SpotError(f"课程页回了重定向({code})", "http")


def fetch(eid: str) -> str:
    if not GUID_RE.fullmatch(eid or ""):
        raise SpotError("EventId 不对", "input")
    req = urllib.request.Request(url_of(eid), headers={"User-Agent": UA, "Accept": "text/html"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=TIMEOUT_S) as r:
            raw = r.read(PAGE_MAX + 1)
    except SpotError:
        raise
    except urllib.error.HTTPError as e:
        raise SpotError(f"课程页 HTTP {e.code}", "http") from None
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise SpotError(f"连不上课程页:{type(e).__name__}", "http") from None
    if len(raw) > PAGE_MAX:
        raise SpotError("课程页太大", "format")
    return raw.decode("utf-8", "replace")


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _flag(v, what: str) -> bool:
    """True / false flag on the page: missing = false; bool / "true" / "false" accepted; anything else -> SpotError (never treat an unreadable "registration closed" as open)."""
    if v is None or isinstance(v, bool):
        return bool(v)
    t = str(v).strip().lower()
    if t in ("true", "false"):
        return t == "true"
    raise SpotError(f"课程页的{what}标志认不出", "format")


def parse(html: str, eid: str) -> dict:
    """Course page -> {no, id, name, spots_left, full, spots, closed, reg_end, end, location, time}; never match another course: EventId must match."""
    dec = json.JSONDecoder()
    for m in re.finditer(r'\{"', html or ""):
        try:
            o, _ = dec.raw_decode(html, m.start())
        except (ValueError, RecursionError):              # too deeply nested fragment: skip it, never crash the run
            continue
        if not (isinstance(o, dict) and "SpotsLeft" in o and "CourseId" in o and "EventId" in o):
            continue
        if str(o.get("EventId") or "").lower() != eid.lower():
            continue
        left, full = _num(o.get("SpotsLeft")), _flag(o.get("IsFull"), "满员")
        if (left is None and not full) or (left is not None and left < 0):   # spots unreadable and not marked full / negative: treat as not read
            raise SpotError("课程页的余位认不出", "format")                     # (treating it as full would false-alert "spot open" once readings recover)
        closed = _flag(o.get("IsRegistrationClosed"), "关报名")
        reg_end, end = str(o.get("RegistrationEndDateUtc") or "")[:64], str(o.get("EndDateWithOffset") or "")[:64]
        for v, what in ((reg_end, "报名截止"), (end, "结束")):
            if v and _ts(v) is None:                     # present but unreadable: never treat as not closed (would alert for a course that stopped registration)
                raise SpotError(f"课程页的{what}时间认不出", "format")
        return {"no": str(o.get("CourseId") or "")[:20], "id": eid.lower(),
                "name": " ".join(str(o.get("EventName") or o.get("EventTitle") or "").split())[:120],
                "spots_left": 0 if left is None or full else left, "full": full,   # marked full: record 0 spots (list must not show availability)
                "spots": " ".join(str(o.get("Spots") or "").split())[:80], "closed": closed,
                "reg_end": reg_end, "end": end,
                "location": " ".join(str(o.get("Location") or "").split())[:120],
                "time": " ".join(str(o.get("EventTimeDescription") or "").split())[:40],
                "dates": " ".join(str(o.get("EventDates") or "").split())[:60]}
    raise SpotError("课程页里没认出这门课的名额信息(页面改版了?)", "format")


def _ts(v: str) -> float | None:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.timestamp() if d.tzinfo else d.replace(tzinfo=timezone.utc).timestamp()


def over(info: dict, now: float) -> str:
    """Reason to stop watching: registration closed / course ended; still watching -> ""."""
    if info.get("closed"):
        return "报名已关闭"
    for k, why in (("reg_end", "报名截止了"), ("end", "课已经结束了")):
        t = _ts(info.get(k) or "")
        if t is not None and t < now:
            return why
    return ""


def has_room(info: dict) -> bool:
    """Spot open = spots > 0, not marked full, registration not closed (page says full but gives positive spots: treat as full, no alert)."""
    n = info.get("spots_left")
    return isinstance(n, int) and n > 0 and not info.get("full") and not info.get("closed")


def step(sub: dict, info: dict | None, err: SpotError | None, now: float) -> tuple[dict | None, str, str]:
    """One check of one subscription -> (new subscription record or None = unsubscribe, a line for Alex or "", an ops alert line or "").
    sub = {id, no, name, armed, fails, ...}; armed=True = full last time (or just subscribed), alert if a spot opens now."""
    s = dict(sub)
    if err is not None:
        s["fails"] = int(s.get("fails") or 0) + 1
        s["last_error"] = f"{err.kind}:{err}"[:200]      # raw text goes only into the alert's detail line
        alert = (f"空位提醒:{s.get('name') or '订的那门课'} 的课程页连续 {s['fails']} 次没读出名额"
                 if s["fails"] == FAIL_ALERT else "")
        return s, "", alert
    s["fails"] = 0
    s.pop("last_error", None)
    s.update({k: info.get(k) for k in ("no", "name", "location", "time", "dates") if info.get(k)})
    why = over(info, now)
    name = s.get("name") or s.get("no") or "这门课"
    if why:
        return None, f"空位提醒:{name} {why},不再帮你盯了", ""
    s["spots_left"], s["checked_at"] = info.get("spots_left"), now
    if has_room(info):
        if s.get("armed", True):
            s["armed"] = False
            n = info["spots_left"]
            return s, f"有空位了:{name}({info.get('time') or ''})现在剩 {n} 个名额,要报就尽快", ""
        return s, "", ""
    s["armed"] = True                                    # full: alert again next time a spot opens
    return s, "", ""
