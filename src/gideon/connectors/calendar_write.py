# -*- coding: utf-8 -*-
"""gideon-calendar write capabilities: direct iCloud CalDAV (via the HA host). The Apple app-specific password lives in
the NAS secret table (`icloud-caldav.pw`); each call fetches it locally and injects it over stdin into node/caldav.py on
HA — never in argv, receipts or logs.

Core actions, each with a read-back (verify):
- create_event      new one-off event; UID derived from request_id + PUT If-None-Match:* — a lost receipt and a retry
                    can never create a second copy
- cancel_occurrence cancel one occurrence of a series (adds EXDATE); PUT If-Match on the original ETag — fails instead
                    of overwriting if someone edited it meanwhile
- move_occurrence   reschedule one occurrence (adds a RECURRENCE-ID override)

Never adds VALARM; deleting a whole series only via delete_series (uid + title double lock); HTTP 412 = someone just
edited it -> failed, the caller re-reads and decides.

Capability result messages (BeforeEffectError texts, read-back values, the duplicate-refusal text) are Chinese by design:
they are relayed verbatim to the family, stored in receipts, and the duplicate-refusal format is parsed by
`parse_duplicate_refusal` and other modules (SAME_DAY_ALL_DAY_MARK / SINGLE_ONLY_MARK).
"""
from __future__ import annotations

import difflib
import re
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote, urlparse

from ..core.executor import BeforeEffectError, RetryableBeforeEffectError
from ..timeutil import home_tz
from . import calendar_recur as R
from . import ics as I
from . import vtimezone as V
from .. import secretstore
from ._remote import run_node_script
from .ha import HA_SSH

FAMILY = {
    # source: the calendar-migration status file on the NAS (icloud_calendar_url)
    "calendar_url": "https://p00-caldav.icloud.com:443/000000000/calendars/00000000-0000-4000-8000-000000000000/",
    "username": "alex.cn@example.com",
}
#: secret-table key of the Apple app-specific password (formerly icloud_account_pwd in HA /config/secrets.yaml)
SECRET_NAME = "icloud-caldav.pw"


def caldav(ctx, op: str, **kw) -> dict:
    # no password = iCloud never contacted, nothing written -> _prepare turns it into BeforeEffectError (SecretError never contains the value)
    pw = _prepare(secretstore.get, SECRET_NAME).strip()
    if not pw:
        raise BeforeEffectError(f"秘密表 {SECRET_NAME} 是空的")
    return run_node_script(ctx, HA_SSH, "caldav.py", {"op": op, **FAMILY, **kw}, timeout=60,
                           side_effect=op in ("put", "delete"), secrets={"password": pw})


def _prepare(fn, *a, **kw):
    """Any error before the PUT (lookup, parsing, ICS edits) = nothing written -> BeforeEffectError (recorded as failed, not unknown)."""
    try:
        return fn(*a, **kw)
    except BeforeEffectError:
        raise
    except (TimeoutError, ConnectionError) as e:      # timeout / dropped connection while reading the calendar / duplicate check: nothing written, may queue a retry
        raise RetryableBeforeEffectError(f"准备修改时出错(没有写入):{type(e).__name__}: {e}",
                                         "read_timeout" if isinstance(e, TimeoutError) else "connect") from e
    except Exception as e:  # noqa: BLE001
        raise BeforeEffectError(f"准备修改时出错(没有写入):{type(e).__name__}: {e}") from e


def reject_write(r: dict, msg: str) -> BeforeEffectError:
    """iCloud did not accept the write request (`ok` false, not 412) -> the exception to raise: 5xx = server busy, not accepted -> retryable (write_5xx,
    only capabilities registered in writeretry.TABLE really queue); 4xx etc. = explicitly refused, BeforeEffectError as before."""
    status = r.get("status")
    if isinstance(status, int) and 500 <= status < 600:
        return RetryableBeforeEffectError(msg, "write_5xx")
    return BeforeEffectError(msg)


def collection_path() -> str:
    return urlparse(FAMILY["calendar_url"]).path


def uid_for(request_id: str) -> str:
    return f"gideon-{request_id}"


def href_for(uid: str) -> str:
    return collection_path() + quote(uid, safe="") + ".ics"


def describe(arrangement: str, notes: str) -> str:
    lines = []
    if arrangement:
        lines.append(f"安排：{arrangement}")          # existing HA reminders key on this Chinese "schedule:" prefix (full-width colon)
    if notes:
        lines.append(notes)
    lines.append("(由 Gideon 创建)")
    return "\n".join(lines)


# ---------------- create ----------------

def _start_end(params: dict) -> tuple[datetime, datetime]:
    tz = home_tz()
    start = datetime.combine(params["date"], params["start"], tzinfo=tz)
    if params.get("end"):
        end = datetime.combine(params["date"], params["end"], tzinfo=tz)
        if end <= start:
            raise BeforeEffectError("结束时间必须晚于开始时间")
    else:
        end = start + timedelta(minutes=int(params.get("duration_min") or 60))
    return start, end


_WD = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def _norm_title(t: str) -> str:
    return "".join(ch for ch in t.lower() if ch.isalnum())


def similar_title(a: str, b: str) -> bool:
    """Same / similar title: equal after normalisation, one contains the other (>=2 chars), or similarity >=0.75."""
    x, y = _norm_title(a), _norm_title(b)
    if not x or not y:
        return False
    if x == y or (min(len(x), len(y)) >= 2 and (x in y or y in x)):
        return True
    return difflib.SequenceMatcher(None, x, y).ratio() >= 0.75


_NO_LAST = object()


