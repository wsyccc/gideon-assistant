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

- Per-segment last day / pause: a config segment's `until` = last day;
  `pause = [{from, resume}]`, an empty resume = not decided yet. An open-ended pause = series UNTIL ends the day before it (⛔ no EXDATE per day for the whole year);
  a pause with a resume date = EXDATE for those days (including past ones: the series is lengthened on resume and the gap must not show as attended). The daily reconciliation computes it this way, ⛔ never adds them back.
  Runtime pause changes (decision card / a sentence to Elsa) go through capability `calendar.school_day_pause`, which writes the override file `<state>/calendar/school_day_pause.json`
  (replaces the config's pause per segment) and reconciles right away.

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

from .. import calendar_reconcile as RC
from ..core.executor import DISPATCH_SESSION_ENV, BeforeEffectError, RetryableBeforeEffectError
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
RELEASE_DAYS = 3              # a pause override's `was` (pause removed / shortened) applies at most this many days after writing (dropped once the pause capability's own reconciliation succeeds)


@dataclass(frozen=True)
class Segment:
    key: str
    title: str
    days: tuple[str, ...]
    start: time
    end: time
    location: str = ""
    family_day: tuple[time, time] | None = None
    until: date | None = None                                     # segment's last day (no occurrences after it)
    pauses: tuple[tuple[date, date | None], ...] = ()             # (first paused day, resume day | None = not decided)
    released: tuple[tuple[date, date | None], ...] = ()           # ranges paused earlier, now removed / shortened (override file `was`; may overlap)

    def freed(self, d: date) -> bool:
        """d was removed by a pause and no longer is: drop that EXDATE at once (config decides, ⛔ don't wait for two matching days of school calendar)."""
        return not self.paused(d) and any(a <= d and (b is None or d < b) for a, b in self.released)

    def cap(self) -> date | None:
        """Latest day this segment is scheduled: min(last day, day before an open-ended pause); neither -> None."""
        c = [self.until] if self.until else []
        c += [a - timedelta(days=1) for a, b in self.pauses if b is None]
        return min(c) if c else None

    def paused(self, d: date) -> bool:
        """d falls in a pause (with resume: [from, resume); open-ended: from `from` on)."""
        return any(a <= d and (b is None or d < b) for a, b in self.pauses)


@dataclass(frozen=True)
class Conf:
    start_from: date
    end_md: tuple[int, int]
    segments: tuple[Segment, ...]
    follow: tuple[tuple[str, tuple[str, ...]], ...] = ()          # [follow] groups: (name, (segment key, …))


def _hm(s: str) -> time:
    return time.fromisoformat(s.strip())


def parse_pauses(items, key: str) -> tuple[tuple[date, date | None], ...]:
    """[{from, resume?}] -> sorted (from, resume|None); resume not after from / two overlapping -> ValueError."""
    out = []
    for p in items or []:
        if not isinstance(p, dict) or not p.get("from"):
            raise ValueError(f"school_day segment {key}: each pause needs from: {p}")
        a = date.fromisoformat(str(p["from"]))
        b = date.fromisoformat(str(p["resume"])) if p.get("resume") else None
        if b is not None and b <= a:
            raise ValueError(f"school_day segment {key}: pause resume {b} is not after start {a}")
        out.append((a, b))
    out.sort(key=lambda x: x[0])
    for (a0, b0), (a1, _b1) in zip(out, out[1:]):
        if b0 is None or a1 < b0:
            raise ValueError(f"school_day segment {key}: pauses overlap: the one from {a0} has not resumed when another starts {a1}")
    return tuple(out)


def apply_overrides(conf: Conf, overrides: dict, today: date | None = None) -> Conf:
    """Runtime pause overrides (`read_overrides`) replace the config's pause per segment; segments not in the overrides are untouched.
    was (removed / shortened pauses) -> released: a one-off "add these days back now", dropped once the pause capability's reconciliation succeeds; if not (unknown result) left to later
    daily reconciliations, void RELEASE_DAYS days after writing (⛔ keeping it would stop requiring "two matching days" for later closure removals there, and edge extensions would skip the step)."""
    from dataclasses import replace

    def released(o: dict, key: str) -> tuple:
        at = str(o.get("at") or "")[:10]
        if today is not None and (not at or date.fromisoformat(at) < today - timedelta(days=RELEASE_DAYS)):
            return ()
        return parse_released(o.get("was"), key)
    segs = tuple(replace(x, pauses=parse_pauses(overrides[x.key]["pause"], x.key),
                         released=released(overrides[x.key], x.key)) if x.key in overrides else x
                 for x in conf.segments)
    return replace(conf, segments=segs)


def parse_released(items, key: str) -> tuple[tuple[date, date | None], ...]:
    """Override file `was`: [{from, resume?}] (may overlap, only used to tell "this day was removed by a pause")."""
    out = []
    for p in items or []:
        if not isinstance(p, dict) or not p.get("from"):
            raise ValueError(f"school_day segment {key}: each was needs from: {p}")
        out.append((date.fromisoformat(str(p["from"])), date.fromisoformat(str(p["resume"])) if p.get("resume") else None))
    return tuple(sorted(out, key=lambda x: (x[0], x[1] or date.max)))


def pauses_json(pauses) -> list[dict]:
    return [{"from": a.isoformat(), "resume": b.isoformat() if b else ""} for a, b in pauses]


def load_conf(path: Path = CONFIG) -> Conf:
    """The config itself (runtime pause overrides are layered on by `apply_overrides`)."""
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
        pz = parse_pauses(s.get("pause"), s["key"])
        segs.append(Segment(key=s["key"], title=s["title"], days=days, start=st, end=en,
                            location=s.get("location") or "", family_day=fam,
                            until=date.fromisoformat(str(s["until"])) if s.get("until") else None, pauses=pz))
    if not segs:
        raise ValueError("school_day.toml has no [[segment]]")
    m, d = (int(x) for x in raw["school_year_end"].split("-"))
    follow = []
    for name, ks in (raw.get("follow") or {}).items():
        if not ks or any(k not in keys for k in ks):
            raise ValueError(f"school_day.toml [follow] {name} points to a missing segment: {ks}")
        follow.append((str(name).lower(), tuple(ks)))
    return Conf(start_from=date.fromisoformat(raw["start_from"]), end_md=(m, d), segments=tuple(segs),
                follow=tuple(follow))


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
    ex |= {d for d in (current.exdates if current else ()) if d in occ
           and (d < today or not (can("ex", d) or (seg.freed(d) and (covered is None or d <= covered))))}
    # ↑ days whose pause was removed / shortened: added back at once within trusted calendar coverage (closures added on the line above; ⛔ never treat as school days beyond it)
    ex |= {d for d in occ if seg.paused(d)}          # paused days (including past ones: ⛔ the gap must not show as attended when resume lengthens the series)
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
                      family: set[date], seg: Segment | None = None) -> set[str]:
    """Exceptions of the existing series from today up to covered that this snapshot no longer supports -> candidate keys (paused / just-unpaused days don't count: config decides them, not the school calendar)."""
    out = {f"ex:{d.isoformat()}" for d in cur.exdates if today <= d <= covered and d not in closed
           and not (seg and (seg.paused(d) or seg.freed(d)))}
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


