# -*- coding: utf-8 -*-
"""Write school activity days as all-day events in the family travel calendar.

Design goal: activity days (Grandparents Day, Hero Day, ...) should land in the calendar automatically.

- Sources (code): the EXS official school calendar (school.calendar_snapshot, HA subscription) ∪ the newsletter's
  "Upcoming Key Dates" (school_keydates).
- Recognition (code, `is_activity`): the child's campus (derived from that day's grade; SC / MC-only entries don't
  count); a title that names grades must include the child's grade ("Gr. 5 Field Trip" no, "K-5 Grandparents Day"
  yes); not a closure; not a family day (that belongs to school_family_day); the title matches the `ACTIVITY`
  allow-list (Field Trip / Concert / Grandparents / ... or "X Day") and not the `EXCLUDE` list (Pro-D, Last / First
  Day, Report Cards Published, in session, Hearing Screening, statutory holidays, ...).
- Write: one all-day event per day (several activities on one day merge into one title); identity = the date. State
  file `calendar/school_activity.json` records what was written for each day (uid / title / notes). New ->
  calendar.create_event (request_id = date + content hash, so a rerun with the same content is a replay); title /
  notes changed -> calendar.update_event; the activity was withdrawn / moved -> calendar.delete_event only after two
  runs on different dates both miss it. Newsletter unreadable / has unrecognized lines -> create only, never update
  or delete (unknown != withdrawn), and don't refresh the recorded sources.
- Sliding-window protection is per item: state `items` records the source of each original entry; only an item that
  came solely from an old newsletter issue that slid out of the window is restored via `carried`.
- failed (failed before any side effect) -> next run uses -r2 / -r3; unknown is never retried (treated as written).
  Read-back lives inside each capability.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from . import calendar_reconcile as RC

SCHOOL = "exs"
# Calendar event title / notes are read by the family (Chinese by design).
PREFIX = "Mia 学校活动:"
SUFFIX = "(EXS)"
NOTES_HEAD = ("Example Christian School 学校活动日。Gideon 每天按 EXS 官方校历 + 学校通讯 Key Dates 自动维护"
              "(改了跟着改、撤了会删)。原条目:")
WINDOW_DAYS = 400
MAX_ATTEMPTS = 3                # max request_ids per action after failures before any side effect
MAX_SPAN_DAYS = 5               # multi-day activities (a week-long Book Fair) expand to at most this many weekdays; longer ones are skipped (likely breaks / terms)

#: Activity allow-list: a title must match one ("X Day" catches new names), then passes the exclude list
ACTIVITY = re.compile(
    r"field\s*-?\s*trip|concert|matinee|grandparent|performance|musical|recital|assembly|celebration|party|parade|"
    r"picnic|carnival|festival|\bfair\b|sports?\s+day|track\s+and\s+field|cross\s+country|jog-?a-?thon|"
    r"walk-?a-?thon|fun\s+run|\bnight\b|open\s+house|photo\s+day|picture\s+day|pajama|\bpj\b|jersey|dress[\s-]?up|"
    r"costume|halloween|gingerbread|\bhero\b|\bday\b", re.I)
#: Exclusions: school schedule / admin / statutory holidays / health screenings / photo retakes are not activity days
EXCLUDE = re.compile(
    r"pro\s*-?\s*d\b|professional\s+development|last\s+day|first\s+day|in\s+session|report|publish|conference|"
    r"screening|deadline|registration|\bdue\b|\bstarts?\b|\bends?\b|\bq\d\b|\bterm\b|semester|exam|"
    r"remembrance|moment\s+of\s+silence|poppy|retake|\bagm\b|society|meeting|\bboard\b|\bEL\b|early\s+learning|"
    r"\bstat(?:utory)?\b|labou?r\s+day|canada\s+day|victoria\s+day|thanksgiving\s+day|truth\s+and\s+reconciliation|"
    r"christmas\s+day|boxing\s+day|new\s+year|good\s+friday|easter\s+monday", re.I)
_CAMPUS_HEAD = re.compile(r"^\s*(?:EC|MC|SC)(?:\s*/\s*(?:EC|MC|SC))*\s*:\s*")
_GRADES = ["K"] + [str(i) for i in range(1, 13)]
_STOP = {"k", "gr", "grade", "grades", "kindergarten", "and", "the", "of"}


def _grade_range(a: str, b: str) -> set[str]:
    i, j = _GRADES.index(a), _GRADES.index(b)
    return set(_GRADES[min(i, j): max(i, j) + 1])


def grades_in(title: str) -> set[str]:
    """Grades named in the title (none = empty set = everyone). Recognizes K / Kindergarten, K-5 / K–Grade 5, Gr. 1, Grade 4/5, Grades 3-5."""
    t = title or ""
    out: set[str] = set()
    for m in re.finditer(r"\bK\s*[-–]\s*(?:gr(?:ade)?s?\.?\s*)?(\d{1,2})\b", t, re.I):
        if m.group(1) in _GRADES:
            out |= _grade_range("K", m.group(1))
    for m in re.finditer(r"\bgr(?:ade)?s?\.?\s*(\d{1,2})((?:\s*(?:[-–/,&]|to\b|and\b)\s*\d{1,2})*)", t, re.I):
        rest = m.group(2) or ""
        nums = [n for n in [m.group(1)] + re.findall(r"\d{1,2}", rest) if n in _GRADES]
        if len(nums) == 2 and re.search(r"[-–]|to", rest):
            out |= _grade_range(nums[0], nums[1])
        else:
            out |= set(nums)
    if re.search(r"\bK\b(?!\s*[-–]\s*(?:gr|\d))|kindergarten", t, re.I):
        out.add("K")
    return out


def name_of(summary: str) -> str:
    """Activity name with the campus prefix stripped."""
    return _CAMPUS_HEAD.sub("", summary or "").strip()


def is_activity(e: dict, d: date) -> bool:
    """Whether this calendar / newsletter entry counts as a school activity day for the child on day d."""
    from . import school_family_day as FD
    from .connectors import school as S
    s = str(e.get("summary") or "")
    name = name_of(s)
    if not name or not ACTIVITY.search(name) or EXCLUDE.search(name) or FD.has_keyword(s):
        return False
    if S.is_closure_event(e) or S.possibly_closure_event(e):
        return False
    try:
        grade = S.grade_for_date(d)
        campus = S.campus_for_grade(grade)
    except ValueError:
        return False
    if not S.applies_to_campus(e, campus):
        return False
    gs = grades_in(name)
    return not gs or grade in gs


def _days(e: dict) -> list[date]:
    """Days an entry covers: timed = its start day; all-day = weekdays in [start, end) (end exclusive)."""
    st, en = str(e.get("start") or ""), str(e.get("end") or "")
    try:
        a = date.fromisoformat(st[:10])
    except ValueError:
        return []
    if "T" in st or "T" in en:
        return [a]
    try:
        b = date.fromisoformat(en[:10])
    except ValueError:
        b = a + timedelta(days=1)
    if b <= a + timedelta(days=1):
        return [a]
    out, d = [], a
    while d < b:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out if len(out) <= MAX_SPAN_DAYS else []


def _words(name: str) -> frozenset[str]:
    return frozenset(w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _STOP and w not in _GRADES)


def merge_names(names: list[str]) -> list[str]:
    """Two sources describing the same thing on one day ("K-5 Grandparents Day" ⊂ "Grandparents Day and Christmas
    Matinee (1:00pm)") -> keep the more informative one; names whose word sets don't contain each other are all kept.
    Sorted alphabetically (stable: the title doesn't flip with source order)."""
    kept: list[str] = []
    for n in sorted({n for n in names if n}, key=lambda n: (-len(_words(n)), -len(n), n)):
        if not any(_words(n) <= _words(k) for k in kept):
            kept.append(n)
    return sorted(kept, key=str.lower)


@dataclass(frozen=True)
class Want:
    title: str
    notes: str
    #: One group per activity (merged name): every pre-merge name for it (short names match others' descriptions more easily)
    groups: tuple[tuple[str, ...], ...] = field(default=(), compare=False)
    #: Sources: whether an official calendar entry exists ("calendar"); latest newsletter issue date (newsletter only)
    src: tuple[str, ...] = field(default=(), compare=False)
    pub: str = field(default="", compare=False)
    #: Per-item sources: {original entry: {"src": [...], "pub": latest issue date}}; sliding-window protection is per item
    items: dict = field(default_factory=dict, compare=False, hash=False)


def desired(events: list[dict], today: date) -> dict[date, Want]:
    """Calendar ∪ newsletter entries -> {date: desired all-day event}; only within WINDOW_DAYS from today."""
    by_day: dict[date, list[str]] = {}
    raw: dict[date, set[str]] = {}
    srcs: dict[date, set[str]] = {}
    pubs: dict[date, str] = {}
    items: dict[date, dict[str, dict]] = {}
    hi = today + timedelta(days=WINDOW_DAYS)
    for e in events:
        for d in _days(e):
            if today <= d <= hi and is_activity(e, d):
                by_day.setdefault(d, []).append(name_of(str(e.get("summary"))))
                raw.setdefault(d, set()).add(str(e.get("summary")).strip())
                news = e.get("source") == "newsletter"
                srcs.setdefault(d, set()).add("newsletter" if news else "calendar")
                it = items.setdefault(d, {}).setdefault(str(e.get("summary")).strip(), {"src": [], "pub": ""})
                it["src"] = sorted(set(it["src"]) | {"newsletter" if news else "calendar"})
                if news:
                    pubs[d] = max(pubs.get(d, ""), str(e.get("published") or ""))
                    it["pub"] = max(it["pub"], str(e.get("published") or ""))
    out = {}
    for d in sorted(by_day):
        names = merge_names(by_day[d])
        groups = tuple(tuple(sorted(n for n in set(by_day[d]) if _words(n) <= _words(k))) for k in names)
        out[d] = Want(PREFIX + " / ".join(names) + SUFFIX, NOTES_HEAD + ";".join(sorted(raw[d], key=str.lower)), groups,
                      tuple(sorted(srcs[d])), pubs.get(d, ""), {r: items[d][r] for r in sorted(items[d])})
    return out


def _h(w: Want) -> str:
    return hashlib.sha256(f"{w.title}\n{w.notes}".encode()).hexdigest()[:10]


def _status(rec) -> str | None:
    return None if rec is None else str(getattr(rec, "status", ""))


def fresh_rid(base: str, get, *, dead=lambda rid: False) -> str | None:
    """First usable request_id: unused -> use it; used, not failed and not deleted (dead) -> replay it (never rerun
    unknown); failed / dead -> try -r2 / -r3; all used up -> None."""
    for n in range(1, MAX_ATTEMPTS + 1):
        rid = base if n == 1 else f"{base}-r{n}"
        st = _status(get(rid) if get else None)
        if st is None:
            return rid
        if st != "failed" and not dead(rid):
            return rid
    return None


def create_params(d: date, w: Want) -> dict:
    return {"title": w.title, "date": d.isoformat(), "start": "00:00", "all_day": True, "notes": w.notes,
            "dup_scope": "same_day_all_day"}


def _uid(rid: str) -> str:
    from .connectors.calendar_write import uid_for
    return uid_for(rid)


def _del_base(uid: str) -> str:
    return f"school-activity-del-{uid}"


def _deleted(uid: str, get) -> bool:
    """This event (created by us) was deleted by us before: a delete receipt that is succeeded or unknown counts
    (unknown may have deleted it, so don't replay the create)."""
    for n in range(1, MAX_ATTEMPTS + 1):
        rid = _del_base(uid) if n == 1 else f"{_del_base(uid)}-r{n}"
        if _status(get(rid) if get else None) in ("succeeded", "unknown"):
            return True
    return False


def _others(evs: list[dict], mine) -> list[dict]:
    """All-day events on that day created by others; mine = uids we track in state (our own leftover from a lost state
    counts as someone else's, so the duplicate check doesn't make us churn request ids)."""
    return [e for e in evs or [] if e.get("all_day") and str(e.get("uid") or "") not in mine]


def covered_by_other(evs: list[dict], w: Want, mine=frozenset()) -> str | None:
    """Every activity that day is already covered by someone else's all-day event -> return those titles (treated as
    already in the calendar: don't create, don't edit / delete theirs). Any activity uncovered -> None (never skip
    the whole day because one item is covered). Covered = the title + description words contain one of the item's
    original names (e.g. a manual "祖父母日" (Grandparents Day) event described as "学校活动:Grandparents Day" covers
    "K-5 Grandparents Day")."""
    others = _others(evs, mine)
    hit: list[str] = []
    for g in w.groups:
        for e in others:
            have = _words(f"{e.get('summary') or ''} {e.get('description') or ''}")
            if any(_words(n) and _words(n) <= have for n in g):
                hit.append(str(e.get("summary") or ""))
                break
        else:
            return None
    return "、".join(dict.fromkeys(hit)) if hit else None


def blocked_by(evs: list[dict], w: Want, mine=frozenset()) -> str | None:
    """Someone else's all-day event that day has a title similar to ours (calendar.create_event with
    dup_scope=same_day_all_day would block it) -> its title. Uncovered activities can't be written then (only an
    explicit owner request allows force_new); report it honestly instead of hitting the duplicate check."""
    from .connectors.calendar_write import similar_title
    for e in _others(evs, mine):
        if similar_title(str(e.get("summary") or ""), w.title):
            return str(e.get("summary") or "")
    return None


def _lookback() -> int:
    from .connectors.school_keydates import LOOKBACK_DAYS
    return LOOKBACK_DAYS


def _slid_out(cur: dict, gone: str) -> bool:
    """A newsletter-only day (not in the calendar) whose issue had reached the edge of the LOOKBACK window on the day it
    disappeared -> the window slid past it; the school did not withdraw it."""
    src, pub = cur.get("src"), cur.get("pub")
    if not src or "calendar" in src or not pub:
        return False
    return (date.fromisoformat(gone) - date.fromisoformat(pub)).days >= _lookback() - 1


def _items_of(cur: dict) -> dict:
    """Per-item sources for that day from state. Legacy state without `items` -> derive from the original entries in
    the notes plus the whole-day src / pub: if the day had a newsletter source, treat every item as newsletter-only
    (we can't tell which came from where; prefer keeping over wrongly deleting), otherwise as calendar."""
    if isinstance(cur.get("items"), dict):
        return cur["items"]
    notes, src = str(cur.get("notes") or ""), list(cur.get("src") or [])
    if not notes.startswith(NOTES_HEAD) or not src:
        return {}
    one = {"src": ["newsletter"], "pub": str(cur.get("pub") or "")} if "newsletter" in src else {"src": ["calendar"], "pub": ""}
    return {r: dict(one) for r in notes[len(NOTES_HEAD):].split(";") if r.strip()}


def _same_thing(a: str, b: str) -> bool:
    """Whether two source item names mean the same thing (merge_names rule: one word set contains the other)."""
    x, y = _words(name_of(a)), _words(name_of(b))
    return bool(x and y) and (x <= y or y <= x)


def _still_says(now: str, was: str) -> bool:
    """Today's calendar item still covers all of the original one (half of a merged title gone = that one was withdrawn)."""
    return bool(_words(name_of(was))) and _words(name_of(was)) <= _words(name_of(now))


def _mark_calendar_twins(old: dict, new: dict) -> dict:
    """Note on the item the school-calendar name(s) of the same thing (cal): once the calendar withdraws it, the newsletter item
    must not be restored when it slides out of the window. Matched by the calendar's own name only (newsletter punctuation / wording
    changes still match); never passed on through a newsletter title: "Grandparents Day and Christmas Matinee" records the
    calendar's Grandparents Day, a separately listed "Christmas Matinee" has nothing to do with it."""
    cals = {r for items in (old, new) for r, it in items.items() if "calendar" in (it.get("src") or [])}
    cals |= {c for it in old.values() for c in it.get("cal") or []}
    out = {}
    for r, it in new.items():
        mine = sorted(c for c in cals if _same_thing(r, c))
        out[r] = {**it, "cal": mine} if mine else it
    return out


def _add_sources(old: dict, w) -> dict:
    """Sources recorded when writing on a partial newsletter run: old record ∪ seen now - unseen items must not be lost, new ones are recorded."""
    was = _items_of(old)
    items = dict(was)
    for r, it in w.items.items():
        o = items.get(r) or {}
        items[r] = {**o, "src": sorted(set(o.get("src") or []) | set(it["src"])), "pub": max(o.get("pub") or "", it["pub"])}
    return {"src": sorted(set(old.get("src") or []) | set(w.src)), "pub": max(old.get("pub") or "", w.pub),
            "items": _mark_calendar_twins(was, items)}


def carried(days: dict, events: list[dict], today: date, missing: dict | None = None) -> tuple[list[dict], list[str]]:
    """Per-item sliding-window protection: an item recorded for a day in state that is missing from today's calendar /
    newsletters, came only from a newsletter (not the calendar), and whose issue had reached the LOOKBACK window edge
    **on the day it disappeared** (whole day gone = first miss recorded in `missing`; otherwise today) -> the window
    slid past it, so restore it from the original entry (as a synthetic newsletter event). That way a remaining
    item on the same day doesn't trigger an "update" that drops it from the title, and a fully gone day isn't
    deleted. Items that vanished while still inside the window (truly withdrawn) are not restored later; nor are items the
    school calendar once had as the same thing (names may differ) and no longer has today (= the school withdrew it).
    Returns (restored events, explanations)."""
    want = desired(events, today)
    seen = {d.isoformat(): set(w.items) for d, w in want.items()}
    on_cal = {d.isoformat(): [r for r, it in w.items.items() if "calendar" in it["src"]] for d, w in want.items()}
    out: list[dict] = []
    why: list[str] = []
    for k in sorted(days):
        cur = days[k]                                    # also for "exists" (covered by others): if theirs is deleted later we must recreate every item
        gone = (missing or {}).get(k) or today.isoformat()
        items = _items_of(cur)
        items = _mark_calendar_twins(items, items)
        for raw, it in sorted(items.items()):
            if raw in seen.get(k, set()) or not isinstance(it, dict):
                continue
            if not _slid_out({"src": it.get("src"), "pub": it.get("pub")}, gone):
                continue
            # if any recorded calendar name is gone today, don't restore (matching by the merged newsletter title would bring back the withdrawn one)
            if not all(any(_still_says(n, c) for n in on_cal.get(k, [])) for c in it.get("cal") or []):
                why.append(f"not restored: {k} {name_of(raw)} (the same thing in the school calendar was withdrawn)")
                continue
            d = date.fromisoformat(k)
            out.append({"summary": raw, "start": k, "end": (d + timedelta(days=1)).isoformat(), "uid": f"carried:{k}:{raw}",
                        "description": "", "source": "newsletter", "published": it.get("pub")})
            why.append(f"keep (not deleting): {k} {name_of(raw)} (only in the {it.get('pub')} newsletter issue, which slid out "
                       f"of the {_lookback()}-day window: not visible != withdrawn)")
    return out, why


def _same_day_exists(text) -> bool:
    from .connectors.calendar_write import SAME_DAY_ALL_DAY_MARK
    return SAME_DAY_ALL_DAY_MARK in str(text or "")


def state_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "calendar" / "school_activity.json"


def load_state(path: Path) -> dict:
    try:
        st = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"days": {}, "missing": {}}
    return {"days": dict(st.get("days") or {}), "missing": dict(st.get("missing") or {})}


def save_state(path: Path, st: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    failed: int = 0


def _outcome(o) -> tuple[str, str]:
    rec = getattr(o, "receipt", None)
    msg = str(getattr(o, "message", "") or "") + " " + str(getattr(rec, "error", "") or "")
    return str(getattr(o, "status", "failed")), msg.strip()


def _unsure(s: str) -> str:
    return " (submitted, read-back not confirmed)" if s == "unknown" else ""


def sync(events: list[dict], today: date, execute, *, path: Path, get=None, news_full: bool = True,
         real: bool = True, existing=None) -> Report:
    """Reconcile: activity days from calendar ∪ newsletters vs what state says we wrote -> create / update / delete,
    persisting state after every step. news_full=False (newsletter unreadable / incomplete): create only, no update or
    delete. real=False: plan only; never writes or touches state. existing(d) -> that day's family-calendar events
    (calendar.events shape); if given, first check whether someone else already created the same thing
    (covered_by_other).
    Which step to take = the calendar reconcile subgraph (`calendar_reconcile`); this only says what each step does."""
    return RC.run(ActivityJob(events, today, execute, path=path, get=get, news_full=news_full, real=real,
                               existing=existing)).rep


class ActivityJob(RC.Job):
    """Job of the calendar reconcile subgraph: each method is what one graph step does."""
    def __init__(self, events, today, execute, *, path, get, news_full, real, existing):
        self.events, self.today, self.execute, self.path = events, today, execute, path
        self.get, self.news_full, self.dry, self.existing = get, news_full, not real, existing
        self.rep = Report()

    def source(self) -> str:
        return RC.FULL if self.news_full else RC.PARTIAL

    def current(self) -> None:
        st = load_state(self.path)
        lo = self.today.isoformat()
        self.days = {k: v for k, v in st["days"].items() if k >= lo}          # past days are left alone (kept in the calendar as a record)
        self.missing = {k: v for k, v in st["missing"].items() if k in self.days}

    def observe(self) -> None:
        """Compute what should exist after window restores, then find days gone from state: withdrawn only if missed by runs on two different dates."""
        keep, why = carried(self.days, self.events, self.today, self.missing)
        self.rep.lines.extend(why)
        self.want = desired(list(self.events) + keep, self.today)
        self.gone = [(k, self._vanished(k)) for k in sorted(self.days) if date.fromisoformat(k) not in self.want]

    def _vanished(self, k: str) -> str:
        """A day that disappeared -> untrack (someone else's) / frozen / slid / wait (first day) / confirmed."""
        cur = self.days[k]
        if cur.get("status") == "exists":
            return "untrack"
        if self.frozen:
            return "frozen"
        today, first = self.today.isoformat(), self.missing.get(k)
        # an item the school calendar also had is gone (carried didn't restore it) = really withdrawn, no whole-day window protection
        if _slid_out(cur, first or today) and not any(it.get("cal") for it in _items_of(cur).values()):
            return "slid"
        if first is None or first >= today:
            if not self.dry:
                self.missing[k] = first or today
            return "wait"
        return "confirmed"

    def plan(self) -> list:
        steps = [self._plan_day(d, w) for d, w in self.want.items()]
        steps += [self._plan_gone(k, verdict) for k, verdict in self.gone]
        return [s for s in steps if s is not None]

    def _srcrec(self, k: str, w: Want) -> dict:
        """Sources to record: newsletter complete -> what we saw now; incomplete -> keep the recorded ones (a partial view must not overwrite)."""
        old = self.days.get(k) or {}
        if not self.frozen:
            return {"src": list(w.src), "pub": w.pub, "items": _mark_calendar_twins(_items_of(old), w.items)}
        return {f: old[f] for f in ("src", "pub", "items") if f in old}

    def _plan_day(self, d: date, w: Want):
        k = d.isoformat()
        self.missing.pop(k, None)
        if k in self.days and not self.dry and not self.frozen:
            # refresh sources every run (later tells "not visible" from "withdrawn"); never overwrite on a partial newsletter run
            self.days[k] = {**self.days[k], **self._srcrec(k, w)}
        cur = self.days.get(k)
        if cur is not None and cur.get("status") == "exists" and self.existing is not None:
            cur = None                                         # re-check others' event every run: deleted / new activity that day -> create
        if cur is None:
            return self._plan_new(d, w)
        if cur.get("status") == "exists" or (cur.get("title"), cur.get("notes")) == (w.title, w.notes):
            return None
        if self.frozen:
            return RC.Step("hold", lines=[f"not updating yet: {k} (school newsletter unreadable / incomplete)"])
        return RC.Step("update", apply=self._update, data=(k, cur, w),
                       preview=f"would update: {k} {cur.get('title')} → {w.title} (dry-run, not written)")

    def _plan_new(self, d: date, w: Want):
        k = d.isoformat()
        if self.existing is not None:
            mine = frozenset(v["uid"] for v in self.days.values() if v.get("uid"))
            try:
                evs = self.existing(d)
            except (OSError, ValueError, LookupError, RuntimeError, TypeError) as e:
                self.rep.failed += 1
                return RC.Step("hold", lines=[f"not written: {k} {w.title} (could not read that day's family calendar: {type(e).__name__}; retry next run)"])
            other = covered_by_other(evs, w, mine)
            block = None if other is not None else blocked_by(evs, w, mine)
            if other is not None or block is not None:
                line = (f"already in calendar: {k} \"{other}\" (someone else's all-day event; not creating, not editing / deleting it)" if other is not None else
                        f"cannot write: {k} {w.title} (a similar all-day \"{block}\" exists that day; the duplicate check would block it; "
                        f"keeping both needs an explicit owner request)")
                return RC.Step("hold", apply=self._record_exists, data=(k, w), lines=[line])
        return RC.Step("create", apply=self._create, data=(d, w), preview=f"would create: {k} {w.title} (dry-run, not written)")

    def _plan_gone(self, k: str, verdict: str):
        cur = self.days[k]
        if verdict == "untrack":                             # not ours: don't delete, just stop tracking
            if not self.dry:
                self.days.pop(k)
                self.missing.pop(k, None)
            return None
        if verdict == "confirmed":
            return RC.Step("delete", apply=self._delete, data=(k, cur),
                           preview=f"would delete: {k} {cur.get('title')} (dry-run, not deleted)")
        line = {"frozen": f"keep (not deleting): {k} (school newsletter unreadable / incomplete)",
                "slid": f"keep (not deleting): {k} {cur.get('title')} (only in the {cur.get('pub')} newsletter issue, which slid out of "
                        f"the {_lookback()}-day window: not visible != withdrawn)",
                "wait": f"withdrawn? {k} {cur.get('title')} (missing from today's calendar / newsletters; deleted only if still missing on a later day)"}[verdict]
        return RC.Step("hold", lines=[line])

    def _save(self) -> None:
        if not self.dry:
            save_state(self.path, {"days": self.days, "missing": self.missing})

    def _say(self, step, line: str, bad: bool = False) -> None:
        step.lines.append(line)
        self.rep.failed += bad

    def _record_exists(self, step) -> None:
        k, w = step.data
        self.days[k] = {"status": "exists", "title": w.title, "notes": w.notes, **self._srcrec(k, w)}
        self._save()

    def _create(self, step) -> None:
        d, w = step.data
        k, get = d.isoformat(), self.get
        rid = fresh_rid(f"school-activity-{SCHOOL}-{d:%Y%m%d}-{_h(w)}", get, dead=lambda r: _deleted(_uid(r), get))
        if rid is None:
            return self._say(step, f"write failed: {k} {w.title} (failed {MAX_ATTEMPTS} times; waiting for content to change)", True)
        s, msg = _outcome(self.execute("calendar.create_event", create_params(d, w), rid))
        # creating on a partial newsletter run (an "exists" day): don't overwrite the record with incomplete sources
        rec = _add_sources(self.days.get(k) or {}, w) if self.frozen else self._srcrec(k, w)
        if s == "failed" and _same_day_exists(msg):
            self.days[k] = {"status": "exists", "title": w.title, "notes": w.notes, **rec}
            self._say(step, f"already in calendar: {k} {w.title} (same-name all-day event exists; not creating, not editing / deleting it)")
        elif s == "failed":
            self._say(step, f"write failed: {k} {w.title} ({msg[:80]})", True)
        else:
            self.days[k] = {"status": "unknown" if s == "unknown" else "ok", "uid": _uid(rid), "rid": rid,
                            "title": w.title, "notes": w.notes, **rec}
            self._say(step, f"created: {k} {w.title}" + _unsure(s))
        self._save()

    def _update(self, step) -> None:
        k, cur, w = step.data
        n = int(cur.get("n") or 0)                         # update counter: in A→B→A→B the second →B must not replay the first receipt
        rid = fresh_rid(f"school-activity-upd-{cur['uid']}-{n}-{_h(w)}", self.get)
        if rid is None:                                    # most likely deleted manually: stop tracking (don't error every day)
            self._say(step, f"cannot update, no longer tracking: {k} {cur.get('title')} (failed {MAX_ATTEMPTS} times; probably deleted manually)", True)
            self.days.pop(k)
            return self._save()
        s, msg = _outcome(self.execute("calendar.update_event", {"uid": cur["uid"], "scope": "series",
                                                                 "title": w.title, "notes": w.notes}, rid))
        if s == "failed":
            self._say(step, f"update failed: {k} {w.title} ({msg[:80]})", True)
        else:
            self.days[k] = {**cur, "title": w.title, "notes": w.notes, "n": n + 1,
                            "status": "unknown" if s == "unknown" else cur.get("status", "ok")}
            self._say(step, f"updated: {k} {cur.get('title')} → {w.title}" + _unsure(s))
        self._save()

    def _delete(self, step) -> None:
        k, cur = step.data
        rid = fresh_rid(_del_base(cur["uid"]), self.get)
        if rid is None:
            self._say(step, f"cannot delete, no longer tracking: {k} {cur.get('title')} (failed {MAX_ATTEMPTS} times; probably deleted manually)", True)
            self.days.pop(k)
            self.missing.pop(k, None)
            return self._save()
        s, msg = _outcome(self.execute("calendar.delete_event", {"uid": cur["uid"]}, rid))
        if s == "failed":
            self._say(step, f"delete failed: {k} {cur.get('title')} ({msg[:80]})", True)
        else:
            self.days.pop(k)
            self.missing.pop(k, None)
            self._say(step, f"deleted: {k} {cur.get('title')} (still missing from calendar / newsletters on a later day)" + _unsure(s))
        self._save()

    def persist(self) -> None:
        for step in self.steps:
            self.rep.lines.extend(step.lines)
        self._save()