def _series_hits(master, d: date, tz, *, last=_NO_LAST, exdates: bool = True) -> bool:
    """Does the master event (with RRULE) have an occurrence on local date d? Only DAILY / WEEKLY (BYDAY, INTERVAL) are
    expanded; other frequencies return False. last = last COUNT occurrence precomputed by `_series_last` (avoids
    recounting from DTSTART for repeated queries); exdates=False ignores EXDATE."""
    st = I.parse_when(master.get("DTSTART"))
    st_date = st.astimezone(tz).date() if isinstance(st, datetime) and st.tzinfo else (st.date() if isinstance(st, datetime) else st)
    if d < st_date:
        return False
    rule = dict(x.split("=", 1) for x in master.get("RRULE").value.split(";") if "=" in x)
    until = rule.get("UNTIL")
    if until and len(until) >= 8 and d > date(int(until[:4]), int(until[4:6]), int(until[6:8])):
        return False
    interval = int(rule.get("INTERVAL", "1"))
    freq = rule.get("FREQ")
    if freq not in ("DAILY", "WEEKLY"):
        return False
    byday = rule.get("BYDAY", _WD[st_date.weekday()]).split(",")

    def match(x: date) -> bool:
        if freq == "DAILY":
            return (x - st_date).days % interval == 0
        return _WD[x.weekday()] in byday and (((x - st_date).days + st_date.weekday()) // 7) % interval == 0
    if not match(d):
        return False
    count = rule.get("COUNT", "")
    if last is not _NO_LAST:
        if last is not None and d > last:
            return False
    elif count.isdigit():       # COUNT counts rule expansions (EXDATE-removed ones too); if d is beyond COUNT there is no occurrence
        if sum(1 for i in range((d - st_date).days + 1) if match(st_date + timedelta(days=i))) > int(count):
            return False
    for ex in (master.all("EXDATE") if exdates else []):
        for v in ex.value.split(","):
            try:
                if _same_day(I.parse_when(I.Prop("EXDATE", ex.params, v.strip())), d, tz):
                    return False
            except ValueError:
                continue
    return True


def _series_last(master, tz, limit: date) -> date | None:
    """Local date of the last occurrence when RRULE has COUNT (one linear walk from DTSTART; EXDATE-removed ones still use
    up COUNT), walking only up to limit (end of the duplicate window): not exhausted by limit -> limit. No COUNT /
    unexpanded frequency -> None."""
    rule = dict(x.split("=", 1) for x in master.get("RRULE").value.split(";") if "=" in x)
    count = rule.get("COUNT", "")
    if not count.isdigit() or rule.get("FREQ") not in ("DAILY", "WEEKLY"):
        return None
    st = I.parse_when(master.get("DTSTART"))
    x = st.astimezone(tz).date() if isinstance(st, datetime) and st.tzinfo else (st.date() if isinstance(st, datetime) else st)
    left = int(count)
    while x < limit:
        if _series_hits(master, x, tz, last=None, exdates=False):
            left -= 1
            if left <= 0:
                return x
        x += timedelta(days=1)
    return x


def _same_day(w, d: date, tz) -> bool:
    if isinstance(w, datetime):
        return (w.astimezone(tz) if w.tzinfo else w).date() == d
    return w == d


_DUR_RE = re.compile(r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T.*)?$")


def _all_day_span(e, w) -> int:
    """Days covered by one all-day occurrence: DTEND (exclusive) or DURATION (PnD / PnW); timed / missing / odd = 1.
    Huge DURATIONs are capped at date.max (date overflow must not crash the duplicate check)."""
    if isinstance(w, datetime):
        return 1
    n = 1
    if e.get("DTEND") is not None:
        end = I.parse_when(e.get("DTEND"))
        if not isinstance(end, datetime) and end > w:
            n = (end - w).days
    elif e.get("DURATION") is not None and (m := _DUR_RE.match(e.get("DURATION").value.strip())):
        n = int(m.group(1) or 0) * 7 + int(m.group(2) or 0) or 1
    return max(1, min(n, (date.max - w).days + 1))


def find_duplicates(ctx, title: str, day: date, *, window_days: int = 1) -> list[dict]:
    """Same / similar-titled events within window_days of day on the family calendar (including occurrences of series
    and individually modified occurrences in that window)."""
    tz = home_tz()
    lo = datetime.combine(day - timedelta(days=window_days), time(0, 0), tzinfo=tz)
    hi = datetime.combine(day + timedelta(days=window_days + 1), time(0, 0), tzinfo=tz)
    days = [day + timedelta(days=i) for i in range(-window_days, window_days + 1)]
    out = []
    for res in caldav(ctx, "report", start=I.utc_stamp(lo), end=I.utc_stamp(hi))["resources"]:
        cal = I.parse(res["ics"])
        evs = cal.events()
        try:
            m = I.master(cal)
        except ValueError:
            continue
        uid = m.get("UID").value if m.get("UID") else ""
        for e in evs:
            name = I.unescape_text(e.get("SUMMARY").value) if e.get("SUMMARY") else ""
            if not similar_title(title, name):
                continue
            is_ov = e.get("RECURRENCE-ID") is not None
            if is_ov or e.get("RRULE") is None:
                w = I.parse_when(e.get("DTSTART"))
                on = [d for d in days if _same_day(w, d, tz)]
                if not isinstance(w, datetime):     # multi-day all-day event: every covered day counts (DTEND exclusive / DURATION)
                    span = _all_day_span(e, w)
                    on = [d for d in days if 0 <= (d - w).days < span]
                if not on:
                    continue
                kind = "moved_occurrence" if is_ov else "single"
                at = w
            else:
                st = I.parse_when(e.get("DTSTART"))
                span = _all_day_span(e, st)     # multi-day all-day series: each occurrence covers span days; d inside a later covered day counts

                last = _series_last(e, tz, max(days)) if span > 1 else _NO_LAST      # multi-day series only: compute the last COUNT occurrence once (else quadratic)

                def cover(d: date) -> date | None:
                    """Start date of the occurrence covering d (moved / cancelled ones excluded; a moved one is judged as its own
                    event). Candidates are limited to [series start, last COUNT occurrence], so it stays linear."""
                    back = span if isinstance(st, datetime) else min(span, (d - st).days + 1)   # not before the series start
                    first = max(0, (d - last).days) if isinstance(last, date) else 0            # not after the last occurrence
                    for k in range(first, max(0, back)):
                        s0 = d - timedelta(days=k)
                        if _series_hits(e, s0, tz, last=last) and not any(
                                o.get("RECURRENCE-ID") is not None and _same_day(I.parse_when(o.get("RECURRENCE-ID")), s0, tz)
                                for o in evs):
                            return s0
                    return None
                starts = {d: s0 for d in days if (s0 := cover(d)) is not None}
                if not starts:
                    continue
                kind = "series_occurrence"
                on = list(starts)
                at = datetime.combine(starts[on[0]], st.astimezone(tz).time() if isinstance(st, datetime) and st.tzinfo else time(0, 0), tzinfo=tz)
            out.append({"uid": uid, "href": res["href"], "title": name, "kind": kind, "at": at.isoformat(),
                        "all_day": not isinstance(I.parse_when(e.get("DTSTART")), datetime),
                        "days": [d.isoformat() for d in on],        # every matching day in the window (a series may hit several)
                        "location": I.unescape_text(e.get("LOCATION").value) if e.get("LOCATION") else "",
                        "made_by_gideon": uid.startswith("gideon-")})
    return out


SAME_DAY_ALL_DAY_MARK = "目标日当天已有同名全天事件"     # refusal marker for dup_scope=same_day_all_day; school_family_day keys "already on calendar" on it


def same_day_all_day(dups: list[dict], day: date) -> list[dict]:
    """dup_scope=same_day_all_day: keep only all-day events on the target day (adjacent days / timed events do not block)."""
    return [d for d in dups if d.get("all_day") and day.isoformat() in d.get("days", [str(d.get("at") or "")[:10]])]


def duplicate_advice(title: str, dups: list[dict], *, scope: str = "nearby") -> str:
    # Refusal text for the agent and the family (Chinese by design); the head and line format are parsed below.
    head = (f"家庭日历{SAME_DAY_ALL_DAY_MARK}「{title}」,⛔ 没有新建:" if scope == "same_day_all_day"
            else f"家庭日历这天前后已有同名 / 近似「{title}」的安排,⛔ 没有新建:")
    lines = [head]
    for d in dups:
        days = d.get("days") or [str(d["at"])[:10]]
        lines.append(f"- {d['title']} @ {d['at']}({d['kind']},uid={d['uid']}"
                     + (",Gideon 建的" if d["made_by_gideon"] else "") + f",日期 {'/'.join(days)})")
    lines.append("请改提议:要换时间 → calendar.move_occurrence(系列的某一次)/ calendar.update_event;要补地点标题 → calendar.update_event;"
                 "已有的 Gideon 自己建的重复那条 → 提议 calendar.delete_event(仍需 Alex 回「做」,⛔ 不要让他去 App 手动删)。"
                 "只有 Alex 明确说「再建一个」才带 force_new=true 重来。")
    return "\n".join(lines)


_DUP_HEADS = ("家庭日历这天前后已有同名 / 近似「", f"家庭日历{SAME_DAY_ALL_DAY_MARK}「")
_DUP_LINE = re.compile(r"^- (?P<title>.*) @ (?P<at>\d{4}-\d{2}-\d{2}\S*?)\((?P<kind>[a-z_]+),uid=(?P<uid>[^,)]*)"
                       r"(?:,Gideon 建的)?(?:,日期 (?P<days>[\d/-]+))?\)$", re.M)


def parse_duplicate_refusal(message: str) -> list[dict] | None:
    """create_event duplicate-refusal text (duplicate_advice) -> [{title, at, kind, uid, days}]; not a duplicate refusal
    -> None (callers treat "already on the calendar" as present instead of pushing "not written"). Older texts without
    the date segment use the date of at; truncated text with no parsable line -> [] (a duplicate, target unknown)."""
    text = str(message or "").strip()
    if not text.startswith(_DUP_HEADS):
        return None
    return [{"title": m["title"], "at": m["at"], "kind": m["kind"], "uid": m["uid"],
             "days": (m["days"] or m["at"][:10]).split("/")} for m in _DUP_LINE.finditer(text)]


def _when(params: dict) -> tuple[datetime | date, datetime | date]:
    """all_day=true -> (day, next day) (all-day, DTEND exclusive; start / end / duration_min ignored); else _start_end."""
    if params.get("all_day"):
        return params["date"], params["date"] + timedelta(days=1)
    return _start_end(params)


def create_event(params: dict, ctx) -> dict:
    start, end = _when(params)
    if not params.get("force_new"):
        dups = _prepare(find_duplicates, ctx, params["title"], params["date"])
        dups = [d for d in dups if d["uid"] != uid_for(ctx.request_id)]       # replay of the same request_id: our own event is not a duplicate
        scope = params.get("dup_scope") or "nearby"
        if scope == "same_day_all_day":
            dups = same_day_all_day(dups, params["date"])
        if dups:
            raise BeforeEffectError(duplicate_advice(params["title"], dups, scope=scope))
    uid = uid_for(ctx.request_id)
    href = href_for(uid)
    text = I.new_event(uid=uid, summary=params["title"], start=start, end=end,
                       now=datetime.now(timezone.utc), location=params.get("location") or "",
                       description=describe(params.get("arrangement") or "", params.get("notes") or ""))
    r = caldav(ctx, "put", href=href, ics=text, if_match=None)
    if r.get("precondition_failed"):
        # UID already exists: only possible if this request_id created it before -> let read-back decide, never overwrite
        return {"href": href, "uid": uid, "already_existed": True}
    if not r.get("ok"):
        raise reject_write(r, f"iCloud 拒绝新建(HTTP {r.get('status')})")
    return {"href": href, "uid": uid, "etag": r.get("etag", "")}


def verify_create(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    g = caldav(ctx, "get", href=result["href"])
    if not g.get("found"):
        return False, {"readback": "没找到"}
    ev = I.master(I.parse(g["ics"]))
    start, _ = _when(params)
    got_start = I.parse_when(ev.get("DTSTART"))
    ok = (I.unescape_text(ev.get("SUMMARY").value) == params["title"] and got_start == start
          and not I.has_alarm(g["ics"]))   # all-day read-back: date != datetime, so a timed event cannot match
    return ok, {"readback": "ok" if ok else "内容不符", "etag": g.get("etag"), "dtstart": str(got_start)}


# ---------------- create_recurring: create a recurring series ----------------

SHIFT_HORIZON_DAYS = 180      # school-holiday shifting only covers this many days from the start (the school calendar spans ~400 days); later holidays: rerun or handle manually
SHIFT_MAX_OCC = 40            # max occurrences checked one by one via school.day_status (each call goes through HA)


def school_open(ctx, d: date) -> bool:
    """Is school open that day: school.day_status open (computed in code, no model)."""
    from . import school
    return bool(school.day_status({"date": d}, ctx)["open"])


def find_series_duplicates(ctx, title: str, first: date, *, uid: str) -> list[dict]:
    """Same / similar-titled recurring series (master has RRULE) within 90 days from first; uid is the one being created
    (a replay does not match itself)."""
    tz = home_tz()
    lo = datetime.combine(first, time(0, 0), tzinfo=tz)
    hi = lo + timedelta(days=90)
    out = []
    for res in caldav(ctx, "report", start=I.utc_stamp(lo), end=I.utc_stamp(hi))["resources"]:
        try:
            m = I.master(I.parse(res["ics"]))
        except ValueError:
            continue
        name = I.unescape_text(m.get("SUMMARY").value) if m.get("SUMMARY") else ""
        muid = m.get("UID").value if m.get("UID") else ""
        if m.get("RRULE") is None or muid == uid or not similar_title(title, name):
            continue
        out.append({"uid": muid, "href": res["href"], "title": name, "rrule": m.get("RRULE").value,
                    "dtstart": m.get("DTSTART").value, "made_by_gideon": muid.startswith("gideon-")})
    return out


# Refusal text (Chinese by design, relayed to the family).
def _series_advice(title: str, dups: list[dict]) -> str:
    lines = [f"家庭日历里已有同名 / 近似「{title}」的重复系列,⛔ 没有新建:"]
    for d in dups:
        lines.append(f"- {d['title']}(uid={d['uid']},{d['rrule']},起 {d['dtstart']}"
                     + (",Gideon 建的" if d["made_by_gideon"] else "") + ")")
    lines.append("请改提议:改标题 / 地点 / 备注 / 钟点 → calendar.update_event(scope=series 或 following);"
                 "某一次取消 / 改期 → calendar.cancel_occurrence / move_occurrence。"
                 "只有 Alex 明确说「再建一个」才带 force_new=true 重来。")
    return "\n".join(lines)


def _utc_safe(parts: dict, occ_all, start: datetime, end: datetime, tz) -> tuple[bool, str]:
    """Can the whole series safely be written in fixed UTC: bounded (COUNT/UNTIL), entirely after the last DST change,
    one UTC offset for all occurrences, and no UTC date crossing."""
    if not occ_all:
        return False, "无限重复,跨夏令时,保留 TZID"
    offs = set()
    for d in occ_all:
        s0 = datetime.combine(d, start.timetz().replace(tzinfo=None), tzinfo=tz)
        e0 = s0 + (end - start)
        if s0.replace(tzinfo=None) < LAST_OFFSET_CHANGE:
            return False, "早于最后一次换时,保留 TZID"
        offs.add((s0.utcoffset(), e0.utcoffset()))
        if s0.astimezone(timezone.utc).date() != d:
            return False, "转 UTC 跨日,保留 TZID"
    if len(offs) != 1:
        return False, "系列跨夏令时换时,固定 UTC 会差 1 小时,保留 TZID"
    return True, "单一偏移,已写 UTC"


def _plan_recurring(params: dict, ctx) -> dict:
    """All computation before the PUT (validate RRULE, expand, duplicate check, holiday shifts); any problem = nothing
    written -> BeforeEffectError (via _prepare)."""
    tz = home_tz()
    first: date = params["date"]
    start, end = _start_end(params)
    until = params.get("until")
    parts = R.parse_rrule(params["rrule"], first, until=until, tz=tz)
    horizon = first + timedelta(days=SHIFT_HORIZON_DAYS)
    occ = R.expand(parts, first, tz, horizon_end=horizon)
    occ_all = R.expand(parts, first, tz, horizon_end=first + timedelta(days=3650)) if ("COUNT" in parts or "UNTIL" in parts) else None
    if not occ or occ[0] != first:
        raise BeforeEffectError(f"起始日 {first} 按 RRULE {R.rrule_text(parts)} 不是一次发生(起始日要落在规则上)")
    uid = uid_for(ctx.request_id)
    if not params.get("force_new"):
        dups = find_series_duplicates(ctx, params["title"], first, uid=uid)
        if dups:
            raise BeforeEffectError(_series_advice(params["title"], dups))
    fol = follow_decision(params, parts, start, end)            # is this an activity that follows school days (decision subgraph school-follow)
    skipped: list[date] = []
    if fol["follows"]:
        try:
            parts, skipped = _follow_parts(ctx, parts, first, fol["follows"], tz)
            occ_all = R.expand(parts, first, tz, horizon_end=first + timedelta(days=3650))
        except BeforeEffectError as e:
            if fol["by"] == "param":                            # explicitly asked to follow: if it can't attach, don't create (say why)
                raise
            fol = {"follows": "", "by": fol["by"], "why": f"判为跟学校走但挂不上({e}),按普通系列建"}
    shifts: list[dict] = []
    unplaced: list[dict] = []
    if params.get("holiday_shift") and not fol["follows"]:     # one that follows school days simply doesn't occur that day, ⛔ no shifting
        if len(occ) > SHIFT_MAX_OCC:
            raise BeforeEffectError(f"{SHIFT_HORIZON_DAYS} 天内有 {len(occ)} 次发生,太密了不做逐日顺延(上限 {SHIFT_MAX_OCC});"
                                    "顺延只适合每周 / 每月这类规则")
        shifts, unplaced = R.compute_shifts(occ, lambda d: school_open(ctx, d))
    now = datetime.now(timezone.utc)
    text = I.new_series(uid=uid, summary=params["title"], start=start, end=end, rrule=R.rrule_text(parts),
                        tzid=tz.key, now=now, location=params.get("location") or "",
                        description=describe(params.get("arrangement") or "", params.get("notes") or ""))
    utc_ok, utc_why = _utc_safe(parts, occ_all, start, end, tz)
    dur = end - start
    for sh in shifts:                       # original date -> RECURRENCE-ID override in the same resource (exception + replacement, atomic in one PUT)
        d0, d1 = date.fromisoformat(sh["from"]), date.fromisoformat(sh["to"])
        ns = datetime.combine(d1, start.time(), tzinfo=tz)
        text = I.add_override(text, datetime.combine(d0, start.time(), tzinfo=tz), ns, ns + dur, now=now)
    for un in unplaced:                     # no school day that week to move to: just add EXDATE (cancel this one)
        d0 = date.fromisoformat(un["date"])
        text = I.add_exdate(text, datetime.combine(d0, start.time(), tzinfo=tz), now=now)
    if fol["follows"]:                      # follow marker + EXDATE + SKIP for EXS no-school / not-yet-scheduled days (reconciled daily afterwards)
        from . import school_follow as F
        f = F.parse(text, tz, need_mark=False)
        text = F.rewrite(text, f, target=fol["follows"], exdates=set(skipped), skip=set(skipped), drop=set(),
                         until=f.until, tz=tz, now=now)
    if utc_ok:                              # iCloud rewrites TZID with its outdated tz database (1 h late in winter); write UTC when safe
        text = to_utc_text(text, tz)
    return {"uid": uid, "href": href_for(uid), "text": text, "rrule": R.rrule_text(parts), "utc": utc_ok, "utc_note": utc_why,
            "shifts": shifts, "unplaced": unplaced, "horizon_end": horizon.isoformat(), "follows": fol["follows"],
            "follow_by": fol["by"], "follow_why": fol["why"], "skipped": [d.isoformat() for d in skipped]}


def follow_decision(params: dict, parts: dict, start: datetime, end: datetime) -> dict:
    """Decision subgraph school-follow (school_follow.APP): code decides first; only an unclear source within class hours asks the local model; no answer falls back on class hours."""
    from . import school_day as SD
    from . import school_follow as F
    req = {"title": params["title"], "days": parts.get("BYDAY", "").split(",") if parts.get("FREQ") == "WEEKLY" and
           parts.get("BYDAY") else [], "start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"),
           "location": params.get("location") or "", "notes": params.get("notes") or "",
           "source": params.get("source") or "", "follows": params.get("follows") or "auto",
           "holiday_shift": bool(params.get("holiday_shift"))}
    try:
        conf = SD.load_conf()
    except (OSError, ValueError, KeyError, TypeError) as e:   # a broken school-day config ⛔ must not stop all recurring events; refuse only if asked to follow
        if req["follows"].strip().lower() == "exs":
            raise BeforeEffectError(f"上学日配置读不了({e}),挂不上 EXS") from e
        return {"follows": "", "by": "fallback", "why": f"上学日配置读不了({e}),按普通系列建"}
    return F.classify(req, conf)


def _follow_parts(ctx, parts: dict, first: date, target: str, tz) -> tuple[dict, list[date]]:
    """Attach: only weekly on those school days; UNTIL capped at the school year end (COUNT becomes UNTIL); no-school / not-yet-scheduled days (per the current EXS series) are removed."""
    from . import school_day as SD
    from . import school_follow as F
    try:
        conf = SD.load_conf()
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise BeforeEffectError(f"上学日配置读不了:{e}") from e
    days = set(parts.get("BYDAY", "").split(","))
    if parts.get("FREQ") != "WEEKLY" or not days <= set(F.school_hours(F.targets(conf).get(target, ()))):
        raise BeforeEffectError(f"只有每周固定在 {target.upper()} 上学日的安排能跟着上学日走(BYDAY={parts.get('BYDAY')})")
    _sy, _lo, year_end = SD.school_year_bounds(first, conf)
    if year_end < first:
        raise BeforeEffectError(f"{first} 在学年末 {year_end} 之后,新学年的上学日还没排,先别建跟着上学日走的安排")
    p = dict(parts)
    last = R._until_date(p, tz)
    if "COUNT" in p:
        occ = R.expand(p, first, tz, horizon_end=first + timedelta(days=3650))
        last = occ[-1] if occ else first
        p.pop("COUNT")
    p["UNTIL"] = F.until_stamp(min(last, year_end) if last else year_end, tz)
    rdays, _hi = F.current_days(ctx, conf, target, first, tz)
    return p, [d for d in R.expand(p, first, tz, horizon_end=year_end) if d not in rdays]


def create_recurring(params: dict, ctx) -> dict:
    plan = _prepare(_plan_recurring, params, ctx)
    r = caldav(ctx, "put", href=plan["href"], ics=plan["text"], if_match=None)
    base = {"href": plan["href"], "uid": plan["uid"], "rrule": plan["rrule"], "utc": plan["utc"], "utc_note": plan["utc_note"], "shifts": plan["shifts"],
            "unplaced": plan["unplaced"], "shift_horizon_end": plan["horizon_end"] if params.get("holiday_shift") and not plan["follows"] else None,
            "follows": plan["follows"], "follow_by": plan["follow_by"], "follow_why": plan["follow_why"], "skipped": plan["skipped"]}
    if r.get("precondition_failed"):                   # this request_id already created it -> read-back decides, never overwrite
        stored = _as_stored(ctx, plan["href"])
        if stored.get("follows"):                       # the last PUT succeeded but crashed before registering -> register now
            from . import school_follow as F
            F.remember([plan["href"]])
        return {**base, **stored, "already_existed": True}
    if not r.get("ok"):
        raise reject_write(r, f"iCloud 拒绝新建(HTTP {r.get('status')})")
    if plan["follows"]:
        from . import school_follow as F
        F.remember([plan["href"]])                      # register the following series: reconciliation still finds it when all its days get removed
    return {**base, "etag": r.get("etag", "")}


def _as_stored(ctx, href: str) -> dict:
    """Already created (412): follow decision / RRULE / removed days / shift coverage all come from the copy in iCloud (the two decisions can differ: model / fallback / reconciliation changed,
    recomputing would falsely report a mismatch; needed in both directions)."""
    from . import school_follow as F
    g = caldav(ctx, "get", href=href)
    if not g.get("found"):
        return {}
    tz = home_tz()
    cal = I.parse(g["ics"])
    m = I.master(cal)
    mark = _follow_mark(m)
    ex = sorted(d.isoformat() for d in F.exdates_of(m, tz))
    shifts = [{"from": F.local_date(I.parse_when(e.get("RECURRENCE-ID"), tz), tz).isoformat(),
               "to": F.local_date(I.parse_when(e.get("DTSTART"), tz), tz).isoformat()}
              for e in cal.events() if e.get("RECURRENCE-ID") is not None and e.get("DTSTART") is not None]
    return {"follows": mark, "rrule": m.get("RRULE").value if m.get("RRULE") else "",
            "skipped": ex if mark else [], "unplaced": [] if mark else [{"date": d} for d in ex], "shifts": shifts,
            "utc": bool(m.get("DTSTART") and m.get("DTSTART").value.endswith("Z"))}


def verify_create_recurring(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Read back 3 times (iCloud is occasionally eventually consistent): each read must match RRULE / DTSTART / no VALARM /
    shift overrides / EXDATE, and all 3 must be identical."""
    tz = home_tz()
    start, _ = _start_end(params)
    texts, etags = [], []
    for _ in range(3):
        g = caldav(ctx, "get", href=result["href"])
        if not g.get("found"):
            return False, {"readback": "没找到"}
        texts.append(g["ics"])
        etags.append(g.get("etag"))
    if len({I.events_digest(t) for t in texts}) != 1:
        return False, {"readback": "3 次读回内容不一致", "etags": etags}
    cal = I.parse(texts[0])
    m = I.master(cal)
    want_rr = R.parse_rrule(params["rrule"], params["date"], until=params.get("until"), tz=tz)
    if result.get("follows"):               # follows school days: UNTIL was capped at the school year end, the computed one wins
        want_rr = dict(x.split("=", 1) for x in result["rrule"].split(";"))
    got_rr = dict(x.split("=", 1) for x in m.get("RRULE").value.split(";") if "=" in x) if m.get("RRULE") else {}
    first_last_ok = True
    if result.get("utc"):                  # first and last occurrence read back as HA does (UTC -> home tz); clock time must equal the request
        occ = R.expand(want_rr, params["date"], tz, horizon_end=params["date"] + timedelta(days=3650))
        base = I.parse_when(m.get("DTSTART")).astimezone(timezone.utc)
        for d in ([occ[0], occ[-1]] if occ else [None]):
            got = None if d is None else datetime.combine(d, base.timetz(), tzinfo=None).replace(tzinfo=timezone.utc).astimezone(tz)
            if got is None or got.replace(tzinfo=None).time() != start.replace(tzinfo=None).time():
                first_last_ok = False
    ov = {I.parse_when(e.get("RECURRENCE-ID"), tz).date().isoformat(): I.parse_when(e.get("DTSTART")).astimezone(tz).date().isoformat()
          for e in cal.events() if e.get("RECURRENCE-ID") is not None}
    ex = sorted(I.parse_when(I.Prop("EXDATE", p.params, v.strip()), tz).date().isoformat()
                for p in m.all("EXDATE") for v in p.value.split(","))
    ok = (I.unescape_text(m.get("SUMMARY").value) == params["title"] and got_rr == want_rr
          and I.parse_when(m.get("DTSTART")) == start
          and (m.get("DTSTART").params.get("TZID") is None if result.get("utc") else m.get("DTSTART").params.get("TZID") == tz.key)
          and not I.has_alarm(texts[0]) and first_last_ok
          and ov == {s["from"]: s["to"] for s in result.get("shifts", [])}
          and ex == sorted([u["date"] for u in result.get("unplaced", [])] + list(result.get("skipped") or []))
          and _follow_mark(m) == (result.get("follows") or ""))
    return ok, {"readback": "ok(3 次一致)" if ok else "内容不符", "etag": etags[-1], "rrule": m.get("RRULE").value if m.get("RRULE") else None,
                "overrides": ov, "exdates": ex,
                "dtstart": str(I.parse_when(m.get("DTSTART")))}      # a successful-retry notice carries the start time read back


def _follow_mark(m) -> str:
    p = m.get("X-GIDEON-FOLLOWS")
    return p.value.strip().lower() if p is not None else ""


# ---------------- locating a series ----------------

def _find_series(ctx, uid: str, occurrence: datetime) -> dict:
    lo = (occurrence - timedelta(days=1)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    hi = (occurrence + timedelta(days=1)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for res in caldav(ctx, "report", start=lo, end=hi)["resources"]:
        cal = I.parse(res["ics"])
        if any((e.get("UID") and e.get("UID").value == uid) for e in cal.events()):
            return res
    raise BeforeEffectError(f"在 {occurrence:%Y-%m-%d} 前后没找到 UID={uid} 的安排(先用 calendar.events 查准)")


def _occurs(text: str, occurrence: datetime) -> bool:
    """Is this a real occurrence of the series (only checks clock time against DTSTART; weekdays are expanded by the
    calendar, the RRULE is not recomputed here)."""
    m = I.master(I.parse(text))
    st = I.parse_when(m.get("DTSTART"))
    if isinstance(st, datetime) and st.tzinfo:
        return st.astimezone(occurrence.tzinfo).time() == occurrence.time()
    return True


def _put_modified(ctx, res: dict, new_text: str) -> dict:
    r = caldav(ctx, "put", href=res["href"], ics=new_text, if_match=res["etag"])
    if r.get("precondition_failed"):
        raise BeforeEffectError("日历刚被别人改过(ETag 不符),没有写入;重读后再决定")
    if not r.get("ok"):
        raise reject_write(r, f"iCloud 拒绝修改(HTTP {r.get('status')})")
    return {"href": res["href"], "old_etag": res["etag"], "etag": r.get("etag", "")}


def _put_new_series(ctx, href: str, text: str) -> dict:
    """Step two of update_series (create the new series): step one already changed the old series, so an error here must
    never be recorded as failed. No BeforeEffectError: let it propagate as a normal exception so the executor records
    unknown (do not rerun the same request_id; read back first)."""
    try:
        r = caldav(ctx, "put", href=href, ics=text, if_match=None)
    except BeforeEffectError as e:     # incl. transient ones (handshake timeout / no connect): step one took effect, ⛔ don't queue a full redo as side-effect free (it would misjudge because the old series now has UNTIL)
        raise RuntimeError(f"旧系列已经加了 UNTIL,但新系列创建没成({e}):状态不确定,⛔ 别用同一个 request_id 重跑,先读回核对再决定怎么补") from e
    if r.get("precondition_failed"):
        return {"etag": "", "already_existed": True}          # replay of the same request_id: new series already created
    if not r.get("ok"):
        raise RuntimeError(f"旧系列已经加了 UNTIL,但新系列创建失败(HTTP {r.get('status')}):"
                           "状态不确定,⛔ 别用同一个 request_id 重跑,先读回核对再决定怎么补")
    return {"etag": r.get("etag", "")}


def _duration(master_event) -> timedelta:
    st, en = I.parse_when(master_event.get("DTSTART")), master_event.get("DTEND")
    return (I.parse_when(en) - st) if (en is not None and isinstance(st, datetime)) else timedelta(hours=1)


# ---------------- cancel one ----------------

def cancel_occurrence(params: dict, ctx) -> dict:
    occ = params["occurrence"]

    def prep():
        res = _find_series(ctx, params["uid"], occ)
        if not _occurs(res["ics"], occ):
            raise BeforeEffectError("给的时间和这个系列的开始钟点对不上")
        return res, I.add_exdate(res["ics"], occ, now=datetime.now(timezone.utc))
    res, new = _prepare(prep)
    return _put_modified(ctx, res, new)


def verify_cancel(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    g = caldav(ctx, "get", href=result["href"])
    if not g.get("found"):
        return False, {"readback": "资源不见了"}
    cal = I.parse(g["ics"])
    m = I.master(cal)
    val, _ = I.format_like(m.get("DTSTART"), params["occurrence"])
    ok = any(val in p.value.split(",") for p in m.all("EXDATE"))
    return ok, {"readback": "EXDATE 已在" if ok else "没看到 EXDATE", "etag": g.get("etag")}


# ---------------- move one ----------------

def move_occurrence(params: dict, ctx) -> dict:
    occ = params["occurrence"]
    new_start = params["new_start"]

    def prep():
        res = _find_series(ctx, params["uid"], occ)
        if not _occurs(res["ics"], occ):
            raise BeforeEffectError("给的时间和这个系列的开始钟点对不上")
        m = I.master(I.parse(res["ics"]))
        new_end = params.get("new_end") or new_start + _duration(m)
        if new_end <= new_start:
            raise BeforeEffectError("结束时间必须晚于开始时间")
        return res, I.add_override(res["ics"], occ, new_start, new_end, now=datetime.now(timezone.utc))
    res, new = _prepare(prep)
    out = _put_modified(ctx, res, new)
    out["new_start"] = new_start.isoformat()
    return out


def verify_move(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    g = caldav(ctx, "get", href=result["href"])
    if not g.get("found"):
        return False, {"readback": "资源不见了"}
    cal = I.parse(g["ics"])
    val, _ = I.format_like(I.master(cal).get("DTSTART"), params["occurrence"])
    for e in cal.events():
        rid = e.get("RECURRENCE-ID")
        if rid is not None and rid.value == val:
            ok = I.parse_when(e.get("DTSTART")) == params["new_start"]
            return ok, {"readback": "覆盖事件已在" if ok else "覆盖事件时间不符", "etag": g.get("etag")}
    return False, {"readback": "没看到覆盖事件"}


# ---------------- update_series: end the old series with UNTIL + create a new series ----------------
#
# Two writes: (1) PUT the old series with UNTIL (no side effect before this; problems in prep() are BeforeEffectError);
# (2) PUT the new series (now (1) is live, so a failure in (2) must never count as failed — _put_new_series does not
# raise BeforeEffectError; it propagates as a normal exception and the executor records unknown: do not rerun the same
# request_id, read back both series first).
#
# By default the new series copies the old RRULE (same BYDAY/FREQ, new DTSTART computed with the current home_tz()).
# If the old RRULE has UNTIL/COUNT we refuse to guess — the series already had an end (e.g. end of the school year),
# and whether to carry it over is a human decision: pass rrule explicitly.

def update_series(params: dict, ctx) -> dict:
    uid = params["uid"]
    until = params["until"]
    new_start = params["new_start"]

    def prep():
        res = _find_series(ctx, uid, until)
        if not _occurs(res["ics"], until):
            raise BeforeEffectError("until 的时间和这个系列的开始钟点对不上(先用 calendar.events 查准)")
        m = I.master(I.parse(res["ics"]))
        rr = m.get("RRULE")
        if rr is None:
            raise BeforeEffectError("不是重复系列,没有系列可拆(改单次事件用别的能力)")
        rrule = params.get("rrule")
        if not rrule:
            if I.rrule_has_until_or_count(rr.value):
                raise BeforeEffectError("旧系列的 RRULE 本来就带 UNTIL/COUNT,要不要带到新系列上要人决定,"
                                        "显式传 rrule 参数(抄旧的再自己改,或给一个新的)")
            rrule = rr.value
        new_end = params.get("new_end") or new_start + _duration(m)
        if new_end <= new_start:
            raise BeforeEffectError("结束时间必须晚于开始时间")
        now = datetime.now(timezone.utc)
        cut_text = I.set_until(res["ics"], until, now=now)
        new_uid = uid_for(ctx.request_id)
        new_text = I.new_series(
            uid=new_uid, summary=I.unescape_text(m.get("SUMMARY").value),
            location=I.unescape_text(m.get("LOCATION").value) if m.get("LOCATION") else "",
            description=I.unescape_text(m.get("DESCRIPTION").value) if m.get("DESCRIPTION") else "",
            start=new_start, end=new_end, rrule=rrule, tzid=home_tz().key, now=now)
        return res, cut_text, new_uid, new_text

    res, cut_text, new_uid, new_text = _prepare(prep)
    cut = _put_modified(ctx, res, cut_text)                      # (1) old series gets UNTIL — no side effects before this
    new_href = href_for(new_uid)
    created = _put_new_series(ctx, new_href, new_text)            # (2) create new series — (1) is live, a failure here is unknown
    return {"old_href": cut["href"], "old_etag": cut["etag"], "until": until.isoformat(),
            "new_href": new_href, "new_uid": new_uid, "new_start": new_start.isoformat(),
            "new_etag": created.get("etag", ""), "new_already_existed": created.get("already_existed", False)}


def verify_update_series(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    g_old = caldav(ctx, "get", href=result["old_href"])
    if not g_old.get("found"):
        return False, {"readback": "旧系列资源不见了"}
    g_new = caldav(ctx, "get", href=result["new_href"])
    if not g_new.get("found"):
        return False, {"readback": "旧系列已经拆了,但新系列没建成 —— ⛔ 别重跑,先人工核对再决定怎么补"}
    old_m = I.master(I.parse(g_old["ics"]))
    until_ok = I.rrule_until(old_m.get("RRULE").value) == I.until_value(old_m.get("DTSTART"), params["until"])
    new_m = I.master(I.parse(g_new["ics"]))
    start_ok = I.parse_when(new_m.get("DTSTART")) == params["new_start"]
    ok = until_ok and start_ok and not I.has_alarm(g_new["ics"])
    return ok, {"readback": "ok" if ok else "内容不符", "old_etag": g_old.get("etag"), "new_etag": g_new.get("etag"),
                "new_dtstart": str(I.parse_when(new_m.get("DTSTART")))}


# ---------------- delete_event: delete a one-off event ----------------

def _find_single(ctx, uid: str, when: datetime | None) -> dict:
    if when is not None:
        return _find_series(ctx, uid, when)
    return _find_by_uid(ctx, uid)


def delete_event(params: dict, ctx) -> dict:
    uid = params["uid"]

    def prep():
        res = _find_single(ctx, uid, params.get("start"))
        cal = I.parse(res["ics"])
        if any(e.get("RRULE") is not None or e.get("RECURRENCE-ID") is not None for e in cal.events()):
            raise BeforeEffectError("这是重复系列(或系列里的某一次),不能整条删:取消某一次用 calendar.cancel_occurrence")
        return res
    res = _prepare(prep)
    r = caldav(ctx, "delete", href=res["href"], if_match=res["etag"])
    if r.get("precondition_failed"):
        raise BeforeEffectError("日历刚被别人改过(ETag 不符),没有删除;重读后再决定")
    if not r.get("ok"):
        raise reject_write(r, f"iCloud 拒绝删除(HTTP {r.get('status')})")
    return {"href": res["href"], "uid": uid, "deleted_etag": res["etag"]}


def verify_delete(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    g = caldav(ctx, "get", href=result["href"])
    ok = not g.get("found")
    return ok, {"readback": "已不存在" if ok else "资源还在"}


# ---------------- delete_series: delete an entire recurring series ----------------
#
# Only for series the owner explicitly names (e.g. imported 10-minute reminder series): uid and title must both match
# (the title is a second lock against a mistyped uid); the resource must contain only that UID; If-Match on the original
# ETag. The content read before deletion is stored in the receipt (manual restore possible).

def delete_series(params: dict, ctx) -> dict:
    uid, title = params["uid"], params["title"]

    def prep():
        res = _find_single(ctx, uid, params.get("occurrence"))
        cal = I.parse(res["ics"])
        if any(e.get("UID") is None or e.get("UID").value != uid for e in cal.events()):
            raise BeforeEffectError("这个资源里还有别的事件(UID 不同),不整条删")
        m = I.master(cal)
        if m.get("RRULE") is None:
            raise BeforeEffectError("不是重复系列:删一次性事件用 calendar.delete_event")
        name = I.unescape_text(m.get("SUMMARY").value) if m.get("SUMMARY") else ""
        if name != title:
            raise BeforeEffectError(f"标题对不上(日历里是「{name}」,给的是「{title}」),没删")
        return res
    res = _prepare(prep)
    r = caldav(ctx, "delete", href=res["href"], if_match=res["etag"])
    if r.get("precondition_failed"):
        raise BeforeEffectError("日历刚被别人改过(ETag 不符),没有删除;重读后再决定")
    if not r.get("ok"):
        raise reject_write(r, f"iCloud 拒绝删除(HTTP {r.get('status')})")
    return {"href": res["href"], "uid": uid, "title": title, "deleted_etag": res["etag"], "deleted_ics": res["ics"]}


def verify_delete_series(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    return verify_delete(params, result, ctx)


# ---------------- update_event: field-level edits, scope occurrence / series / following ----------------
#
# occurrence = one occurrence only (override event); series = the master event (one-off events use this too, occurrence
# optional); following = split the series at occurrence (old series UNTIL just before it + new series with the new
# fields; two writes, a failed second write is unknown, as in update_series).
# Times: start/end are the new start / end (home-tz local). A series-scope time change only changes clock time and
# duration; the date stays the master's.

SCOPES = ("occurrence", "series", "following")
FIELDS = ("title", "location", "notes", "notes_append")
#: refusal marker when require_single=true hits a recurring series (an edit meant for a one-off event must never
#: change a whole series via scope=series); calendar_same matches on it
SINGLE_ONLY_MARK = "这是重复安排,require_single 不按一次性事件改"
#: refusal text when expect_start doesn't match the resource's start at write time (moved after being read, ⛔ don't overwrite with the old date)
MOVED_MARK = "这条的开始时间和读到时不一样(刚被人挪过),没改"


def _start_moved(m, expect: str) -> bool:
    """expect = the start the caller read (calendar.events start: an instant with offset, a date for all-day)."""
    want = date.fromisoformat(expect) if len(expect) <= 10 else datetime.fromisoformat(expect)
    cur = I.parse_when(m.get("DTSTART"), home_tz())              # floating times use the home timezone (same as calendar.events)
    if isinstance(cur, datetime) and isinstance(want, datetime):
        return cur.timestamp() != want.timestamp()                # compare instants: repeated fall-back hours never compare equal directly across timezones
    return cur != want


def _fields(params: dict) -> dict:
    # normalise newlines to LF: ICS writes turn CR into LF, so read-back / idempotency comparisons must use the same form
    return {k: (params[k].replace("\r\n", "\n").replace("\r", "\n") if isinstance(params[k], str) else params[k])
            for k in FIELDS if params.get(k) is not None}


def _series_time(m, params: dict):
    """Series scope: apply the clock time of the new start/end to the master event's start date."""
    st = I.parse_when(m.get("DTSTART"))
    if not isinstance(st, datetime):
        raise BeforeEffectError("全天事件不支持改时间")
    tz = home_tz()
    local = st.astimezone(tz)
    if m.get("DTSTART").value.endswith("Z") and local.replace(tzinfo=None) < LAST_OFFSET_CHANGE:
        raise BeforeEffectError("这个系列开始于 2026-03 换时之前,直接改钟点会错一小时:改「从此以后」(scope=following)")
    ns = params.get("start")
    dur = _duration(m)
    new_s = datetime.combine(local.date(), (ns.astimezone(tz) if ns else local).time(), tzinfo=tz)
    if params.get("end") and params.get("start"):
        dur = params["end"] - params["start"]                       # both given: duration as given (may cross midnight)
        if dur <= timedelta(0):
            raise BeforeEffectError("结束时间必须晚于开始时间")
        new_e = new_s + dur
    elif params.get("end"):
        new_e = datetime.combine(local.date(), params["end"].astimezone(tz).time(), tzinfo=tz)
        if new_e <= new_s:
            raise BeforeEffectError("只给 end 时它必须晚于开始;跨日的结束请同时给 start")
    else:
        new_e = new_s + dur
    return new_s, new_e


def update_event(params: dict, ctx) -> dict:
    uid = params["uid"]
    scope = params.get("scope") or "series"
    if scope not in SCOPES:
        raise BeforeEffectError(f"scope 必须是 {SCOPES} 之一")
    fields = _fields(params)
    timed = bool(params.get("start") or params.get("end"))
    if not fields and not timed:
        raise BeforeEffectError("没有要改的字段(title / location / notes / start / end 至少给一个)")
    occ = params.get("occurrence")
    now = datetime.now(timezone.utc)

    def prep():
        if scope in ("occurrence", "following") and occ is None:
            raise BeforeEffectError(f"scope={scope} 必须给 occurrence(calendar.events 返回的那一次的 start)")
        res = _find_single(ctx, uid, occ)           # never locate by the new start: a one-off moved by more than a day would not be found
        m = I.master(I.parse(res["ics"]))
        recurring = m.get("RRULE") is not None
        # caller assumes a one-off (expanded instances may lack recurrence_id): RRULE / RDATE / extra override events all mean recurring
        if params.get("require_single") and (recurring or m.get("RDATE") is not None or len(I.parse(res["ics"]).events()) > 1):
            raise BeforeEffectError(SINGLE_ONLY_MARK)
        expect = params.get("expect_start")
        if expect and scope != "series":
            raise BeforeEffectError("expect_start 只配 scope=series")
        if expect and _start_moved(m, expect):
            raise BeforeEffectError(MOVED_MARK)
        if scope != "series" and not recurring:
            raise BeforeEffectError("这是一次性事件,没有「某一次 / 从此以后」,用 scope=series")
        if not recurring or scope == "series":
            if timed and not recurring:
                st = I.parse_when(m.get("DTSTART"))
                dur = _duration(m)
                ns = params.get("start") or st
                ne = params.get("end") or (ns + dur)
                if ne <= ns:
                    raise BeforeEffectError("结束时间必须晚于开始时间")
                return res, I.update_fields(res["ics"], fields, now=now, start=ns, end=ne), None
            if timed:
                if m.all("EXDATE") or any(e.get("RECURRENCE-ID") is not None for e in I.parse(res["ics"]).events()):
                    raise BeforeEffectError("这个系列已有取消 / 单独改过的某一次,直接改钟点会让它们对不上:改「从此以后」(scope=following)")
                ns, ne = _series_time(m, params)
                return res, I.update_fields(res["ics"], fields, now=now, start=ns, end=ne), None
            return res, I.update_fields(res["ics"], fields, now=now), None
        if not _occurs(res["ics"], occ):
            raise BeforeEffectError("给的时间和这个系列的开始钟点对不上(先用 calendar.events 查准)")
        if scope == "occurrence":
            ns, ne = params.get("start"), params.get("end")
            if ns and ne and ne <= ns:
                raise BeforeEffectError("结束时间必须晚于开始时间")
            return res, I.update_occurrence(res["ics"], occ, fields, now=now, start=ns, end=ne,
                                            default_end=occ + _duration(m)), None
        # following
        rr = m.get("RRULE")
        if I.rrule_has_until_or_count(rr.value):
            raise BeforeEffectError("系列的 RRULE 本来就带 UNTIL/COUNT,「从此以后」要人决定怎么带,先别用这个")
        val, _ = I.format_like(m.get("DTSTART"), occ)
        if any(v >= val for ex in m.all("EXDATE") for v in ex.value.split(",")):
            raise BeforeEffectError("这次及以后已有取消的某一次,拆系列会让它们重新出现:先别用 following")
        late = [e for e in I.parse(res["ics"]).events() if e.get("RECURRENCE-ID") is not None
                and e.get("RECURRENCE-ID").value >= val]
        if late:
            raise BeforeEffectError("这次及以后已有单独改过的某一次,拆系列会丢它们:先逐个处理")
        tz = home_tz()
        new_s = (params.get("start") or occ).astimezone(tz)          # new_series labels clock times with the home TZID, so convert first
        new_e = (params.get("end") or new_s + _duration(m)).astimezone(tz)
        if new_e <= new_s:
            raise BeforeEffectError("结束时间必须晚于开始时间")
        cut = I.set_until(res["ics"], occ - timedelta(minutes=1), now=now)
        new_uid = uid_for(ctx.request_id)
        base_loc = I.unescape_text(m.get("LOCATION").value) if m.get("LOCATION") else ""
        base_desc = I.unescape_text(m.get("DESCRIPTION").value) if m.get("DESCRIPTION") else ""
        tmp = I.Component("VEVENT")
        tmp.set("SUMMARY", I.escape_text(I.unescape_text(m.get("SUMMARY").value)))
        if base_loc:
            tmp.set("LOCATION", I.escape_text(base_loc))
        if base_desc:
            tmp.set("DESCRIPTION", I.escape_text(base_desc))
        I._apply_text_fields(tmp, fields)
        new_text = I.new_series(
            uid=new_uid, summary=I.unescape_text(tmp.get("SUMMARY").value),
            location=I.unescape_text(tmp.get("LOCATION").value) if tmp.get("LOCATION") else "",
            description=I.unescape_text(tmp.get("DESCRIPTION").value) if tmp.get("DESCRIPTION") else "",
            start=new_s, end=new_e, rrule=rr.value, tzid=home_tz().key, now=now)
        return res, cut, (new_uid, new_text, (new_s, new_e))

    res, new_text, second = _prepare(prep)
    first = _put_modified(ctx, res, new_text)
    out = {"href": first["href"], "uid": uid, "scope": scope, "old_etag": first["old_etag"], "etag": first["etag"],
           "fields": sorted(fields), "timed": timed}
    if occ is not None:
        out["occurrence"] = occ.isoformat()
    if second is not None:
        new_uid, text, second_t = second
        created = _put_new_series(ctx, href_for(new_uid), text)       # (1) is live; a failed (2) is unknown
        out.update(new_href=href_for(new_uid), new_uid=new_uid, new_etag=created.get("etag", ""),
                   new_start=second_t[0].isoformat(), new_end=second_t[1].isoformat())
    return out


def _text_ok(ev, fields: dict) -> bool:
    if "title" in fields and I.unescape_text(ev.get("SUMMARY").value) != fields["title"]:
        return False
    if "location" in fields and (I.unescape_text(ev.get("LOCATION").value) if ev.get("LOCATION") else "") != fields["location"]:
        return False
    for k in ("notes", "notes_append"):
        if fields.get(k) and fields[k] not in (I.unescape_text(ev.get("DESCRIPTION").value) if ev.get("DESCRIPTION") else ""):
            return False
    return True


def verify_update(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    g = caldav(ctx, "get", href=result["href"])
    if not g.get("found"):
        return False, {"readback": "资源不见了"}
    cal = I.parse(g["ics"])
    fields = _fields(params)
    scope = result["scope"]
    if scope == "following":
        g2 = caldav(ctx, "get", href=result["new_href"])
        if not g2.get("found"):
            return False, {"readback": "旧系列已经拆了,但新系列没建成 —— ⛔ 别重跑,先人工核对"}
        nm = I.master(I.parse(g2["ics"]))
        ok = _text_ok(nm, fields) and not I.has_alarm(g2["ics"])
        ok = ok and I.parse_when(nm.get("DTSTART")) == datetime.fromisoformat(result["new_start"])
        ok = ok and nm.get("DTEND") is not None and I.parse_when(nm.get("DTEND")) == datetime.fromisoformat(result["new_end"])
        old_m = I.master(cal)
        ok = ok and I.rrule_until(old_m.get("RRULE").value) is not None
        return ok, {"readback": "ok" if ok else "内容不符", "etag": g.get("etag"), "new_etag": g2.get("etag")}
    if scope == "occurrence":
        val, _ = I.format_like(I.master(cal).get("DTSTART"), params["occurrence"])
        ev = next((e for e in cal.events() if e.get("RECURRENCE-ID") is not None and e.get("RECURRENCE-ID").value == val), None)
        if ev is None:
            return False, {"readback": "没看到覆盖事件"}
    else:
        ev = I.master(cal)
    ok = _text_ok(ev, fields) and not I.has_alarm(g["ics"])
    recurring = I.master(cal).get("RRULE") is not None
    if ok and (recurring and scope == "series"):
        tz = home_tz()
        if params.get("start"):
            ok = I.parse_when(ev.get("DTSTART")).astimezone(tz).time() == params["start"].astimezone(tz).time()
        if ok and params.get("end") and ev.get("DTEND"):
            ok = I.parse_when(ev.get("DTEND")).astimezone(tz).time() == params["end"].astimezone(tz).time()
    elif ok:                                                   # one-off / single occurrence: read back the full timestamp
        if params.get("start"):
            ok = I.parse_when(ev.get("DTSTART")) == params["start"]
        if ok and params.get("end"):
            ok = ev.get("DTEND") is not None and I.parse_when(ev.get("DTEND")) == params["end"]
    return ok, {"readback": "ok" if ok else "内容不符", "etag": g.get("etag"),
                "title": I.unescape_text(ev.get("SUMMARY").value),
                "location": I.unescape_text(ev.get("LOCATION").value) if ev.get("LOCATION") else "",
                "dtstart": str(I.parse_when(ev.get("DTSTART")))}


# ---------------- fix_timezone: replace only the embedded VTIMEZONE ----------------
#
# Root cause: the embedded America/Vancouver VTIMEZONE ends with "fall back to -0800 on the first Sunday of November",
# while tzdata has the province on -0700 year-round from 2026-03; HA follows the embedded block -> 1 h late from November.
# Fix: leave VEVENTs untouched and replace only this VTIMEZONE with one generated from current tzdata (home_tz). A single
# PUT (If-Match on the original ETag), so unlike update_series there is no partial state: errors before the PUT =
# failed; after it = unknown (default).

HISTORY_FROM = datetime(2000, 1, 1, tzinfo=timezone.utc)
FUTURE_TO = datetime(2050, 1, 1, tzinfo=timezone.utc)


def _find_by_uid(ctx, uid: str) -> dict:
    now = ctx.now().astimezone(timezone.utc)
    lo, hi = now - timedelta(days=1), now + timedelta(days=400)
    for res in caldav(ctx, "report", start=I.utc_stamp(lo), end=I.utc_stamp(hi))["resources"]:
        if any((e.get("UID") and e.get("UID").value == uid) for e in I.parse(res["ics"]).events()):
            return res
    raise BeforeEffectError(f"没找到 UID={uid} 的重复安排(先用 calendar.events 查准;已结束的系列不在查找范围)")


def _home_block(text: str, tzid: str):
    hit = [c for _m, c in V.blocks(text) if V.tzid_of(c) == tzid]
    if not hit:
        raise BeforeEffectError(f"资源里没有 TZID={tzid} 的 VTIMEZONE,没东西可换")
    return hit[0]


def fix_timezone(params: dict, ctx) -> dict:
    tzid = home_tz().key
    uid = params["uid"]

    def prep():
        res = _find_by_uid(ctx, uid)
        old = _home_block(res["ics"], tzid)
        new = V.generate(tzid)
        now = ctx.now().astimezone(timezone.utc)
        past = V.first_divergence(old, new, HISTORY_FROM, now)
        if past is not None:
            raise BeforeEffectError(f"新旧 VTIMEZONE 在已发生的历史里就不一致({past.isoformat()}),"
                                    "换了会改历史发生,拒绝;需要人看")
        fut = V.first_divergence(old, new, now, FUTURE_TO)
        digest = I.events_digest(res["ics"])
        if fut is None:
            return res, None, digest, None
        new_text = V.replace_vtimezone(res["ics"], tzid, new)
        if I.events_digest(new_text) != digest:                      # self-check: VEVENTs must be unchanged
            raise BeforeEffectError("自检失败:替换后 VEVENT 摘要变了,没有写入")
        return res, new_text, digest, fut

    res, new_text, digest, fut = _prepare(prep)
    out = {"href": res["href"], "uid": uid, "tzid": tzid, "events_digest": digest}
    if new_text is None:
        out.update(changed=False, etag=res["etag"])
        return out
    put = _put_modified(ctx, res, new_text)
    out.update(changed=True, old_etag=put["old_etag"], etag=put["etag"], diverged_at=fut.isoformat())
    return out


def verify_fix_timezone(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    g = caldav(ctx, "get", href=result["href"])
    if not g.get("found"):
        return False, {"readback": "资源不见了"}
    tzid = result["tzid"]
    try:
        got = _home_block(g["ics"], tzid)
    except BeforeEffectError:
        return False, {"readback": "读回里没有这个 VTIMEZONE"}
    now = ctx.now().astimezone(timezone.utc)
    try:
        tz_ok = V.first_divergence(got, V.generate(tzid), HISTORY_FROM, FUTURE_TO) is None
    except ValueError as e:
        return False, {"readback": f"读回的 VTIMEZONE 认不出:{e}"}
    ev_ok = I.events_digest(g["ics"]) == result["events_digest"]          # includes VALARM: an added alarm changes the digest too
    ok = tz_ok and ev_ok
    return ok, {"readback": "ok" if ok else ("VTIMEZONE 没按新的保存" if not tz_ok else "VEVENT 摘要变了"),
                "etag": g.get("etag"), "vtimezone_matches_tzdata": tz_ok, "events_unchanged": ev_ok,
                "checked_at": now.isoformat()}



# ---------------- to_utc: convert a recurring series to UTC times ----------------
#
# Verified on the real server: iCloud does not keep the client's VTIMEZONE and rewrites it from its own outdated tz
# database, so HA is 1 h late from November. Workaround: write DTSTART/DTEND/EXDATE/RECURRENCE-ID/RDATE in UTC (with Z,
# no TZID); UID and every other field unchanged.
# Preconditions: every converted local time is after the province's last offset change (2026-03-08), otherwise a fixed
# offset rewrites history; for series with day-based rules (BYDAY etc.) the UTC date must not cross midnight (that
# would require changing BYDAY — refused, left to a human).

UTC_TIME_PROPS = ("DTSTART", "DTEND", "EXDATE", "RECURRENCE-ID", "RDATE")
LAST_OFFSET_CHANGE = datetime(2026, 3, 8, 3, 0)              # local clock: just after the last offset change (PST->PDT)
_DAY_RULES = ("BYDAY", "BYMONTHDAY", "BYYEARDAY", "BYWEEKNO", "BYSETPOS")


def _is_date(p) -> bool:
    v = p.value.strip()
    return p.params.get("VALUE") == "DATE" or (len(v) == 8 and v.isdigit())


def _tz_refs(cal) -> set:
    return {p.params["TZID"].strip('"') for e in cal.events() for p in e.props
            if p.name in UTC_TIME_PROPS and p.params.get("TZID")}


def _convert_value(v: str, tz) -> tuple[str, datetime]:
    naive = datetime.strptime(v.strip(), "%Y%m%dT%H%M%S")
    if naive < LAST_OFFSET_CHANGE:
        raise ValueError(f"{v} 在 2026-03-08 换时之前,固定偏移会改历史,拒绝")
    return I.utc_stamp(naive.replace(tzinfo=tz)), naive


def to_utc_text(text: str, tz) -> str:
    """Pure function: convert every time property with TZID==tz to UTC and drop VTIMEZONEs no longer referenced; other
    properties unchanged. No TZID left -> text returned as is. Unmet preconditions (other TZID / floating time / history /
    BYDAY crossing midnight / UNTIL without Z) raise ValueError."""
    cal = I.parse(text)
    if not _tz_refs(cal):
        return text
    key = tz.key
    for e in cal.events():
        rr = e.get("RRULE")
        rule = dict(x.split("=", 1) for x in rr.value.split(";") if "=" in x) if rr else {}
        if "UNTIL" in rule and len(rule["UNTIL"]) > 8 and not rule["UNTIL"].endswith("Z"):
            raise ValueError("RRULE 的 UNTIL 不是 UTC(无 Z),拒绝")
        first_naive = None
        for p in e.props:
            if p.name not in UTC_TIME_PROPS or _is_date(p):
                continue
            tzid = p.params.get("TZID", "").strip('"')
            if not tzid:
                if all(x.strip().endswith("Z") for x in p.value.split(",")):
                    continue                                       # already UTC
                raise ValueError(f"{p.name} 是浮动时间(无 TZID 无 Z),拒绝")
            if tzid != key:
                raise ValueError(f"{p.name} 的 TZID={tzid} 不是家庭时区 {key},拒绝")
            conv = [_convert_value(x, tz) for x in p.value.split(",")]
            p.value = ",".join(c[0] for c in conv)
            del p.params["TZID"]
            if p.name == "DTSTART" and first_naive is None:
                first_naive = conv[0][1]
                if any(k in rule for k in _DAY_RULES):
                    if first_naive.replace(tzinfo=tz).astimezone(timezone.utc).date() != first_naive.date():
                        raise ValueError("带 BYDAY 的规则转 UTC 后日期跨日(本地时刻太晚),拒绝;需要同步改 BYDAY,交人看")
    if not _tz_refs(cal):
        cal.children = [c for c in cal.children if c.name != "VTIMEZONE"]
    return I.serialize(cal)


def utc_digest(text: str, tz) -> str:
    """VEVENT digest independent of timezone notation: time properties become UTC instants (TZID and Z equivalent), all
    other properties included one by one (X- skipped). Equal digests before and after = same instants and untouched
    fields (SUMMARY/DESCRIPTION/VALARM/RRULE...)."""
    import hashlib
    import json
    from zoneinfo import ZoneInfo

    def norm(p):
        if p.name in UTC_TIME_PROPS and not _is_date(p):
            zone = ZoneInfo(p.params["TZID"].strip('"')) if p.params.get("TZID") else tz
            vals = [x.strip() if x.strip().endswith("Z")
                    else I.utc_stamp(datetime.strptime(x.strip(), "%Y%m%dT%H%M%S").replace(tzinfo=zone))
                    for x in p.value.split(",")]
            return (p.name, sorted((k, v) for k, v in p.params.items() if k != "TZID"), ",".join(vals))
        return (p.name, sorted(p.params.items()), p.value)

    def canon(c):
        props = sorted(norm(p) for p in c.props if not p.name.startswith("X-"))
        return [c.name, props, sorted(canon(ch) for ch in c.children)]
    evs = sorted(json.dumps(canon(e), ensure_ascii=False, sort_keys=True) for e in I.parse(text).events())
    return hashlib.sha256("\n".join(evs).encode("utf-8")).hexdigest()


def to_utc(params: dict, ctx) -> dict:
    tz = home_tz()
    uid = params["uid"]

    def prep():
        res = _find_by_uid(ctx, uid)
        digest = utc_digest(res["ics"], tz)
        new_text = to_utc_text(res["ics"], tz)
        if new_text == res["ics"]:
            return res, None, digest
        if utc_digest(new_text, tz) != digest:                       # self-check: instants and other fields must be unchanged
            raise BeforeEffectError("自检失败:转换后摘要变了,没有写入")
        return res, new_text, digest

    res, new_text, digest = _prepare(prep)
    out = {"href": res["href"], "uid": uid, "events_digest": digest}
    if new_text is None:
        out.update(changed=False, etag=res["etag"])
        return out
    put = _put_modified(ctx, res, new_text)
    out.update(changed=True, old_etag=put["old_etag"], etag=put["etag"])
    return out


def verify_to_utc(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    g = caldav(ctx, "get", href=result["href"])
    if not g.get("found"):
        return False, {"readback": "资源不见了"}
    tz = home_tz()
    try:
        still_tz = sorted(_tz_refs(I.parse(g["ics"])))
        digest_ok = utc_digest(g["ics"], tz) == result["events_digest"]
    except (ValueError, KeyError) as e:
        return False, {"readback": f"读回解析失败:{type(e).__name__}: {e}"}
    ok = not still_tz and digest_ok
    why = "ok" if ok else ("iCloud 读回仍带 TZID:" + ",".join(still_tz) if still_tz else "读回摘要变了")
    return ok, {"readback": why, "etag": g.get("etag"), "utc_only": not still_tz, "events_unchanged": digest_ok,
                "checked_at": ctx.now().astimezone(timezone.utc).isoformat()}

# ---------------- audit_timezone: read-only audit ----------------

def _affected(events, d: datetime) -> bool:
    """Does this resource still occur after divergence time d? Recurring (RRULE / RDATE) counts as yes; one-offs check start / end."""
    for e in events:
        if e.get("RRULE") is not None or e.get("RDATE") is not None:
            return True
        for name in ("DTSTART", "DTEND"):
            p = e.get(name)
            if p is None:
                continue
            w = I.parse_when(p)
            if isinstance(w, datetime):
                if (w if w.tzinfo else w.replace(tzinfo=timezone.utc)) >= d:
                    return True
            elif w >= d.date():
                return True
    return False


def audit_timezone(params: dict, ctx) -> dict:
    """Scan resources occurring in the next 400 days and list those whose embedded VTIMEZONE disagrees with current tzdata."""
    now = ctx.now().astimezone(timezone.utc)
    end = now + timedelta(days=400)
    rep = caldav(ctx, "report", start=I.utc_stamp(now - timedelta(days=1)), end=I.utc_stamp(end))["resources"]
    bad, skipped, checked, harmless = [], [], 0, 0
    for res in rep:
        try:
            cal = I.parse(res["ics"])
            blocks = V.blocks(res["ics"])
        except Exception as e:  # noqa: BLE001
            skipped.append({"href": res["href"], "why": f"解析失败 {type(e).__name__}"})
            continue
        evs = cal.events()
        m = next((e for e in evs if e.get("RECURRENCE-ID") is None), evs[0] if evs else None)
        refs = _tz_refs(cal)
        for _mm, vtz in blocks:
            tzid = V.tzid_of(vtz)
            if tzid not in refs:
                continue                          # UTC-timed series: nothing references it, a leftover old block is harmless
            checked += 1
            try:
                new = V.generate(tzid)
                d = V.first_divergence(vtz, new, now, end)
            except Exception as e:  # noqa: BLE001
                skipped.append({"href": res["href"], "tzid": tzid, "why": f"{type(e).__name__}: {e}"[:120]})
                continue
            if d is not None and not _affected(evs, d):
                harmless += 1                     # one-off entirely before the divergence: an outdated block is harmless
            elif d is not None:
                bad.append({"uid": m.get("UID").value if m and m.get("UID") else "",
                            "summary": I.unescape_text(m.get("SUMMARY").value) if m and m.get("SUMMARY") else "",
                            "href": res["href"], "tzid": tzid, "diverges_at": d.isoformat(),
                            "embedded_offset": V.fmt_offset(V.offset_at(vtz, d)),
                            "tzdata_offset": V.fmt_offset(V.offset_at(new, d))})
    return {"checked_vtimezones": checked, "resources": len(rep), "harmless_single_events": harmless,
            "mismatched": bad, "skipped": skipped}
