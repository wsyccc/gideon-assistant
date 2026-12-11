# -*- coding: utf-8 -*-
"""Minimal iCalendar (RFC 5545) read/write: just enough for the family calendar's "add / cancel one / change one". Pure functions, no network.

Only these jobs; do not grow it into a general calendar library:
- parse (with unfolding) / serialize (CRLF, 75-byte folding that never splits UTF-8);
- create single events (times always written in UTC, so no VTIMEZONE needed);
- add EXDATE to a recurring series (cancel one occurrence) / add a RECURRENCE-ID override (change one occurrence);
- never add VALARM (the calendar is muted on Apple devices by design; reminders are handled by HA / Gideon).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PRODID = "-//Alex//Gideon//ZH"


@dataclass
class Prop:
    name: str
    params: dict[str, str]
    value: str

    def line(self) -> str:
        ps = "".join(f";{k}={v}" for k, v in self.params.items())
        return f"{self.name}{ps}:{self.value}"


@dataclass
class Component:
    name: str
    props: list[Prop] = field(default_factory=list)
    children: list["Component"] = field(default_factory=list)

    def get(self, name: str) -> Prop | None:
        return next((p for p in self.props if p.name == name), None)

    def all(self, name: str) -> list[Prop]:
        return [p for p in self.props if p.name == name]

    def set(self, name: str, value: str, params: dict[str, str] | None = None) -> None:
        self.props = [p for p in self.props if p.name != name]
        self.props.append(Prop(name, params or {}, value))

    def events(self) -> list["Component"]:
        return [c for c in self.children if c.name == "VEVENT"]


def unfold(text: str) -> list[str]:
    out: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw.startswith((" ", "\t")) and out:
            out[-1] += raw[1:]
        elif raw:
            out.append(raw)
    return out


def _split_prop(line: str) -> Prop:
    # name;param=value (param values may be quoted and contain colons):value
    i, inq = 0, False
    while i < len(line):
        ch = line[i]
        if ch == '"':
            inq = not inq
        elif ch == ":" and not inq:
            break
        i += 1
    head, value = line[:i], line[i + 1:]
    parts = head.split(";")
    params = {}
    for p in parts[1:]:
        k, _, v = p.partition("=")
        params[k.upper()] = v
    return Prop(parts[0].upper(), params, value)


def parse(text: str) -> Component:
    stack: list[Component] = []
    root: Component | None = None
    for line in unfold(text):
        up = line.upper()
        if up.startswith("BEGIN:"):
            c = Component(line[6:].strip().upper())
            if stack:
                stack[-1].children.append(c)
            else:
                root = c
            stack.append(c)
        elif up.startswith("END:"):
            if stack:
                stack.pop()
        elif stack:
            stack[-1].props.append(_split_prop(line))
    if root is None or root.name != "VCALENDAR":
        raise ValueError("not a VCALENDAR")
    return root


def _fold(line: str) -> str:
    b = line.encode("utf-8")
    if len(b) <= 75:
        return line
    out, cur, limit = [], b"", 75
    for ch in line:
        e = ch.encode("utf-8")
        if len(cur) + len(e) > limit:
            out.append(cur.decode("utf-8"))
            cur, limit = b"", 74          # continuation lines carry one leading space
        cur += e
    out.append(cur.decode("utf-8"))
    return "\r\n ".join(out)


def serialize(c: Component) -> str:
    lines: list[str] = []

    def emit(comp: Component) -> None:
        lines.append(f"BEGIN:{comp.name}")
        lines.extend(_fold(p.line()) for p in comp.props)
        for ch in comp.children:
            emit(ch)
        lines.append(f"END:{comp.name}")
    emit(c)
    return "\r\n".join(lines) + "\r\n"


def escape_text(s: str) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n")          # a stray CR would truncate the property line
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def unescape_text(s: str) -> str:
    # single pass: two-step replacement would mis-restore a literal "backslash + n"
    return re.sub(r"\\([nN,;\\])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), s)


def utc_stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def parse_when(p: Prop, default_tz=None) -> datetime | date:
    v = p.value
    if p.params.get("VALUE") == "DATE" or (len(v) == 8 and v.isdigit()):
        return date(int(v[:4]), int(v[4:6]), int(v[6:8]))
    dt = datetime.strptime(v.rstrip("Z"), "%Y%m%dT%H%M%S")
    if v.endswith("Z"):
        return dt.replace(tzinfo=timezone.utc)
    tzid = p.params.get("TZID", "").strip('"')
    if tzid:
        return dt.replace(tzinfo=ZoneInfo(tzid))
    return dt.replace(tzinfo=default_tz) if default_tz else dt


def format_like(ref: Prop, when: datetime) -> tuple[str, dict[str, str]]:
    """Write an instant in the same form as ref (usually the series DTSTART): EXDATE / RECURRENCE-ID must match DTSTART."""
    if ref.params.get("VALUE") == "DATE":
        return when.strftime("%Y%m%d"), {"VALUE": "DATE"}
    if ref.value.endswith("Z"):
        return utc_stamp(when), {}
    tzid = ref.params.get("TZID", "").strip('"')
    if tzid:
        return when.astimezone(ZoneInfo(tzid)).strftime("%Y%m%dT%H%M%S"), {"TZID": ref.params["TZID"]}
    return when.strftime("%Y%m%dT%H%M%S"), {}


def master(cal: Component) -> Component:
    for e in cal.events():
        if e.get("RECURRENCE-ID") is None:
            return e
    raise ValueError("no master event")


def new_event(*, uid: str, summary: str, start: datetime | date, end: datetime | date, now: datetime,
              location: str = "", description: str = "") -> str:
    """start / end as date (not datetime) = all-day event: DTSTART;VALUE=DATE, DTEND is the exclusive next day."""
    ev = Component("VEVENT")
    ev.set("UID", uid)
    ev.set("DTSTAMP", utc_stamp(now))
    ev.set("CREATED", utc_stamp(now))
    if isinstance(start, datetime):
        ev.set("DTSTART", utc_stamp(start))
        ev.set("DTEND", utc_stamp(end))
    else:
        ev.set("DTSTART", start.strftime("%Y%m%d"), {"VALUE": "DATE"})
        ev.set("DTEND", end.strftime("%Y%m%d"), {"VALUE": "DATE"})
    ev.set("SUMMARY", escape_text(summary))
    if location:
        ev.set("LOCATION", escape_text(location))
    if description:
        ev.set("DESCRIPTION", escape_text(description))
    ev.set("SEQUENCE", "0")
    cal = Component("VCALENDAR", [Prop("VERSION", {}, "2.0"), Prop("PRODID", {}, PRODID)], [ev])
    return serialize(cal)


def new_series(*, uid: str, summary: str, start: datetime, end: datetime, rrule: str, tzid: str, now: datetime,
              location: str = "", description: str = "") -> str:
    """Create a recurring series: DTSTART/DTEND in local time + TZID (no VTIMEZONE block), so subscribers (iCloud / HA)
    compute absolute instants from the IANA zone name with their own current tzdata. Used only for the new series
    produced when update_series splits a series; bakes in no offset. Do not use it for single events (new_event
    writes UTC, which is simpler and avoids DST crossings).
    """
    ev = Component("VEVENT")
    ev.set("UID", uid)
    ev.set("DTSTAMP", utc_stamp(now))
    ev.set("CREATED", utc_stamp(now))
    ev.set("DTSTART", start.strftime("%Y%m%dT%H%M%S"), {"TZID": tzid})
    ev.set("DTEND", end.strftime("%Y%m%dT%H%M%S"), {"TZID": tzid})
    ev.set("RRULE", rrule)
    ev.set("SUMMARY", escape_text(summary))
    if location:
        ev.set("LOCATION", escape_text(location))
    if description:
        ev.set("DESCRIPTION", escape_text(description))
    ev.set("SEQUENCE", "0")
    cal = Component("VCALENDAR", [Prop("VERSION", {}, "2.0"), Prop("PRODID", {}, PRODID)], [ev])
    return serialize(cal)


def _parse_rrule(value: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in value.split(";") if "=" in part)


def _format_rrule(parts: dict[str, str]) -> str:
    return ";".join(f"{k}={v}" for k, v in parts.items())


def rrule_has_until_or_count(value: str) -> bool:
    parts = _parse_rrule(value)
    return "UNTIL" in parts or "COUNT" in parts


def rrule_until(value: str) -> str | None:
    return _parse_rrule(value).get("UNTIL")


def until_value(dtstart: Prop, until: datetime) -> str:
    """RFC 5545 3.3.10: when DTSTART is local time + TZID or UTC, the RRULE UNTIL must be UTC (no TZID);
    when DTSTART is all-day / floating local time, UNTIL uses the same form as DTSTART."""
    if dtstart.params.get("VALUE") == "DATE":
        return until.strftime("%Y%m%d")
    if dtstart.value.endswith("Z") or dtstart.params.get("TZID"):
        return utc_stamp(until)
    return until.strftime("%Y%m%dT%H%M%S")


def set_until(text: str, until: datetime, *, now: datetime) -> str:
    """Add / replace the RRULE UNTIL on the series DTSTART, i.e. split the old series (ending at the `until` occurrence)."""
    cal = parse(text)
    m = master(cal)
    rr = m.get("RRULE")
    if rr is None:
        raise ValueError("not a recurring series, no RRULE to split (not needed for single events)")
    rule = _parse_rrule(rr.value)
    rule["UNTIL"] = until_value(m.get("DTSTART"), until)
    m.set("RRULE", _format_rrule(rule))
    _bump(m, now)
    return serialize(cal)


def add_exdate(text: str, occurrence: datetime, *, now: datetime) -> str:
    cal = parse(text)
    m = master(cal)
    if m.get("RRULE") is None:
        raise ValueError("not a recurring event; cancelling one occurrence is meaningless (delete the whole event instead)")
    val, params = format_like(m.get("DTSTART"), occurrence)
    for p in m.all("EXDATE"):
        if val in p.value.split(","):
            return serialize(cal)                     # already cancelled: idempotent
    m.props.append(Prop("EXDATE", params, val))
    # if this occurrence was edited separately before, drop its override too, or it would still show up
    cal.children = [c for c in cal.children
                    if not (c.name == "VEVENT" and c.get("RECURRENCE-ID") and c.get("RECURRENCE-ID").value == val)]
    _bump(m, now)
    return serialize(cal)


def add_override(text: str, occurrence: datetime, new_start: datetime, new_end: datetime, *, now: datetime) -> str:
    cal = parse(text)
    m = master(cal)
    if m.get("RRULE") is None:
        raise ValueError("not a recurring event; edit the event directly instead")
    val, params = format_like(m.get("DTSTART"), occurrence)
    cal.children = [c for c in cal.children
                    if not (c.name == "VEVENT" and c.get("RECURRENCE-ID") and c.get("RECURRENCE-ID").value == val)]
    ov = Component("VEVENT")
    for name in ("UID", "SUMMARY", "LOCATION", "DESCRIPTION", "URL", "CLASS", "TRANSP"):
        p = m.get(name)
        if p is not None:
            ov.props.append(Prop(p.name, dict(p.params), p.value))
    ov.set("RECURRENCE-ID", val, params)
    ov.set("DTSTART", utc_stamp(new_start))
    ov.set("DTEND", utc_stamp(new_end))
    ov.set("DTSTAMP", utc_stamp(now))
    seq = int((m.get("SEQUENCE") or Prop("SEQUENCE", {}, "0")).value or 0)
    ov.set("SEQUENCE", str(seq + 1))
    cal.children.append(ov)
    return serialize(cal)


def _bump(ev: Component, now: datetime) -> None:
    seq = int((ev.get("SEQUENCE") or Prop("SEQUENCE", {}, "0")).value or 0)
    ev.set("SEQUENCE", str(seq + 1))
    ev.set("DTSTAMP", utc_stamp(now))
    ev.set("LAST-MODIFIED", utc_stamp(now))


def has_alarm(text: str) -> bool:
    return any(c.name == "VALARM" for e in parse(text).events() for c in e.children)


def events_digest(text: str) -> str:
    """Content digest of all VEVENTs (including VALARM and other subcomponents): property names / params / values,
    independent of property order, folding and line endings; X- properties are skipped (servers may add them).
    The digest must be identical before and after a VTIMEZONE replacement = VEVENTs untouched."""
    import hashlib
    import json

    def canon(c: Component):
        props = sorted((p.name, sorted(p.params.items()), p.value) for p in c.props if not p.name.startswith("X-"))
        return [c.name, props, sorted(canon(ch) for ch in c.children)]
    evs = sorted(json.dumps(canon(e), ensure_ascii=False, sort_keys=True) for e in parse(text).events())
    return hashlib.sha256("\n".join(evs).encode("utf-8")).hexdigest()


# ---------------- field-level edits (calendar.update_event) ----------------

def _apply_text_fields(ev: Component, fields: dict) -> None:
    """title/location/notes -> SUMMARY/LOCATION/DESCRIPTION. notes replaces the note lines but keeps the "安排：" (plan) lines
    and the "(由 Gideon 创建)" (created by Gideon) marker (Chinese markers written into family events; matched as data)."""
    if fields.get("title"):
        ev.set("SUMMARY", escape_text(fields["title"]))
    if fields.get("location") is not None:
        if fields["location"] == "":
            ev.props = [p for p in ev.props if p.name != "LOCATION"]
        else:
            ev.set("LOCATION", escape_text(fields["location"]))
    if fields.get("notes") is not None:
        old = unescape_text(ev.get("DESCRIPTION").value) if ev.get("DESCRIPTION") else ""
        lines_old = old.split("\n")
        head = [ln for ln in lines_old if ln.startswith("安排：")]
        tail = [ln for ln in lines_old if ln == "(由 Gideon 创建)"]
        lines = head + ([fields["notes"]] if fields["notes"] else []) + tail
        if lines:
            ev.set("DESCRIPTION", escape_text("\n".join(lines)))
        else:
            ev.props = [p for p in ev.props if p.name != "DESCRIPTION"]
    if fields.get("notes_append"):
        # Append a note: built from the resource as of this PUT, never overwriting with notes the caller read earlier
        # (edits made in between would be lost); if the same text is already present (replay / rerun), do not add it again.
        old = unescape_text(ev.get("DESCRIPTION").value) if ev.get("DESCRIPTION") else ""
        if fields["notes_append"] not in old:
            lines_old = old.split("\n") if old else []
            head = [ln for ln in lines_old if ln.startswith("安排：")]
            tail = [ln for ln in lines_old if ln == "(由 Gideon 创建)"]
            body = [ln for ln in lines_old if ln not in head and ln not in tail]
            ev.set("DESCRIPTION", escape_text("\n".join(head + body + [fields["notes_append"]] + tail)))


def _set_time(ev: Component, start: datetime, end: datetime) -> None:
    ev.set("DTSTART", utc_stamp(start))
    ev.set("DTEND", utc_stamp(end))
    ev.props = [p for p in ev.props if p.name != "DURATION"]


def update_fields(text: str, fields: dict, *, now: datetime, start: datetime | None = None,
                  end: datetime | None = None) -> str:
    """Edit fields of the master event (single event / whole series); start/end keep the master's original form (UTC or TZID local)."""
    cal = parse(text)
    m = master(cal)
    for ov in cal.events():                      # existing overrides follow only if their field still equals the master's old value
        if ov is m:
            continue
        mine = {}
        for key, name in (("title", "SUMMARY"), ("location", "LOCATION"), ("notes", "DESCRIPTION"), ("notes_append", "DESCRIPTION")):
            if key in fields and (ov.get(name).value if ov.get(name) else None) == (m.get(name).value if m.get(name) else None):
                mine[key] = fields[key]
        if mine:
            _apply_text_fields(ov, mine)
    _apply_text_fields(m, fields)
    if start is not None and end is not None:
        ref = m.get("DTSTART")
        if ref.params.get("VALUE") == "DATE":
            raise ValueError("time change not supported for all-day events")
        for name, v in (("DTSTART", start), ("DTEND", end)):
            val, params = format_like(ref, v)
            m.set(name, val, params)
        m.props = [p for p in m.props if p.name != "DURATION"]
    _bump(m, now)
    return serialize(cal)


