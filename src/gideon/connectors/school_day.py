# -*- coding: utf-8 -*-
"""School-day time blocks (spec: docs/design/school-day.md).

Goal: the family calendar keeps only clear time blocks — EXS (school) + after-school activities — shown only on EXS school days;
when the school calendar changes (holidays / closures / family days) the calendar is updated automatically and the EXS group is told.

Approach (reconciliation, not append-only):
- Each segment ([[segment]] in config/school_day.toml) = one recurring series in iCloud, UID `gideon-schoolday-<key>-<school year>`,
  fixed weekdays for the school year, UNTIL = last day of the year (bounded -> safe to write as UTC, sidestepping iCloud's old tz database, like create_recurring).
- Non-school days (official EXS calendar, `school.closure_basis`, same rule as `school.day_status`) = EXDATE;
  school family days (calendar title / the all-day "Mia 学校家庭日(EXS)" (school family day) event written to the family calendar) = RECURRENCE-ID override with changed hours.
- Desired state is computed purely from config + school calendar + today (code, not a model); compared with the existing iCloud resource by "semantic state" (title / location / notes /
  weekdays / hours / start-end / exceptions / overrides). Identical = no write, so a daily run writes and notifies only on real calendar changes.
- Past exceptions are kept as-is (the calendar snapshot starts today; a past holiday falling out of the window is not a cancelled holiday).
- Empty calendar snapshot (HA / subscription broken) -> leave the calendar alone (otherwise every holiday would be written back as a school day).
- Prefer missing over wrong: series extend only to the trusted coverage edge (`trusted_until`: HA school calendar ∪ newsletter Upcoming Key Dates
  `school_keydates`, the continuous range from today with event gaps <= 14 days); nothing is scheduled beyond it until published.
- Revoking known state (existing future EXDATE / family-day override / shrinking edge) needs two consecutive days of matching snapshots (candidates stored in `calendar/school_day_obs.json`);
  day one only records. Notifications say "not seen two days in a row". New closures / family days / edge extensions apply immediately.

No VALARM (alerts come from the calendar's own notifications on the phone); never touches other events (other activities / Gideon one-off events).
Calendar descriptions and change lines below are read by the family, so they stay Chinese by design.
"""
from __future__ import annotations

import json
import os
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from ..core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from ..timeutil import home_tz
from . import calendar_write as W
from . import ics as I
from . import school as S
from . import school_keydates as KD

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config" / "school_day.toml"
WD = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
WD_CN = "一二三四五六日"
DESC = ("上学日时间段:只在 EXS 上学日出现。Gideon 按 EXS 官方校历每天自动维护"
        "(不上学的日子不出现、学校家庭日改钟点),改了会在 EXS 群说。\n(由 Gideon 创建)")
UID_PREFIX = "gideon-schoolday-"
COVERAGE_GAP_DAYS = 14        # a gap this long between calendar events = published up to here (a lone far-off event does not extend coverage)
EXTEND_STEP_DAYS = 7          # extend the series only when the edge grows by at least this much (each extension = a shared-calendar update for Sam + one EXS group message)


@dataclass(frozen=True)
class Segment:
    key: str
    title: str
    days: tuple[str, ...]
    start: time
    end: time
    location: str = ""
    family_day: tuple[time, time] | None = None


@dataclass(frozen=True)
class Conf:
    start_from: date
    end_md: tuple[int, int]
    segments: tuple[Segment, ...]


def _hm(s: str) -> time:
    return time.fromisoformat(s.strip())


def load_conf(path: Path = CONFIG) -> Conf:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    segs, keys = [], set()
    for s in raw.get("segment") or []:
        days = tuple(x for x in WD if x in [d.upper() for d in s["days"]])
        if not days or len(days) != len(s["days"]):
            raise ValueError(f"school_day.toml segment {s.get('key')}: invalid days {s['days']}")
        st, en = _hm(s["start"]), _hm(s["end"])
        fam = None
        if s.get("family_day"):
            a, b = s["family_day"].split("-")
            fam = (_hm(a), _hm(b))
            if fam[1] <= fam[0]:
                raise ValueError(f"school_day.toml segment {s['key']}: family_day end is not after start")
        if en <= st or s["key"] in keys:
            raise ValueError(f"school_day.toml segment {s['key']}: end not after start, or duplicate key")
        keys.add(s["key"])
        segs.append(Segment(key=s["key"], title=s["title"], days=days, start=st, end=en,
                            location=s.get("location") or "", family_day=fam))
    if not segs:
        raise ValueError("school_day.toml has no [[segment]]")
    m, d = (int(x) for x in raw["school_year_end"].split("-"))
    return Conf(start_from=date.fromisoformat(raw["start_from"]), end_md=(m, d), segments=tuple(segs))