def _pause_words(seg: Segment, d: date) -> str:
    """Why the segment no longer appears from d: pause (resume date / undecided) or last day."""
    for a, b in seg.pauses:
        if a <= d and (b is None or d < b):
            return f"暂停,{_fmt(b)} 起恢复" if b else "暂停(恢复日待定)"
    return "不再出现(最后一天已过)" if seg.until and d > seg.until else "不再出现"


REVOKED_WHY = "校历里这天的停课撤了(连续两天都没看到)"
REVOKED_FAM_WHY = "学校家庭日撤了(连续两天都没看到)"


def changes(before: dict[str, State | None], after: dict[str, State | None], today: date, *,
            closed: dict[date, list[str]], family: set[date], revoked: frozenset[str] | set[str] = frozenset(),
            removed: frozenset[str] | set[str] = frozenset(), pauses: dict[str, Segment] | None = None,
            follow: list[tuple[dict, dict]] | tuple = (), follow_titles: list[str] | tuple = (),
            follow_notes: list[str] | tuple = ()) -> list[dict]:
    """Per-day diff (only segments that existed in before; new segments have no "before" and are not changes) -> [{date, before, after, why, line}].
    pauses = {segment key: segment config}: days a segment itself lost / regained by stopping / pausing / resuming are merged into one line.
    Changed scheduling edge (series UNTIL): no per-day list beyond the edge, just one line "scheduled to X" / "not scheduled from X" (closures in the extension are merged into ranges).
    revoked = exception keys revoked this run (`ex:<date>` / `fam:<date>`), used as that day's reason; removed = segments deleted from config.
    follow = activities that follow school days [(before {date: (title, start, end)}, after {…})]: merged into the same day's line (⛔ not a separate one);
    follow_titles = their titles (named in the edge-extension line); follow_notes = notes not listed per day (end-of-year cutoff)."""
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
    pauses = pauses or {}
    for k in keys:
        # per-segment pause / stop / resume: merge the days this segment lost / regained into one line, ⛔ don't flood the EXS group per day
        sb, sa = before[k].schedule(today), after[k].schedule(today)
        pz = pauses.get(k)
        gone = sorted(d for d in set(sb) - set(sa) if d <= edge and pz is not None
                      and (d > after[k].until or pz.paused(d)) and d not in closed)
        back = sorted(d for d in set(sa) - set(sb) if d <= edge and pz is not None and d > before[k].until)
        if gone:
            out.append({"date": "", "before": "", "after": "", "why": "暂停",
                        "line": f"{after[k].title}:{_fmt(gone[0])} 起{_pause_words(pz, gone[0])}"})
        if back:
            out.append({"date": "", "before": "", "after": "", "why": "恢复",
                        "line": f"{after[k].title}:{_fmt(back[0])} 起恢复(每周{_wd(after[k].days)} "
                                f"{after[k].start:%H:%M}–{after[k].end:%H:%M})"})
        skip = set(gone) | set(back)
        for src, dst in ((before[k], day_b), (after[k], day_a)):
            for d, (a, b) in src.schedule(today).items():
                if d <= edge and d not in skip:
                    dst.setdefault(d, []).append((src.title, a, b))
    for fb, fa in (follow if keys else ()):                 # followers: within the edge merged per day into that day's line; beyond it covered by the extension line along with EXS
        for src, dst in ((fb, day_b), (fa, day_a)):
            for d, slot in src.items():
                if d <= edge:
                    dst.setdefault(d, []).append(slot)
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
        fol = f"(含跟着 EXS 的 {'、'.join(dict.fromkeys(follow_titles))})" if follow_titles else ""
        out.append({"date": "", "before": "", "after": "", "why": "校历发布到更远",
                    "line": f"上学日时间段{fol}排到 {_fmt(new_edge)}(EXS 校历 / 学校通讯发布到这天,更远的发布后再排)"
                            + (f";其间不上学:{rng}" if rng else "")})
    elif keys and new_edge < old_edge and old_edge >= today:
        out.append({"date": "", "before": "", "after": "", "why": "校历覆盖往回缩",
                    "line": f"{_fmt(max(new_edge + timedelta(days=1), today))} 起校历还没发布,先不排"
                            f"(之前排到 {_fmt(old_edge)};连续两天都只看到这里)"})
    out += [{"date": "", "before": "", "after": "", "why": "跟着上学日走", "line": n} for n in follow_notes]
    return out


