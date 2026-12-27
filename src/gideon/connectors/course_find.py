# -*- coding: utf-8 -*-
"""Extracurricular / community course lookup (design: docs/design/course-find.md, config: config/course_find.toml).

Motivating case: asked "is there still a skating class this Sunday at 12:45?", the assistant treated it as a school class,
checked the school calendar / timetable and said "no school on weekends"; the family calendar actually held a weekly
Sunday 12:45 "Learn to Skate" series. Extracurricular courses never go down the school path; code looks first, then the model:

1. `parse_question`: identify the course by `[[course]]` name groups (incl. proper-noun synonyms, skating 滑冰 = Learn to Skate);
   "社区课 / 课外课" (community / extracurricular class) = generic; otherwise an "X课" (X class) pattern yields X as the course name. `is_course_question` lets the
   school-source gate (srcprio) exclude extracurricular questions.
2. `ask_span`: which day / week is asked about (today, this Sunday, next Saturday, Dec 6, this weekend...).
3. `find`: search family-calendar titles around today (default 120 days back, 180 ahead) by course name and group by series
   (uid): start/end, weekdays, time, location, next occurrence, whether the asked day has one; then merge the MyCity
   registration snapshot; only if both are empty, search Gmail (read-only).
4. `answer_hint` is built by code (e.g. "no skating this Sunday: ... starts 2027-01-10 (Sun) 12:45 ... at Example City Oval");
   on a miss it says "not sure" and lists the sources checked. `check_reply` lets the outbound gate verify the model's reply
   (says "not sure" despite a hit / asks the family for the weekday / omits the key date).
No model calls: everything is decided by code. Calendar unreadable = failed read (raises); MyCity / mail failures are
only recorded in `sources` and do not fail the lookup.
"""
from __future__ import annotations

import imaplib
import json
import re
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Callable

from .. import readonly
from ..core.executor import BeforeEffectError
from ..timeutil import home_tz

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config" / "course_find.toml"
PROPER = ROOT / "config" / "proper_nouns.toml"
# Chinese weekday / numeral tables and the user-facing reply text below are Chinese by design.
WD = "一二三四五六日"
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}
EDGE = 8                    # first / last occurrence closer than this to the window edge = more may exist outside
SERIES_MAX = 4              # max series described in answer_hint
SERIES_OUT = 8              # max series groups in the result (total count in series_total)
ReadEvents = Callable[[date, date], list[dict]]      # (start, end inclusive) -> family-calendar events (calendar.normalize_event shape)
MailSearch = Callable[[list[str], int], dict]        # (English course names, days) -> {"status", "hits": [{date, subject, from}]}
MyCity = Callable[[], dict]                      # () → {"status", "as_of", "courses": [...]}


@dataclass(frozen=True)
class Group:
    key: str
    names: tuple[str, ...]
    school_too: bool


@dataclass(frozen=True)
class Conf:
    days_back: int
    days_ahead: int
    mail_days: int
    mail_max: int
    mycity_state: str
    school_words: tuple[str, ...]
    generic: tuple[str, ...]
    community: tuple[str, ...]
    groups: tuple[Group, ...]


@lru_cache(maxsize=4)
def load(path: str | None = None, proper: str | None = None) -> Conf:
    d = tomllib.loads(Path(path or CONFIG).read_text(encoding="utf-8"))
    f = d["find"]
    pairs = _proper_pairs(proper or str(PROPER))
    groups = []
    for g in d["course"]:
        names = [str(n) for n in g["names"]]
        cjk = [n for n in names if re.search(r"[一-鿿]", n)]
        for zh, en in pairs:                     # proper-noun table: a Chinese rendering containing this group's Chinese name adds the English original as a synonym
            if any(c in zh for c in cjk) and en not in names:
                names.append(en)
        if not names or not g.get("key"):
            raise ValueError("course_find.toml [[course]] needs a key and non-empty names")
        groups.append(Group(str(g["key"]), tuple(names), bool(g.get("school_too"))))
    return Conf(int(f["days_back"]), int(f["days_ahead"]), int(f["mail_days"]), int(f["mail_max"]), str(f["mycity_state"]),
                tuple(f["school_words"]), tuple(f["generic"]), tuple(f["community"]), tuple(groups))


def _proper_pairs(path: str) -> tuple[tuple[str, str], ...]:
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):      # unreadable proper-noun table only loses a few synonyms; never block the lookup
        return ()
    return tuple((str(zh), str(o["en"])) for o in data.get("org", ()) for zh in o.get("zh", ()) if o.get("en"))


# ---------------------------------------------------------------- course names

def _hit(text: str, name: str) -> bool:
    """ASCII names match at word starts (skate does not match inside another word); Chinese names match as substrings."""
    if re.fullmatch(r"[\x00-\x7f]+", name):
        return re.search(r"(?<![a-z])" + re.escape(name.lower()), text.lower()) is not None
    return name in text


# Chinese filler / non-course words for the "X课" extractor (parser vocabulary, Chinese by design).
FILLER = re.compile(r"(还有没有|有没有|还有|没有|有|上|去|是|的|几点|什么时候|哪天|今天|明天|后天|(?:这|下|上)?(?:周|星期|礼拜)[一二三四五六日天末]?|这个|那个|今晚|中午|下午|上午|早上|晚上)")
NOT_COURSE = {"什么", "哪门", "哪些", "几节", "这节", "那节", "一节", "补", "停", "请假", "选", "报", "体育", "音乐", "美术", "图书馆", "游泳"}