# ---------------- a series' "semantic state" ----------------

@dataclass(frozen=True)
class State:
    title: str
    location: str
    description: str
    days: tuple[str, ...]
    start: time
    end: time
    first: date
    until: date
    exdates: frozenset[date] = field(default_factory=frozenset)
    overrides: tuple[tuple[date, time, time], ...] = ()          # sorted by date
    rrule_extra: tuple[tuple[str, str], ...] = (("FREQ", "WEEKLY"),)   # RRULE parts other than BYDAY / UNTIL / WKST (biweekly etc. must compare too)
    rdates: frozenset[datetime] = field(default_factory=frozenset)

    def pattern(self) -> tuple:
        """Weekly pattern (without exceptions): a change gets one summary line, not a per-day list."""
        return (self.title, self.days, self.start, self.end, self.rrule_extra)

    def ov(self) -> dict[date, tuple[time, time]]:
        return {d: (a, b) for d, a, b in self.overrides}

    def occurrences(self) -> list[date]:
        out, d = [], self.first
        while d <= self.until:
            if WD[d.weekday()] in self.days:
                out.append(d)
            d += timedelta(days=1)
        return out

    def schedule(self, lo: date) -> dict[date, tuple[time, time]]:
        """Each actual occurrence from lo -> (start, end) local times."""
        ov = self.ov()
        return {d: ov.get(d, (self.start, self.end)) for d in self.occurrences()
                if d >= lo and d not in self.exdates}

    def to_json(self) -> dict:
        j = asdict(self)
        j.update(days=list(self.days), start=self.start.strftime("%H:%M"), end=self.end.strftime("%H:%M"),
                 first=self.first.isoformat(), until=self.until.isoformat(),
                 exdates=sorted(d.isoformat() for d in self.exdates),
                 overrides=[[d.isoformat(), a.strftime("%H:%M"), b.strftime("%H:%M")] for d, a, b in self.overrides],
                 rrule_extra=[list(x) for x in self.rrule_extra], rdates=sorted(x.isoformat() for x in self.rdates))
        return j


def _local(p, tz) -> datetime:
    w = I.parse_when(p, tz)
    if not isinstance(w, datetime):
        raise ValueError(f"{p.name} is an all-day date, not a school-day time block")
    return w.astimezone(tz)


def state_from_ics(text: str, tz) -> State:
    """iCloud resource read back -> semantic state (TZID and UTC forms read the same)."""
    cal = I.parse(text)
    m = I.master(cal)
    st, en = _local(m.get("DTSTART"), tz), _local(m.get("DTEND"), tz)
    rr = m.get("RRULE")
    if rr is None:
        raise ValueError("not a recurring series")
    rule = dict(x.split("=", 1) for x in rr.value.split(";") if "=" in x)
    u = rule.get("UNTIL", "")
    if len(u) == 8:
        until = date(int(u[:4]), int(u[4:6]), int(u[6:8]))
    else:
        until = _local(I.Prop("UNTIL", {} if u.endswith("Z") else {"TZID": tz.key}, u), tz).date()
    ex = frozenset(_local(I.Prop("EXDATE", p.params, v.strip()), tz).date()
                   for p in m.all("EXDATE") for v in p.value.split(",") if v.strip())
    ov = sorted((_local(e.get("RECURRENCE-ID"), tz).date(), _local(e.get("DTSTART"), tz).time(),
                 _local(e.get("DTEND"), tz).time()) for e in cal.events() if e.get("RECURRENCE-ID") is not None)

    def txt(name):
        p = m.get(name)
        return I.unescape_text(p.value) if p is not None else ""
    rd = frozenset(_local(I.Prop("RDATE", p.params, v.strip()), tz) for p in m.all("RDATE")
                   for v in p.value.split(",") if v.strip())
    extra = tuple(sorted((k.upper(), v.upper()) for k, v in rule.items() if k.upper() not in ("BYDAY", "UNTIL", "WKST")))
    return State(title=txt("SUMMARY"), location=txt("LOCATION"), description=txt("DESCRIPTION"),
                 days=tuple(x for x in WD if x in rule.get("BYDAY", "").split(",")),
                 start=st.time(), end=en.time(), first=st.date(), until=until, exdates=ex, overrides=tuple(ov),
                 rrule_extra=extra, rdates=rd)