def update_occurrence(text: str, occurrence: datetime, fields: dict, *, now: datetime,
                      start: datetime | None = None, end: datetime | None = None,
                      default_end: datetime | None = None) -> str:
    """Change only one occurrence of a series: edit its override if it exists, else create one from the master (like add_override)."""
    cal = parse(text)
    m = master(cal)
    if m.get("RRULE") is None:
        raise ValueError("not a recurring event")
    val, params = format_like(m.get("DTSTART"), occurrence)
    ov = next((e for e in cal.events()
               if e.get("RECURRENCE-ID") is not None and e.get("RECURRENCE-ID").value == val), None)
    if ov is None:
        ov = Component("VEVENT")
        for name in ("UID", "SUMMARY", "LOCATION", "DESCRIPTION", "URL", "CLASS", "TRANSP"):
            p = m.get(name)
            if p is not None:
                ov.props.append(Prop(p.name, dict(p.params), p.value))
        ov.set("RECURRENCE-ID", val, params)
        _set_time(ov, occurrence, default_end if default_end is not None else occurrence + timedelta(hours=1))
        cal.children.append(ov)
    _apply_text_fields(ov, fields)
    if start is not None or end is not None:
        cur_s = parse_when(ov.get("DTSTART"))
        cur_e = parse_when(ov.get("DTEND")) if ov.get("DTEND") else cur_s + timedelta(hours=1)
        s2 = start or cur_s
        e2 = end or (s2 + (cur_e - cur_s))
        if e2 <= s2:
            raise ValueError("end time must be after start time")
        _set_time(ov, s2, e2)
    seq = int((m.get("SEQUENCE") or Prop("SEQUENCE", {}, "0")).value or 0)
    ov.set("SEQUENCE", str(seq + 1))
    ov.set("DTSTAMP", utc_stamp(now))
    return serialize(cal)