def _extract(text: str) -> list[str]:
    """The X in "X课" (a course name not in config, e.g. 冰壶课 = curling class); leading filler words removed."""
    out = []
    for m in re.finditer(r"([一-鿿]{1,10})课", text):
        run = FILLER.split(m.group(1))[-1]
        if 2 <= len(run) <= 6 and run not in NOT_COURSE:
            out.append(run)
    for m in re.finditer(r"([A-Za-z][A-Za-z ]{2,30}?)\s*(?:\s(?:class|lesson)s?\b|课)", text, re.I):      # tennis class / tennis课
        out.append(m.group(1).strip())
    return out


@dataclass(frozen=True)
class Question:
    text: str
    groups: tuple[Group, ...]          # matched courses
    terms: tuple[str, ...]             # all names used to search the calendar
    label: str                         # how the reply refers to it (e.g. 滑冰课 / 社区课 / 课外课)
    generic: bool                      # generic "extracurricular" (no course named): all courses in the calendar
    school: bool                       # question explicitly mentions school
    community: bool = False            # generic "community course": only MyCity / community-centre courses
    specific: bool = False             # a course was named (registered group or extracted "X课"): search by name only, generic words do not widen it


def _strip(text: str, names) -> str:
    out = text
    for n in sorted(names, key=len, reverse=True):
        out = re.sub(re.escape(n), " ", out, flags=re.I)
    return out


def _no_school(extracted: list[str], c: Conf) -> list[str]:
    """Extracted "X课" names containing a school word (学校音乐课 "school music class" -> 学校音乐) are not stripped as course names; stripping
    them would hide that the question is about school. Registered names (e.g. Chinese school) are stripped: they are extracurricular."""
    return [x for x in extracted if not any(_hit(x, w) for w in c.school_words)]


def parse_question(text: str, conf: Conf | None = None) -> Question:
    c = conf or load()
    t = text or ""
    groups = tuple(g for g in c.groups if any(_hit(t, n) for n in g.names))
    generic = any(_hit(t, w) for w in c.generic)
    community = any(_hit(t, w) for w in c.community)
    terms: list[str] = [n for g in groups for n in g.names]
    said_generic = [w for w in c.generic + c.community if _hit(t, w)]
    extra = [x for x in _extract(_strip(t, said_generic)) if not any(_hit(x, n) or _hit(n, x) for n in terms)   # "哪些课外课" (which extracurricular classes) must not yield "哪些课外"
             and not any(_hit(w, x) for w in c.generic + c.community)]      # "社区课" (community class) is generic, must not yield a course named "社区"
    terms += extra
    said = [n for g in groups for n in g.names if _hit(t, n)]
    first = (max(said, key=len) if said else "") or (extra[0] if extra else "")
    label = ((first + ("" if first.endswith(("课", "班")) or re.fullmatch(r"[\x00-\x7f]+", first) else "课")) if first
             else "社区课" if community and not generic else "课外课" if generic or community else "")
    rest = _strip(t, said + _no_school(extra, c))   # the "学校" (school) inside a course name like 中文学校 (Chinese school) does not count as mentioning school
    return Question(t, groups, tuple(dict.fromkeys(terms)), label, generic, any(_hit(rest, w) for w in c.school_words), community,
                    bool(groups or extra))


def is_course_question(text: str, conf: Conf | None = None) -> bool:
    """Extracurricular question (must not take the school-source path): names a course that only exists outside school,
    or generically asks about community / extracurricular courses; explicit school questions do not count. A school_too
    course (swimming) alone does not count: school has it too, so the school timetable is checked first."""
    q = parse_question(text, conf)
    if q.school:
        return False
    return q.generic or q.community or any(not g.school_too for g in q.groups)


def without_course(text: str, conf: Conf | None = None) -> str:
    """Strip course names / generic words so srcprio can see whether anything school-related is still asked."""
    c = conf or load()
    t = text or ""
    names = [n for g in c.groups for n in g.names if _hit(t, n)] + _no_school(_extract(t), c) + [w for w in c.generic + c.community if _hit(t, w)]
    return _strip(t, names)


def is_course_subject(subject: str, conf: Conf | None = None) -> bool:
    """A school.routine subject that is extracurricular -> query the family calendar directly (not the school timetable)."""
    return is_course_question(subject, conf)


# ---------------------------------------------------------------- which day is asked

def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def ask_span(text: str, today: date) -> tuple[date, date, str] | None:
    """-> (start, end inclusive, label); None if no day is mentioned. Weeks start on Monday (Chinese usage: on Saturday,
    "这周日" (this Sunday) = tomorrow)."""
    t = (text or "").strip()
    low = t.lower()
    m = re.search(r"(?<!\d)(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})(?!\d)", t)
    if m:                                   # invalid dated year form (2027-02-30) = unrecognized; never fall back to a yearless "02-30"
        d = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return (d, d, d.isoformat()) if d else None
    m = re.search(r"(?<![A-Za-z\d])(\d{1,2})\s*(?:月|/|-)\s*(\d{1,2})\s*(?:日|号)?(?!\d)", t)      # "L3-5" is a level, not March 5
    if m:
        d = _safe_date(today.year, int(m.group(1)), int(m.group(2)))
        if d and d < today - timedelta(days=180):
            d = _safe_date(today.year + 1, int(m.group(1)), int(m.group(2)))
        if d:
            return d, d, f"{d.month}月{d.day}日"
    for w, off in (("大后天", 3), ("后天", 2), ("明天", 1), ("明日", 1), ("今天", 0), ("今日", 0), ("今晚", 0), ("昨天", -1),
                   ("tomorrow", 1), ("today", 0), ("tonight", 0)):
        if w in low:
            d = today + timedelta(days=off)
            return d, d, w
    m = re.search(r"(?<!每)(这|本|这个|下|下个|上|上个)?\s*(?:周|星期|礼拜)([一二三四五六日天])", t)      # "每周日" (every Sunday) asks about the pattern, not a specific day
    if m:
        wd = CN_NUM[m.group(2)]
        pre = m.group(1) or ""
        base = _monday(today)
        if pre.startswith("下"):
            d = base + timedelta(days=7 + wd - 1)
        elif pre.startswith("上"):
            d = base + timedelta(days=-7 + wd - 1)
        elif pre:
            d = base + timedelta(days=wd - 1)
        else:                                    # bare "周日" (Sunday): the nearest one from today
            d = today + timedelta(days=(wd - today.isoweekday()) % 7)
        return d, d, m.group(0).replace(" ", "")
    m = re.search(r"(?<!每)(这|本|下|下个|上|上个)?\s*(周末|周|星期|礼拜)(?![一二三四五六日天])", t)
    if m and (m.group(1) or m.group(2) == "周末"):
        pre = m.group(1) or ""
        base = _monday(today) + timedelta(days=7 if pre.startswith("下") else -7 if pre.startswith("上") else 0)
        if m.group(2) == "周末":
            return base + timedelta(days=5), base + timedelta(days=6), m.group(0).replace(" ", "")
        return base, base + timedelta(days=6), m.group(0).replace(" ", "")
    return None


