# -*- coding: utf-8 -*-
"""MyCity "my courses" -> course snapshot / changes / calendar reconciliation plan. All decided in code, no model.
Feature card docs/features/mycity.md, design doc docs/design/mycity.md.

The API returns one row per session (a live sample had 133 rows, including past courses): CourseBarcodeNumber (course number), ActivityDate (session date),
StartTime / EndTime (HH:MM, family timezone), EventName, VenueName / VenueAddress / VenueDetails (room), ClientName, URL, ID.
Rows with the same course number form one course; a holiday week simply has no row (e.g. a Monday course has no row on a statutory holiday).
User-facing text (describe / Change lines / calendar notes / step descriptions) is Chinese by design: it is pushed to the family.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import astuple, dataclass, field, replace
from datetime import date, timedelta

NEED = ("CourseBarcodeNumber", "ActivityDate", "StartTime", "EndTime", "EventName")
NO_RE = re.compile(r"\d{4,12}")
HM_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
RAW_DAY_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:T00:00(?::00(?:\.0+)?)?)?")
RAW_HM_RE = re.compile(r"(([01]\d|2[0-3]):[0-5]\d)(?::[0-5]\d)?")      # full-string match: "10:00 PM" must never be truncated to 10 am
BYDAY = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
CN_WEEK = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")  # Chinese weekday names (family-facing)
SMALL = {"and", "for", "of", "the", "a", "an", "to", "in", "on", "with", "at", "or"}
LOC_MAX = 200


class ParseError(Exception):
    """API returned an unrecognised shape (format changed): hand off to the agent fallback, never write the calendar."""


@dataclass(frozen=True)
class Session:
    day: str            # YYYY-MM-DD
    start: str          # HH:MM
    end: str
    venue: str = ""
    address: str = ""
    room: str = ""


@dataclass
class Course:
    no: str
    name: str
    client: str = ""
    url: str = ""
    id: str = ""
    age_group: str = ""
    sessions: tuple[Session, ...] = field(default_factory=tuple)

    # ---------------- derived from the individual sessions (the most common value wins; ties -> the latest session)

    def _most(self, key):
        vals = [key(s) for s in self.sessions]
        if not vals:
            return None
        c = Counter(vals)
        top = max(c.values())
        return next(v for v in reversed(vals) if c[v] == top)

    @property
    def first(self) -> str:
        return self.sessions[0].day if self.sessions else ""

    @property
    def last(self) -> str:
        return self.sessions[-1].day if self.sessions else ""

    @property
    def hours(self) -> tuple[str, str]:
        return self._most(lambda s: (s.start, s.end)) or ("", "")

    @property
    def place(self) -> tuple[str, str, str]:
        """(venue, address, room)."""
        return self._most(lambda s: (s.venue, s.address, s.room)) or ("", "", "")

    @property
    def weekdays(self) -> tuple[int, ...]:
        """Regular weekdays (date.weekday(): 0 = Monday): usual time and that weekday occurred >= 2 times; if all occur once -> the first session's day.
        A one-off make-up day (e.g. one Wednesday) is not regular; otherwise the series would recur every Wednesday and need weekly cancellations."""
        h = self.hours
        cnt = Counter(date.fromisoformat(s.day).weekday() for s in self.sessions if (s.start, s.end) == h)
        keep = {w for w, n in cnt.items() if n >= 2}
        if not keep and cnt:
            keep = {next(date.fromisoformat(s.day).weekday() for s in self.sessions if (s.start, s.end) == h)}
        return tuple(sorted(keep))

    @property
    def title(self) -> str:
        """"Mia Hip Hop"; two family members in the same course (parent-and-child class) -> "Mia & Alex ..."."""
        who = " & ".join(p.split()[0] for p in (self.client or "").split(" & ") if p.split())
        return " ".join(x for x in (who, nice_name(self.name, self.age_group)) if x)

    @property
    def location(self) -> str:
        venue, addr, _ = self.place
        return _loc(venue, addr)

    def dates(self) -> set[str]:
        return {s.day for s in self.sessions}

    def snapshot(self) -> dict:
        return {"no": self.no, "name": self.name, "client": self.client, "url": self.url, "id": self.id,
                "age_group": self.age_group, "sessions": [[s.day, s.start, s.end, s.venue, s.address, s.room] for s in self.sessions]}

    @classmethod
    def from_snapshot(cls, d: dict) -> "Course":
        return cls(no=str(d.get("no") or ""), name=str(d.get("name") or ""), client=str(d.get("client") or ""),
                   url=str(d.get("url") or ""), id=str(d.get("id") or ""), age_group=str(d.get("age_group") or ""),
                   sessions=tuple(Session(*[str(x or "") for x in s][:6]) for s in d.get("sessions") or []
                                  if isinstance(s, list) and len(s) >= 3))


def _loc(venue: str, addr: str) -> str:
    """Calendar location: "venue, address" (address only, if it already contains the venue name)."""
    if addr and venue and venue.lower() not in addr.lower():
        return f"{venue}, {addr}"[:LOC_MAX]
    return (addr or venue)[:LOC_MAX]


def nice_name(name: str, age_group: str = "") -> str:
    """"CANTONESE FUN FOR PRESCHOOLERS - PRESCHOOLERS" -> "Cantonese Fun for Preschoolers" (drop the repeated trailing age group, convert all-caps to title case)."""
    n = " ".join(str(name or "").split())
    ag = " ".join(str(age_group or "").split())
    if ag and n.upper().endswith(" - " + ag.upper()) and len(n) > len(ag) + 3:
        n = n[: -(len(ag) + 3)].rstrip()
    if n != n.upper():                                   # already mixed case: keep as is
        return n
    out = []
    for i, w in enumerate(n.split(" ")):
        lw = w.lower()
        if i and lw in SMALL:
            out.append(lw)
        elif re.fullmatch(r"[A-Z]{2,4}'S[,.]?", w):          # ABC'S → ABC's
            out.append(w[: w.index("'")] + "'s" + w[w.index("'") + 2:])
        else:
            out.append(w[:1] + w[1:].lower())
    return " ".join(out)


def _str(v) -> str:
    return " ".join(str(v).split()) if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""


def parse(payload) -> list[Course]:
    """Raw API payload -> courses (sorted by first session). Wrong shape (not a list, missing keys, unreadable date / time / course number) -> ParseError."""
    if not isinstance(payload, list):
        raise ParseError(f"not a list ({type(payload).__name__})")
    by: dict[str, dict] = {}
    bad = 0
    for it in payload:
        if not isinstance(it, dict) or any(k not in it for k in NEED):
            bad += 1
            continue
        no, name = _str(it["CourseBarcodeNumber"]), _str(it["EventName"])
        md_, ms, me = (RAW_DAY_RE.fullmatch(_str(it["ActivityDate"])), RAW_HM_RE.fullmatch(_str(it["StartTime"])),
                       RAW_HM_RE.fullmatch(_str(it["EndTime"])))
        if not (NO_RE.fullmatch(no) and md_ and ms and me and name):
            bad += 1                                     # empty / object course name: never reconcile (would replace the series with an event named after a person)
            continue
        day, st, en = md_.group(1), ms.group(1), me.group(1)
        try:
            date.fromisoformat(day)
        except ValueError:
            bad += 1
            continue
        who = _str(it.get("ClientName"))
        c = by.setdefault(no, {"no": no, "name": name, "client": who, "age_group": _str(it.get("AgeGroup")), "s": {}, "ids": []})
        c["ids"].append((day, st, _str(it.get("ID")), _str(it.get("URL"))))
        if who and who not in c["client"].split(" & "):  # two family members on one course number: one course (same sessions), title carries both names
            c["client"] = " & ".join(sorted([*filter(None, c["client"].split(" & ")), who]))
        ses = Session(day, st, en, _str(it.get("VenueName")), _str(it.get("VenueAddress")), _str(it.get("VenueDetails")))
        old = c["s"].get((day, st))                      # two rows for one session (two family members; or, seen live, two EventIds of one course number overlapping on a day with different rooms)
        c["s"][(day, st)] = ses if old is None else min(old, ses, key=astuple)   # choose by content, never by response order (would change the calendar spuriously)
    if bad:
        raise ParseError(f"{bad} rows unrecognised (missing course number / date / time)")
    out = []
    for c in by.values():
        _, _, eid, url = max(c["ids"])                   # URL / EventId from the last session (also chosen by content)
        out.append(Course(no=c["no"], name=c["name"], client=c["client"], url=url, id=eid, age_group=c["age_group"],
                          sessions=tuple(c["s"][k] for k in sorted(c["s"]))))
    return sorted(out, key=lambda c: (c.first, c.no))


def current(courses, today: date) -> dict[str, Course]:
    """Courses not yet finished (last session >= today) -> {course number: course}. Finished courses are no longer tracked."""
    t = today.isoformat()
    return {c.no: c for c in courses if c.last >= t}


# ---------------------------------------------------------------- plain-language text (Chinese, family-facing)

def md(day: str) -> str:
    """Chinese "1月12日" (Jan 12) style; never "1/12" (the plain-language gate treats "digits/digits" as a path and rejects the push)."""
    d = date.fromisoformat(day)
    return f"{d.month}月{d.day}日"


def describe(c: Course) -> str:
    """e.g. (in Chinese) "Tue 16:00–16:45, Example City Cultural Centre Annex (Performing Arts Studio 2), Jan 12–Mar 9, 8 sessions (none on Feb 16)"."""
    st, en = c.hours
    venue, _, room = c.place
    wd = "、".join(CN_WEEK[w] for w in c.weekdays)
    skip = skipped(c)
    parts = [f"{wd} {st}–{en}".strip(), f"{venue}{f'({room})' if room else ''}",
             f"{md(c.first)}–{md(c.last)} 共 {len(c.sessions)} 次" + (f"({'、'.join(md(d) for d in skip[:4])} 不上)" if skip else "")]
    return ",".join(p for p in parts if p)


def skipped(c: Course) -> list[str]:
    """Regular weekdays between first and last session that are missing from the API (holidays / cancellations)."""
    wds = set(c.weekdays)
    if not wds or not c.sessions:
        return []
    have, out = c.dates(), []
    d, end = date.fromisoformat(c.first), date.fromisoformat(c.last)
    while d <= end:
        if d.weekday() in wds and d.isoformat() not in have:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _by_day(c: Course) -> dict[str, tuple[Session, ...]]:
    out: dict[str, list[Session]] = {}
    for s in c.sessions:
        out.setdefault(s.day, []).append(s)
    return {d: tuple(v) for d, v in out.items()}


def _ahead(c: Course, t: str) -> Course:
    """Keep only sessions from today on (overall time / place computed from these: the API dropping past sessions must never shift the mode and report a "time change")."""
    rest = tuple(s for s in c.sessions if s.day >= t)
    return replace(c, sessions=rest) if rest else c


def _hm(ss) -> str:
    return "、".join(f"{s.start}–{s.end}" for s in ss)


@dataclass(frozen=True)
class Change:
    kind: str           # new | gone | time | venue | room | moved (one session re-timed) | spot (one session moved) | dropped | added
    no: str
    line: str           # one line for Alex


def changes(old: dict[str, Course], new: dict[str, Course], today: date) -> list[Change]:
    """Previous snapshot (unfinished courses) vs this one -> changes. Only today onward: a finished course leaving the API is not a cancellation."""
    t = today.isoformat()
    out: list[Change] = []
    for no, c in new.items():
        o = old.get(no)
        if o is None:
            out.append(Change("new", no, f"新报名:{c.title},{describe(c)}"))
            continue
        oa, ca = _ahead(o, t), _ahead(c, t)
        if ca.hours != oa.hours:
            out.append(Change("time", no, f"改时间:{c.title} {'–'.join(oa.hours)} → {'–'.join(ca.hours)}"))
        (ov, _, orm), (nv, _, nrm) = oa.place, ca.place
        if (oa.place[0], oa.place[1]) != (ca.place[0], ca.place[1]):
            out.append(Change("venue", no, f"改地点:{c.title} {ov or '(无)'} → {nv or '(无)'}"))
        elif orm != nrm:
            out.append(Change("room", no, f"换教室:{c.title} {orm or '(无)'} → {nrm or '(无)'}"))
        ob, nb = _by_day(o), _by_day(c)
        both = [d for d in sorted(set(ob) & set(nb)) if d >= t]
        if ca.hours == oa.hours:                         # course time unchanged overall: still report a single session re-timed / added / dropped (incl. a second session that day)
            hit = [d for d in both if [(x.start, x.end) for x in ob[d]] != [(x.start, x.end) for x in nb[d]]]
            if hit:
                out.append(Change("moved", no, f"那天改时间:{c.title} " + "、".join(
                    f"{md(d)} {_hm(ob[d])} → {_hm(nb[d])}" for d in hit[:3])))
        if ca.place == oa.place:                         # course place unchanged overall: still report a single session that moved
            hit = [d for d in both if [(x.venue, x.address, x.room) for x in ob[d]] != [(x.venue, x.address, x.room) for x in nb[d]]]
            if hit:
                out.append(Change("spot", no, f"那次换地方:{c.title} " + "、".join(
                    f"{md(d)} 在 {nb[d][0].venue}{f'({nb[d][0].room})' if nb[d][0].room else ''}" for d in hit[:3])))
        gone = sorted(d for d in o.dates() - c.dates() if d >= t)
        if gone:
            out.append(Change("dropped", no, f"停课:{c.title} {'、'.join(md(d) for d in gone[:6])} 那次没了"))
        more = sorted(d for d in c.dates() - o.dates() if d >= t)
        if more:
            out.append(Change("added", no, f"加课:{c.title} 加了 {'、'.join(md(d) for d in more[:6])}"))
    for no, o in old.items():
        if no not in new and o.last >= t:
            out.append(Change("gone", no, f"取消了:{o.title}(原定{describe(o)})"))
    return out


# ---------------------------------------------------------------- calendar reconciliation plan (each step has a content-derived request_id: replay, never re-run)

@dataclass(frozen=True)
class Op:
    cap: str
    params: dict
    rid: str
    what: str           # one sentence for logs / failure messages to the family
    ident: str = ""     # follow-up step identity: n notes / x<day> cancel / o<day> single override / e<day><time> extra / d<day><time> remove extra
    mark: tuple = ()    # what to record in the calendar ledger on success (watch records it)


# UID of the series / single main event: gideon-myr-<course no>-<signature>-v<generation>[-r<retry>] (used to re-adopt from the calendar after state loss)
SERIES_UID_RE = re.compile(r"gideon-myr-(\d{4,12})-([0-9a-f]{8})-v(\d{1,4})(?:-r\d{1,2})?")


def sig(c: Course) -> str:
    """Series identity: title, weekdays, time, start/end dates, place, room, single vs series, series start; any change = a new series (old one deleted).
    (First session is a make-up / first regular session cancelled -> start changes; single-session course gains a second session -> single becomes series: both need replacing.)"""
    st, en = c.hours
    key = json.dumps([c.title, c.weekdays, st, en, c.first, c.last, c.location, c.place[2],
                      "single" if len(c.sessions) == 1 else series_start(c)], ensure_ascii=False)
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def series_rid(c: Course, gen: int = 0) -> str:
    """Generation (gen) +1 on every series replacement: when a course changes to B and back to A, never reuse A's deleted series id (the executor would replay the old receipt while the calendar no longer has it)."""
    return f"myr-{c.no}-{sig(c)}-v{gen}"