def build_ics(st: State, uid: str, tz, *, now: datetime, sequence: int = 0) -> str:
    """Semantic state -> full resource text. Bounded + single UTC offset (W._utc_safe) -> all UTC; otherwise keep TZID. No VALARM."""
    s0 = datetime.combine(st.first, st.start, tzinfo=tz)
    e0 = datetime.combine(st.first, st.end, tzinfo=tz)
    until = datetime.combine(st.until, st.start, tzinfo=tz)
    # rrule_extra is written back verbatim (when retiring a segment keep the existing FREQ / INTERVAL; never silently switch to weekly)
    head = ";".join(f"{k}={v}" for k, v in sorted(st.rrule_extra, key=lambda kv: (kv[0] != "FREQ", kv[0])))
    rrule = f"{head};BYDAY={','.join(st.days)};UNTIL={I.utc_stamp(until)}"
    text = I.new_series(uid=uid, summary=st.title, start=s0, end=e0, rrule=rrule, tzid=tz.key, now=now,
                        location=st.location, description=st.description)
    if st.rdates:
        cal = I.parse(text)
        I.master(cal).props.append(I.Prop("RDATE", {}, ",".join(I.utc_stamp(x) for x in sorted(st.rdates))))
        text = I.serialize(cal)
    for d in sorted(st.exdates):
        text = I.add_exdate(text, datetime.combine(d, st.start, tzinfo=tz), now=now)
    for d, a, b in st.overrides:
        text = I.add_override(text, datetime.combine(d, st.start, tzinfo=tz), datetime.combine(d, a, tzinfo=tz),
                              datetime.combine(d, b, tzinfo=tz), now=now)
    cal = I.parse(text)
    for e in cal.events():                                   # add_* bumps each time; full rebuild, uniform sequence numbers
        e.set("SEQUENCE", str(sequence))
        e.props = [p for p in e.props if p.name != "LAST-MODIFIED"]
    text = I.serialize(cal)
    ok, _why = W._utc_safe({}, st.occurrences(), s0, e0, tz)
    return W.to_utc_text(text, tz) if ok else text


# ---------------- desired state ----------------

def school_year_bounds(today: date, conf: Conf) -> tuple[int, date, date]:
    sy = S.school_year_start(today)
    lo = max(date(sy, 9, 1), conf.start_from)
    return sy, lo, date(sy + 1, *conf.end_md)


def uid_for(seg: Segment, sy: int) -> str:
    return f"{UID_PREFIX}{seg.key}-{sy}"


def closed_days(events_list: list[dict], lo: date, hi: date) -> dict[date, list[str]]:
    """Weekdays in lo..hi closed per the school calendar -> {date: [closure reason summaries]} (campus by that day's grade)."""
    out: dict[date, list[str]] = {}
    d = lo
    while d <= hi:
        if d.weekday() < 5:
            basis = S.closure_basis(events_list, d, S.campus_for_grade(S.grade_for_date(d)))
            if basis:
                names: list[str] = []
                for e in basis:                         # HA calendar and newsletter often state the same event; case differences count as one
                    t = str(e.get("summary") or "")
                    if t.lower() not in {x.lower() for x in names}:
                        names.append(t)
                out[d] = names
        d += timedelta(days=1)
    return out