def _safe_date(y: int, mo: int, d: int) -> date | None:
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def resolve_when(v, today: date) -> tuple[date, date, str] | None:
    """Capability param date: today / tomorrow / YYYY-MM-DD / 这周日 (this Sun) / 下周六 (next Sat) ...; unrecognized -> BeforeEffectError."""
    s = str(v or "").strip()
    if not s:
        return None
    sp = ask_span(s, today)
    if sp is None:
        raise BeforeEffectError("date must be today / tomorrow / YYYY-MM-DD / a phrase like 这周日 / 下周六")
    return sp


# ---------------------------------------------------------------- calendar search / series grouping

def ask_time(text: str) -> str | None:
    """Time asked in the question (noon 中午12:45, 下午3点半 = 3:30pm, 3:45pm) -> "HH:MM"; None if absent."""
    m = re.search(r"(上午|早上|中午|下午|晚上|傍晚)?\s*(?<![\d:：.-])(\d{1,2})\s*(?:[:：]\s*(\d{2})|点\s*(半|\d{1,2})?)\s*(?:分)?\s*(am|pm|a\.m\.|p\.m\.)?",
                  text or "", re.I)
    if not m:
        return None
    h = int(m.group(2))
    mi = 30 if m.group(4) == "半" else int(m.group(3) or m.group(4) or 0)
    pm = (m.group(5) or "").lower().startswith("p") or m.group(1) in ("下午", "晚上", "傍晚") or (m.group(1) == "中午" and h <= 2)
    if pm and h < 12:
        h += 12
    return f"{h:02d}:{mi:02d}" if h < 24 and mi < 60 else None


def _local(v: str) -> datetime | None:
    """Event start / end -> local time in the home zone; all-day (date only) -> None. UTC / other-zone values from HA are
    converted too (so cross-midnight events land on the right day)."""
    s = str(v or "")
    if "T" not in s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(home_tz()) if dt.tzinfo else dt.replace(tzinfo=home_tz())


def _d(e: dict) -> date | None:
    lt = _local(e.get("start") or "")
    if lt is not None:
        return lt.date()
    try:
        return date.fromisoformat(str(e.get("start") or "")[:10])
    except ValueError:
        return None


def _hm(iso: str) -> str:
    lt = _local(iso)
    return lt.strftime("%H:%M") if lt else ""


# Chinese/English cancellation words in event titles.
CANCELLED = re.compile(r"取消|停课|cancel", re.I)


def matches(e: dict, q: Question) -> bool:
    title = str(e.get("summary") or "")
    if CANCELLED.search(title) or re.match(r"\s*exs\b", title.lower()):     # a cancelled class does not count; "EXS Swimming Class" is a school class
        return False
    if any(_hit(title, n) for n in q.terms):
        return True
    if q.specific:                     # course named: match by name only, generic MyCity / extracurricular words do not widen it
        return False
    myr = (str(e.get("uid") or "").startswith("gideon-myr-") or "MyCity" in str(e.get("description") or "")
           or bool(re.search(r"community (centre|center|hall)", str(e.get("location") or "").lower())))
    if q.community and myr:
        return True
    if q.generic:
        return myr or "课" in title or bool(re.search(r"(?<![a-z])(lesson|class)", title.lower()))
    return False


def _short_loc(loc: str) -> str:
    return (loc or "").split(",")[0].strip()


def _series_key(e: dict) -> str:
    return str(e.get("uid") or "") or "title:" + str(e.get("summary") or "")


def _started(e: dict, now: datetime | None, today: date) -> bool:
    """Has this occurrence already started (asked in the evening, that morning's class is not the "next" one); by date if no time."""
    lt = _local(e.get("start") or "")
    if now is not None and lt is not None:
        return lt < now
    return _d(e) < today


