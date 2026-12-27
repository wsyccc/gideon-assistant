# -*- coding: utf-8 -*-
"""gideon-calendar: school source watching + automatic grade derivation (design: docs/design/school-watch.md).

The child's grade is derived year by year from "enrollment school year + rules"; the code never hard-codes
Kindergarten. The school has three campuses: Elementary Campus (EC, K-5), Middle Campus (MC, 6-8) and Secondary
Campus (SC, 9-12). EXS calendar event summaries / descriptions tag the applicable campus with these abbreviations;
untagged = whole school.

Values shown to the family (basis, notes, source, fallback situations) stay Chinese by design.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from .. import readonly
from . import calendar_fallback as CF
from . import ha
from ..timeutil import home_tz
from .calendar import CALENDARS, events

#: Start year of the enrollment school year (boundary: September) and that year's grade -- K in 2026-27.
ENROLLMENT_SCHOOL_YEAR = 2026
ENROLLMENT_GRADE_INDEX = 0
GRADE_SEQUENCE = ["K", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12"]

#: Grade -> campus. K-5 Elementary, 6-8 Middle, 9-12 Secondary.
CAMPUS_BY_GRADE = {g: "EC" for g in GRADE_SEQUENCE[:6]}
CAMPUS_BY_GRADE.update({g: "MC" for g in GRADE_SEQUENCE[6:9]})
CAMPUS_BY_GRADE.update({g: "SC" for g in GRADE_SEQUENCE[9:]})

CAMPUS_TOKEN_RE = re.compile(r"\b(EC|MC|SC)\b")
#: Word boundaries: a bare `break` would also match non-closure words like Breakfast.
CLOSURE_RE = re.compile(r"\bno school\b|\bbreak\b", re.IGNORECASE)
#: The two calendar_write.create_event arrangement enum values meaning "going to school that day"
#: (connectors/calendar_write.py; Chinese enum data).
SCHOOL_ARRANGEMENTS = {"学校出发", "学校接人"}

#: day_status query window: look back far enough to cover the longest break (winter ~3 weeks, with margin),
#: and a few days ahead so multi-day events are complete.
LOOKBACK_DAYS = 120
LOOKAHEAD_DAYS = 3


def school_year_start(d: date) -> int:
    """Start year of the school year containing `d`: September onward belongs to the year starting this year,
    earlier months to the one that started last year."""
    return d.year if d.month >= 9 else d.year - 1


def grade_for_date(d: date) -> str:
    """Derive the grade on `d` from enrollment year + rules. Outside the known range (before enrollment / after
    graduation) raise `ValueError`: the enrollment setting needs updating, never silently return a wrong grade."""
    idx = ENROLLMENT_GRADE_INDEX + (school_year_start(d) - ENROLLMENT_SCHOOL_YEAR)
    if idx < 0 or idx >= len(GRADE_SEQUENCE):
        raise ValueError(f"{d.isoformat()}: derived grade index {idx} is out of range (before enrollment or after graduation); the enrollment setting needs updating")
    return GRADE_SEQUENCE[idx]


def campus_for_grade(grade: str) -> str:
    try:
        return CAMPUS_BY_GRADE[grade]
    except KeyError:
        raise ValueError(f"unknown grade {grade!r}") from None


def campus_tokens(event: dict) -> set[str]:
    text = f"{event.get('summary', '')} {event.get('description', '')}"
    return set(CAMPUS_TOKEN_RE.findall(text))


def applies_to_campus(event: dict, campus: str) -> bool:
    """No campus in the summary / description = whole school; otherwise only the named campuses."""
    tokens = campus_tokens(event)
    return not tokens or campus in tokens


def is_closure_event(event: dict) -> bool:
    text = f"{event.get('summary', '')} {event.get('description', '')}"
    return bool(CLOSURE_RE.search(text))


#: EXS puts the campus tag at the start of the summary (`EC: ...` / `MC: ...` / `SC: ...`). A summary with that
#: "2-3 capitals + colon" prefix whose abbreviation is not a known campus is an unrecognized entry (new campus or
#: renamed tag): code cannot decide, so an agent takes a look (never silently drop it; see docs/features/school-watch.md).
CAMPUS_PREFIX_RE = re.compile(r"^\s*([A-Z]{2,3}):\s")


def unrecognized_campus_marker(event: dict) -> str | None:
    m = CAMPUS_PREFIX_RE.match(event.get("summary") or "")
    if m and m.group(1) not in {"EC", "MC", "SC"}:
        return m.group(1)
    return None


#: Broader "looks like a closure" keywords than CLOSURE_RE: not treated as closures directly (a false positive would
#: bother the family), but new closure wording must go to an agent rather than be silently missed.
POSSIBLE_CLOSURE_RE = re.compile(r"\bholiday\b|\bearly dismissal\b|\blate start\b|\bschool closed\b|"
                                 r"\bno classes\b|\bpd day\b", re.IGNORECASE)


# Family-facing basis label (Chinese by design).
WEEKEND_BASIS = "周末(校历没写周末上课)"
WEEKEND_SCHOOL_RE = re.compile(r"make-?up (school )?day|saturday (school|class)|sunday (school|class)|"
                               r"instructional day|school day", re.IGNORECASE)


def possibly_closure_event(event: dict) -> bool:
    if is_closure_event(event):
        return False
    text = f"{event.get('summary', '')} {event.get('description', '')}"
    return bool(POSSIBLE_CLOSURE_RE.search(text))


def _date_range(event: dict) -> tuple[str, str]:
    start = (event.get("start") or "")[:10]
    end = (event.get("end") or "")[:10] or start
    return start, end


def is_past(event: dict, today: date) -> bool:
    """Whether the event is entirely in the past (exclusive end). `school-calendar-watch` uses this to drop fake
    "removed" items caused only by the fetch window sliding forward, not by a real EXS cancellation."""
    _, end = _date_range(event)
    return bool(end) and end <= today.isoformat()


def covers(event: dict, d: date) -> bool:
    """Whether the event covers this day. All-day events have an exclusive end (iCal convention); timed events
    compare by date."""
    iso = d.isoformat()
    start, end = _date_range(event)
    if end > start:
        return start <= iso < end
    return iso == start


def events_digest(events_list: list[dict]) -> dict[str, dict]:
    """Calendar event list -> `{uid: event}` for cross-run snapshot diffs (`school-calendar-watch`). Events without
    a uid (should not happen; HA-expanded events all have one) are skipped."""
    return {e["uid"]: e for e in events_list if e.get("uid")}


def _same_event(a: dict, b: dict) -> bool:
    def key(e: dict) -> tuple:
        return e.get("summary"), e.get("start"), e.get("end"), e.get("description")
    return key(a) == key(b)


def diff_digests(old: dict[str, dict], new: dict[str, dict]) -> dict[str, list]:
    added_ids = sorted(set(new) - set(old))
    removed_ids = sorted(set(old) - set(new))
    changed_ids = sorted(u for u in set(old) & set(new) if not _same_event(old[u], new[u]))
    return {"added": [new[u] for u in added_ids], "removed": [old[u] for u in removed_ids],
            "changed": [(old[u], new[u]) for u in changed_ids]}


def notify_worthy(diff: dict[str, list], campus: str) -> dict[str, list]:
    """Keep only changes in this diff that are closures applicable to `campus`; other campuses' changes are not pushed."""
    def relevant(e: dict) -> bool:
        return applies_to_campus(e, campus) and is_closure_event(e)

    return {"added": [e for e in diff["added"] if relevant(e)],
            "removed": [e for e in diff["removed"] if relevant(e)],
            "changed": [(o, n) for o, n in diff["changed"] if relevant(o) or relevant(n)]}