def desired(seg: Segment, conf: Conf, today: date, *, closed: dict[date, list[str]], family: set[date],
            current: State | None, until: date | None = None, covered: date | None = None,
            revoke: set[str] | None = None) -> State | None:
    """This segment's desired shape for the school year; no remaining days this year -> None. Past exceptions are carried over from current.
    New series (current=None) start today, never at the start of the year (past holidays have no exceptions to carry over and would show as school days).
    until = how far the series is scheduled (trusted coverage edge from `_plan`; None = end of year); covered = how far today's snapshot is trusted (None = unlimited).
    Existing future exceptions (EXDATE / family-day overrides) beyond covered are kept; within covered, ones missing from the snapshot are revoked only if listed in revoke
    (`ex:<date>` / `fam:<date>`, two consecutive matching days, `settle_obs`); revoke=None = all allowed (pure-function use)."""
    _sy, lo, hi = school_year_bounds(today, conf)
    end = min(hi, until) if until else hi
    first = max(lo, current.first if current else today)
    while WD[first.weekday()] not in seg.days:
        first += timedelta(days=1)
    if first > end:
        return None
    base = State(title=seg.title, location=seg.location, description=DESC, days=seg.days, start=seg.start,
                 end=seg.end, first=first, until=end)
    occ = set(base.occurrences())

    def can(kind: str, d: date) -> bool:
        return (covered is None or d <= covered) and (revoke is None or f"{kind}:{d.isoformat()}" in revoke)
    ex = {d for d in occ if d >= today and d in closed}
    ex |= {d for d in (current.exdates if current else ()) if d in occ and (d < today or not can("ex", d))}
    ov = {d: v for d, v in (current.ov() if current else {}).items()
          if d in occ and (d < today or (d not in ex and not can("fam", d)))}
    if seg.family_day and seg.family_day != (seg.start, seg.end):
        ov.update({d: seg.family_day for d in occ if d >= today and d in family and d not in ex})
    return State(**{**base.__dict__, "exdates": frozenset(ex),
                    "overrides": tuple(sorted((d, a, b) for d, (a, b) in ov.items()))})


def _first_day(e: dict) -> date:
    try:
        return date.fromisoformat(str(e.get("start") or "")[:10])
    except ValueError:
        return date.max


def trusted_until(events_list: list[dict], today: date, gap: int = COVERAGE_GAP_DAYS) -> date:
    """How far the snapshot is trusted: walk forward from today over days covered by events (any campus), stopping at a gap of gap days or more. Nothing connects -> yesterday.
    Only decides how far to schedule; it does not prove completeness before that (missing earlier closures are covered by "revocation needs two consecutive days")."""
    cur = today - timedelta(days=1)
    for a, b in sorted((_first_day(e), _last_day(e)) for e in events_list):
        if b < today or a == date.max:
            continue
        if a > cur + timedelta(days=gap):
            break
        cur = max(cur, b)
    return cur


def obs_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "calendar" / "school_day_obs.json"