def uid_of(rid: str) -> str:
    return f"gideon-{rid}"


def notes(c: Course) -> str:
    _, _, room = c.place
    lines = [f"MyCity 报名(课号 {c.no})" + (f",教室:{room}" if room else ""), f"{md(c.first)}–{md(c.last)} 共 {len(c.sessions)} 次"]
    skip = skipped(c)
    if skip:
        lines[-1] += f",{'、'.join(md(d) for d in skip[:8])} 不上"
    if c.url.startswith("https://"):
        lines.append(c.url[:400])
    return "\n".join(lines)


def _minutes(st: str, en: str) -> int:
    a, b = int(st[:2]) * 60 + int(st[3:]), int(en[:2]) * 60 + int(en[3:])
    return b - a


def _h(v) -> str:
    return hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:6]


def series_start(c: Course) -> str:
    """Series start: first session on a regular weekday (if the first session is an off-weekday make-up, never use it as DTSTART: the capability rejects it against BYDAY)."""
    wds = set(c.weekdays)
    return next((s.day for s in c.sessions if date.fromisoformat(s.day).weekday() in wds), c.first)


def series_days(c: Course) -> list[str]:
    """Every day the series will generate (series_start to the last session, regular weekdays)."""
    wds, out = set(c.weekdays), []
    d, end = date.fromisoformat(series_start(c)), date.fromisoformat(c.last)
    while d <= end:
        if d.weekday() in wds:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def create_op(c: Course, gen: int, *, force: bool = False) -> Op | None:
    """Main calendar entry for this course: multiple sessions = weekly series (UNTIL last session); one session = single event. Unreadable time / under 5 minutes -> None.
    force: series replacement (old still present) / Alex already added that session himself -> force_new (otherwise the capability's near-name dedupe blocks it)."""
    st, en = c.hours
    if not c.sessions or not st or _minutes(st, en) < 5:
        return None
    rid, extra = series_rid(c, gen), ({"force_new": True} if force else {})
    if len(c.sessions) == 1:
        s = c.sessions[0]
        p = {"title": c.title, "date": s.day, "start": s.start, "end": s.end, "location": c.location, "notes": notes(c), **extra}
        return Op("calendar.create_event", p, rid, f"建 {c.title} {md(s.day)}")
    wds = c.weekdays
    p = {"title": c.title, "date": series_start(c), "start": st, "duration_min": _minutes(st, en),
         "rrule": "FREQ=WEEKLY;BYDAY=" + ",".join(BYDAY[w] for w in wds), "until": c.last, "location": c.location, **extra}
    return Op("calendar.create_recurring", p, rid, f"建 {c.title} 每{'、'.join(CN_WEEK[w] for w in wds)}系列")