def group_series(events: list[dict], *, today: date, span: tuple[date, date] | None, lo: date, hi: date,
                 now: datetime | None = None) -> list[dict]:
    by: dict[str, list[dict]] = {}
    for e in events:
        if _d(e) is not None:
            by.setdefault(_series_key(e), []).append(e)
    out = []
    for key, evs in by.items():
        evs.sort(key=lambda e: (_d(e), _hm(e.get("start") or "")))
        days = [_d(e) for e in evs]
        first, last = days[0], days[-1]
        nxt = next((e for e in evs if not _started(e, now, today)), None)
        prev = next((e for e in reversed(evs) if _started(e, now, today)), None)
        on = [e for e in evs if span and span[0] <= _d(e) <= span[1]]
        times = sorted({f"{_hm(e.get('start'))}–{_hm(e.get('end'))}" for e in evs if _hm(e.get("start") or "")})
        gaps = {(b - a).days for a, b in zip(days, days[1:])}
        every = min(gaps) // 7 if gaps and all(g > 0 and g % 7 == 0 for g in gaps) else 0    # 1 weekly / 2 biweekly (a single skipped week does not count) / 0 irregular
        if every and any(g % (every * 7) for g in gaps):       # mixed 14- and 21-day gaps != biweekly
            every = 0
        out.append({
            "title": evs[0].get("summary") or "", "uid": key if not key.startswith("title:") else "",
            "location": _short_loc(evs[-1].get("location") or ""), "address": evs[-1].get("location") or "",
            "source": evs[0].get("_source") or "家庭日历",   # source names are user-facing (Chinese)
            "first": first.isoformat(), "last": last.isoformat(), "count": len(evs),
            "weekly": every == 1, "every_weeks": every,     # single / biweekly / irregular must never be described as weekly
            "weekdays": ["周" + WD[w - 1] for w in sorted({d.isoweekday() for d in days})],
            "time": times[0] if len(times) == 1 else " / ".join(times[:3]),
            "first_occ": _occ(evs[0]), "last_occ": _occ(evs[-1]), "next": _occ(nxt), "prev": _occ(prev),
            "on_span": [_occ(e) for e in on],
            "maybe_earlier": (first - lo).days < EDGE, "maybe_later": (hi - last).days < EDGE,
        })
    out.sort(key=lambda s: (not s["on_span"], s["next"]["date"] if s["next"] else "9999", s["title"]))
    return out


def _occ(e: dict | None) -> dict | None:
    if not e:
        return None
    d = _d(e)
    return {"date": d.isoformat(), "weekday": "周" + WD[d.isoweekday() - 1], "time": _hm(e.get("start") or ""),
            "end": _hm(e.get("end") or ""), "location": _short_loc(e.get("location") or ""),
            "source": e.get("_source") or "家庭日历", "arrive": _arrive(e)}


def _arrive(e: dict) -> bool:
    """Arrival reminder entries ("安排：到达" = arrangement: arrive, e.g. arrive at ballet 11:40): the start time is the arrival time, not class start."""
    desc = str(e.get("description") or "")
    return ("到达" in (e.get("arrangements") or []) or str(e.get("summary") or "").startswith("到达")
            or any(ln.strip() in ("安排：到达", "安排:到达") for ln in desc.splitlines()))


# ---------------------------------------------------------------- MyCity snapshot

def load_mycity(path: str | Path) -> dict:
    """Local snapshot of the community-course watcher (state.json cal: course id -> {title, uid, course:{name, sessions:[[day, start, end, venue, address, room]...]}}).
    Read-only; no file = watcher never ran (status none); unreadable / wrong shape = unreadable. Never raises."""
    p = Path(str(path)).expanduser()
    if not p.exists():
        return {"status": "none", "courses": []}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        cal = d.get("cal") or {}
        ok_at = (d.get("login") or {}).get("ok_at")
        courses = []
        for no, c in cal.items():
            co = c.get("course") or {}
            sess = []
            for s in co.get("sessions") or []:
                if (isinstance(s, (list, tuple)) and len(s) >= 3 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(s[0]))
                        and re.fullmatch(r"\d{1,2}:\d{2}", str(s[1])) and re.fullmatch(r"\d{1,2}:\d{2}", str(s[2]))):   # drop rows without times; never treat them as all-day classes
                    sess.append({"date": str(s[0]), "start": str(s[1]), "end": str(s[2]),
                                 "location": str(s[3]) if len(s) > 3 else "", "address": str(s[4]) if len(s) > 4 else ""})
            courses.append({"no": str(no), "title": str(c.get("title") or co.get("name") or ""), "name": str(co.get("name") or ""),
                            "client": str(co.get("client") or ""),
                            "uid": str(c.get("uid") or ""), "sessions": sess})
        as_of = datetime.fromtimestamp(float(ok_at), home_tz()).strftime("%Y-%m-%d %H:%M") if isinstance(ok_at, (int, float)) else ""
    except (OSError, ValueError, AttributeError, TypeError, OverflowError) as e:      # an out-of-range timestamp also means a bad snapshot; must not fail the lookup
        return {"status": "unreadable", "error": f"{type(e).__name__}", "courses": []}
    return {"status": "ok", "as_of": as_of, "courses": courses}


def _myr_events(snap: dict, q: Question) -> list[dict]:
    """Snapshot courses matching the course name -> calendar-event shape (_source marks the origin)."""
    out = []
    for c in snap.get("courses") or []:
        blob = f"{c['title']} {c['name']}"
        named = any(_hit(blob, n) for n in q.terms)
        if not named and (q.specific or not (q.generic or q.community)):     # course named: other snapshot courses must not count
            continue
        for s in c["sessions"]:
            out.append({"summary": c["title"] or c["name"], "uid": c["uid"] or f"mycity-{c['no']}", "client": c.get("client", ""),
                        "start": f"{s['date']}T{s['start']}:00", "end": f"{s['date']}T{s['end']}:00",
                        "location": ", ".join(x for x in (s["location"], s["address"]) if x), "_source": "MyCity 报名"})
    return out


# ---------------------------------------------------------------- Gmail (read-only; only if neither calendar nor MyCity has it)