def settle_obs(candidates: set[str], today: date, path: Path | None = None, *,
               extents: dict[str, str] | None = None, record: bool = True) -> dict[str, str]:
    """Revocation candidates -> {key: largest extent seen during observation} revocable today: first seen before today and seen every day since (last seen = today or yesterday;
    a one-day gap restarts from today). Candidates are stored as {key: [first, max extent, last]}; non-candidates are dropped.
    extents = this run's candidate extents (edge shrink `cov`: shrink only to the farthest edge seen across consecutive days, never to a shorter edge seen once).
    record=False (manual dry run without observe / newsletter unreadable) or dev / dispatch sessions (DISPATCH_SESSION_ENV): read only, no recording."""
    path = path or obs_path()
    extents = extents or {}
    try:
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        old = {}
    t, y = today.isoformat(), (today - timedelta(days=1)).isoformat()
    old = {k: v for k, v in old.items() if isinstance(v, list) and len(v) == 3 and all(isinstance(x, str) for x in v)
           and v[2] >= y}                                          # observations with a gap of more than one day are void
    new = {k: [old[k][0], max(old[k][1], extents.get(k, "")), t] if k in old else [t, extents.get(k, ""), t]
           for k in sorted(candidates)}
    ok = {k: new[k][1] for k in candidates if k in old and old[k][0] < t}
    if record and new != old and not os.environ.get(DISPATCH_SESSION_ENV):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(new, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    return ok


def revoke_candidates(cur: State, today: date, covered: date, *, closed: dict[date, list[str]],
                      family: set[date]) -> set[str]:
    """Exceptions of the existing series from today up to covered that this snapshot no longer supports -> candidate keys."""
    out = {f"ex:{d.isoformat()}" for d in cur.exdates if today <= d <= covered and d not in closed}
    out |= {f"fam:{d.isoformat()}" for d in cur.ov() if today <= d <= covered and d not in family and d not in closed}
    return out


def plan_until(cur: State | None, covered: date, hi: date, today: date, *, shrink_ok: bool) -> date:
    """How far this series is scheduled: extend immediately (but not by less than EXTEND_STEP_DAYS, except at year end / when the series has no days left from today);
    shrinking needs shrink_ok (two consecutive matching days), otherwise keep as is."""
    want = min(covered, hi)
    if cur is None:
        return want
    if cur.until < want:
        if want < hi and cur.until >= today and want - cur.until < timedelta(days=EXTEND_STEP_DAYS):
            return cur.until
        return want
    return want if shrink_ok else min(cur.until, hi)


def family_days_from_calendar(ctx, lo: date, hi: date) -> set[date]:
    """All-day "Mia school family day (EXS)" events written to the family calendar (from Klasso / email / announcements)."""
    from .. import school_family_day as FD
    tz = home_tz()
    a, b = datetime.combine(lo, time.min, tzinfo=tz), datetime.combine(hi + timedelta(days=1), time.min, tzinfo=tz)
    out: set[date] = set()
    for res in W.caldav(ctx, "report", start=I.utc_stamp(a), end=I.utc_stamp(b))["resources"]:
        try:
            for e in I.parse(res["ics"]).events():
                p, t = e.get("DTSTART"), e.get("SUMMARY")
                if p is None or t is None or I.unescape_text(t.value) != FD.TITLE:
                    continue
                d = I.parse_when(p)
                if not isinstance(d, datetime) and lo <= d <= hi:
                    out.add(d)
        except ValueError:
            continue
    return out


def _fmt(d: date) -> str:
    return f"{d:%m-%d}(周{WD_CN[d.weekday()]})"


def _wd(days: tuple[str, ...]) -> str:
    return "".join(WD_CN[WD.index(x)] for x in days)


def _slots(items: list[tuple[str, time, time]]) -> str:
    return "、".join(f"{t} {a:%H:%M}–{b:%H:%M}" for t, a, b in sorted(items, key=lambda x: (x[1], x[0])))


def _closure_ranges(closed: dict[date, list[str]], lo: date, hi: date) -> str:
    """Closure days in lo..hi merged into ranges by "consecutive weekdays + same reason": 12-16(Wed)–01-05(Tue) EC: Christmas Break (weekdays rendered in Chinese)."""
    out: list[list] = []
    for d in sorted(x for x in closed if lo <= x <= hi):
        why = "、".join(closed[d])
        if out and out[-1][2] == why and all(x.weekday() >= 5 for x in
                                              (out[-1][1] + timedelta(days=i) for i in range(1, (d - out[-1][1]).days))):
            out[-1][1] = d
        else:
            out.append([d, d, why])
    return ";".join((_fmt(a) if a == b else f"{_fmt(a)}–{_fmt(b)}") + f" {w}" for a, b, w in out)


REVOKED_WHY = "校历里这天的停课撤了(连续两天都没看到)"
REVOKED_FAM_WHY = "学校家庭日撤了(连续两天都没看到)"


def changes(before: dict[str, State | None], after: dict[str, State | None], today: date, *,
            closed: dict[date, list[str]], family: set[date], revoked: frozenset[str] | set[str] = frozenset(),
            removed: frozenset[str] | set[str] = frozenset()) -> list[dict]:
    """Per-day diff (only segments that existed in before; new segments have no "before" and are not changes) -> [{date, before, after, why, line}].
    Changed scheduling edge (series UNTIL): no per-day list beyond the edge, just one line "scheduled to X" / "not scheduled from X" (closures in the extension are merged into ranges).
    revoked = exception keys revoked this run (`ex:<date>` / `fam:<date>`), used as that day's reason; removed = segments deleted from config."""
    out: list[dict] = []
    keys = []
    for k, v in before.items():
        if v is None:
            continue
        a = after.get(k)
        if a is None or k in removed:
            out.append({"date": "", "before": "", "after": "", "why": "配置里删了这一段",
                        "line": f"{v.title}(每周{_wd(v.days)} {v.start:%H:%M}–{v.end:%H:%M})以后不再出现(配置里删了这一段)"})
        elif a.pattern() != v.pattern():
            out.append({"date": "", "before": "", "after": "", "why": "作息改了",
                        "line": f"{v.title}:每周{_wd(v.days)} {v.start:%H:%M}–{v.end:%H:%M} → "
                                f"{a.title} 每周{_wd(a.days)} {a.start:%H:%M}–{a.end:%H:%M}(以后都按新的)"})
        else:
            keys.append(k)
    old_edge = max((before[k].until for k in keys), default=None)
    new_edge = max((after[k].until for k in keys), default=None)
    edge = min(old_edge, new_edge) if keys else None
    day_b: dict[date, list] = {}
    day_a: dict[date, list] = {}
    for k in keys:
        for src, dst in ((before[k], day_b), (after[k], day_a)):
            for d, (a, b) in src.schedule(today).items():
                if d <= edge:
                    dst.setdefault(d, []).append((src.title, a, b))
    for d in sorted(set(day_b) | set(day_a)):
        b0, a0 = sorted(day_b.get(d, [])), sorted(day_a.get(d, []))
        if b0 == a0:
            continue
        iso = d.isoformat()
        why = ("、".join(closed[d]) if d in closed else "学校家庭日" if d in family
               else REVOKED_WHY if f"ex:{iso}" in revoked else REVOKED_FAM_WHY if f"fam:{iso}" in revoked else "")
        old = _slots(b0) or "没有安排"
        new = _slots(a0) if a0 else ("不上学,这天不出现" if d in closed else "这天不再有安排")
        prev = out[-1] if out and out[-1].get("closed_run") else None
        if (d in closed and prev and prev["why"] == why
                and all(x.weekday() >= 5 for x in (date.fromisoformat(prev["dates"][-1]) + timedelta(days=i)
                                                    for i in range(1, (d - date.fromisoformat(prev["dates"][-1])).days)))):
            prev["dates"].append(iso)          # consecutive closures (winter break) merge into one line; never spam the EXS group per day
            prev["line"] = f"{_fmt(date.fromisoformat(prev['dates'][0]))}–{_fmt(d)}:不上学,这几天都不出现({why})"
            continue
        line = f"{_fmt(d)}:{old} → {new}" + (f"({why})" if why else "")
        out.append({"date": iso, "dates": [iso], "before": old, "after": new, "why": why, "line": line,
                    "closed_run": d in closed and not a0})
    for x in out:
        x.pop("closed_run", None)
    if keys and new_edge > old_edge and new_edge >= today:
        rng = _closure_ranges(closed, max(old_edge + timedelta(days=1), today), new_edge)
        out.append({"date": "", "before": "", "after": "", "why": "校历发布到更远",
                    "line": f"上学日时间段排到 {_fmt(new_edge)}(EXS 校历 / 学校通讯发布到这天,更远的发布后再排)"
                            + (f";其间不上学:{rng}" if rng else "")})
    elif keys and new_edge < old_edge and old_edge >= today:
        out.append({"date": "", "before": "", "after": "", "why": "校历覆盖往回缩",
                    "line": f"{_fmt(max(new_edge + timedelta(days=1), today))} 起校历还没发布,先不排"
                            f"(之前排到 {_fmt(old_edge)};连续两天都只看到这里)"})
    return out


# ---------------- capability calendar.school_day_sync ----------------

def _retire(cur: State, today: date) -> tuple[State | None, str]:
    """A series that should have no further days: not started -> delete entirely; started -> UNTIL = yesterday (past records kept)."""
    if cur.first >= today:
        return None, "delete"
    last = today - timedelta(days=1)
    return State(**{**cur.__dict__, "until": last, "exdates": frozenset(d for d in cur.exdates if d <= last),
                    "overrides": tuple(x for x in cur.overrides if x[0] <= last)}), "update"


def _seq(ics_text: str) -> int:
    sp = I.master(I.parse(ics_text)).get("SEQUENCE")
    return int(sp.value or 0) + 1 if sp is not None else 1


def _plan(params: dict, ctx) -> dict:
    tz = home_tz()
    today = ctx.now().astimezone(tz).date()
    conf = load_conf()
    sy, lo, hi = school_year_bounds(today, conf)
    evs = S.calendar_snapshot({}, ctx)["events"]
    if not evs:
        raise BeforeEffectError("EXS school calendar returned no events (HA subscription may be broken); calendar left untouched, otherwise holidays would be written back as school days")
    from .. import school_family_day as FD
    campus = S.campus_for_grade(S.grade_for_date(today))
    incomplete: list[dict] = []
    try:
        news, incomplete = KD.fetch_issues(today, campus)      # newsletter Upcoming Key Dates (winter break etc. not yet in the HA calendar)
        evs = list(evs) + news
        news_ok = True
    except KD.Unavailable:
        news_ok = False                                        # newsletter contents unknown: revoke nothing and record no observations this run
    # A Key Dates line we cannot parse might be a closure -> freeze revocation / observation as if unreadable;
    # newsletter events still add closures, but the whole newsletter (including the earlier complete issue: the unparsed line may fall in its range) is not used to extend the edge
    news_full = news_ok and not incomplete
    closed = closed_days(evs, today, hi)
    covered = trusted_until([e for e in evs if news_full or e.get("source") != "newsletter"], today)
    family = set(FD.days_from_events(evs, today, lambda e: S.applies_to_campus(e, campus)))
    family |= family_days_from_calendar(ctx, today, hi)
    got = {}
    for seg in conf.segments:
        uid = uid_for(seg, sy)
        href = W.href_for(uid)
        g = W.caldav(ctx, "get", href=href)
        got[seg.key] = (seg, uid, href, g, state_from_ics(g["ics"], tz) if g.get("found") else None)
    cands: set[str] = set()
    for _seg, _u, _h, _g, cur in got.values():
        if cur is not None:
            cands |= revoke_candidates(cur, today, covered, closed=closed, family=family)
            if cur.until > max(covered, today - timedelta(days=1)) and cur.schedule(today):
                cands.add("cov")
    ok = settle_obs(cands, today, extents={"cov": covered.isoformat()}, record=bool(params.get("observe")) and news_full)
    if not news_full:
        ok = {}
    segs, before, after = [], {}, {}
    for seg, uid, href, g, cur in got.values():
        # shrink only to the farthest edge seen across consecutive days (both days agree on "at most up to here")
        cov_k = max(covered, date.fromisoformat(ok["cov"])) if ok.get("cov") else covered
        until = plan_until(cur, cov_k, hi, today, shrink_ok="cov" in ok)
        want = desired(seg, conf, today, closed=closed, family=family, current=cur, until=until, covered=covered,
                       revoke=set(ok)) if until >= today else None
        if want is None and cur is not None and cur.schedule(today):
            want, action = _retire(cur, today)                 # coverage shrank before today / no days left this year: stop from today
        elif want is None:
            action = "same"                     # no days left for this segment this year; existing resource kept (past records)
        elif cur is None:
            action = "create"
        else:
            action = "same" if cur == want else "update"
        before[seg.key] = cur
        after[seg.key] = want if want is not None else (
            State(**{**cur.__dict__, "until": today - timedelta(days=1)}) if cur is not None else None)
        segs.append({"key": seg.key, "uid": uid, "href": href, "action": action, "etag": g.get("etag", ""),
                     "want": want.to_json() if want else None, "seq": _seq(g["ics"]) if g.get("found") else 0,
                     "_want": want})
    removed = set()
    for o in _orphans(ctx, conf, sy, today, hi, tz):
        before[o["key"]], after[o["key"]] = o.pop("_cur"), o["_want"]
        removed.add(o["key"])
        segs.append(o)
    return {"today": today.isoformat(), "school_year": sy, "segments": segs,
            "changes": changes(before, after, today, closed=closed, family=family, revoked=set(ok), removed=removed),
            "closed": {d.isoformat(): v for d, v in sorted(closed.items())},
            "family_days": sorted(d.isoformat() for d in family), "covered_until": covered.isoformat(),
            "revoke_pending": sorted(cands - set(ok)), "revoked": sorted(ok), "newsletter_ok": news_ok,
            "newsletter_incomplete": incomplete}


def _last_day(e: dict) -> date:
    """Last day covered by calendar events (all-day event end is exclusive)."""
    st, en = str(e.get("start") or "")[:10], str(e.get("end") or "")[:10]
    try:
        d0 = date.fromisoformat(st)
        d1 = date.fromisoformat(en) if en else d0
    except ValueError:
        return date.min
    return max(d0, d1 - timedelta(days=1)) if len(str(e.get("end") or "")) == 10 else max(d0, d1)


def _orphans(ctx, conf: Conf, sy: int, today: date, hi: date, tz) -> list[dict]:
    """Gideon-created school-day series of this year whose segment is gone from config: still has days from today -> retire (UNTIL=yesterday) or delete (not started)."""
    keys = {s.key for s in conf.segments}
    suffix = f"-{sy}"
    a, b = datetime.combine(today, time.min, tzinfo=tz), datetime.combine(hi + timedelta(days=1), time.min, tzinfo=tz)
    out = []
    for res in W.caldav(ctx, "report", start=I.utc_stamp(a), end=I.utc_stamp(b))["resources"]:
        try:
            m = I.master(I.parse(res["ics"]))
            uid = m.get("UID").value if m.get("UID") else ""
            if not (uid.startswith(UID_PREFIX) and uid.endswith(suffix)):
                continue
            key = uid[len(UID_PREFIX):-len(suffix)]
            if key in keys:
                continue
            cur = state_from_ics(res["ics"], tz)
        except ValueError:
            continue
        if not cur.schedule(today):
            continue
        seq = _seq(res["ics"])
        want, action = _retire(cur, today)
        out.append({"key": key, "uid": uid, "href": res["href"], "action": action, "etag": res.get("etag", ""),
                    "want": want.to_json() if want else None, "seq": seq, "_want": want, "_cur": cur, "orphan": True})
    return out


def plan_sig(segments: list[dict]) -> str:
    """Plan signature: each segment's key / action / current ETag / desired state. Same signature = same situation and same writes (the watcher derives request_id from it and the real run checks it)."""
    import hashlib
    import json
    body = json.dumps([[x["key"], x["action"], x.get("etag"), x.get("want")] for x in segments], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def sync(params: dict, ctx) -> dict:
    """Reconcile: compute desired -> compare with iCloud -> write only changed segments. Error before the first write = failed; after any write = unknown."""
    tz = home_tz()
    plan = W._prepare(_plan, params, ctx)
    plan["sig"] = plan_sig(plan["segments"])
    if params.get("expect") and params["expect"] != plan["sig"]:
        # The calendar changed after the watcher's dry-run plan: do not write the stale plan (the notification would not match what was written)
        raise BeforeEffectError("situation differs from the plan (school calendar or calendar just changed); nothing written, next run recomputes")
    now = datetime.now(timezone.utc)
    dry = bool(params.get("dry_run"))
    written = 0
    for s in plan["segments"]:
        want = s.pop("_want")
        if s["action"] == "same" or dry:
            continue
        try:
            if s["action"] == "delete":
                r = W.caldav(ctx, "delete", href=s["href"], if_match=s["etag"])
            else:
                text = W._prepare(build_ics, want, s["uid"], tz, now=now, sequence=s["seq"])
                r = W.caldav(ctx, "put", href=s["href"], ics=text, if_match=s["etag"] if s["action"] == "update" else None)
            if not r.get("ok"):
                why = ("calendar just changed by someone else / already exists (412)" if r.get("precondition_failed") else f"HTTP {r.get('status')}")
                raise BeforeEffectError(f"segment {s['key']} not written: {why}")
        except BeforeEffectError as e:
            if written == 0:
                raise BeforeEffectError(f"{e}; nothing written, next run re-reads and reconciles") from e
            # other segments already written: the call is no longer side-effect free -> plain exception = unknown
            raise RuntimeError(f"{e}; {written} segment(s) already written, state uncertain; do not rerun with the same request_id, the next run re-reads and reconciles") from e
        s["etag"] = r.get("etag", "")
        written += 1
    return {**plan, "dry_run": dry, "written": written}


def verify_sync(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Read back every written segment: semantic state == desired and no VALARM. Dry-run / nothing written -> no readback."""
    if result.get("dry_run") or not result.get("written"):
        return True, {"readback": "nothing written, no readback needed"}
    tz = home_tz()
    bad = []
    for s in result["segments"]:
        if s["action"] == "same":
            continue
        g = W.caldav(ctx, "get", href=s["href"])
        if s["action"] == "delete":
            if g.get("found"):
                bad.append(f"{s['key']}: still present")
            continue
        if not g.get("found"):
            bad.append(f"{s['key']}: not found")
            continue
        got = state_from_ics(g["ics"], tz).to_json()
        if got != s["want"] or I.has_alarm(g["ics"]):
            bad.append(f"{s['key']}: content mismatch")
    return not bad, {"readback": "ok" if not bad else ";".join(bad)}