def day_plan(c: Course, cancelled=(), covered=()) -> tuple[dict, dict]:
    """-> ({day: occurrence on the series}, {dayTtime: session to create separately}). On a regular weekday the session at the regular time hangs off the series (a second session that day,
    off-weekday make-ups and a cancelled-then-restored session are created separately); covered = days where Alex already added that session (cancelled on the series, never created again)."""
    st, en = c.hours
    wds, start, cancelled, covered = set(c.weekdays), series_start(c), set(cancelled), set(covered)
    by: dict[str, list[Session]] = {}
    for s in c.sessions:
        by.setdefault(s.day, []).append(s)
    inst, extra = {}, {}
    for d, ss in by.items():
        on = date.fromisoformat(d).weekday() in wds and d >= start
        main = next((s for s in ss if (s.start, s.end) == (st, en)), ss[0]) if on else None
        mine = next((x for x in ss if f"{d}T{x.start}" in covered), None)   # the session Alex added (dayTtime); other sessions that day are still created
        if mine is None and d in covered:                # old ledger recorded only the day: use that day's regular session
            mine = main or ss[0]
        for s in ss:
            if s is mine:
                continue
            if s is main and d not in cancelled:
                inst[d] = s
            else:
                extra[f"{d}T{s.start}"] = s
    return inst, extra


