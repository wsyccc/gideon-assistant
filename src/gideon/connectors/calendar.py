# -*- coding: utf-8 -*-
"""Read-only capabilities of gideon-calendar: read through HA calendar entities (HA has already expanded
RRULEs / exceptions).

Calendar entities (source of truth: nas:~/memory/personal/family-assistant/current-state.md):
- family: the shared iCloud family calendar (owned by alex.cn@example.com, Sam can edit) -> calendar.jia_ting_chu_xing_2
- school: the school's official calendar -> calendar.exs_xue_xiao_xiao_li (closures judged per Elementary / whole school)
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta

from .. import readonly
from ..core.executor import RetryableBeforeEffectError
from . import calendar_fallback as CF
from . import ha
from ..timeutil import home_tz

CALENDARS = {
    "family": "calendar.jia_ting_chu_xing_2",
    "school": "calendar.exs_xue_xiao_xiao_li",
}
ARRANGEMENT_PREFIX = "安排："   # description-line marker written by the family (Chinese by design)


def _when(v: dict) -> tuple[str, bool]:
    if "dateTime" in v:
        return v["dateTime"], False
    return v.get("date", ""), True


def normalize_event(e: dict) -> dict:
    start, all_day = _when(e.get("start") or {})
    end, _ = _when(e.get("end") or {})
    desc = e.get("description") or ""
    tags = [ln.strip()[len(ARRANGEMENT_PREFIX):] for ln in desc.splitlines() if ln.strip().startswith(ARRANGEMENT_PREFIX)]
    return {"summary": e.get("summary", ""), "start": start, "end": end, "all_day": all_day,
            "location": e.get("location") or "", "arrangements": tags, "description": desc,
            "uid": e.get("uid") or "", "recurrence_id": e.get("recurrence_id") or ""}


def mark_duplicates(evs: list[dict]) -> list[dict]:
    """Several events with the same title and start (e.g. one Gideon just created + a moved occurrence of a series)
    are never merged or hidden: each is kept, tagged with `duplicate_count` (group size), and summarized in
    `duplicates` so a human / model can see they are duplicates."""
    groups: dict[tuple, list[dict]] = {}
    for e in evs:
        groups.setdefault((e.get("summary", ""), e.get("start", "")), []).append(e)
    out = []
    for (summary, start), g in groups.items():
        if len(g) > 1:
            for e in g:
                e["duplicate_count"] = len(g)
            out.append({"summary": summary, "start": start, "count": len(g), "uids": [e.get("uid", "") for e in g]})
    return out


def _wall_clock(iso: str) -> str | None:
    """`iso` looks like `2026-11-07T18:15:00-08:00` or `...Z`: HA / iCloud already return local wall clock + offset,
    not just a UTC instant. Return the part after `T` and before the offset (`Z`, `+`, or the first `-` in the time
    part); with no `T` (all-day bare date) return None so it is excluded from drift detection."""
    if "T" not in iso:
        return None
    t = iso.split("T", 1)[1]
    for i, c in enumerate(t):
        if c in "Z+" or (c == "-" and i > 0):      # HH:MM:SS has no +/-, so the first one is the offset separator
            return t[:i]
    return t


def detect_time_drift(events_list: list[dict]) -> list[dict]:
    """Sanity check for "implausible read-back time" (a code rule, not an agent guess): one recurring series (same
    uid, excluding explicit rescheduled exceptions with `recurrence_id` and all-day events) should read back the same
    local wall-clock time on every date; more than one distinct time is an anomaly (e.g. an embedded stale VTIMEZONE
    makes HA apply an abolished DST rule, 1 hour late from November; see `docs/design/calendar-vtimezone.md`).
    Group by uid and report one anomaly per group with more than one wall-clock time."""
    by_uid: dict[str, list[dict]] = {}
    for e in events_list:
        if e.get("all_day") or e.get("recurrence_id") or not e.get("uid"):
            continue
        by_uid.setdefault(e["uid"], []).append(e)
    anomalies = []
    for uid, group in by_uid.items():
        by_clock: dict[str, list[dict]] = {}
        for e in group:
            clock = _wall_clock(e.get("start") or "")
            if clock is not None:
                by_clock.setdefault(clock, []).append(e)
        if len(by_clock) > 1:
            anomalies.append({"uid": uid, "summary": group[0].get("summary", ""),
                              "distinct_local_times": sorted(by_clock),
                              "sample_starts": {c: es[0]["start"] for c, es in by_clock.items()}})
    return anomalies


def read_range(ctx, start: datetime, end: datetime, cal: str = "family") -> list[dict]:
    """Read events for a window through HA (recurrences expanded, normalized, sorted by start). No drift detection /
    agent diagnosis: this is for internal wide-window queries (course_find reads ~300 days at once; the 62-day cap on
    calendar.events only limits model input). Raises on read failure; callers treat it as a failed read."""
    raw = ha.call(ctx, {"op": "calendar", "entity_id": CALENDARS[cal], "start": start.isoformat(), "end": end.isoformat()})["events"]
    evs = sorted((normalize_event(x) for x in raw), key=lambda x: (x["start"], x["summary"]))
    evs = readonly.visible_events(ctx, evs, cal)      # the read-only family profile only sees child-related entries
    return [readonly.with_last_day(e) for e in evs] if readonly.restricted(ctx) else evs


def events(params: dict, ctx) -> dict:
    entity = CALENDARS[params.get("calendar", "family")]
    # The window starts at local 00:00 in the home zone (IANA, DST-aware), never ctx.now().tzinfo (the server runs
    # in UTC, so events after 17:00 local would fall on the next UTC day and be missed). +timedelta is wall-clock
    # addition, so day boundaries stay local even across DST changes.
    tz = home_tz()
    start = datetime.combine(params["start"], time.min, tzinfo=tz)
    end = start + timedelta(days=int(params.get("days", 7)))
    cal = params.get("calendar", "family")
    try:
        # normalize/sort are inside the try too, so parse errors from malformed events also get the agent
        # diagnosis ("parse failures are covered by the fallback").
        evs = read_range(ctx, start, end, cal)
    except Exception as e:  # noqa: BLE001 -- a failed read is still failed (code.connector-semantics.md);
                            # we only ask the agent for a one-line "why" before re-raising, never swallow it
        if readonly.restricted(ctx):      # a read-only member's query starts no agent and doesn't bother Alex
            raise
        # `situation` (judge() dedupes Bark pushes on it, see calendar_fallback._request_id) must not include the
        # raw exception text: Connection refused/timeout details vary between attempts during an outage, which
        # would defeat "same situation, one push per day" and spam pushes. The detail goes into `evidence`
        # (affects only what the agent sees, not the dedupe key).
        # situation text is shown to the owner inside a Chinese push / verdict (Chinese by design).
        fb = CF.judge(name="calendar.events", today=ctx.now().astimezone(home_tz()).date(),
                      situation=f"{entity}(calendar={cal})读不到(来源拉不到 / 解析失败,{type(e).__name__})",
                      evidence=f"calendar={cal} entity={entity} window={start.isoformat()}..{end.isoformat()}\n"
                               f"error: {type(e).__name__}: {e}"[:500])
        diag = f"{e};{fb['label']}:{fb['verdict']}"
        try:
            new_exc = RetryableBeforeEffectError(diag, e.kind) if isinstance(e, RetryableBeforeEffectError) else type(e)(diag)   # keep the "temporary" class: duplicate-check reads of writes (school calendar …) queue a retry on it
        except TypeError:  # some exception classes need more than one constructor arg; fall back to RuntimeError
            new_exc = RuntimeError(diag)
        raise new_exc from e
    out = {"calendar": entity, "from": start.isoformat(), "to": end.isoformat(), "count": len(evs), "events": evs}
    dups = mark_duplicates(evs)
    if dups:
        out["duplicates"] = dups
    drift = detect_time_drift(evs)
    if drift and not readonly.restricted(ctx):
        out["time_drift"] = drift
        out["fallback"] = CF.judge(
            name="calendar.events", today=ctx.now().astimezone(home_tz()).date(),
            situation=f"{entity}(calendar={cal})里有 {len(drift)} 个重复系列同一 uid 读出不止一种本地时刻"
                      "(读出时间不合理)",
            evidence=json.dumps(drift, ensure_ascii=False))
    return out
