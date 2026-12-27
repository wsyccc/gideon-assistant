# -*- coding: utf-8 -*-
"""Before writing to the family calendar, recognise "the calendar already has this same event".
Feature card `docs/features/calendar-same.md`, design note `docs/design/calendar-same.md`.

Design decision: never add a duplicate and never re-announce something already on the calendar. If the same event exists,
compare field by field (date, start / end, location, things to bring / do): identical -> stay silent and change nothing;
different -> the new information wins and the existing event is updated (calendar.update_event, read back, no new event),
with a note saying what changed and which message it came from; unsure whether it is the same event -> touch nothing,
report once.

Decided entirely in code (no model call); see the design note for the exact rules:
- Candidates = family-calendar events on the same day, minus school-day time blocks (`gideon-schoolday-*`).
- Same event (strong): a UID this path created itself; similar titles (after removing the place name); two or more
  distinguishing tokens in common; one token plus matching location / start time; or location plus start time. When the
  location matches, words from the location no longer count as tokens (two events at one venue are not merged by name).
  All-day entries synced from the school calendar match only on activity concepts (trip / concert ..., Chinese and English
  synonyms), and every activity of the new item must appear in that entry. One shared token only / location only = unsure (hold).
- Compares start / end time, location and things to bring / do; when the original text (source_text) is given, time and
  location only count if written there (values the model filled in never modify the calendar).
- Never modifies school-calendar-synced entries (counted as existing, silent); a differing occurrence of a recurring series
  -> hold; updates carry require_single, so a series whose expanded instance lacks recurrence_id is refused by the capability.
- Nothing that day → also look NEARBY_DAYS days either side (`moved_from`): the same event moved to another date → hold and report once, never add another.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta

from . import calendar_reconcile as RC
from .connectors import calendar_write as CW
from .timeutil import home_tz

SCHOOLDAY_PREFIX = "gideon-schoolday-"                                       # school-day time block (school-day card): not an "event"
MANAGED_PREFIXES = ("gideon-school-activity-", "gideon-school-familyday-")   # all-day entries owned by school-calendar sync: count as existing, never modified

_WORD = re.compile(r"[a-z][a-z0-9]{2,}|[一-鿿]{2,}")
# Non-distinguishing words: child / school names / notice boilerplate / calendar names.
# Chinese entries are matched against Chinese family text (Chinese by design).
STOP = {
    "mia", "the", "and", "with", "for", "from", "your", "our", "her", "his", "will", "day", "days", "today", "tomorrow",
    "school", "class", "kindergarten", "grade", "exs", "examplecity", "christian", "elementary", "secondary", "student",
    "parent", "reminder", "notice", "event", "please", "remind", "update", "klasso", "gmail", "email", "mail",
    "学校", "班级", "孩子", "家长", "活动", "提醒", "通知", "参加", "安排", "一起", "今天", "明天", "老师", "同学", "全班",
    "家庭", "日历", "加入", "建议", "记得", "需要", "学生", "幼儿", "全天",
}
# Address words that do not identify a place: street suffixes / city / province / country (ignored in titles too)
LOC_STOP = {
    "ave", "avenue", "road", "street", "way", "drive", "blvd", "boulevard", "unit", "suite", "highway", "hwy", "place",
    "canada", "riverton", "maplewood", "lakeside", "hillcrest", "harbor", "north", "south", "east", "west",
}
# Chinese/English concept synonyms (Chinese title vs English calendar entry); school / family activities only, kept small
CONCEPTS = {
    "trip": ("trip", "fieldtrip", "excursion", "outing", "出行", "研学", "参观", "郊游", "远足", "考察", "外出"),
    "museum": ("museum", "博物", "物馆"),
    "concert": ("concert", "recital", "音乐", "乐会", "演出", "汇演"),
    "christmas": ("christmas", "xmas", "圣诞"),
    "swim": ("swim", "swimming", "游泳"),
    "library": ("library", "图书"),
    "photo": ("photo", "picture", "拍照", "照相", "合影"),
    "sports": ("sports", "运动"),
    "pajama": ("pajama", "pyjama", "睡衣"),
    "conference": ("conference", "家长会", "面谈"),
}
#: "What you do" concepts (the only match for school-calendar all-day entries); museum / library are places and
#: christmas is a theme, so they are not enough to call two items the same
ACTIVITY = {"trip", "concert", "swim", "photo", "sports", "pajama", "conference"}
_CONCEPT_OF = {w: k for k, ws in CONCEPTS.items() for w in ws}
_CN_LONG = [w for w in _CONCEPT_OF if len(w) > 2 and "一" <= w[0] <= "鿿"]
_CAL_NAME = re.compile(r"家庭出行日历|家庭日历|出行日历|日历|calendar", re.I)
_FOOTER = "(由 Gideon 创建)"
# Negation phrases (Chinese patterns match family text): only explicit forms like "no need / do not / don't bring / not ...";
# never bare single characters (they appear inside non-negating words). "Don't forget" is a reminder, not a negation.
_NEG = re.compile(r"不(?:用|要(?!忘)|需|必|能|得|可|带|准|许|穿|拿)|无需|无须|请勿|勿|禁止|免带|别(?:带|拿|穿|交|让|给)"
                  r"|\bno\b|\bnot\b(?!\s+forget)|n't(?!\s+forget)|\bnever\b|\bwithout\b", re.I)
# Full-width punctuation is always written as \uFF.. escapes (editors / IMEs silently turn it into half-width)
_SEP = ";；。\n"                                    # clause separators: half/full-width semicolon, full stop, newline
_COLON = ":："
_COMMA = ",，"


def _stem(w: str) -> str:
    return w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w


def _cjk(w: str) -> bool:
    return "一" <= w[0] <= "鿿"


def tokens(text: str) -> set[str]:
    """Distinguishing tokens: English words of >=3 letters (plural s stripped), Chinese 2-char shingles; concept words become
    "概念:x" ("concept:x", internal tag); STOP and LOC_STOP removed."""
    out: set[str] = set()
    for w in _WORD.findall(_CAL_NAME.sub(" ", str(text or "")).lower()):
        # English: look up concepts before stripping the plural ("christmas" / "sports" would break otherwise)
        parts = [w[i:i + 2] for i in range(len(w) - 1)] + [c for c in _CN_LONG if c in w] if _cjk(w) else \
            [w if w in _CONCEPT_OF else _stem(w)]
        for p in parts:
            if p in STOP or p in LOC_STOP:
                continue
            out.add(f"概念:{_CONCEPT_OF[p]}" if p in _CONCEPT_OF else p)
    return out


def concepts(text: str) -> set[str]:
    return {t[3:] for t in tokens(text) if t.startswith("概念:")}


def _norm(s: str) -> str:
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def place(loc: str) -> str:
    """Place name of an address = the part before the first comma (normalised); too short (<5) does not count (e.g. "EXS")."""
    p = _norm(re.split(f"[{_COMMA}]", str(loc or ""), maxsplit=1)[0])
    return p if len(p) >= 5 and not p.isdigit() else ""


def _house_numbers(loc: str) -> list[str]:
    return re.findall(r"\d+", re.split(f"[{_COMMA}]", str(loc or ""), maxsplit=1)[0])


def same_place(a: str, b: str) -> bool:
    """Two addresses name the same place: one place name contains the other, or two or more place tokens match;
    both have house numbers that differ = different places (123 / 125 Maple Grove Road)."""
    na, nb = _house_numbers(a), _house_numbers(b)
    if na and nb and na != nb:
        return False
    pa, pb = place(a), place(b)
    if pa and pb and (pa in _norm(b) or pb in _norm(a)):
        return True
    return len(tokens(a) & tokens(b)) >= 2


def title_like(a: str, b: str, places=()) -> bool:
    """Titles are similar (place names removed first, so two different events at "Maplewood Village Museum" are not merged by
    venue): containment needs >=6 chars (short words do not count), or similarity ratio >=0.75."""
    x, y = _norm(a), _norm(b)
    for p in places:
        if p:
            x, y = x.replace(p, ""), y.replace(p, "")
    if len(x) < 2 or len(y) < 2:
        return False
    if x == y or (min(len(x), len(y)) >= 6 and (x in y or y in x)):
        return True
    return difflib.SequenceMatcher(None, x, y).ratio() >= 0.75


# ---------------------------------------------------------------- the incoming item

@dataclass(frozen=True)
class Want:
    title: str
    day: date
    start: str = ""          # HH:MM; "" = not given / all day
    end: str = ""
    location: str = ""
    notes: str = ""          # things to bring / do (model summary)
    source: str = ""         # originating message, shown in the calendar note / push line, e.g. "Gmail 12-01《Field trip reminder》" (must be stable: part of request_id)
    uid: str = ""            # UID this path would create (gideon-<request_id>): present in the calendar = we wrote it

    @classmethod
    def of(cls, params: dict, *, source: str = "", uid: str = "") -> "Want":
        """calendar.create_event params (the shape of gmail-watch's val) -> Want."""
        d = params["date"]
        return cls(title=str(params.get("title") or ""), day=d if isinstance(d, date) else date.fromisoformat(str(d)),
                   start=hm_of(params.get("start")), end=hm_of(params.get("end")),
                   location=str(params.get("location") or ""), notes=strip_auto(str(params.get("notes") or "")),
                   source=source, uid=uid)


def hm_of(v) -> str:
    """Normalise a clock time to HH:MM (the capability accepts 9:00 / 09:00 / 09:00:00; slicing 5 chars would make 9:00 != 09:00);
    unrecognised -> ""."""
    if isinstance(v, time):
        return v.strftime("%H:%M")
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*", str(v or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return ""
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def local_hm(at) -> str:
    """The "@ time" in a duplicate refusal (UTC or with a TZID offset) -> HH:MM in the home timezone; all-day / unrecognised -> ""."""
    try:
        x = datetime.fromisoformat(str(at or ""))
    except ValueError:
        return ""
    if len(str(at)) <= 10:
        return ""
    return (x.astimezone(home_tz()) if x.tzinfo else x).strftime("%H:%M")


_AUTO_TAIL = re.compile(  # matches the Chinese "(from ...)" source tail Gideon appends to notes
    r"\s*[(（]来自[^()（）]*[)）]\s*$")


def strip_auto(notes: str) -> str:
    """A source tail like "(from email, added by Gideon)" is not a thing to bring / do."""
    return _AUTO_TAIL.sub("", notes).strip()


# ---------------------------------------------------------------- a calendar item (calendar.events result)

def ev_day(e: dict) -> str:
    return str(e.get("start") or "")[:10]


def ev_hm(e: dict, key: str = "start") -> str:
    """Start / end clock time (offset as given, same convention as calendar.events); all-day -> ""."""
    v = str(e.get(key) or "")
    return v[11:16] if len(v) > 10 and not e.get("all_day") else ""


def managed(e: dict) -> bool:
    return str(e.get("uid") or "").startswith(MANAGED_PREFIXES)


def recurring(e: dict) -> bool:
    """Has recurrence_id = one occurrence of a recurring series. Expanded instances sometimes lack it -> writes also carry
    require_single so the capability refuses based on the resource RRULE."""
    return bool(e.get("recurrence_id"))


def ev_notes(e: dict) -> str:
    """Note body (without the Chinese "schedule:" line and the "created by Gideon" footer)."""
    lines = str(e.get("description") or "").split("\n")
    return "\n".join(ln for ln in lines if not ln.startswith("安排：") and ln.strip() != _FOOTER).strip()


def when(e: dict) -> str:
    hm, end = ev_hm(e), ev_hm(e, "end")
    return f"{hm}{('-' + end) if end else ''}" if hm else "全天"


# ---------------------------------------------------------------- identity + field-by-field comparison

@dataclass(frozen=True)
class Diff:
    field: str               # start | end | location | notes
    old: str
    new: str


# Field labels and the strings below go into family-facing calendar notes / push lines (Chinese by design).
LABEL = {"start": "开始", "end": "结束", "location": "地点", "notes": "要带 / 要做"}
SUBSTANTIVE = {"start", "end", "location"}       # changes worth a one-line message; only adding bring / do items = silent update


def diff_text(diffs) -> str:
    return ";".join(f"{LABEL[d.field]} {d.old or '(无)'} → {d.new}" for d in diffs if d.field in SUBSTANTIVE) or "补了要带 / 要做"


@dataclass
class Match:
    kind: str                            # none | same | update | hold
    event: dict | None = None
    diffs: tuple[Diff, ...] = ()
    why: str = ""                        # why it was judged the same / why held (plain language, Chinese)
    strong: bool = False                 # judged the same event (a hold can be strong too: two candidates / recurring)
    targets: dict = field(default_factory=dict)   # every target value this message asks for (`wanted`), whether or not it differs this time


def _identity(w: Want, e: dict) -> tuple[int, str, bool]:
    """-> (score, reason, strong). score 0 = not alike; score > 0 with strong=False = unsure."""
    if w.uid and str(e.get("uid") or "") == w.uid:
        return 1000, "这一路之前自己建的", True
    e_loc = str(e.get("location") or "")
    w_text, e_text = f"{w.title} {w.location}", f"{e.get('summary') or ''} {e_loc}"
    if managed(e):                                   # school-calendar entry: title is the calendar text; match on activity concepts only, all of ours must be in it
        mine, theirs = concepts(w_text) & ACTIVITY, concepts(e_text) & ACTIVITY
        return (1, "学校校历里同一天的活动", True) if e.get("all_day") and mine and mine <= theirs else (0, "", False)
    pw, pe = place(w.location), place(e_loc)
    at_place = bool((pw and pw in _norm(e_text)) or (pe and pe in _norm(w_text)))
    # Both sides name a location and they differ: two trips on one day (Discovery Hall / Riverton Aquarium) are not merged
    # because both say "Field Trip"; only a title match with place names kept (same event, new venue) counts, else at most unsure
    elsewhere = bool(w.location and e_loc and not at_place and not same_place(w.location, e_loc))
    common = tokens(w_text) & tokens(e_text)
    if at_place:                                     # location already counted: its words are no longer tokens (two events at one venue)
        common -= tokens(w.location) | tokens(e_loc)
    kw = len(common)
    same_start = bool(w.start and ev_hm(e) == w.start)
    title = title_like(w.title, str(e.get("summary") or ""), () if elsewhere else (pw, pe))
    why = "、".join(x for x in ("标题" if title else "", "地点" if at_place else "",
                               (f"{kw} 个词" if kw > 1 else "一个词") if kw else "", "开始时间" if same_start else "") if x)
    strong = title or kw >= 2 or (kw >= 1 and (at_place or same_start)) or (at_place and same_start)
    if elsewhere:
        strong = title
        why = f"{why}(地点不一样)" if why else ""
    if not (strong or kw or at_place):
        return 0, "", False
    return 10 * title + 6 * at_place + 3 * same_start + kw + 2, why, strong


_AMPM = r"\s*(a\.?\s?m\.?|p\.?\s?m\.?)?"
# Chinese AM / PM words (parse family text; Chinese by design)
_CN_AM, _CN_PM = ("上午", "早上", "早晨", "凌晨"), ("下午", "晚上", "傍晚", "中午")


def time_in_text(hm: str, text: str) -> bool:
    """Clock time HH:MM is written in the source text (9:30 / 09:30 / 9.30 / 2:30 pm / 9 am / Chinese "9 o'clock" / "half past 9"
    / "9:30" forms). If AM/PM is stated it must agree: "2:30 am" is no evidence for 14:30, Chinese "9 AM" is not 21:00."""
    try:
        h, m = int(hm[:2]), int(hm[3:5])
    except ValueError:
        return False
    t = str(text or "").lower()
    pats = [rf"(?<![\d:.])0?(?P<h>\d{{1,2}})\s*[:.{_COLON[1]}]\s*{m:02d}(?!\d){_AMPM}"]
    if m == 0:
        pats.append(rf"(?<![\d:.])(?P<h>\d{{1,2}})\s*(?:(a\.?\s?m\.?|p\.?\s?m\.?)|o'?clock|点(?!\s*\d)(?!半))")
    if m == 30:
        pats.append(rf"(?<![\d:.])(?P<h>\d{{1,2}})\s*点半()")
    pats.append(rf"(?<![\d:.])(?P<h>\d{{1,2}})\s*点\s*{m}\s*分()")
    for pat in pats:
        for x in re.finditer(pat, t):
            hh = int(x.group("h"))
            suffix = (x.group(2) or "").replace(".", "").replace(" ", "")
            before = t[max(0, x.start() - 3):x.start()]
            pm = suffix.startswith("p") or any(c in before for c in _CN_PM)
            am = suffix.startswith("a") or any(c in before for c in _CN_AM)
            if pm or am:
                if hh > 12 or (hh % 12 + (12 if pm else 0)) != h:
                    continue
                return True
            if hh == h or (hh <= 12 and hh % 12 == h % 12 and 12 <= h):      # no AM/PM: accept both 9:30 and 2:30 (pm)
                return True
    return False


def loc_in_text(loc: str, text: str) -> bool:
    """The location is written in the source: its place name (normalised) appears, or every token of it does
    (a single "Village" hit is not enough)."""
    p = place(loc)
    if p and p in _norm(text):
        return True
    need = tokens(loc)
    return bool(need) and need <= tokens(text)


def notes_covered(new: str, old: str) -> bool:
    """The bring / do item is already in the note: contained verbatim, or >=60% of its tokens present with matching negation
    ("Do not bring lunch" != "Bring lunch")."""
    a, b = _norm(new), _norm(old)
    if not a:
        return True
    if bool(_NEG.search(new)) != bool(_NEG.search(old)):      # negation first: "Do not bring lunch" contains "bring lunch" but is not the same
        return False
    if a in b:
        return True
    tn = tokens(new)
    return not tn or len(tn & tokens(old)) >= 0.6 * len(tn)


def wanted(w: Want, source_text: str | None = None) -> dict[str, str]:
    """Target values this message asks for: {start / end / location / notes}. With source_text: time / location count only if written
    there (model-filled times / places never modify the calendar)."""
    said = {"start": w.start and (source_text is None or time_in_text(w.start, source_text)),
            "end": w.end and (source_text is None or time_in_text(w.end, source_text)),
            "location": w.location and (source_text is None or loc_in_text(w.location, source_text)),
            "notes": w.notes}
    return {k: getattr(w, k) for k, ok in said.items() if ok}


def compare(w: Want, e: dict, source_text: str | None = None) -> tuple[Diff, ...]:
    """Compare the new item with the existing one (same date): start / end time (timed events only), location, bring / do."""
    out: list[Diff] = []
    t = wanted(w, source_text)
    if ev_hm(e):
        if "start" in t and w.start != ev_hm(e):
            out.append(Diff("start", ev_hm(e), w.start))
        old_end, start = ev_hm(e, "end"), (out[0].new if out else ev_hm(e))
        if "end" in t and old_end and w.end != old_end and w.end > start:
            out.append(Diff("end", old_end, w.end))
    loc_old = str(e.get("location") or "")
    if "location" in t and not same_place(w.location, loc_old):
        out.append(Diff("location", loc_old, w.location))
    if "notes" in t and not notes_covered(w.notes, ev_notes(e)):
        out.append(Diff("notes", "", w.notes))
    return tuple(out)


def match(w: Want, events, source_text: str | None = None) -> Match:
    """Is this item already on that family-calendar day (events = calendar.events result)?
    none = absent (create); same = present and identical (silent); update = present but different (update it);
    hold = unsure / cannot auto-update (touch nothing, report once)."""
    day = w.day.isoformat()
    scored = []
    for e in events or []:
        if ev_day(e) != day or str(e.get("uid") or "").startswith(SCHOOLDAY_PREFIX):
            continue
        score, why, strong = _identity(w, e)
        if score:
            scored.append((strong, score, why, e))
    if not scored:
        return Match("none")
    strong_ones = sorted((x for x in scored if x[0]), key=lambda x: -x[1])
    if not strong_ones:
        _, _, why, e = max(scored, key=lambda x: x[1])
        return Match("hold", e, why=f"跟这次的「{w.title}」只有{why}对得上,拿不准是不是同一件")
    _, score, why, e = strong_ones[0]
    rivals = [x[3] for x in strong_ones[1:] if x[1] == score and not managed(x[3]) and x[3].get("uid") != e.get("uid")]
    if rivals and not managed(e):
        return Match("hold", e, why=f"这天还有「{rivals[0].get('summary')}」也像这次的「{w.title}」,拿不准是哪条", strong=True)
    if managed(e):
        return Match("same", e, why=why, strong=True)
    diffs = compare(w, e, source_text)
    if not diffs:
        return Match("same", e, why=why, strong=True)
    if recurring(e):
        return Match("hold", e, diffs, why=f"是重复安排的某一次,这次说的不一样({diff_text(diffs)}),不自动改", strong=True)
    return Match("update", e, diffs, why=why, strong=True, targets=wanted(w, source_text))


NEARBY_DAYS = 6                          # search for the same event moved to another date; never 7: same name and place a week apart is a separately booked weekly class


def _same_thing_elsewhere(w: Want, e: dict) -> bool:
    """Is an entry on another day the same event: a UID this path created, or title + location both match. Recurring instances / school-calendar entries / school days don't count."""
    uid = str(e.get("uid") or "")
    if uid.startswith(SCHOOLDAY_PREFIX) or managed(e) or recurring(e):
        return False
    if w.uid and uid == w.uid:
        return True
    loc = str(e.get("location") or "")
    return bool(w.location and loc and same_place(w.location, loc)
                and title_like(w.title, str(e.get("summary") or ""), (place(w.location), place(loc))))


def moved_from(w: Want, lookup) -> Match | None:
    """Look NEARBY_DAYS days either side (nearest first) for the same event → hold (moved date; never add another or move it automatically). A day
    that can't be read is skipped (`lookup_real` returns None right away for a while after a failure, so no day-by-day timeouts)."""
    for off in sorted((x for x in range(-NEARBY_DAYS, NEARBY_DAYS + 1) if x), key=abs):
        day = w.day + timedelta(days=off)
        for e in lookup(day) or []:
            if ev_day(e) == day.isoformat() and _same_thing_elsewhere(w, e):
                return Match("hold", e, why="像是同一件改了日子", strong=True)
    return None


NOTES_APPEND_MAX = 600
REUSED_MARK = "已用于另一个请求"          # executor text when one request_id is reused with different params -> rejected


def update_params(w: Want, m: Match) -> dict:
    """update -> calendar.update_event params for a one-off event (scope=series + require_single; a series is refused by the capability).
    The note gets notes_append "[updated per <source>] what changed" + new bring / do items, appended to the note as it is at
    write time (never overwriting with an earlier read). request_id depends only on what this message wants (`update_rid`), not old
    values: if the outcome was unknown and someone edited the calendar since, a rerun hits the same id and the executor refuses."""
    e, tz = m.event or {}, home_tz()
    p: dict = {"uid": e["uid"], "scope": "series", "require_single": True}
    if e.get("start"):                                  # moved by someone between read and write → the capability refuses before writing
        p["expect_start"] = str(e["start"])
    by = {d.field: d for d in m.diffs}

    def at(hm: str) -> str:
        return datetime.combine(w.day, time.fromisoformat(hm), tzinfo=tz).isoformat()
    if "start" in by:
        p["start"] = at(w.start)
    # When the start changes: send the end if it was verified in the text (even if unchanged, or the capability shifts it by the old duration);
    # otherwise omit it and the duration at write time applies. The value is the one in this message, never the earlier-read end.
    if "end" in by or ("start" in by and m.targets.get("end", "") > w.start):
        p["end"] = at(w.end)
    if "location" in by:
        p["location"] = w.location[:200]
    what = ";".join(f"{LABEL[d.field]} {d.old or '(无)'} → {d.new}" if d.field != "notes" else "补了要带 / 要做" for d in m.diffs)
    p["notes_append"] = "\n".join(x for x in (f"[按{w.source or '新消息'}更新] {what}", w.notes if "notes" in by else "") if x)[:NOTES_APPEND_MAX]
    return p


def update_rid(rid: str, w: Want, m: Match) -> str:
    """request_id for updating an existing event: this message (rid) + which event + all target values it asks for (`Match.targets`); not which of them
    differ this time, and never old values (replaying the message after the user restored one item still hits the same id). Bring / do is
    model-summarized wording, so only "present or not" is recorded; location counts only as the normalized place name (case / punctuation /
    trailing address drift): a rerun with slightly different wording must not mint a new id and write again.
    Receipts from the old algorithm (current differences) need no compatibility: `ensure` had no production caller when it changed."""
    loc = re.split(f"[{_COMMA}]", m.targets.get("location", ""), maxsplit=1)[0]
    target = {**m.targets, "notes": bool(m.targets.get("notes")), "location": _norm(loc)}
    return f"{rid}-upd-{_key((m.event or {}).get('uid'), json.dumps(target, sort_keys=True, ensure_ascii=False))[:10]}"


# ---------------------------------------------------------------- write path (gmail-watch etc.): look up -> compare -> update / create

@dataclass
class Outcome:
    status: str          # same | exists | updated | update_unknown | update_failed | hold | created | create_unknown | create_failed | dry-run
    line: str = ""       # one line for the family (Chinese); "" = silent
    key: str = ""        # "report once" key (same day, same event, same situation); the caller records it
    event: dict | None = None


def _key(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _brief(w: Want) -> str:
    return " ".join(x for x in (w.title, w.day.isoformat(), w.start) if x)


def _first_line(msg: str) -> str:
    return str(msg or "").strip().split("\n", 1)[0][:80]


def ensure(w: Want, create: dict, *, lookup, execute, rid: str, today: date | None = None, source_text: str | None = None) -> Outcome:
    """Look before writing: lookup(day) -> that day's calendar.events | None (unreadable); execute(cap, params, request_id) ->
    (status, message) (a failed message must be the capability's own text: on replay the executor only says "already executed"
    and the original is in the receipt error; `execute_real` handles that).
    Unreadable -> create directly (create_event has its own title duplicate guard); duplicate refusal on the same day =
    exists, silent; on another day / day unclear = unsure, report once; any other failure -> say why (never ask the user to
    "confirm whether to add"). Updates and creates go through the executor with a request_id; read-back lives in the
    capability. `today` is kept for compatibility and unused.
    Which step runs = the calendar reconcile subgraph (`calendar_reconcile`); this only defines what each step does."""
    return RC.run(EnsureJob(w, create, lookup=lookup, execute=execute, rid=rid, source_text=source_text)).out


class EnsureJob(RC.Job):
    """Job for the calendar reconcile subgraph: each method is what one graph step does."""
    def __init__(self, w: Want, create: dict, *, lookup, execute, rid: str, source_text: str | None):
        self.w, self.create, self.lookup, self.execute = w, create, lookup, execute
        self.rid, self.source_text = rid, source_text
        self.evs, self.m, self.out, self.done = None, Match("none"), None, None

    def source(self) -> str:
        """That day's family calendar: unreadable = partial (never modify an existing entry, only create)."""
        self.evs = self.lookup(self.w.day)
        return RC.FULL if self.evs is not None else RC.PARTIAL

    def current(self) -> None:
        if self.evs is not None:
            self.m = match(self.w, self.evs, self.source_text)
            if self.m.kind == "none":
                self.m = moved_from(self.w, self.lookup) or self.m

    def plan(self) -> list:
        w, m = self.w, self.m
        e = m.event or {}
        if m.kind == "same":
            self.out = Outcome("same", "", _key(w.day, e.get("uid"), "same"), e)
        elif m.kind == "hold":
            line = f"日历:家庭出行日历 {ev_day(e) or w.day.isoformat()} 已有「{e.get('summary') or ''}」{when(e)},{m.why},没动"
            if ev_day(e) != w.day.isoformat():                      # moved date: say which day this message means and that nothing was added
                line += f"也没另建(这次说的「{w.title}」是 {w.day.isoformat()},要挪日子请在日历里改)"
            self.out = Outcome("hold", line, _key(w.day, e.get("uid"), "hold"), e)
        elif m.kind == "update":
            return [RC.Step("update", apply=self._update)]
        else:
            return [RC.Step("create", apply=self._create)]
        return []

    def _update(self, step) -> None:
        self.done = self.execute("calendar.update_event", update_params(self.w, self.m), update_rid(self.rid, self.w, self.m))

    def _create(self, step) -> None:
        self.done = self.execute("calendar.create_event", self.create, self.rid)

    def readback(self) -> None:
        """The write capability reads back itself; here (status, message) becomes what to say."""
        st, msg = self.done
        if self.m.kind == "update":
            self.out = _updated(self.w, self.m, st, msg)
        else:
            self.out = _created(self.w, st, msg, self.rid, self.source_text, day_read=self.evs is not None)


def _updated(w: Want, m: Match, st: str, msg: str) -> Outcome:
    """update_event result → Outcome."""
    e = m.event or {}
    name = f"「{e.get('summary') or ''}」{w.day.isoformat()}"
    loud = any(d.field in SUBSTANTIVE for d in m.diffs)
    k = _key(w.day, e.get("uid"), "update", *(f"{d.field}={d.new}" for d in m.diffs))
    if st == "succeeded":
        return Outcome("updated", f"日历:已按{w.source or '新消息'}更新 {name}:{diff_text(m.diffs)}" if loud else "", k, e)
    if st == "dry-run":
        return Outcome("dry-run", f"(dry-run 未改)日历 {name}:{diff_text(m.diffs)}", k, e)
    if st == "unknown":
        return Outcome("update_unknown", f"日历:更新 {name} 结果不明(⛔ 不重跑,去日历看一眼):{diff_text(m.diffs)}", k, e)
    if st == "rejected" and REUSED_MARK in str(msg or ""):         # same message, same change already tried once (unknown outcome / calendar changed since)
        return Outcome("hold", f"日历:{name} 之前按这封信改过 / 试过一次,现在日历又不一样了({diff_text(m.diffs)}),⛔ 不再改,没动",
                       _key(w.day, e.get("uid"), "hold"), e)
    if CW.MOVED_MARK in str(msg or ""):                            # moved by someone after the read: refused by the capability before writing, unchanged
        return Outcome("hold", f"日历:{name} 刚被人挪过,这次说的不一样({diff_text(m.diffs)})也没改,没动",
                       _key(w.day, e.get("uid"), "hold"), e)
    if CW.SINGLE_ONLY_MARK in str(msg or ""):                     # recurring series whose instance lacked recurrence_id: refused by the capability, unchanged
        return Outcome("hold", f"日历:家庭出行日历 {name} 是重复安排,这次说的不一样({diff_text(m.diffs)}),不自动改,没动",
                       _key(w.day, e.get("uid"), "hold"), e)
    return Outcome("update_failed", f"日历:{name} 和这次说的不一样({diff_text(m.diffs)}),没改成:{_first_line(msg)}", k, e)


def _created(w: Want, st: str, msg: str, rid: str, source_text: str | None, *, day_read: bool) -> Outcome:
    """create_event result → Outcome."""
    if st == "succeeded":
        return Outcome("created", f"日历:已写入家庭出行日历 —— {_brief(w)}", _key(w.day, rid, "created"))
    if st == "dry-run":
        return Outcome("dry-run", f"(dry-run 未写)日历:{_brief(w)}", _key(w.day, rid, "dry-run"))
    if st == "unknown":
        return Outcome("create_unknown", f"日历:写入结果不明(⛔ 不重写,去日历看一眼):{_brief(w)}", _key(w.day, rid, "unknown"))
    dups = CW.parse_duplicate_refusal(msg)
    if dups is not None:
        return _refused_duplicate(w, dups, rid, source_text, day_read=day_read)
    return Outcome("create_failed", f"日历:没写进家庭出行日历({_first_line(msg)}):{_brief(w)}", _key(w.day, rid, "failed"))


def _refused_duplicate(w: Want, dups: list[dict], rid: str, source_text: str | None, *, day_read: bool) -> Outcome:
    """Duplicate refusal: hit on that day = exists; only other days / day unclear = unsure, report once.
    day_read = that day was read this round with no same event: the refusal (maybe a replayed old receipt) is not proof it exists, report once."""
    here = [d for d in dups if w.day.isoformat() in d["days"]]
    if here and day_read:
        return Outcome("hold", f"日历:{w.day.isoformat()} 没读到同一件,但写前查重说已有近似的「{here[0]['title']}」"
                               f"(可能是早先那次的旧结果),没建:{_brief(w)}", _key(w.day, rid, "stale-dup"))
    if here:                                                     # a similar entry exists that day = already on the calendar, silent
        h0, at_hm = here[0], local_hm(here[0].get("at"))
        ev = {"uid": h0["uid"], "summary": h0["title"]}
        if w.start and at_hm and at_hm != w.start and (source_text is None or time_in_text(w.start, source_text)):
            return Outcome("hold", f"日历:家庭出行日历 {w.day.isoformat()} 已有「{h0['title']}」{at_hm},这次说的是 {w.start},"
                                   f"日历没读到细节,没改", _key(w.day, h0["uid"], "hold"), ev)
        return Outcome("exists", "", _key(w.day, h0["uid"], "same"), ev)
    if not dups:                                                 # refusal text truncated, day unknown: do not guess, report once
        return Outcome("hold", f"日历:家庭出行日历这几天已有近似「{w.title}」的安排(看不出是哪天),拿不准是不是同一件,没动",
                       _key(w.day, rid, "hold"))
    d0 = dups[0]
    return Outcome("hold", f"日历:家庭出行日历 {d0['days'][0]} 已有近似的「{d0['title']}」(这次说的「{w.title}」是 "
                           f"{w.day.isoformat()}),拿不准是不是同一件改了日子,没动",
                   _key(w.day, d0["uid"], "hold"), {"uid": d0["uid"], "summary": d0["title"]})


# ---------------------------------------------------------------- suggestion-only path (klasso-watch / exs-watch): drop what is already on the calendar

_MONTHS = {m: i for i, ms in enumerate((("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",),
                                        ("jun", "june"), ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"),
                                        ("oct", "october"), ("nov", "november"), ("dec", "december")), 1) for m in ms}
_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
# Chinese date / range patterns parse family text (Chinese by design).
_CN = re.compile(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_EN = re.compile(r"\b(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s*(\d{4}))?", re.I)
_MD = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])")
_HM = re.compile(rf"(?<![\d:])([01]?\d|2[0-3])[:.{_COLON[1]}]([0-5]\d)(?!\d)\s*(a\.?\s?m\.?|p\.?\s?m\.?)?", re.I)
# Date ranges (Chinese "Dec 2 to 5" / Dec 2-5 / 12/2-12/5 / 2026-12-02 to 2026-12-05): several days -> do not guess, keep as is
_DASH = "\\-~\uff5e\u2013\u2014"
_RANGE = re.compile(
    rf"\d\s*[日号]?\s*(?:至|到|[{_DASH}])\s*(?:\d{{4}}\s*年\s*)?(?:\d{{1,2}}\s*月\s*)?\d{{1,2}}\s*[日号]"
    rf"|\b(?:{'|'.join(_MONTHS)})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\s*(?:[{_DASH}]|to|through|thru|until)\s*"
    rf"(?:(?:{'|'.join(_MONTHS)})\.?\s+)?\d{{1,2}}\b"
    rf"|\b\d{{1,2}}\s*[{_DASH}]\s*\d{{1,2}}\s+(?:{'|'.join(_MONTHS)})\b"
    rf"|(?<![\d/])\d{{1,2}}/\d{{1,2}}\s*(?:至|到|[{_DASH}]|to)\s*\d{{1,2}}(?:/\d{{1,2}})?(?![\d/])"
    rf"|\d{{4}}-\d{{1,2}}-\d{{1,2}}\s*(?:至|到|[~\uff5e\u2013\u2014]|to|-)\s*\d{{4}}-\d{{1,2}}-\d{{1,2}}", re.I)
_CLAUSE = re.compile(f"([{_SEP}])")
_WORDY = re.compile(r"[0-9A-Za-z一-鿿]")


def _near(today: date, mo: int, d: int) -> date | None:
    """No year given: pick the year closest to today that is not more than 60 days in the past."""
    best = None
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            x = date(y, mo, d)
        except ValueError:
            continue
        if x >= today - timedelta(days=60) and (best is None or abs((x - today).days) < abs((best - today).days)):
            best = x
    return best


def days_in(text: str, today: date) -> list[date]:
    """Dates written in a sentence (2026-12-02 / Chinese "12月2日" / Dec 2 / 12/2)."""
    out: list[date] = []

    def add(y, mo, d):
        try:
            x = date(int(y), int(mo), int(d)) if y else _near(today, int(mo), int(d))
        except ValueError:
            x = None
        if x and x not in out:
            out.append(x)
    t = str(text or "")
    for m in _ISO.finditer(t):
        add(*m.groups())
    t = _ISO.sub(" ", t)
    for m in _CN.finditer(t):
        add(m.group(1), m.group(2), m.group(3))
    for m in _EN.finditer(t):
        add(m.group(3), _MONTHS[m.group(1).lower()], m.group(2))
    for m in _MD.finditer(_CN.sub(" ", t)):
        add(None, m.group(1), m.group(2))
    return out


def times_in(text: str) -> list[str]:
    """Clock times in a sentence (HH:MM); stated AM/PM is applied (Chinese "afternoon 2:30" / "2:30 pm" = 14:30); otherwise as written."""
    t, out = str(text or ""), []
    for m in _HM.finditer(t):
        h, suf = int(m.group(1)), (m.group(3) or "").lower().replace(".", "").replace(" ", "")
        before = t[max(0, m.start() - 3):m.start()]
        pm = suf.startswith("p") or any(c in before for c in _CN_PM)
        am = suf.startswith("a") or any(c in before for c in _CN_AM)
        if pm and h < 12:
            h += 12
        elif am and h == 12:
            h = 0
        out.append(f"{h:02d}:{m.group(2)}")
    return out


def _said(evs, key: str, text: str, fallback: str) -> str:
    """If a time in this sentence equals some event's start / end that day (AM/PM checked) -> use it; otherwise use the
    sentence's own time (a mismatch = the time changed)."""
    return next((hm for e in evs or [] if (hm := ev_hm(e, key)) and time_in_text(hm, text)), fallback)


def known_in(text: str, days: list[date], lookup) -> dict | None:
    """Every day in the suggestion already has the identical event (same) -> that event; unreadable / unsure / different time
    / any day missing -> None. (A different time is new information; this path does not write, so the sentence stays
    visible. With several dates, one unrecorded day keeps the whole sentence.)"""
    ts = times_in(text)
    hit = None
    for d in days:
        evs = lookup(d)
        if evs is None:
            return None
        start = _said(evs, "start", text, ts[0]) if ts else ""
        end = _said(evs, "end", text, ts[1]) if len(ts) > 1 else ""
        m = match(Want(title=str(text), day=d, start=start, end=end), evs, source_text=str(text))
        if m.kind != "same" or m.event is None:
            return None
        hit = hit or m.event
    return hit


def drop_known(suggestion: str, *, lookup, today: date, fallback_day: str = "", context: str = "") -> str:
    """Drop clauses of the model's "add to calendar" suggestion that are already on the family calendar that day (design
    decision: don't repeat what is already there); everything dropped -> "".
    A clause without its own date: if it is the only clause use fallback_day (the activity / due date from the model), else
    the single date in context (the model summary) — date normalisation may rewrite "tomorrow" in the summary while the
    suggestion has no date. Calendar unreadable / unsure -> keep the clause."""
    if not str(suggestion or "").strip():
        return ""
    cache: dict[date, list | None] = {}

    def look(d: date):
        if None in cache.values():                       # a read already failed: stop reading, keep the rest
            return None
        if d not in cache:
            cache[d] = lookup(d)
        return cache[d]
    parts = _CLAUSE.split(suggestion)
    fb = None
    if len([p for i, p in enumerate(parts) if i % 2 == 0 and _WORDY.search(p)]) == 1:     # a trailing ")" after the last full stop is not a clause
        try:
            fb = date.fromisoformat(str(fallback_day or "").strip())
        except ValueError:
            ctx = days_in(context, today)
            fb = ctx[0] if len(ctx) == 1 else None                       # only when the summary has exactly one date; never guess among several
    kept = []
    drop_next = False
    for i, p in enumerate(parts):
        if i % 2 == 1 or not _WORDY.search(p):
            kept.append("" if drop_next and i % 2 == 0 else p)      # drop fragments like ")" that follow a dropped clause
            continue
        ds = [] if _RANGE.search(p) else (days_in(p, today) or ([fb] if fb else []))      # a date range: do not guess, keep it
        drop_next = bool(ds) and known_in(p, ds, look) is not None
        kept.append("" if drop_next else p)
    out = re.sub(f"([{_SEP}])\\1+", r"\1", "".join(kept)).strip(" " + _SEP)
    return "" if re.fullmatch(f"(?:[^{_SEP}{_COLON}]{{0,12}}[{_COLON}])?\\s*", out) else out


# ---------------------------------------------------------------- production (via the executor)

_DOWN: dict[str, float] = {}           # when this process last failed to read the calendar (on an HA outage, avoid a timeout + agent diagnosis per message / day)
DOWN_FOR_S = 600


def lookup_real(day: date, *, executor=None) -> list[dict] | None:
    """Read one family-calendar day via the executor (read-only calendar.events); any failure -> None (callers carry on:
    better to over-report than miss). After a failure this process returns None for DOWN_FOR_S seconds without reading."""
    import getpass
    import time as _t
    import uuid
    if _t.monotonic() - _DOWN.get("at", -1e9) < DOWN_FOR_S:
        return None
    try:
        ex = executor
        if ex is None:
            from . import config as C
            from .core.executor import Executor
            from .core.store import Store
            ex = Executor(C.load(), Store())
        out = ex.execute("calendar.events", {"calendar": "family", "start": day.isoformat(), "days": 1},
                                                  principal_kind="cli", principal_id=getpass.getuser(),
                                                  request_id=f"r-calsame-{uuid.uuid4().hex[:12]}")
    except Exception as e:                                  # noqa: BLE001 a calendar read error must not block the push
        print(f"family calendar read failed: {type(e).__name__}: {e}"[:160])
        _DOWN["at"] = _t.monotonic()
        return None
    if out.status != "succeeded" or out.receipt is None:
        _DOWN["at"] = _t.monotonic()
        return None
    return list((out.receipt.result or {}).get("events") or [])


def execute_real(*, real: bool, executor=None):
    """-> execute(cap, params, request_id) -> (status, message); real=False (dev / dispatch sessions): write capabilities are
    always dry-run and never called. message is not truncated (duplicate-refusal detail lines must be complete); on a failed
    replay the executor only says "already executed", so the capability's original text is taken from the receipt."""
    def run(cap: str, params: dict, rid: str) -> tuple[str, str]:
        if not real:
            return "dry-run", "dry-run 未写"
        import getpass
        ex = executor
        if ex is None:
            from . import config as C
            from .core.executor import Executor
            from .core.store import Store
            ex = Executor(C.load(), Store())
        out = ex.execute(cap, params, principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)
        msg = str(out.message or "")
        if out.status == "failed" and out.receipt is not None and getattr(out.receipt, "error", ""):
            msg = str(out.receipt.error)
        return out.status, msg
    return run