def step_rid(rec: dict, ident: str, params: dict) -> str:
    """Follow-up request_id = series rid + identity + number of prior successes for that identity + params hash."""
    k = int((rec.get("k") or {}).get(ident) or 0)
    return f"{rec['rid']}-{ident}{k}-{_h(params)}"


def follow_ops(c: Course, rec: dict, *, today: date, fresh: bool = False) -> list[Op]:
    """After the series exists: compare ledger rec with how the course should look now -> remaining steps. Only today onward (fresh = just-created series, backfill the past too).
    rec: rid / uid / notes (notes hash) / cancelled (cancelled days) / over ({day: [start, end, place]} single overrides) /
    extra ({dayTtime: uid} separately created) / covered / k ({identity: success count}).
    request_id = series rid + identity + count + params hash: retries / unknown results replay the same id; flip-flops (17 -> 18 -> 17) get a different count, never replaying an old receipt."""
    if rec.get("kind") != "series":
        return []
    st, en = c.hours
    uid, t, loc = rec["uid"], today.isoformat(), c.location
    cancelled, covered = set(rec.get("cancelled") or ()), set(rec.get("covered") or ())
    over, have_extra = dict(rec.get("over") or {}), dict(rec.get("extra") or {})
    ops: list[Op] = []

    def act(d: str) -> bool:
        return fresh or d >= t

    def op(cap, params, ident, what, mark):
        ops.append(Op(cap, params, step_rid(rec, ident, params), what, ident, mark))

    n = notes(c)
    if rec.get("notes") != _h(n):
        op("calendar.update_event", {"uid": uid, "scope": "series", "notes": n}, "n", f"{c.title} 备注写课号 / 教室", ("notes", _h(n)))
    inst, extra = day_plan(c, cancelled, covered)
    for d in series_days(c):
        if d not in inst and d not in cancelled and act(d):
            op("calendar.cancel_occurrence", {"uid": uid, "occurrence": f"{d}T{st}:00"}, "x" + d.replace("-", ""),
               f"{c.title} {md(d)} 不上", ("cancel", d))
    for d, s in inst.items():
        want = [s.start, s.end, _loc(s.venue, s.address) or loc]
        if want != (over.get(d) or [st, en, loc]) and act(d):
            op("calendar.update_event", {"uid": uid, "scope": "occurrence", "occurrence": f"{d}T{st}:00",
                                          "start": f"{d}T{s.start}:00", "end": f"{d}T{s.end}:00", "location": want[2]},
               "o" + d.replace("-", ""), f"{c.title} {md(d)} 改成 {s.start}–{s.end}", ("over", d, want))
    extra_h = dict(rec.get("extra_h") or {})
    for key, s in extra.items():
        where = _loc(s.venue, s.address) or loc
        h = _h([s.end, where])
        if key not in have_extra and act(s.day):
            p = {"title": c.title, "date": s.day, "start": s.start, "end": s.end, "location": where,
                 "notes": f"MyCity 报名(课号 {c.no})单加的一次", "force_new": True}   # adjacent days are this same series: near-name dedupe would collide
            op("calendar.create_event", p, "e" + re.sub(r"\D", "", key), f"{c.title} {md(s.day)} 加的一次", ("extra", key, h))
        elif key in have_extra and extra_h.get(key, h) != h and act(s.day):   # that session's end / venue changed: update it (a start change = replace it)
            p = {"uid": have_extra[key], "scope": "series", "require_single": True, "occurrence": f"{key}:00", "start": f"{s.day}T{s.start}:00",
                 "end": f"{s.day}T{s.end}:00", "location": where}
            op("calendar.update_event", p, "u" + re.sub(r"\D", "", key), f"{c.title} {md(s.day)} 加的那次改成 {s.start}–{s.end}",
               ("extra_h", key, h))
    for key, xuid in have_extra.items():
        if key not in extra and act(key[:10]):
            op("calendar.delete_event", {"uid": xuid, "start": f"{key}:00"}, "d" + re.sub(r"\D", "", key), f"{c.title} {md(key[:10])} 单加的那次撤掉",
               ("unextra", key))
    return ops
