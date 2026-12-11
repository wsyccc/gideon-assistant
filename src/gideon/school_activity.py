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


def carried(days: dict, events: list[dict], today: date, missing: dict | None = None) -> tuple[list[dict], list[str]]:
    """Per-item sliding-window protection: an item recorded for a day in state that is missing from today's calendar /
    newsletters, came only from a newsletter (not the calendar), and whose issue had reached the LOOKBACK window edge
    **on the day it disappeared** (whole day gone = first miss recorded in `missing`; otherwise today) -> the window
    slid past it, so restore it from the original entry (as a synthetic newsletter event). That way a remaining
    item on the same day doesn't trigger an "update" that drops it from the title, and a fully gone day isn't
    deleted. Items that vanished while still inside the window (truly withdrawn) are not restored later.
    Returns (restored events, explanations)."""
    seen = {d.isoformat(): set(w.items) for d, w in desired(events, today).items()}
    out: list[dict] = []
    why: list[str] = []
    for k in sorted(days):
        cur = days[k]                                    # also for "exists" (covered by others): if theirs is deleted later we must recreate every item
        gone = (missing or {}).get(k) or today.isoformat()
        for raw, it in sorted(_items_of(cur).items()):
            if raw in seen.get(k, set()) or not isinstance(it, dict):
                continue
            if not _slid_out({"src": it.get("src"), "pub": it.get("pub")}, gone):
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
    (covered_by_other)."""
    st = load_state(path)
    days: dict = {k: v for k, v in st["days"].items() if k >= today.isoformat()}   # past days are left alone (kept in the calendar as a record)
    missing: dict = {k: v for k, v in st["missing"].items() if k in days}
    rep = Report()
    keep, why = carried(days, events, today, missing)
    rep.lines.extend(why)
    want = desired(list(events) + keep, today)

    def save():
        if real:
            save_state(path, {"days": days, "missing": missing})

    def srcrec(k: str, w: Want) -> dict:
        """Sources to record: newsletter complete -> what we saw now; incomplete -> keep the recorded ones (partial view must
        not overwrite)."""
        if news_full:
            return {"src": list(w.src), "pub": w.pub, "items": w.items}
        return {f: days[k][f] for f in ("src", "pub", "items") if f in days.get(k, {})}

    def note(s: str, bad: bool = False):
        rep.lines.append(s)
        rep.failed += bad

    for d, w in want.items():
        k = d.isoformat()
        missing.pop(k, None)
        if k in days and real and news_full:
            # refresh sources every run (used later to tell "not visible" from "withdrawn"); never overwrite on a partial newsletter run
            days[k] = {**days[k], "src": list(w.src), "pub": w.pub, "items": w.items}
        cur = days.get(k)
        if cur is not None and cur.get("status") == "exists" and existing is not None:
            cur = None                                         # re-check others' event every run: deleted / new activity that day -> create
        if cur is None:
            if existing is not None:
                mine = frozenset(v["uid"] for v in days.values() if v.get("uid"))
                try:
                    evs = existing(d)
                except (OSError, ValueError, LookupError, RuntimeError, TypeError) as e:
                    note(f"not written: {k} {w.title} (could not read that day's family calendar: {type(e).__name__}; retry next run)", True)
                    continue
                other = covered_by_other(evs, w, mine)
                block = None if other is not None else blocked_by(evs, w, mine)
                if other is not None or block is not None:
                    if real:
                        days[k] = {"status": "exists", "title": w.title, "notes": w.notes, **srcrec(k, w)}
                        save()
                    note(f"already in calendar: {k} \"{other}\" (someone else's all-day event; not creating, not editing / deleting it)"
                         if other is not None else
                         f"cannot write: {k} {w.title} (a similar all-day \"{block}\" exists that day; the duplicate check "
                         f"would block it; keeping both needs an explicit owner request)")
                    continue
            if not real:
                note(f"would create: {k} {w.title} (dry-run, not written)")
                continue
            rid = fresh_rid(f"school-activity-{SCHOOL}-{d:%Y%m%d}-{_h(w)}", get, dead=lambda r: _deleted(_uid(r), get))
            if rid is None:
                note(f"write failed: {k} {w.title} (failed {MAX_ATTEMPTS} times; waiting for content to change)", True)
                continue
            s, msg = _outcome(execute("calendar.create_event", create_params(d, w), rid))
            if s == "failed" and _same_day_exists(msg):
                days[k] = {"status": "exists", "title": w.title, "notes": w.notes, **srcrec(k, w)}
                note(f"already in calendar: {k} {w.title} (same-name all-day event exists; not creating, not editing / deleting it)")
            elif s == "failed":
                note(f"write failed: {k} {w.title} ({msg[:80]})", True)
            else:
                days[k] = {"status": "unknown" if s == "unknown" else "ok", "uid": _uid(rid), "rid": rid,
                           "title": w.title, "notes": w.notes, "src": list(w.src), "pub": w.pub, "items": w.items}
                note(f"created: {k} {w.title}" + _unsure(s))
            save()
        elif cur.get("status") == "exists":
            continue
        elif (cur.get("title"), cur.get("notes")) != (w.title, w.notes):
            if not news_full:
                note(f"not updating yet: {k} (school newsletter unreadable / incomplete)")
                continue
            if not real:
                note(f"would update: {k} {cur.get('title')} → {w.title} (dry-run, not written)")
                continue
            n = int(cur.get("n") or 0)                         # update counter: in A→B→A→B the second →B must not replay the first receipt
            rid = fresh_rid(f"school-activity-upd-{cur['uid']}-{n}-{_h(w)}", get)
            if rid is None:                                  # most likely deleted manually: stop tracking (don't error every day)
                note(f"cannot update, no longer tracking: {k} {cur.get('title')} (failed {MAX_ATTEMPTS} times; probably deleted manually)", True)
                days.pop(k)
                save()
                continue
            s, msg = _outcome(execute("calendar.update_event", {"uid": cur["uid"], "scope": "series",
                                                                "title": w.title, "notes": w.notes}, rid))
            if s == "failed":
                note(f"update failed: {k} {w.title} ({msg[:80]})", True)
            else:
                days[k] = {**cur, "title": w.title, "notes": w.notes, "n": n + 1,
                           "status": "unknown" if s == "unknown" else cur.get("status", "ok")}
                note(f"updated: {k} {cur.get('title')} → {w.title}" + _unsure(s))
            save()

    for k in sorted(days):
        if date.fromisoformat(k) in want:
            continue
        cur = days[k]
        if cur.get("status") == "exists":                    # not ours: don't delete, just stop tracking
            if real:
                days.pop(k)
                missing.pop(k, None)
            continue
        if not news_full:
            note(f"keep (not deleting): {k} (school newsletter unreadable / incomplete)")
            continue
        first = missing.get(k)
        if _slid_out(cur, first or today.isoformat()):
            note(f"keep (not deleting): {k} {cur.get('title')} (only in the {cur.get('pub')} newsletter issue, which slid out of "
                 f"the {_lookback()}-day window: not visible != withdrawn)")
            continue
        if first is None or first >= today.isoformat():
            if real:
                missing[k] = first or today.isoformat()
            note(f"withdrawn? {k} {cur.get('title')} (missing from today's calendar / newsletters; deleted only if still missing on a later day)")
            continue
        if not real:
            note(f"would delete: {k} {cur.get('title')} (dry-run, not deleted)")
            continue
        rid = fresh_rid(_del_base(cur["uid"]), get)
        if rid is None:
            note(f"cannot delete, no longer tracking: {k} {cur.get('title')} (failed {MAX_ATTEMPTS} times; probably deleted manually)", True)
            days.pop(k)
            missing.pop(k, None)
            save()
            continue
        s, msg = _outcome(execute("calendar.delete_event", {"uid": cur["uid"]}, rid))
        if s == "failed":
            note(f"delete failed: {k} {cur.get('title')} ({msg[:80]})", True)
        else:
            days.pop(k)
            missing.pop(k, None)
            note(f"deleted: {k} {cur.get('title')} (still missing from calendar / newsletters on a later day)" + _unsure(s))
        save()
    save()
    return rep