def notify_worthy_empty(w: dict[str, list]) -> bool:
    return not (w["added"] or w["removed"] or w["changed"])


#: school-calendar-watch fetch window (same convention as calendar.audit_timezone). Not exposed via the `days` parameter
#: of `calendar.events` (capped at 62 for manual queries); the 400-day window is hard-coded in this dedicated capability.
SNAPSHOT_WINDOW_DAYS = 400


def calendar_snapshot(params: dict, ctx) -> dict:
    """For the `school-calendar-watch` job: the next 400 days of the EXS calendar (read-only); same data as
    `calendar.events` with `calendar=school`, just a longer window."""
    today = ctx.now().astimezone(home_tz()).date()
    return events({"calendar": "school", "start": today, "days": SNAPSHOT_WINDOW_DAYS}, ctx)


def calendar_published_for_school_year(events_list: list[dict], school_year_start_year: int) -> bool:
    """Whether any of these events belongs to the school year starting in `school_year_start_year` (from September).
    Used by the new-year reminder to tell if the calendar is published; reuses the same fetch."""
    cutoff = date(school_year_start_year, 9, 1).isoformat()
    return any((e.get("start") or "")[:10] >= cutoff for e in events_list)


def annotate(on_date: list[dict], campus: str) -> list[dict]:
    """Tag the day's calendar events with "applies to Mia" (right campus and a recognizable tag) and "is closure".
    day_status and the school-day time-block sync (school_day.py) share this one rule; never duplicate it."""
    return [{**e, "applies_to_mia": applies_to_campus(e, campus) and not unrecognized_campus_marker(e),
             "closure": is_closure_event(e)} for e in on_date]


def closure_basis(events_list: list[dict], d: date, campus: str) -> list[dict]:
    """Whether weekday d is closed per the calendar: returns the closing events (empty = school day; weekend rules
    live in day_status). Pure function."""
    return [e for e in annotate([e for e in events_list if covers(e, d)], campus)
            if e["applies_to_mia"] and e["closure"]]