# ---------------- capability calendar.school_day_sync ----------------

def _retire(cur: State, today: date, cap: date | None = None) -> tuple[State | None, str]:
    """A series that should have no further days: not started -> delete entirely; started -> UNTIL = yesterday (past records kept).
    cap = the segment's last day / day before an open-ended pause (pause set in the past: end at cap, ⛔ ending yesterday would show the paused days as attended)."""
    last = today - timedelta(days=1) if cap is None else min(today - timedelta(days=1), cap)
    if cur.first > last:
        return None, "delete"
    return State(**{**cur.__dict__, "until": last, "exdates": frozenset(d for d in cur.exdates if d <= last),
                    "overrides": tuple(x for x in cur.overrides if x[0] <= last)}), "update"


def _seq(ics_text: str) -> int:
    sp = I.master(I.parse(ics_text)).get("SEQUENCE")
    return int(sp.value or 0) + 1 if sp is not None else 1


class SchoolDayJob(RC.Job):
    """Job of the calendar reconciliation subgraph: each method is what one graph step does."""
    def __init__(self, params: dict, ctx):
        self.params, self.ctx, self.dry = params, ctx, bool(params.get("dry_run"))
        self.written, self.conflicts, self.result = 0, [], None

    def source(self) -> str:
        return W._prepare(self._source)

    def current(self) -> None:
        W._prepare(self._current)

    def observe(self) -> None:
        W._prepare(self._observe)

    def plan(self) -> list:
        plan = self.planned = W._prepare(self._segments)
        plan["sig"] = plan_sig(plan["segments"])
        expect = self.params.get("expect")
        if expect and expect != plan["sig"]:
            # The calendar changed after the watcher's dry-run plan: do not write the stale plan (the notification would not match what was written)
            raise BeforeEffectError("situation differs from the plan (school calendar or calendar just changed); nothing written, next run recomputes")
        self.tz, self.now = home_tz(), datetime.now(timezone.utc)
        out = []
        for seg in plan["segments"]:
            extra = (seg.pop("_want"), seg.pop("_text", None), seg.pop("_redo", None))
            if seg["action"] != "same":
                out.append(RC.Step(seg["action"], apply=self._write_segment, data=(seg, *extra)))
        return out

    def _source(self) -> str:
        """School calendar ∪ newsletter: not a single calendar event -> skip the whole run; newsletter unreadable / has unparsed lines -> freeze revocation."""
        ctx = self.ctx
        today = self.today = ctx.now().astimezone(home_tz()).date()
        self.conf = apply_overrides(load_conf(), read_overrides(), today)
        self.sy, self.lo, self.hi = school_year_bounds(today, self.conf)
        evs = S.calendar_snapshot({}, ctx)["events"]
        if not evs:
            return RC.ABSENT
        self.campus = S.campus_for_grade(S.grade_for_date(today))
        self.incomplete = []
        try:
            news, self.incomplete = KD.fetch_issues(today, self.campus)    # newsletter Upcoming Key Dates (winter break etc. not yet in the HA calendar)
            evs = list(evs) + news
            self.news_ok = True
        except KD.Unavailable:
            self.news_ok = False                                # newsletter contents unknown: revoke nothing and record no observations this run
        self.evs = evs
        # A Key Dates line we cannot parse might be a closure -> freeze revocation / observation as if unreadable;
        # newsletter events still add closures, but the whole newsletter (including the earlier complete issue: the unparsed line may fall in its range) is not used to extend the edge
        return RC.FULL if self.news_ok and not self.incomplete else RC.PARTIAL

    def _current(self) -> None:
        """Closures / family days / trusted coverage edge + each segment's existing iCloud series."""
        from .. import school_family_day as FD
        ctx, today, evs, hi = self.ctx, self.today, self.evs, self.hi
        self.closed = closed_days(evs, today, hi)
        self.covered = trusted_until([e for e in evs if not self.frozen or e.get("source") != "newsletter"], today)
        family = set(FD.days_from_events(evs, today, lambda e: S.applies_to_campus(e, self.campus)))
        self.family = family | family_days_from_calendar(ctx, today, hi)
        self.got = {}
        for seg in self.conf.segments:
            uid = uid_for(seg, self.sy)
            href = W.href_for(uid)
            g = W.caldav(ctx, "get", href=href)
            self.got[seg.key] = (seg, uid, href, g, state_from_ics(g["ics"], home_tz()) if g.get("found") else None)

    def _observe(self) -> None:
        """Removing closures / family days / shrinking the edge needs two consecutive matching days (`settle_obs`); source missing / partial: neither record nor revoke."""
        today, covered = self.today, self.covered
        cands: set[str] = set()
        for seg, _u, _h, _g, cur in self.got.values():
            if cur is not None:
                cands |= revoke_candidates(cur, today, covered, closed=self.closed, family=self.family, seg=seg)
                if cur.until > max(covered, today - timedelta(days=1)) and cur.schedule(today):
                    cands.add("cov")
        ok = settle_obs(cands, today, extents={"cov": covered.isoformat()},
                        record=bool(self.params.get("observe")) and not self.frozen)
        self.cands, self.ok = cands, {} if self.frozen else ok

    def _segment(self, seg: Segment, uid: str, href: str, g: dict, cur: State | None) -> tuple[dict, State | None]:
        """One segment: desired state -> create / update / delete / same. -> (plan item, state after reconciliation)."""
        today, hi, ok, covered, cap = self.today, self.hi, self.ok, self.covered, seg.cap()
        # shrink only to the farthest edge seen across consecutive days (both days agree on "at most up to here")
        cov_k = max(covered, date.fromisoformat(ok["cov"])) if ok.get("cov") else covered
        until = plan_until(cur, cov_k, hi, today, shrink_ok="cov" in ok)
        if cur is not None and cap != cur.until and any(
                b is None and a == cur.until + timedelta(days=1) for a, b in seg.released):
            until = max(until, min(cov_k, hi))   # the series was cut short by an open-ended pause that is now removed / given a resume date: reschedule at once (⛔ don't wait for the extension step)
        if cap is not None:
            until = min(until, cap)                            # last day / open-ended pause: schedule up to the day before, the watcher ⛔ adds nothing back
        want = desired(seg, self.conf, today, closed=self.closed, family=self.family, current=cur, until=until,
                       covered=covered, revoke=set(ok)) if until >= today else None
        if want is None and cur is not None and (cur.schedule(today) or (cap is not None and cur.until > cap)):
            want, action = _retire(cur, today, cap)            # coverage shrank before today / no days left this year / pause: stop from today
        elif want is None:
            action = "same"                     # no days left for this segment this year; existing resource kept (past records)
        elif cur is None:
            action = "create"
        else:
            action = "same" if cur == want else "update"
        after = want if want is not None else (
            State(**{**cur.__dict__, "until": today - timedelta(days=1)}) if cur is not None else None)
        return ({"key": seg.key, "uid": uid, "href": href, "action": action, "etag": g.get("etag", ""),
                 "want": want.to_json() if want else None, "seq": _seq(g["ics"]) if g.get("found") else 0,
                 "_want": want}, after)

    def _segments(self) -> dict:
        ctx, conf, today, tz = self.ctx, self.conf, self.today, home_tz()
        segs, before, after = [], {}, {}
        for seg, uid, href, g, cur in self.got.values():
            item, after[seg.key] = self._segment(seg, uid, href, g, cur)
            before[seg.key] = cur
            segs.append(item)
        removed = set()
        for o in _orphans(ctx, conf, self.sy, today, self.hi, tz):
            before[o["key"]], after[o["key"]] = o.pop("_cur"), o["_want"]
            removed.add(o["key"])
            segs.append(o)
        fol = _followers(ctx, conf, after, today, self.lo, self.hi, tz)
        segs += fol["segments"]
        closed, family, ok = self.closed, self.family, self.ok
        return {"today": today.isoformat(), "school_year": self.sy, "segments": segs,
                "changes": changes(before, after, today, closed=closed, family=family, revoked=set(ok),
                                   removed=removed, pauses={sg.key: sg for sg in conf.segments},
                                   follow=fol["pairs"], follow_titles=fol["titles"], follow_notes=fol["notes"]),
                "closed": {d.isoformat(): v for d, v in sorted(closed.items())},
                "family_days": sorted(d.isoformat() for d in family), "covered_until": self.covered.isoformat(),
                "revoke_pending": sorted(self.cands - set(ok)), "revoked": sorted(ok), "newsletter_ok": self.news_ok,
                "newsletter_incomplete": self.incomplete}

    def _write_segment(self, step) -> None:
        """Write one segment (one segment per step). Error before the first write = failed; after any write = unknown."""
        s, want, text, redo = step.data
        ctx = self.ctx
        try:
            if s.get("follow"):                                 # follower: edit only markers / EXDATE / UNTIL on the original resource (⛔ no full rebuild)
                r = W.caldav(ctx, "put", href=s["href"], ics=text, if_match=s["etag"])
                again = redo() if r.get("precondition_failed") and redo else None
                if again:                                       # someone just changed it: re-read and recompute; what is announced unchanged -> write
                    s["want"] = again[2]
                    r = W.caldav(ctx, "put", href=s["href"], ics=again[0], if_match=again[1])
                if r.get("precondition_failed"):
                    s["action"] = "conflict"                    # still mismatched: write the rest, report at the end (the notification includes it)
                    self.conflicts.append(s["title"] or s["key"])
                    return
            elif s["action"] == "delete":
                r = W.caldav(ctx, "delete", href=s["href"], if_match=s["etag"])
            else:
                text = W._prepare(build_ics, want, s["uid"], self.tz, now=self.now, sequence=s["seq"])
                r = W.caldav(ctx, "put", href=s["href"], ics=text,
                             if_match=s["etag"] if s["action"] == "update" else None)
            if not r.get("ok"):
                why = ("calendar just changed by someone else / already exists (412)" if r.get("precondition_failed") else f"HTTP {r.get('status')}")
                raise W.reject_write(r, f"segment {s['key']} not written: {why}")
        except BeforeEffectError as e:
            if self.written == 0:
                msg = f"{e}; nothing written, next run re-reads and reconciles"      # temporary (timeout / 5xx / unreachable) keeps its class so the write graph queues a full retry
                raise (RetryableBeforeEffectError(msg, e.kind) if isinstance(e, RetryableBeforeEffectError)
                       else BeforeEffectError(msg)) from e
            # other segments already written: the call is no longer side-effect free -> plain exception = unknown
            raise RuntimeError(f"{e}; {self.written} segment(s) already written, state uncertain; do not rerun with the same request_id, the next run re-reads and reconciles") from e
        s["etag"] = r.get("etag", "")
        self.written += 1

    def readback(self) -> None:
        """Wrap up after writing: report conflicts (412) for the whole run; per-segment content readback is in the capability's verify_sync."""
        if not self.conflicts:                                  # the notification was written per plan but these were not: ⛔ don't report success
            return
        msg = f"{', '.join(self.conflicts)} just changed by someone else (412), differs from the plan after recompute, not written; next run re-reads and reconciles"
        if self.written == 0:
            raise BeforeEffectError(msg + "; nothing written")
        raise RuntimeError(msg + f"; {self.written} other segment(s) written, state uncertain; do not rerun with the same request_id")

    def persist(self) -> None:
        self.result = {**self.planned, "dry_run": self.dry, "written": self.written}