ASCII_TERM = re.compile(r"[A-Za-z][A-Za-z0-9 '&.\-]{1,40}")
# Mail is the third source; these failures are only recorded and never fail the lookup: imapfetch.MailError (login refused /
# unreachable / search failed, RuntimeError), IMAP protocol errors, network / SSL (OSError), imapfetch import failure (ImportError),
# header parsing (ValueError / LookupError).
# Anything else (AttributeError etc.) is a code bug and propagates so tests / receipts see it; never catch with `except Exception`.
MAIL_ERRORS = (RuntimeError, imaplib.IMAP4.error, OSError, ImportError, ValueError, LookupError)


def gmail_search(terms: list[str], days: int, *, connect=None, limit: int = 5) -> dict:
    """Search Gmail All Mail by English course names (X-GM-RAW, read-only EXAMINE + UID SEARCH / FETCH headers). Chinese names
    are not searched (registration mail is mostly English).
    -> {"status": ok|skipped|unreadable, "hits": [{date, subject, from}]}. Mail failures (MAIL_ERRORS) never raise: mail is a supplementary source."""
    words = [t for t in terms if ASCII_TERM.fullmatch(t)]
    if not words:
        return {"status": "skipped", "why": "no English course name to search", "hits": []}
    raw = "{" + " ".join(f'\\"{w}\\"' if " " in w else w for w in words) + "}" + f" newer_than:{int(days)}d"
    c = None
    try:
        from .school_know import _load_by_path
        IF = _load_by_path("gideon_imapfetch_course", "services/gmail_watch/imapfetch.py")
        c = (connect or IF.connect)()
        IF.select_inbox(c, IF.ALL_MAIL)
        typ, data = c.uid("SEARCH", None, "X-GM-RAW", f'"{raw}"')
        if typ != "OK":
            return {"status": "unreadable", "why": "Gmail search failed", "hits": []}
        uids = sorted(int(x) for x in ((data or [b""])[0] or b"").split())[-limit:]
        hits = []
        for u in reversed(uids):
            h = IF.fetch_headers(c, u)
            if not h.get("gone"):
                hits.append({"date": h.get("date", ""), "subject": h.get("subject", ""), "from": h.get("from_name") or h.get("from_addr", ""),
                             "bulk": bool(h.get("bulk"))})
        return {"status": "ok", "query": raw, "hits": hits}
    except MAIL_ERRORS as e:
        return {"status": "unreadable", "why": f"{type(e).__name__}", "hits": []}
    finally:
        if c is not None:
            try:
                c.logout()
            except (imaplib.IMAP4.error, OSError):      # connection already gone on logout: results are in hand, harmless
                pass


# ---------------------------------------------------------------- main flow

TIME_SLACK = 20             # asked time within this many minutes of class start = "this class"
ARRIVE_SPAN = 60            # arrival entries: asked time up to this many minutes after arrival also counts (start time not in calendar)
WINDOW_GAP = 180            # asked day further than this (plus window) from today = read only around that day
MAIL_SCAN = 30              # Gmail: fetch this many recent subjects, pick course-like ones, keep mail_max