def day_status(params: dict, ctx) -> dict:
    """Is there school on a day: filter the official EXS calendar by that day's grade / campus, with source and
    check time. If the family calendar has a drop-off / pick-up but the school calendar says no school -> report
    conflicts without deciding who is right (design doc, "conflicting sources")."""
    d: date = params["date"]
    grade = grade_for_date(d)
    campus = campus_for_grade(grade)
    win_start = d - timedelta(days=LOOKBACK_DAYS)
    win_days = LOOKBACK_DAYS + LOOKAHEAD_DAYS

    school = events({"calendar": "school", "start": win_start, "days": win_days}, ctx)
    # Newsletter Upcoming Key Dates: the HA calendar only publishes ~1 month ahead, while farther closures (winter
    # break, ...) appear in newsletters first; same event shape, same rule
    from . import school_keydates as KD
    news = [e for e in KD.load(ctx.now().astimezone(home_tz()).date(), campus) if covers(e, d)]
    on_date = [e for e in school["events"] if covers(e, d)] + news
    # An unrecognized campus prefix must not count as "untagged = whole school": applies_to_campus would treat an
    # unknown abbreviation as whole-school, so e.g. "WC: ... (no school)" would close the day while the code also
    # says it cannot read the tag. Such events are "applicability uncertain" (applies_to_mia=False), excluded from
    # closed_by, and only raised to the owner via the agent fallback below.
    annotated = annotate(on_date, campus)
    closed_by = [e for e in annotated if e["applies_to_mia"] and e["closure"]]
    # Weekends default to no school (previously a Saturday returned open=true and the assistant said school was open);
    # only an explicit school activity on the calendar that day (make-up day etc., for Mia's campus) opens it.
    weekend = d.weekday() >= 5
    weekend_open = [e for e in annotated if e["applies_to_mia"] and not e["closure"]
                    and WEEKEND_SCHOOL_RE.search(f"{e.get('summary', '')} {e.get('description', '')}")]
    if weekend and not weekend_open:
        closed_by = closed_by or [{"summary": WEEKEND_BASIS}]
    is_open = not closed_by

    ha_state = ha.entity_state({"entity_id": CALENDARS["school"]}, ctx)

    conflicts: list[dict] = []
    if not is_open:
        family = events({"calendar": "family", "start": win_start, "days": win_days}, ctx)
        family_on_date = [e for e in family["events"] if covers(e, d)]
        assumed = [e for e in family_on_date if SCHOOL_ARRANGEMENTS & set(e.get("arrangements") or [])]
        if assumed:
            conflicts.append({"type": "family_calendar_assumes_school",
                               "note": "家庭出行日历这天约了接送,但校历显示没课",   # family-facing
                               "events": [e["summary"] for e in assumed]})

    # Agent fallback: if events() already asked (implausible times), don't ask again; otherwise ask at most once, by
    # priority -- an unrecognized entry (campus tag changed) beats a source conflict.
    # judge()'s today must be the actual run day (ctx.now().astimezone(home_tz()).date()), not d (the queried date):
    # the same d may be queried on many days, and using d would freeze the Bark request_id so later alerts never send.
    # The situation strings feed a Chinese LLM prompt / owner Bark push (Chinese by design).
    run_today = ctx.now().astimezone(home_tz()).date()
    fallback = school.get("fallback")
    if fallback is None and not readonly.restricted(ctx):
        unknown_markers = sorted({m for e in on_date for m in [unrecognized_campus_marker(e)] if m})
        if unknown_markers:
            fallback = CF.judge(
                name="school.day_status", today=run_today,
                situation=f"{d.isoformat()} 校历事件摘要里出现没见过的校区标注 {unknown_markers}"
                          "(已知只有 EC/MC/SC)",
                evidence=json.dumps(on_date, ensure_ascii=False))
        elif conflicts:
            fallback = CF.judge(
                name="school.day_status", today=run_today,
                situation=f"{d.isoformat()} 家庭出行日历与校历对这天是否上学的判断矛盾",
                evidence=json.dumps({"campus": campus, "closed_by": [e["summary"] for e in closed_by],
                                     "conflicts": conflicts}, ensure_ascii=False))

    result = {
        "date": d.isoformat(), "grade": grade, "campus": campus, "open": is_open,
        "basis": [e["summary"] for e in closed_by], "events": annotated, "weekend": weekend,
        "source": f"EXS 官方校历(HA {CALENDARS['school']})" + ("+ EXS 家长门户学校通讯 Upcoming Key Dates" if news else ""),
        "ha_entity_last_updated": ha_state.get("last_updated") or ha_state.get("last_changed"),
        "checked_at": ctx.now().isoformat(),
        "conflicts": conflicts,
    }
    if fallback is not None:
        result["fallback"] = fallback
    return result