def _followers(ctx, conf: Conf, after: dict, today: date, lo: date, hi: date, tz) -> dict:
    """Activities following school days (school_follow): series carrying X-GIDEON-FOLLOWS are reconciled once against that group's **post-reconciliation** days.
    Groups not in the config are left alone. Written after the segments (follow=True in segments, same request_id / expect signature / readback)."""
    from . import school_follow as F
    groups = dict(conf.follow)
    days = {name: F.days_of([after.get(k) for k in keys], today) for name, keys in groups.items()}
    out: dict = {"segments": [], "pairs": [], "titles": [], "notes": []}
    for f, text in F.find(ctx, lo, hi, tz):
        if f.target not in groups:
            continue
        p = F.plan(f, text, days[f.target], today, hi, tz)
        out["pairs"].append((p.before, p.after))
        out["titles"].append(f.title)
        out["notes"] += p.notes
        out["segments"].append({"key": "follow:" + f.uid, "uid": f.uid, "href": f.href, "title": f.title,
                                "action": "update" if p.text else "same", "etag": f.etag, "want": p.want, "seq": 0,
                                "follow": True, "_want": None, "_text": p.text,
                                "_redo": _refollow(ctx, f.href, p, days[f.target], today, hi, tz)})
    return out


def _refollow(ctx, href: str, p0, days: set, today: date, hi: date, tz):
    """412 writing a follower series (someone just changed it): re-read and recompute once; write only if what is shown from today (announced to the EXS group) is as planned -> (text, ETag, want),
    otherwise None (⛔ announcing per the old plan without writing)."""
    from . import school_follow as F

    def redo():
        g = W.caldav(ctx, "get", href=href)
        if not g.get("found"):
            return None
        try:
            f = F.parse(g["ics"], tz, href=href, etag=g.get("etag", ""))
        except (ValueError, BeforeEffectError, AttributeError, TypeError):
            return None
        p = F.plan(f, g["ics"], days, today, hi, tz) if f is not None else None
        if p is None or p.text is None or (p.before, p.after, p.notes) != (p0.before, p0.after, p0.notes):
            return None
        return p.text, g.get("etag", ""), p.want
    return redo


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
    """Reconcile: compute desired -> compare with iCloud -> write only changed segments (which step runs = calendar reconciliation subgraph `calendar_reconcile`).
    Error before the first write = failed; after any write = unknown."""
    job = RC.run(SchoolDayJob(params, ctx))
    if job.level == RC.ABSENT:
        raise BeforeEffectError("EXS school calendar returned no events (HA subscription may be broken); calendar left untouched, otherwise holidays would be written back as school days")
    return job.result