def _mins(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def _at_class(o: dict, asked: int) -> bool:
    """Is the asked time this class: start +/- TIME_SLACK; arrival entries only know arrival time, so TIME_SLACK before to
    ARRIVE_SPAN after arrival counts."""
    if not o["time"]:
        return False                  # all-day entries have no time (find only uses timed entries for time_match)
    t = _mins(o["time"])
    return t - TIME_SLACK <= asked <= t + (ARRIVE_SPAN if o.get("arrive") else TIME_SLACK)


def find(question: str, *, read: ReadEvents, today: date, when=None, conf: Conf | None = None,
         mycity: MyCity | None = None, mail: MailSearch | None = None, now: datetime | None = None,
         owner: bool = False, keep: Callable[[list[dict]], list[dict]] | None = None) -> dict:
    """keep: extra filter on courses from the MyCity snapshot (read-only family tier; the calendar read is already filtered).
    question: original question or course name; when: capability param date (overrides any day in the question); now: for
    "next occurrence" (asked in the evening, that morning's class does not count); owner: Gmail is searched only when the owner
    asks. A raising read = calendar unreadable, re-raised as-is (failed read)."""
    c = conf or load()
    q = parse_question(question, c)
    if not q.terms and not q.generic and not q.community:
        words = re.sub(r"[\s,,。??!!]+", " ", question or "").strip()
        if not words or len(words) > 20:
            raise BeforeEffectError("query must name a course (e.g. 滑冰 / ballet / 钢琴 / 社区课) or be the original question containing one")
        q = Question(q.text, (), (words,), words if words.endswith("课") else words + "课", False, q.school, False, True)
    if q.school:                        # school classes ("EXS swimming", school music class) must not be answered from family-calendar courses
        raise BeforeEffectError("this is a school class (mentions school / EXS / K2 ...): use school.routine for the timetable; calendar.course_find covers extracurricular courses only")
    sp = resolve_when(when, today) if when else ask_span(question, today)
    lo = min(today, sp[0] if sp else today) - timedelta(days=c.days_back)
    hi = max(today, sp[1] if sp else today) + timedelta(days=c.days_ahead)
    if sp and (hi - lo).days > c.days_back + c.days_ahead + WINDOW_GAP:     # a day more than a year away: read only around it, never expand everything in between
        lo, hi = sp[0] - timedelta(days=c.days_back), sp[1] + timedelta(days=c.days_ahead)
    evs = [e for e in read(lo, hi) if matches(e, q)]
    # Source names are user-facing in the reply (Chinese by design).
    sources = [{"name": "家庭日历", "range": f"{lo.isoformat()}~{hi.isoformat()}", "status": "ok", "hits": len(evs)}]
    snap = (mycity or (lambda: load_mycity(c.mycity_state)))()
    myr = _myr_events(snap, q) if snap.get("status") == "ok" else []
    if keep:
        myr = keep(myr)
    cal_uids = {str(e.get("uid") or "") for e in evs}
    extra = [e for e in myr if e["uid"] not in cal_uids and lo <= (_d(e) or lo) <= hi]
    sources.append({"name": "MyCity 报名", "status": snap.get("status", "none"), "as_of": snap.get("as_of", ""),
                    "hits": len({e["uid"] for e in myr}), "not_in_calendar": len({e["uid"] for e in extra})})
    series = group_series(evs + extra, today=today, span=(sp[0], sp[1]) if sp else None, lo=lo, hi=hi, now=now)
    mail_res = None
    if series:
        sources.append({"name": "邮件(Gmail)", "status": "not_needed"})
    elif not owner:                    # Gmail is the owner's mailbox: like gmail.read_thread, search only when the owner asks
        sources.append({"name": "邮件(Gmail)", "status": "owner_only", "hits": 0})
    elif not (mail_terms := [n for g in q.groups for n in g.names]):
        # Search only course names registered in course_find.toml: an arbitrary model-supplied term ("tax class") must not
        # become a keyword over the owner's whole mailbox
        sources.append({"name": "邮件(Gmail)", "status": "unregistered", "hits": 0})
    else:
        mail_res = (mail or (lambda t, d: gmail_search(t, d, limit=MAIL_SCAN)))(mail_terms, c.mail_days)
        sources.append({"name": "邮件(Gmail)", "status": mail_res.get("status", ""), "days": c.mail_days,
                        "hits": len(mail_res.get("hits") or []), "why": mail_res.get("why", "")})
    res = {"ok": True, "extracurricular": True, "query": question, "label": q.label, "terms": list(q.terms),
           "today": today.isoformat(), "found": bool(series), "series": series, "sources": sources,
           "searched": [_source_line(s) for s in sources if s["status"] != "not_needed"]}
    if sp:
        on = [o for s in series for o in s["on_span"]]
        at = ask_time(question)
        res.update(date=sp[0].isoformat(), date_end=sp[1].isoformat(), date_label=sp[2],
                   has_class=bool(on) if series else None, asked_time=at)
        timed = [o for o in on if o["time"]]
        if at and timed:               # "anything Sunday 12:45?": a class that day at another time must be said; all-day entries skip the time check
            res["time_match"] = any(_at_class(o, _mins(at)) for o in timed)
    if mail_res and mail_res.get("hits"):
        # Course-like mail = subject contains the course name and is not a bulk mailing (body-only mentions and promo mail are noise).
        # Other mail is only counted, never surfaced with subject / sender: when asked in a group chat, unrelated subjects would leak.
        hits = mail_res["hits"]
        rel = [m for m in hits if not m.get("bulk") and any(_hit(str(m.get("subject") or ""), t) for t in mail_terms)]
        res["mail_hits"] = [{"date": m.get("date", ""), "subject": m.get("subject", ""), "from": m.get("from", "")} for m in rel[:c.mail_max]]
        res["mail_other"] = len(hits) - len(rel)
    hint = answer_hint(res)
    res["series_total"] = len(series)
    res["series"] = series[:SERIES_OUT]       # wide windows can hit many series and the gateway truncates receipts: conclusion first, keep only the first few series
    res = {"answer_hint": hint, "instruction": INSTRUCTION, **res}
    return res


def _source_line(s: dict) -> str:
    # Source-status phrases below are user-facing (Chinese by design).
    st = {"ok": "查了", "none": "没有快照", "unreadable": "没读成", "skipped": "没搜", "owner_only": "只有 Alex 问时才搜",
          "unregistered": "没登记的课名不搜"}.get(s["status"], s["status"])
    return f"{s['name']}{(' ' + s['range']) if s.get('range') else ''}:{st},命中 {s.get('hits', 0)}"


# Model instruction for a Chinese reply to the family (Chinese by design).
INSTRUCTION = ("这是课外课(滑冰 / 芭蕾 / 钢琴 / 社区课这类,不是 EXS 学校课):⛔ 不要拿学校校历 / Klasso / EXS / K2 课表判它。"
               "按 answer_hint 回答(带「据家庭日历」这类来源);found=true 时 ⛔ 不许说不确定、⛔ 不许让家人告诉你周几;"
               "found=false 时如实说查过 sources 里这些地方都没有。")


def _span_text(res: dict) -> str:
    lab, d0, d1 = res["date_label"], res["date"], res["date_end"]
    dd = date.fromisoformat(d0)
    when = f"{dd.month}月{dd.day}日 周{WD[dd.isoweekday() - 1]}" if d0 == d1 else f"{d0}~{d1}"
    return when if lab in (d0, f"{dd.month}月{dd.day}日") else f"{lab}({when})"


def _occ_text(o: dict) -> str:
    return f"{o['date']}({o['weekday']}){o['time'] or '全天'}" + (" 到场" if o.get("arrive") and o["time"] else "")


def _where(o: dict | None) -> str:
    return f",在 {o['location']}" if o and o.get("location") else ""


def _rule(s: dict) -> str:
    """Weekly series read "每周日 12:45–13:15" (every Sunday); single / irregular ones are never described as weekly."""
    t = f" {s['time']}" if s["time"] else ""
    if s["count"] == 1:
        return "只有这一次"
    every = s.get("every_weeks", 1 if s["weekly"] else 0)
    if every == 1:
        return "每" + "、".join(s["weekdays"]) + t
    if every == 2:
        return "隔周" + "、".join(w.removeprefix("周") for w in s["weekdays"]) + t
    return f"不定期,共 {s['count']} 次({'、'.join(s['weekdays'])}{t})"


def _series_text(s: dict, res: dict) -> str:
    """One sentence per series: not started -> start date; ended -> end date; ongoing -> previous / next. The location is
    taken from the occurrence mentioned (so a venue change mid-series is not misattributed)."""
    src = "" if s["source"] == "家庭日历" else f"(据{s['source']},还没进家庭日历)"
    later = "(之后可能还有)" if s["maybe_later"] else ""
    d0 = res.get("date") or res["today"]
    d1 = res.get("date_end") or d0
    if s["first"] > d1:
        if s["count"] == 1:
            once = "查到的范围里只有这一次,之后可能还有" if s["maybe_later"] else "只有这一次"      # near the window edge: never assert there is only one
            return f"「{s['title']}」{_occ_text(s['first_occ'])}{_where(s['first_occ'])},{once}{src}"
        return f"「{s['title']}」{_occ_text(s['first_occ'])} 才开始,{_rule(s)},到 {s['last']}{later}{_where(s['first_occ'])}{src}"
    if s["last"] < d0:
        if s["count"] == 1:
            once = "查到的范围里只有这一次,之前可能还有" if s["maybe_earlier"] else "有过一次"
            return f"「{s['title']}」只在 {_occ_text(s['last_occ'])} {once}{_where(s['last_occ'])}{src}"
        return f"「{s['title']}」已在 {s['last']} 结束({s['first']} 起,{_rule(s)}){_where(s['last_occ'])}{src}"
    near = [x for x in (f"上一次 {_occ_text(s['prev'])}" if s["prev"] else "", f"下一次 {_occ_text(s['next'])}" if s["next"] else "") if x]
    return (f"「{s['title']}」{_rule(s)}({s['first']}~{s['last']}{later}){_where(s['next'] or s['prev'])}"
            + (f";{','.join(near)}" if near else "") + src)


def _cite(srcs) -> str:
    """Source citation at the end: "据家庭日历" (per family calendar) only when all is from the family calendar; MyCity snapshot use is named too."""
    names = list(dict.fromkeys(srcs)) or ["家庭日历"]
    return "(据" + "、".join(names) + ")"


def _myr_text(res: dict) -> str:
    myr = next(s for s in res["sources"] if s["name"] == "MyCity 报名")
    return {"ok": f"快照{('(' + myr['as_of'] + ')') if myr.get('as_of') else ''}里没有", "none": "本机还没有报名快照",
            "unreadable": "快照读不了"}.get(myr["status"], myr["status"])


def _sources_text(res: dict) -> str:
    cal = next(s for s in res["sources"] if s["name"] == "家庭日历")
    mail = next((s for s in res["sources"] if s["name"].startswith("邮件")), {})
    myr_t = _myr_text(res)
    mail_t = {"ok": f"近 {mail.get('days')} 天" + ("搜了" if mail.get("hits") else "没搜到"), "skipped": "没有英文课名可搜,没搜",
              "unreadable": "没读成", "owner_only": "Alex 的邮箱只在他问时搜,这次没搜",
              "unregistered": "只拿登记过的课名搜,这门没登记,没搜"}.get(mail.get("status", ""), "没搜")
    return (f"家庭日历 {cal['range']}(没有含「{' / '.join(res['terms'][:4])}」的安排)、MyCity 报名({myr_t})、邮件({mail_t})")


def answer_hint(res: dict) -> str:
    """Code-built answer (the model follows it; if the outbound gate rejects twice, the bot sends this directly)."""
    label = res.get("label") or "这门课"
    series = res.get("series") or []
    span = _span_text(res) if res.get("date") else ""
    if not series:
        sub = res.get("mail_hits") or []          # only course-named, non-bulk subjects; others are just counted (subjects must not reach group chats)
        if sub:
            m = sub[0]
            cal = next(s for s in res["sources"] if s["name"] == "家庭日历")
            return (f"家庭日历({cal['range']})里没有{label}、MyCity 报名({_myr_text(res)});邮件里有相关的:{m['date'][:16]}「{m['subject']}」"
                    f"(发件 {m['from']}),没进日历,具体哪天上要看那封信。")
        other = res.get("mail_other") or 0
        body = f";邮件里有 {other} 封提到,但都不像这门课的报名 / 上课信" if other else ""
        return (f"不确定 Mia {span}有没有{label}:查了{_sources_text(res)},都没找到这门课的安排{body}。"
                "要是报了,告诉我在哪报的,我加进日历。")
    shown = series[:SERIES_MAX]
    if span:
        on = [(s, o) for s in series for o in s["on_span"]]
        if res.get("asked_time"):      # put time-matching occurrences first so the only match is never cut
            at = _mins(res["asked_time"])
            on.sort(key=lambda so: not (so[1]["time"] and _at_class(so[1], at)))
        on = on[:SERIES_MAX]
        if on:
            occ = ";".join(f"{_occ_text(o)}「{s['title']}」{_where(o)}" for s, o in on)
            head = (f"有:{span}有{label},不过不是 {res['asked_time']},是 " if res.get("time_match") is False else f"有:{span}有{label}——")
            return head + occ + _cite(o["source"] for _, o in on) + "。"
        return f"{span}没有{label}:" + ";".join(_series_text(s, res) for s in shown) + _cite(s["source"] for s in shown) + "。"
    return ";".join(_series_text(s, res) for s in shown) + _cite(s["source"] for s in shown) + "。"


# ---------------------------------------------------------------- outbound gate / context block for the bot

# Reply-checking patterns over the model's Chinese reply (Chinese by design).
ASK_FAMILY = re.compile(r"(告诉我|跟我说|你知道|麻烦).{0,12}(周几|星期几|哪天|几点|固定)|是周几|固定(在)?周几|哪天上")
UNSURE = re.compile(r"不确定|还没查清|没查清|可能没有|不清楚|拿不准")      # do not add "没找到" (not found): "none found this Sunday, starts Jan 10" is a correct answer
NO_CLASS = re.compile(r"没有[^,，。;；!！]{0,10}课|没课|不用上|不上课|停课")
YES = re.compile(r"\s*(有[的,，:：!！。]|有$|对[,，。!！]|是的)")
NOT_THEN = re.compile(r"不是|没有|没课|不在")


def _date_forms(iso: str) -> tuple[str, ...]:
    d = date.fromisoformat(iso)
    return (iso, f"{d.month}月{d.day}", f"{d.month:02d}-{d.day:02d}", f"{d.month}-{d.day}", f"{d.month}/{d.day}")


DATE_IN = re.compile(r"(?<!\d)(?:\d{4}-(\d{1,2})-(\d{1,2})|(\d{1,2})月(\d{1,2}))")


def _wrong_date(reply: str, dates: list[str]) -> bool:
    """The reply names dates but none of them is one of the found occurrences (no date at all is fine: the asked day is implied)."""
    said = {(int(m.group(1) or m.group(3)), int(m.group(2) or m.group(4))) for m in DATE_IN.finditer(reply)}
    want = {(date.fromisoformat(d).month, date.fromisoformat(d).day) for d in dates}
    return bool(said) and not (said & want)


def check_reply(reply: str, res: dict) -> str:
    """-> "" pass / ask_family: asks the family for the weekday despite a hit / unsure: says "not sure" despite a hit /
    missed: omits the key date or time / no_sources: on a miss, does not say where it looked."""
    r = reply or ""
    if not res.get("found"):
        return "" if "日历" in r else "no_sources"
    if ASK_FAMILY.search(r):
        return "ask_family"
    if UNSURE.search(r):
        return "unsure"
    s0 = (res.get("series") or [{}])[0]
    if res.get("has_class"):
        if _wrong_date(r, [o["date"] for s in res.get("series") or [] for o in s["on_span"]]):
            return "missed"              # found Jan 17, but the reply says Jan 24
        o = s0["on_span"][0] if s0.get("on_span") else None
        if res.get("time_match") is False:
            # a class that day at another time: "none at 12:45, that day it is 10:00" is right; it must give the actual time and
            # never affirm the asked time without negation
            at = res.get("asked_time") or ""
            if o is not None and o["time"] and o["time"] not in r:
                return "missed"
            return "contradict" if at in r and not NOT_THEN.search(r) else ""
        if NO_CLASS.search(r):           # "no class this Sunday, usually 12:45" is still the wrong answer even with a time
            return "contradict"
        return "" if (o is None or o["time"] in r) else "missed"
    if res.get("has_class") is False and YES.match(r):
        return "contradict"
    key = s0.get("first") if s0.get("first", "") > (res.get("date_end") or res["today"]) else (s0.get("next") or {}).get("date") or s0.get("last")
    return "" if key and any(f in r for f in _date_forms(key)) else "missed"


RETRY = {
    # Retry hints for the model (it must answer the family in Chinese; Chinese by design).
    "ask_family": "家庭日历里已经查到这门课了(见【课外课】块),⛔ 不要让家人告诉你周几;按查到的系列直接回答。",
    "unsure": "家庭日历里已经查到这门课了(见【课外课】块),⛔ 不要说不确定;按查到的系列回答起止和下一次上课时间。",
    "missed": "回答漏了关键日期 / 钟点:按【课外课】块的 answer_hint 回答(这次有没有、哪天开始 / 下一次几点、在哪)。",
    "contradict": "回答和家庭日历查到的相反(那天有 / 没有这门课):按【课外课】块的 answer_hint 回答。",
    "no_sources": "没查到这门课时要说清查过哪些地方(家庭日历的日期范围、MyCity 报名、邮件),见【课外课】块。",
}


def prompt_block(res: dict) -> str:
    src = ";".join(f"{s['name']}:{s['status']}" + (f" {s['range']}" if s.get("range") else "") + (f" 命中 {s['hits']}" if "hits" in s else "")
                   for s in res.get("sources") or [])
    return f"【课外课(代码已查,不是学校课)】{res['answer_hint']}\n查过:{src}\n{res['instruction']}"


# ---------------------------------------------------------------- capability calendar.course_find

def read_family(ctx) -> ReadEvents:
    from . import calendar as CAL
    tz = home_tz()
    return lambda lo, hi: CAL.read_range(ctx, datetime.combine(lo, time.min, tzinfo=tz),
                                         datetime.combine(hi + timedelta(days=1), time.min, tzinfo=tz), "family")


OWNER_ACTOR = "alex"       # Gmail is the owner's mailbox: same owner-only rule as gmail.read_thread


def find_for(query: str, when, ctx, **kw) -> dict:
    now = ctx.now().astimezone(home_tz())
    kw.setdefault("owner", getattr(ctx, "actor", None) == OWNER_ACTOR)
    kw.setdefault("keep", lambda evs: readonly.visible_events(ctx, evs))
    return find(query, read=read_family(ctx), today=now.date(), when=when, now=now, **kw)


def course_find(params: dict, ctx) -> dict:
    """Handler for the calendar.course_find capability."""
    q = str(params.get("query") or "").strip()
    if not q:
        raise BeforeEffectError("query is required: a course name (滑冰 / ballet / 钢琴 / 社区课) or the original question containing one")
    return find_for(q, params.get("date"), ctx)
