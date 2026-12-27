# -*- coding: utf-8 -*-
"""Activities that follow school (design: docs/design/school-follow.md).

Some weekly activities only happen when EXS is in session; that relation is stated when the activity is created, so school-day updates know about it.

- The relation is stored on the series itself: the master VEVENT carries `X-GIDEON-FOLLOWS:exs` (which school-day segment group, [follow] in `config/school_day.toml`);
  days removed because EXS is off are also recorded in `X-GIDEON-FOLLOW-SKIP:<YYYYMMDD,…>` (and written as EXDATE).
  An EXDATE not in SKIP = an occurrence someone else cancelled (teacher says no class one week → calendar.cancel_occurrence), ⛔ never restored.
- One rule (code): from today, a follower occurs ⇔ the EXS series also occurs that day (exs-mth / exs-fri after reconciliation).
  Nothing beyond the EXS scheduling edge (trusted coverage) — better missing than wrong, scheduled together with EXS. Ends at school_year_end (RRULE UNTIL).
  A removed occurrence that had been edited individually (RECURRENCE-ID, e.g. an old holiday shift to Thursday) → the override goes too.
- Maintained by calendar.school_day_sync (school-calendar-watch, daily 07:15): followers are computed in the same reconciliation, changes written and announced in the EXS group
  (same line: "12-23(周三):EXS …、Nature Walk … → 不上学,这天不出现"); exceptions before today are kept.
- Decided at creation: calendar.create_recurring runs the school-follow subgraph (rules → judge → fallback):
  code first (follows stated / not weekly school days / outside school hours → no; source is EXS / Klasso / school mail / teacher and within school hours → yes),
  only the rest (within school hours, source unknown) asks the local model (via runner); no answer → code fallback: within school hours = yes.
- Migrating existing series / saying so later: capability calendar.school_follow(uid) marks it and reconciles at once against the current EXS series (EXDATEs on non-school days
  count as automatically removed, ones on school days are kept as single cancellations).

Reasons, notes and the model prompt below are Chinese by design (the family reads them).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import TypedDict

from ..adapters import flowgraph as FG
from ..core.executor import BeforeEffectError
from ..timeutil import home_tz
from . import calendar_recur as R
from . import calendar_write as W
from . import ics as I

FOLLOW = "X-GIDEON-FOLLOWS"
SKIP = "X-GIDEON-FOLLOW-SKIP"
#: school sources (code marks them as followers): the caller (Elsa / watchers) sets create_recurring's source from the message origin
SCHOOL_SOURCES = ("exs", "klasso", "school_mail", "teacher")


# ---------------- which segment group, school hours ----------------

def targets(conf) -> dict[str, tuple]:
    """{follow name: (segment, …)} (school_day.toml [follow], segment keys replaced by Segment)."""
    seg = {s.key: s for s in conf.segments}
    return {name: tuple(seg[k] for k in keys) for name, keys in conf.follow}


def school_hours(segs) -> dict[str, tuple[time, time]]:
    """Follow group segments → {weekday: (start, end)} (school hours, not counting family-day changes)."""
    return {d: (s.start, s.end) for s in segs for d in s.days}


# ---------------- subgraph school-follow: is a new calendar entry a school-attached activity ----------------

class Ask(TypedDict, total=False):
    req: dict          # title / days[weekdays] / start / end(HH:MM)/ location / notes / source / follows / holiday_shift
    hours: dict        # {weekday: [start, end]} (of the follow group)
    target: str        # follow name (exs)
    in_hours: bool     # every weekday is a school day and the whole span falls in that day's school hours
    verdict: str       # "exs" (follow) / "" (don't) / "ask" (code can't tell)
    by: str            # param / rule / model / fallback
    why: str


def in_school_hours(req: dict, hours: dict) -> bool:
    days = req.get("days") or []
    if not days:
        return False
    a, b = time.fromisoformat(req["start"]), time.fromisoformat(req["end"])
    for d in days:
        h = hours.get(d)
        if h is None or a < time.fromisoformat(h[0]) or b > time.fromisoformat(h[1]):
            return False
    return True


def node_rules(s: Ask) -> dict:
    """Code decides first: what was stated; not weekly school days / outside school hours → no; school source within hours → yes; the rest goes to the model."""
    req, t = s["req"], s["target"]
    f = str(req.get("follows") or "auto").strip().lower()
    if f == "none":
        return {"verdict": "", "by": "param", "why": "建的时候说了不跟学校走"}
    if f == t:
        return {"verdict": t, "by": "param", "why": f"建的时候说了跟着 {t.upper()} 上学日走"}
    if not in_school_hours(req, s["hours"]):
        return {"in_hours": False, "verdict": "", "by": "rule", "why": "不在每周上学日的上课时段内,不挂"}
    if str(req.get("source") or "") in SCHOOL_SOURCES:
        return {"in_hours": True, "verdict": t, "by": "rule",
                "why": f"来源是学校({req['source']})且在上课时段内,挂到 {t.upper()} 上学日"}
    return {"in_hours": True, "verdict": "ask"}


def route_rules(s: Ask) -> str:
    return "ask" if s.get("verdict") == "ask" else "decided"


def judge_real(req: dict, target: str) -> bool | None:
    """Via the unified runner (local Qwen first), judge whether this weekly entry within school hours is school-organised; no / bad answer → None."""
    from ..agents.runner import AgentTask, run_agent
    prompt = (
        "判断下面这条家庭日历的每周重复安排,是不是孩子学校(Example Christian School,EXS)组织、跟着上学日走的活动"
        "(如班级户外课、图书课、游泳课、Nature Walk):学校放假 / 停课那天它就不会发生。"
        "家长自己约的(看医生、校外课、请假外出)不算。只回 JSON:{\"school\": true 或 false, \"why\": \"一句中文理由\"}。\n"
        f"标题:{req.get('title')}\n地点:{req.get('location') or '(没写)'}\n备注:{req.get('notes') or '(没写)'}\n"
        f"每周:{'、'.join(req.get('days') or [])} {req.get('start')}–{req.get('end')}(都在 {target.upper()} 上课时段内)\n"
        f"来源:{req.get('source') or '(没说)'};建的人要不要遇学校假期顺延:{'要' if req.get('holiday_shift') else '没说'}")
    res = run_agent(AgentTask(name="school-follow-judge", prompt=prompt, expect="json", required_keys=("school",),
                              tools="none", timeout_sec=90, priority="interactive", think="medium", consult_web=False))
    if not res.ok or not isinstance(res.data, dict) or not isinstance(res.data.get("school"), bool):
        return None
    return res.data["school"]


def node_judge(s: Ask) -> dict:
    """Local model judgement (the part code can't decide); only a bool output counts, anything else = no answer."""
    try:
        got = judge_real(s["req"], s["target"])
    except (RuntimeError, OSError, ValueError, LookupError, TypeError):   # model call errors fall back to code, ⛔ don't block creation (the runner already falls back by tier)
        got = None
    if got is None:
        return {"verdict": "ask"}
    t = s["target"]
    return {"verdict": t if got else "", "by": "model",
            "why": f"模型判是学校活动,挂到 {t.upper()} 上学日" if got else "模型判不是学校活动,不挂"}


def route_judge(s: Ask) -> str:
    return "fallback" if s.get("verdict") == "ask" else "decided"


def node_fallback(s: Ask) -> dict:
    """No model answer: a weekly entry within school hours = the child is at school then, treat as following school days (on a day off it doesn't happen either)."""
    t = s["target"]
    return {"verdict": t, "by": "fallback", "why": f"模型没答,在上课时段内,按跟着 {t.upper()} 上学日走"}


APP = FG.build(Ask, {"rules": node_rules, "judge": node_judge, "fallback": node_fallback}, entry="rules",
               edges=[("fallback", FG.END)],
               branches={"rules": (route_rules, {"decided": FG.END, "ask": "judge"}),
                         "judge": (route_judge, {"decided": FG.END, "fallback": "fallback"})},
               name="school-follow")


def classify(req: dict, conf, target: str = "exs") -> dict:
    """→ {"follows": "exs" | "", "by", "why"}. No such follow group in config → don't follow."""
    segs = targets(conf).get(target)
    if not segs:
        return {"follows": "", "by": "rule", "why": f"配置里没有依附组 {target}"}
    hours = {d: [a.strftime("%H:%M"), b.strftime("%H:%M")] for d, (a, b) in school_hours(segs).items()}
    out = APP.invoke({"req": req, "hours": hours, "target": target})
    return {"follows": out["verdict"], "by": out["by"], "why": out["why"]}


# ---------------- follower series: parse / reconcile (pure functions) ----------------

@dataclass(frozen=True)
class Follower:
    uid: str
    href: str
    etag: str
    target: str
    title: str
    start: time                       # local time of day
    end: time
    first: date
    until: date | None                # RRULE UNTIL (local date); None = unbounded / COUNT
    parts: tuple                      # normalised RRULE parts
    exdates: frozenset
    skip: frozenset
    overrides: frozenset              # individually edited occurrences (local date of RECURRENCE-ID)
    moved: tuple = ()                 # ((RECURRENCE-ID date, date moved to), …)


def _dates(v: str) -> frozenset:
    return frozenset(date(int(x[:4]), int(x[4:6]), int(x[6:8])) for x in (y.strip() for y in v.split(",")) if len(x) >= 8)


def local_date(v, tz) -> date:
    """parse_when result → local date; VALUE=DATE EXDATE / RECURRENCE-ID is a date (⛔ a direct .astimezone crashes the whole reconciliation)."""
    return v.astimezone(tz).date() if isinstance(v, datetime) else v


def exdates_of(m, tz) -> list[date]:
    return [local_date(I.parse_when(I.Prop("EXDATE", p.params, v.strip()), tz), tz)
            for p in m.all("EXDATE") for v in p.value.split(",") if v.strip()]


def parse(text: str, tz, *, href: str = "", etag: str = "", need_mark: bool = True) -> Follower | None:
    """Resource text → Follower; no FOLLOWS marker (need_mark) / not recurring / all-day → None.
    Unrecognised RRULE → BeforeEffectError (calendar_recur); broken ICS → ValueError."""
    cal = I.parse(text)
    m = I.master(cal)
    mark = m.get(FOLLOW)
    if (need_mark and mark is None) or m.get("RRULE") is None:
        return None
    st = I.parse_when(m.get("DTSTART"), tz)
    if not isinstance(st, datetime):
        return None
    st = st.astimezone(tz)
    en = I.parse_when(m.get("DTEND"), tz).astimezone(tz) if m.get("DTEND") else st + timedelta(hours=1)
    parts = R.parse_rrule(m.get("RRULE").value, st.date(), until=None, tz=tz)
    ex = frozenset(exdates_of(m, tz))
    moved = tuple(sorted((local_date(I.parse_when(e.get("RECURRENCE-ID"), tz), tz),
                          local_date(I.parse_when(e.get("DTSTART"), tz), tz))
                         for e in cal.events() if e.get("RECURRENCE-ID") is not None and e.get("DTSTART") is not None))
    ov = frozenset(local_date(I.parse_when(e.get("RECURRENCE-ID"), tz), tz)
                   for e in cal.events() if e.get("RECURRENCE-ID") is not None)
    return Follower(uid=m.get("UID").value if m.get("UID") else "", href=href, etag=etag,
                    target=mark.value.strip().lower() if mark is not None else "",
                    title=I.unescape_text(m.get("SUMMARY").value) if m.get("SUMMARY") else "",
                    start=st.time(), end=en.time(), first=st.date(), until=R._until_date(parts, tz),
                    parts=tuple(sorted(parts.items())), exdates=ex,
                    skip=_dates(m.get(SKIP).value) if m.get(SKIP) else frozenset(), overrides=ov, moved=moved)


def until_stamp(d: date, tz) -> str:
    """UNTIL is always written as UTC of local 23:59:59 that day (same convention as calendar_recur.parse_rrule)."""
    return I.utc_stamp(datetime.combine(d, time(23, 59, 59), tzinfo=tz))


def own_until(f: Follower, tz) -> date | None:
    """How far the series itself is scheduled: UNTIL; for COUNT the last occurrence (⛔ treating it as unbounded: replacing with end of year would silently stretch COUNT=10); neither → None."""
    if f.until or "COUNT" not in dict(f.parts):
        return f.until
    occ = R.expand(dict(f.parts), f.first, tz, horizon_end=f.first + timedelta(days=3650))
    return occ[-1] if occ else f.first


def occurrences(f: Follower, until: date, tz) -> list[date]:
    """Expand to min(until, the series' own UNTIL); COUNT series follow COUNT."""
    p = dict(f.parts)
    if "COUNT" not in p:
        p["UNTIL"] = until_stamp(min(until, f.until) if f.until else until, tz)
    return [d for d in R.expand(p, f.first, tz, horizon_end=until) if d <= until]


@dataclass
class Plan:
    text: str | None                  # new resource to PUT; None = nothing to write
    want: dict                        # semantics the readback must match (follows / until / exdates / skip / overrides)
    before: dict                      # {date: (title, start, end)} occurring from today before
    after: dict                       # occurring after the change
    notes: list                       # notes not listed per day (end-of-year cutoff)


def plan(f: Follower, text: str, exs_days: set, today: date, year_end: date, tz, *, target: str = "",
         adopt: bool = False, now: datetime | None = None) -> Plan:
    """What the follower should look like from today. exs_days = days the segment group actually occurs from today (after reconciliation).
    adopt (just marked / migrated): existing EXDATEs from today on non-school days count as automatically removed, ones on school days as single cancellations."""
    target = target or f.target
    own = own_until(f, tz)
    until = min(own, year_end) if own else year_end
    occ = [d for d in occurrences(f, until, tz) if d >= today]
    old_occ = [d for d in occurrences(f, year_end, tz) if d >= today]
    # A single cancellation (teacher says skip once) stays one: even if the day later has no school ⛔ don't record it in SKIP (else restored automatically when school resumes).
    # adopt: ones on school days / not yet covered by the calendar (can't tell if a holiday shift caused them) are single cancellations; only covered, truly off days count as automatic
    edge = max(exs_days, default=None)
    manual = ({d for d in f.exdates - f.skip if d >= today and (d in exs_days or edge is None or d > edge)} if adopt
              else {d for d in f.exdates - f.skip if d >= today})
    skip_new = {d for d in occ if d not in exs_days and d not in manual}
    # An edited occurrence moved onto a non-school day (old holiday shift to Thursday, now closed) → drop the override, return to the original day and judge by the rule
    moved_bad = {r for r, nd in f.moved if nd != r and nd >= today and nd not in exs_days}
    ex = {d for d in f.exdates if d < today} | manual | skip_new
    skip = {d for d in f.skip if d < today} | skip_new
    drop = {d for d in f.overrides if d in skip_new or d in moved_bad}
    before = {d: (f.title, f.start, f.end) for d in old_occ if d not in f.exdates}
    after = {d: (f.title, f.start, f.end) for d in occ if d not in ex}
    want = {"follows": target, "until": until.isoformat(), "exdates": sorted(d.isoformat() for d in ex),
            "skip": sorted(d.isoformat() for d in skip), "overrides": sorted(d.isoformat() for d in f.overrides - drop)}
    notes = []
    if own is None or own > year_end:
        notes.append(f"{f.title}:跟着 {target.upper()} 上学日走,排到学年末 {year_end:%m-%d} 为止")
    if ex == set(f.exdates) and skip == set(f.skip) and not drop and until == f.until and "COUNT" not in dict(f.parts) \
            and f.target == target:
        return Plan(None, want, before, after, notes)
    return Plan(rewrite(text, f, target=target, exdates=ex, skip=skip, drop=drop, until=until, tz=tz,
                        now=now or datetime.now(timezone.utc)), want, before, after, notes)


def rewrite(text: str, f: Follower, *, target: str, exdates: set, skip: set, drop: set, until: date, tz,
            now: datetime) -> str:
    """Change only the marker / UNTIL / EXDATE / overrides of removed occurrences; title, notes, alarms, location etc. unchanged."""
    cal = I.parse(text)
    m = I.master(cal)
    ref = m.get("DTSTART")
    m.props = [p for p in m.props if p.name not in ("EXDATE", SKIP)]
    for d in sorted(exdates):
        val, params = I.format_like(ref, datetime.combine(d, f.start, tzinfo=tz))
        m.props.append(I.Prop("EXDATE", params, val))
    if skip:
        m.props.append(I.Prop(SKIP, {}, ",".join(d.strftime("%Y%m%d") for d in sorted(skip))))
    m.set(FOLLOW, target)
    if until != f.until:
        rule = I._parse_rrule(m.get("RRULE").value)
        rule.pop("COUNT", None)
        rule["UNTIL"] = until_stamp(until, tz)
        m.set("RRULE", I._format_rrule(rule))
    cal.children = [c for c in cal.children if not (
        c.name == "VEVENT" and c.get("RECURRENCE-ID") is not None
        and local_date(I.parse_when(c.get("RECURRENCE-ID"), tz), tz) in drop)]
    I._bump(m, now)
    return I.serialize(cal)


def readback_problem(text: str, want: dict, tz) -> str:
    """Compare the read-back resource with want; same → ""."""
    try:
        f = parse(text, tz)
    except (ValueError, BeforeEffectError) as e:
        return f"cannot parse: {e}"
    if f is None:
        return f"no {FOLLOW} marker"
    got = {"follows": f.target, "until": f.until.isoformat() if f.until else "",
           "exdates": sorted(d.isoformat() for d in f.exdates), "skip": sorted(d.isoformat() for d in f.skip),
           "overrides": sorted(d.isoformat() for d in f.overrides)}
    bad = [k for k in want if got.get(k) != want[k]]
    return "" if not bad else "mismatch: " + ", ".join(bad)


def registry_path() -> Path:
    """Follower hrefs seen (server state dir): when every day from today is EXDATE'd (EXS not scheduled yet / winter break) a time-range REPORT doesn't return it,
    ⛔ don't rely on REPORT alone (it would be lost forever and not restored when the calendar is published)."""
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "calendar" / "school_follow.json"


def known(path: Path | None = None) -> list[str]:
    path = path or registry_path()
    try:
        j = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except (OSError, ValueError):
        return []
    return [str(x) for x in j if isinstance(x, str)] if isinstance(j, list) else []


def remember(hrefs, path: Path | None = None, *, drop=()) -> None:
    """Record hrefs (deduplicated) / remove those in drop (deleted / marker gone, ⛔ a wasted GET every day); write failures are ignored (REPORT still finds ones with days).
    Read-modify-write under a file lock: series creation and the daily reconciliation record concurrently ⛔ overwriting each other."""
    import fcntl
    path = path or registry_path()
    add, gone = [h for h in dict.fromkeys(hrefs) if h], set(drop)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "a+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            cur = known(path)
            new = [h for h in cur if h not in gone] + [h for h in add if h not in cur and h not in gone]
            if new == cur:
                return
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(new, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
    except OSError:
        pass


def find(ctx, lo: date, hi: date, tz) -> list[tuple[Follower, str]]:
    """Follower (marked) series → [(Follower, raw text)]: REPORT lo..hi (caller passes the school-year start, past occurrences count too) ∪ each recorded href by GET;
    unparseable ones skipped; marker gone / deleted ones dropped. Newly found ones are recorded."""
    a, b = datetime.combine(lo, time.min, tzinfo=tz), datetime.combine(hi + timedelta(days=1), time.min, tzinfo=tz)
    res_all = list(W.caldav(ctx, "report", start=I.utc_stamp(a), end=I.utc_stamp(b))["resources"])
    got = {r["href"] for r in res_all}
    reg, gone = set(known()), set()
    for h in reg - got:
        g = W.caldav(ctx, "get", href=h)
        if g.get("found"):
            res_all.append({"href": h, "etag": g.get("etag", ""), "ics": g["ics"]})
        else:
            gone.add(h)
    out, seen = [], set()
    for res in res_all:
        try:
            f = parse(res["ics"], tz, href=res["href"], etag=res.get("etag", ""))
        except (ValueError, BeforeEffectError, AttributeError, TypeError):
            continue                                    # one broken resource ⛔ must not sink the whole reconciliation
        if f is None:
            gone.add(res["href"])
        elif f.uid not in seen:
            seen.add(f.uid)
            out.append((f, res["ics"]))
    remember([f.href for f, _t in out], drop=gone & reg)
    return out


def days_of(states, lo: date) -> set:
    """Segment group States (None skipped) → days actually occurring from lo."""
    return {d for st in states if st is not None for d in st.schedule(lo)}


# ---------------- capability calendar.school_follow: mark an existing series (migration / said later) and reconcile with the current EXS series at once ----------------

def current_days(ctx, conf, target: str, lo: date, tz) -> tuple[set, date]:
    """Days the segment group actually occurs from lo in current iCloud + end of school year. Not one readable → BeforeEffectError (⛔ treat as never in school)."""
    from . import school_day as SD
    segs = targets(conf).get(target)
    if not segs:
        raise BeforeEffectError(f"no follow group {target} (config/school_day.toml [follow] has: {[n for n, _ in conf.follow]})")
    sy, _lo, hi = SD.school_year_bounds(lo, conf)
    states = []
    for seg in segs:
        g = W.caldav(ctx, "get", href=W.href_for(SD.uid_for(seg, sy)))
        if g.get("found"):
            states.append(SD.state_from_ics(g["ics"], tz))
    if not states:
        raise BeforeEffectError(f"not one {target.upper()} school-day series could be read, school days unknown, nothing changed")
    return days_of(states, lo), hi


def _prepare_follow(params: dict, ctx) -> dict:
    from . import school_day as SD
    tz = home_tz()
    today = ctx.now().astimezone(tz).date()
    conf = SD.load_conf()
    target = str(params.get("target") or "exs")
    days, hi = current_days(ctx, conf, target, today, tz)
    res = _locate(ctx, params["uid"], SD.school_year_bounds(today, conf)[1], hi, tz)
    if res is None:
        raise BeforeEffectError(f"no event with UID={params['uid']} this school year (check with calendar.events first)")
    f = parse(res["ics"], tz, href=res["href"], etag=res.get("etag", ""), need_mark=False)
    if f is None:
        raise BeforeEffectError("not a timed recurring series (all-day / single events can't follow school days)")
    rule = dict(f.parts)
    if rule.get("FREQ") != "WEEKLY" or not set(rule.get("BYDAY", "").split(",")) <= set(school_hours(targets(conf)[target])):
        raise BeforeEffectError(f"only weekly series on fixed {target.upper()} school days can follow (this one is {rule})")
    p = plan(f, res["ics"], days, today, hi, tz, target=target, adopt=True, now=datetime.now(timezone.utc))
    return {"f": f, "plan": p, "target": target, "res": res}


def _locate(ctx, uid: str, lo: date, hi: date, tz) -> dict | None:
    """GET by the path Gideon creates first; else REPORT this school year and find by UID (broken resources skipped, ⛔ one bad one blocking the capability)."""
    g = W.caldav(ctx, "get", href=W.href_for(uid))
    if g.get("found"):
        return {"href": W.href_for(uid), "etag": g.get("etag", ""), "ics": g["ics"]}
    a, b = datetime.combine(lo, time.min, tzinfo=tz), datetime.combine(hi + timedelta(days=1), time.min, tzinfo=tz)
    for r in W.caldav(ctx, "report", start=I.utc_stamp(a), end=I.utc_stamp(b))["resources"]:
        try:
            m = I.master(I.parse(r["ics"]))
        except ValueError:
            continue
        if m.get("UID") is not None and m.get("UID").value == uid:
            return r
    return None


def follow(params: dict, ctx) -> dict:
    """Mark + reconcile once (EXDATE / UNTIL / drop overrides on non-school days). Error before PUT = failed; 412 = failed (someone just changed it)."""
    pre = W._prepare(_prepare_follow, params, ctx)
    f, p = pre["f"], pre["plan"]
    base = {"uid": f.uid, "title": f.title, "href": f.href, "target": pre["target"], "want": p.want,
            "gone": sorted(d.isoformat() for d in set(p.before) - set(p.after)),
            "back": sorted(d.isoformat() for d in set(p.after) - set(p.before)), "notes": p.notes}
    if p.text is None:
        remember([f.href])
        return {**base, "written": False}
    r = W._put_modified(ctx, pre["res"], p.text)
    remember([f.href])
    return {**base, "written": True, "etag": r.get("etag", "")}


def verify_follow(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Readback: marker / UNTIL / EXDATE / SKIP / overrides are as requested."""
    g = W.caldav(ctx, "get", href=result["href"])
    if not g.get("found"):
        return False, {"readback": "not found"}
    bad = readback_problem(g["ics"], result["want"], home_tz())
    return not bad, {"readback": bad or "ok"}