def verify_sync(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Read back every written segment: semantic state == desired and no VALARM. Dry-run / nothing written -> no readback."""
    if result.get("dry_run") or not result.get("written"):
        return True, {"readback": "nothing written, no readback needed"}
    tz = home_tz()
    bad = []
    for s in result["segments"]:
        if s["action"] in ("same", "conflict"):
            continue
        g = W.caldav(ctx, "get", href=s["href"])
        if s["action"] == "delete":
            if g.get("found"):
                bad.append(f"{s['key']}: still present")
            continue
        if not g.get("found"):
            bad.append(f"{s['key']}: not found")
            continue
        if s.get("follow"):
            from . import school_follow as F
            why = F.readback_problem(g["ics"], s["want"], tz)
            if why:
                bad.append(f"{s.get('title') or s['key']}:{why}")
            continue
        got = state_from_ics(g["ics"], tz).to_json()
        if got != s["want"] or I.has_alarm(g["ics"]):
            bad.append(f"{s['key']}: content mismatch")
    return not bad, {"readback": "ok" if not bad else ";".join(bad)}


# ---------------- capability calendar.school_day_pause: per-segment pause / resume, write the override file and reconcile at once ----------------

def pause_path() -> Path:
    """Runtime pause overrides (server state dir, same machine as the daily reconciliation); replace config/school_day.toml's pause per segment."""
    return obs_path().parent / "school_day_pause.json"


def read_overrides(path: Path | None = None) -> dict:
    """{segment key: {"pause": [{from, resume}], "at", "request_id"}}. Broken file -> ValueError (⛔ treating as no pause would add paused segments back to the calendar)."""
    path = path or pause_path()
    if not path.exists():
        return {}
    j = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(j, dict) or not all(isinstance(v, dict) and isinstance(v.get("pause"), list) for v in j.values()):
        raise ValueError(f"{path.name} is malformed")
    return j


def _write_overrides(data: dict, path: Path | None = None) -> None:
    path = path or pause_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def new_pauses(cur: tuple, frm: date | None, resume: date | None, clear: bool) -> tuple:
    """Change this segment's pauses -> new pause list. clear = remove all; only resume = set the date for the open-ended one; from = add one:
    an old pause with the same from = edited (shorter or longer); overlapping other old pauses -> merged (⛔ don't lose their non-overlapping days).
    Invalid -> ValueError (the capability fails before any effect)."""
    if clear:
        return ()
    if frm is None:
        if resume is None:
            raise ValueError("give from (pause starting when) or resume (resuming when), or clear=true to remove all")
        open_ = [p for p in cur if p[1] is None]
        if not open_:
            raise ValueError("this segment has no open-ended pause, so which one to resume is unknown; give from to add a pause")
        a = open_[-1][0]
        if resume <= a:
            raise ValueError(f"resume {resume} is not after the pause start {a}")
        out = [p for p in cur if p != open_[-1]] + [(a, resume)]
    else:
        def hit(p) -> bool:
            return (resume is None or p[0] < resume) and (p[1] is None or frm < p[1])
        rest = [p for p in cur if p[0] != frm]
        merge = [p for p in rest if hit(p)] + [(frm, resume)]
        a = min(p[0] for p in merge)
        b = None if any(p[1] is None for p in merge) else max(p[1] for p in merge)
        out = [p for p in rest if not hit(p)] + [(a, b)]
    return parse_pauses([{"from": a.isoformat(), "resume": b.isoformat() if b else ""} for a, b in out], "?")


def _day(v) -> date | None:
    return date.fromisoformat(str(v)[:10]) if v not in (None, "") else None


def pause(params: dict, ctx) -> dict:
    """Pause / resume a segment: edit the override file -> reconcile at once (same as calendar.school_day_sync, writing changed segments).
    Reconciliation fails before the first write -> restore the override file, whole call failed; error after a write = unknown (override kept, the next daily run follows it)."""
    key = str(params.get("segment") or "").strip()
    old_file = W._prepare(read_overrides)
    today = ctx.now().astimezone(home_tz()).date()
    conf = W._prepare(apply_overrides, W._prepare(load_conf), old_file, today)   # with today: ⛔ an expired `was` must not be copied into the new file and live on
    seg = next((x for x in conf.segments if x.key == key), None)
    if seg is None:
        raise BeforeEffectError(f"no such segment: {key}; have " + ", ".join(f"{x.key}({x.title})" for x in conf.segments))
    want = W._prepare(new_pauses, seg.pauses, _day(params.get("from")), _day(params.get("resume")),
                      bool(params.get("clear")))
    was = [p for p in seg.released + seg.pauses if p[1] is None or p[1] > today]   # removed / shortened old pauses: drop those days' EXDATE at once
    new_file = {**old_file, key: {"pause": pauses_json(want), "was": pauses_json(sorted(set(was), key=lambda p: (p[0], p[1] or date.max))),
                                  "at": ctx.now().isoformat(timespec="seconds"), "request_id": ctx.request_id}}
    W._prepare(_write_overrides, new_file)
    try:
        plan = sync({"dry_run": True}, ctx)
        lines = [c["line"] for c in plan["changes"]]
        if lines:                                       # record before writing (as in the daily run): school-calendar-watch pushes to the EXS group next round per this receipt
            W._prepare(add_notes, lines, ctx.request_id)
        res = sync({"expect": plan["sig"]}, ctx)
    except BeforeEffectError:
        W._prepare(_write_overrides, old_file)          # nothing written to the calendar: restore the override, call not done (the recorded note is not pushed, receipt is failed)
        raise
    try:                                                # `was` is for this reconciliation only: delete on success (⛔ don't keep it, see apply_overrides)
        _write_overrides({**new_file, key: {k: v for k, v in new_file[key].items() if k != "was"}})
    except OSError:
        pass                                            # not deleted: void after RELEASE_DAYS days (calendar already written, ⛔ don't report the whole call as failed)
    return {"segment": key, "title": seg.title, "pause": pauses_json(want), "previous": pauses_json(seg.pauses),
            "sync": res, "notes": lines, "released": new_file[key]["was"]}


def notes_path() -> Path:
    """EXS group notes the pause capability records before writing (school-calendar-watch merges them into its pending each round and pushes after checking the receipt)."""
    return obs_path().parent / "school_day_notes.json"


def add_notes(lines: list[str], rid: str, path: Path | None = None) -> None:
    path = path or notes_path()
    try:
        cur = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except ValueError:
        cur = []
    cur = [x for x in cur if isinstance(x, dict) and x.get("line")]
    cur += [{"line": ln, "rid": rid} for ln in lines if {"line": ln, "rid": rid} not in cur]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def take_notes(path: Path | None = None) -> list[dict]:
    """Read the notes the pause capability recorded (the caller persists them in its own pending, then `clear_notes`). Broken file -> []."""
    path = path or notes_path()
    try:
        cur = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except (OSError, ValueError):
        return []
    return [{"line": str(x["line"]), "rid": str(x.get("rid") or "")} for x in cur if isinstance(x, dict) and x.get("line")]


def clear_notes(taken: list[dict], path: Path | None = None) -> None:
    """Delete only the taken ones (ones recorded after taking stay)."""
    path = path or notes_path()
    left = [x for x in take_notes(path) if x not in taken]
    if left:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(left, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    else:
        path.unlink(missing_ok=True)


def verify_pause(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Readback: the segment's pause in the override file is as requested, and the reconciled segments read back consistent."""
    got = (read_overrides().get(result["segment"]) or {}).get("pause")
    ok_sync, info = verify_sync({}, result.get("sync") or {}, ctx)
    ok = got == result["pause"] and ok_sync
    return ok, {"readback": "ok" if ok else f"override file={got};calendar={info.get('readback')}"}
