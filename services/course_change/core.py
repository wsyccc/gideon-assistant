# -*- coding: utf-8 -*-
"""Pure rules of "class / no-class changes -> family calendar": normalised extraction, the code gate for "is it settled", calendar matching and the write plan. Spec: docs/design/course-change.md.

Division of work (workflow.code-over-prose):
- The model (extract.py, via runner) does semantics only: list each class / cancellation / time change / make-up from the source, quote one sentence verbatim, say whether it's settled.
- Code decides "may it be written automatically" (`check`): the quote is really in the source; the date (both ends of a range) is in the source with the year nearest the send date; the new time of a change / make-up is in the source;
  no vague words such as "可能 / 待定 / TBD" in the quote; range not inverted and within `range_max_days`. Failing = vague -> ask (⛔ don't trust the model's certain).
- Code finds the target (`plan_change`): only among the calendar keywords of courses registered in `config/course_change.toml`, ⛔ never school-day periods (gideon-schoolday-*);
  registered but no series in the calendar -> ask; no affected series (class on that day / range) -> no change; >1 -> ask; exactly one -> write plan.
- request_id comes from the event identity only (`course-chg:<op>:<uid8>:<original start>`), not the source: the same change from Gmail / reminder mail / chat
  is replayed by the executor and written once (dedup key = course series + date + change kind).
"""
# Chinese by design: reasons shown on cards, calendar texts and the words matched in notices.
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from services.convo_cal.core import quote_in, source_times
from services.gmail_watch import datecheck as DC

TZ = ZoneInfo("America/Vancouver")
KINDS = ("cancel", "cancel_range", "move", "add")
SCHOOLDAY_PREFIX = "gideon-schoolday-"
WD = "一二三四五六日"
# : any of these in the quote = not settled (vague) -> ask, no auto write. English by word boundary, Chinese by substring
TENTATIVE = ("may", "might", "maybe", "possibly", "possible", "tentative", "tentatively", "tbd", "tba", "to be confirmed",
             "to be determined", "to be announced", "subject to change", "not confirmed", "if needed", "likely", "pending",
             "probably", "perhaps", "expect", "expected", "plan to", "planning to", "considering", "unless", "weather permitting",
             "可能", "待定", "暂定", "或许", "也许", "未定", "还没定", "待确认", "视情况", "看情况", "大概", "估计", "应该", "打算", "考虑")


# ---------------------------------------------------------------- helpers

def _d(v) -> date | None:
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    try:
        return date.fromisoformat(str(v or "").strip()[:10])
    except ValueError:
        return None


def _iso(v) -> str:
    d = _d(v)
    return d.isoformat() if d else ""


def _hm(v) -> str:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*", str(v or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return ""
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _local(iso: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(iso or "").replace(" ", "T"))
    except ValueError:
        return None
    return dt.astimezone(TZ) if dt.tzinfo else dt.replace(tzinfo=TZ)


def uid8(uid: str) -> str:
    return hashlib.sha1(str(uid).encode()).hexdigest()[:10]


def fmt_day(d: date, hm: str = "") -> str:
    return f"{d.month}-{d.day:02d}(周{WD[d.weekday()]})" + (f" {hm}" if hm else "")


def span(e: dict) -> str:
    s, en = str(e.get("start") or ""), str(e.get("end") or "")
    return f"{s[11:16]}–{en[11:16]}" if len(s) > 10 and len(en) > 10 else "全天"


def _has_word(text_low: str, w: str) -> bool:
    if w.isascii() and w[:1].isalpha():
        return re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", text_low) is not None
    return w in text_low


def notice_id(notice: dict) -> str:
    return hashlib.sha256(f"{notice.get('source', '')}:{notice.get('ref', '')}".encode()).hexdigest()[:12]


# ---------------------------------------------------------------- extraction result -> normalised items (only JSON-storable values: dates as ISO strings)

def parse_changes(data, *, trusted: bool = False) -> list[dict]:
    """JSON from model / source -> normalised item; unreadable fields are blanked (they then fail the code gate = ask).
    trusted = the source is itself structured truth (school calendar snapshot / MyCity registration data): no quote / date check (certain still counts)."""
    raw = data.get("items") if isinstance(data, dict) else data
    out = []
    for it in raw if isinstance(raw, list) else []:
        if not isinstance(it, dict):
            continue
        kind = str(it.get("kind") or "").strip().lower()
        cert = it.get("certain")
        iso = (lambda k: _iso(it.get(k)))
        out.append({"course": str(it.get("course") or "").strip()[:80], "kind": kind if kind in KINDS else "",
                    "date": iso("date"), "date_from": iso("date_from"), "date_to": iso("date_to"),
                    "orig_start": _hm(it.get("orig_start")), "new_date": iso("new_date"),
                    "new_start": _hm(it.get("new_start")), "new_end": _hm(it.get("new_end")),
                    "certain": cert is True or str(cert).strip().lower() == "true",
                    "quote": str(it.get("quote") or "").strip()[:300], "summary_zh": str(it.get("summary_zh") or "").strip()[:200],
                    "trusted": bool(trusted)})
    return out


def change_days(ch: dict) -> list[date]:
    """Dates this change involves (for the calendar read window): original day / both range ends / new date."""
    return [d for d in (_d(ch.get(k)) for k in ("date", "date_from", "date_to", "new_date")) if d]


# ---------------------------------------------------------------- code gate: settled or not

_RANGE_EN = re.compile(DC._MON_RE + r"\s+(\d{1,2})" + DC._ORD + r"\s*(?:-|–|—|~|to|through|thru|until)\s*(\d{1,2})" + DC._ORD
                       + r"\b(?!\s*[:：])(?!\s*(?:am|pm|a\.m|p\.m))(?:,?\s+(\d{4})\b)?", re.I)
_RANGE_ZH = re.compile(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?\s*(?:-|–|—|~|至|到)\s*(\d{1,2})\s*[日号]")


def source_days(text: str, sent: date | None) -> set[tuple[int | None, int, int]]:
    """Dates in the source (datecheck rules) + the far end of ranges (13 / 12 of "November 10-13" / "10月10日至12日")."""
    out = set(DC.source_dates(text, sent))
    for mo in _RANGE_EN.finditer(text):
        y = int(mo.group(4)) if mo.group(4) else None
        out.add((y, DC._MON[mo.group(1)[:3].lower()], int(mo.group(3))))
    for mo in _RANGE_ZH.finditer(text):
        out.add((int(mo.group(1)) if mo.group(1) else None, int(mo.group(2)), int(mo.group(4))))
    return {t for t in out if 1 <= t[1] <= 12 and 1 <= t[2] <= 31}


def _date_in(d: date, src: set, ref: date) -> bool:
    return any(sm == d.month and sd == d.day and (sy == d.year if sy is not None else DC._nearest_year(sm, sd, ref) == d.year)
               for sy, sm, sd in src)


def _sentence(quote: str, text: str) -> str:
    """The sentence holding the quote (vague words in the other half count too: the model copied only part of "Classes on Oct 10 may be cancelled")."""
    low, q = text.lower(), quote.lower().strip()[:60]
    i = low.find(q) if q else -1
    if i < 0:
        return quote
    a = max(low.rfind(c, 0, i) for c in ".!?\n。!?") + 1
    b = min([j for j in (low.find(c, i + len(q)) for c in ".!?\n。!?") if j >= 0] or [len(low)])
    return text[a:b + 1]


def tentative_word(text: str) -> str:
    """Vague words in the quote; a month as in "May 5" doesn't count."""
    low = re.sub(r"\bmay\.?,?\s+\d{1,2}(?:st|nd|rd|th)?\b|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?may\b(?=\s*(?:\d|[,.;)]|$))", " ", (text or "").lower())
    return next((w for w in TENTATIVE if _has_word(low, w)), "")


def check(ch: dict, notice: dict, today: date, conf: dict) -> str:
    """May this item be written automatically: '' = settled by the other side with a sure date; else why it is vague (one Chinese sentence, shown on the decision card)."""
    kind = ch.get("kind")
    if not kind:
        return "看不懂是哪种变更"
    src_text = f"{notice.get('subject') or ''}\n{notice.get('text') or ''}"
    if not ch.get("certain"):
        return "通知里说的还没定"
    if not ch.get("trusted"):
        if not quote_in(ch.get("quote", ""), src_text):
            return "引的原话在原文里找不到"
        w = tentative_word(_sentence(ch["quote"], src_text))
        if w:
            return f"原话里有「{w}」,还没定"
    need = ("date_from", "date_to") if kind == "cancel_range" else ("date",)
    days = [_d(ch.get(k)) for k in need]
    if None in days:
        return "日期不确定" if kind != "cancel_range" else "日期范围不清"
    if kind == "cancel_range":
        if days[1] < days[0]:
            return "日期范围不清(结束早于开始)"
        if (days[1] - days[0]).days > int(conf.get("range_max_days", 120)):
            return "日期范围太长,不像一次停课"
    if kind in ("move", "add"):
        if not ch.get("new_start"):
            return "没给新的钟点"
        if ch.get("new_end") and ch["new_end"] <= ch["new_start"]:
            return "结束钟点不晚于开始"
        if _d(ch.get("new_date")):
            days.append(_d(ch["new_date"]))
    window = int(conf.get("window_days", 400))
    if any(d > today + timedelta(days=window) for d in days):
        return f"日期超出今天起 {window} 天"
    if ch.get("trusted"):
        return ""
    sent = _d(notice.get("sent"))
    src = source_days(src_text, sent)
    for d in days:
        if not _date_in(d, src, sent or today):
            return f"{d.month} 月 {d.day} 日在原文里找不到"
    times = source_times(src_text)
    for hm in (ch.get("orig_start"),):              # a miscopied original time would filter out that day's class -> silent "unaffected": it must be in the source too
        if hm and (int(hm[:2]), int(hm[3:])) not in times:
            return f"原定 {hm} 在原文里找不到"
    if kind in ("move", "add"):
        for hm in (ch["new_start"], ch.get("new_end")):
            if hm and (int(hm[:2]), int(hm[3:])) not in times:
                return f"{hm} 在原文里找不到"
    return ""


# ---------------------------------------------------------------- which registered course

def courses_for(ch: dict, notice: dict, courses: list[dict]) -> list[dict]:
    """Which registered course(s) the change is about: a course key from the source wins; else the course name the model extracted (organisation / course keywords),
    then the organisation / sender from the source (an EDC mail naming another course goes by the name mentioned)."""
    hint = str(notice.get("course") or "")
    if hint:
        return [c for c in courses if c.get("key") == hint]

    def hit(text: str, fields: tuple[str, ...]) -> list[dict]:
        low = text.lower()
        return [c for c in courses if any(_has_word(low, str(n).lower()) for f in fields for n in c.get(f) or [] if n)]
    return (hit(str(ch.get("course") or ""), ("org", "keywords"))
            or hit(f"{notice.get('org') or ''}\n{notice.get('sender') or ''}", ("org",)))


def _owns(e: dict, keywords) -> bool:
    s = str(e.get("summary") or "").lower()
    return any(str(k).lower() in s for k in keywords if k)


def occurrence_of(e: dict) -> str:
    """"Original start" of one occurrence (the occurrence the cancel / move capabilities need): recurrence_id in home timezone, else start."""
    rid = _local(e.get("recurrence_id") or "") if e.get("recurrence_id") else None
    return rid.isoformat() if rid is not None else str(e.get("start") or "")


def orig_day(e: dict) -> date | None:
    dt = _local(occurrence_of(e))
    return dt.date() if dt is not None and len(occurrence_of(e)) > 10 else _d(occurrence_of(e))


def _recurring(e: dict, events: list[dict]) -> bool:
    return bool(e.get("recurrence_id")) or any(o.get("uid") == e.get("uid") and str(o.get("start", ""))[:10] != str(e.get("start", ""))[:10]
                                               for o in events)


def series_of(courses: list[dict], events: list[dict]) -> dict[str, list[dict]]:
    """Family calendar events matching the course keywords, grouped by uid (⛔ school-day periods)."""
    kws = [k for c in courses for k in c.get("keywords") or [] if k]
    out: dict[str, list[dict]] = {}
    for e in events or ():
        uid = str(e.get("uid") or "")
        if uid and not uid.startswith(SCHOOLDAY_PREFIX) and _owns(e, kws):
            out.setdefault(uid, []).append(e)
    return out


# ---------------------------------------------------------------- write plan (with undo plan)

def _verdict(v: str, reason: str = "", ops: list | None = None, label: str = "") -> dict:
    return {"verdict": v, "reason": reason, "ops": list(ops or []), "label": label}


def _compact(iso: str) -> str:
    return str(iso)[:16].replace("-", "").replace(":", "")


def _key(uid: str, occ: str, kind: str) -> str:
    """Dedup key = course series + occurrence (date + original time: two classes a day stay separate) + change kind (the same change from several sources counts once)."""
    return ":".join((uid8(uid), _compact(occ), kind))


def _cancel_op(e: dict, d: date, label: str) -> dict:
    occ, uid = occurrence_of(e), str(e["uid"])
    st, en = _local(e.get("start", "")), _local(e.get("end", ""))
    all_day = len(str(e.get("start") or "")) <= 10
    undo = {"title": str(e.get("summary") or label), "date": (st.date() if st and not all_day else d).isoformat(),
            "start": "00:00" if all_day or st is None else st.strftime("%H:%M"), "force_new": True,
            "location": str(e.get("location") or ""), "notes": "撤销 Gideon 按通知自动取消的这一次(原系列那一次已取消,这里补回)"}
    if all_day:
        undo["all_day"] = True
    elif en is not None and st is not None:
        undo["end"] = en.strftime("%H:%M")
    return {"kind": "cancel", "key": _key(uid, occ, "cancel"), "uid": uid, "day": d.isoformat(), "occurrence": occ,
            "title": undo["title"], "at": d.isoformat() if all_day or st is None else st.isoformat(),
            "cap": "calendar.cancel_occurrence", "params": {"uid": uid, "occurrence": occ},
            "rid": f"course-chg:cancel:{uid8(uid)}:{_compact(occ)}",
            "what": f"{fmt_day(d)}「{e.get('summary') or label}」{span(e)} 取消这一次",
            "done": "已从家庭日历去掉这一次", "undo": {"cap": "calendar.create_event", "params": undo}}


def _move_op(e: dict, d: date, ch: dict, label: str) -> dict | str:
    """-> write plan; already at the new time -> reason string (no change)."""
    occ, uid = occurrence_of(e), str(e["uid"])
    nd = _d(ch.get("new_date")) or d
    ns = datetime.combine(nd, time.fromisoformat(ch["new_start"]), tzinfo=TZ)
    cur, cur_end = _local(e.get("start", "")), _local(e.get("end", ""))
    if cur is not None and cur == ns:
        return f"「{e.get('summary') or label}」已经是 {fmt_day(nd, ch['new_start'])}"
    dur = (cur_end - cur) if cur is not None and cur_end is not None and cur_end > cur else timedelta(hours=1)
    ne = datetime.combine(nd, time.fromisoformat(ch["new_end"]), tzinfo=TZ) if ch.get("new_end") else ns + dur
    was = cur or ns
    back = {"uid": uid, "occurrence": occ, "new_start": was.isoformat(), "new_end": (cur_end or was + dur).isoformat()}
    return {"kind": "move", "key": _key(uid, occ, "move"), "uid": uid, "day": d.isoformat(), "occurrence": occ,
            "cap": "calendar.move_occurrence", "new_start": ns.isoformat(), "new_day": nd.isoformat(),
            "params": {"uid": uid, "occurrence": occ, "new_start": ns.isoformat(), "new_end": ne.isoformat()},
            "rid": f"course-chg:move:{uid8(uid)}:{_compact(occ)}",
            "what": f"{fmt_day(d)}「{e.get('summary') or label}」{span(e)} 改到 {fmt_day(nd, ns.strftime('%H:%M'))}–{ne:%H:%M}",
            "done": "家庭日历已改", "undo": {"cap": "calendar.move_occurrence", "params": back}}


def _plan_add(ch: dict, notice: dict, course: dict, groups: dict, events: list[dict], today: date) -> dict:
    from gideon.connectors.calendar_write import uid_for
    d, label = _d(ch.get("date")), course.get("label") or course.get("key", "")
    if d is None or not ch.get("new_start"):
        return _verdict("ask", "日期 / 钟点不确定", label=label)
    if d < today:
        return _verdict("noop", f"{fmt_day(d)} 已经过去了", label=label)
    ns = datetime.combine(d, time.fromisoformat(ch["new_start"]), tzinfo=TZ)
    dur = timedelta(minutes=int(course.get("duration_min") or 60))
    ne = datetime.combine(d, time.fromisoformat(ch["new_end"]), tzinfo=TZ) if ch.get("new_end") else ns + dur
    for e in events or ():
        s, en = _local(e.get("start", "")), _local(e.get("end", ""))
        if s is None or en is None or len(str(e.get("start") or "")) <= 10 or s.date() != d or not _owns(e, course.get("keywords") or []):
            continue
        if s == ns:
            return _verdict("noop", f"家庭日历 {fmt_day(d)} 已有「{e.get('summary')}」{span(e)}", label=label)
        if s < ne and en > ns:
            return _verdict("ask", f"家庭日历 {fmt_day(d)} 已有「{e.get('summary')}」{span(e)},跟 {ns:%H:%M} 那节重叠但时间不同", label=label)
    rid = f"course-chg:add:{course.get('key') or 'x'}:{ns:%Y%m%dT%H%M}"
    loc = next((str(e.get("location")) for evs in groups.values() for e in evs if e.get("location")), "")
    params = {"title": label, "date": d.isoformat(), "start": ch["new_start"], "duration_min": max(5, int((ne - ns).total_seconds() // 60)),
              "location": loc, "force_new": True,
              "notes": f"{notice.get('label') or notice.get('source') or ''}:「{(ch.get('quote') or '')[:150]}」(Gideon 按通知自动添加)"}
    op = {"kind": "add", "key": ":".join((str(course.get("key")), f"{ns:%Y%m%dT%H%M}", "add")), "uid": uid_for(rid), "day": d.isoformat(),
          "cap": "calendar.create_event", "params": params, "rid": rid, "title": label, "at": ns.isoformat(),
          "what": f"{fmt_day(d)} {ns:%H:%M}–{ne:%H:%M}「{label}」加一节", "done": "已加进家庭日历",
          "undo": {"cap": "calendar.delete_event", "params": {"uid": uid_for(rid)}}}
    return _verdict("auto", "", [op], label)


def _hits(ch: dict, groups: dict) -> dict[str, list[dict]]:
    """Occurrences of each series falling on the change date (by original date; then by original time if given)."""
    if ch["kind"] == "cancel_range":
        lo, hi = _d(ch.get("date_from")), _d(ch.get("date_to"))
    else:
        lo = hi = _d(ch.get("date"))
    out = {}
    for uid, evs in groups.items():
        sel = []
        for e in evs:
            od, at = orig_day(e), _local(occurrence_of(e))
            if od is None or not lo <= od <= hi:
                continue
            if ch.get("orig_start") and (at is None or at.strftime("%H:%M") != ch["orig_start"]):
                continue
            sel.append(e)
        if sel:
            out[uid] = sel
    return out


def target(ch: dict, notice: dict, courses: list[dict], events: list[dict], today: date) -> dict:
    """Match against the family calendar: -> {verdict: auto (unique hit, ops writable) / noop (unaffected / already so / past) / ask (mismatch: reason), reason, ops, label}."""
    cs = courses_for(ch, notice, courses)
    if not cs:
        return _verdict("ask", f"认不出「{ch.get('course') or '这节课'}」是哪门课(config/course_change.toml 没登记)")
    label = "、".join(c.get("label") or c.get("key", "") for c in cs)
    groups = series_of(cs, events)
    if ch.get("kind") == "add":
        if len(cs) > 1:
            return _verdict("ask", f"对上了好几门课({label}),不知道给哪门加", label=label)
        return _plan_add(ch, notice, cs[0], groups, events, today)
    need = ("date_from", "date_to") if ch.get("kind") == "cancel_range" else ("date",)
    if not ch.get("kind") or any(_d(ch.get(k)) is None for k in need) or (ch["kind"] == "move" and not ch.get("new_start")):
        return _verdict("ask", "日期 / 钟点不确定", label=label)
    if not groups:
        return _verdict("ask", f"家庭日历里没找到「{label}」的安排", label=label)
    hits = _hits(ch, groups)
    if not hits and ch.get("orig_start") and _hits({**ch, "orig_start": ""}, groups):
        return _verdict("ask", f"「{label}」那天有课,但钟点跟通知说的 {ch['orig_start']} 对不上", label=label)
    if not hits:
        return _verdict("noop", f"「{label}」{'这段时间' if ch['kind'] == 'cancel_range' else '那天'}没有课,不受影响", label=label)
    if len(hits) > 1:
        names = "、".join(sorted({str(v[0].get("summary") or "") for v in hits.values()}))
        return _verdict("ask", f"命中 {len(hits)} 个系列({names}),不知道改哪个", label=label)
    (uid, evs), = hits.items()
    ops, why = [], []
    for e in sorted(evs, key=lambda x: str(x.get("start") or "")):
        d = orig_day(e)
        nd = _d(ch.get("new_date")) if ch["kind"] == "move" else None
        if (nd or d) < today:                       # a time change is judged by the target day: a past occurrence moved later is still applied
            why.append(f"{fmt_day(d)} 已经过去了")
            continue
        if not _recurring(e, events):
            return _verdict("ask", f"{fmt_day(d)} 的「{e.get('summary')}」是单次安排,没自动改", label=label)
        op = _cancel_op(e, d, label) if ch["kind"] in ("cancel", "cancel_range") else _move_op(e, d, ch, label)
        if isinstance(op, str):
            why.append(op)
        else:
            ops.append(op)
    if ch["kind"] == "move" and len(ops) > 1:
        return _verdict("ask", f"那天「{label}」有 {len(ops)} 节,不知道改哪节", label=label)
    return _verdict("auto", "", ops, label) if ops else _verdict("noop", ";".join(why) or "不用改", label=label)


def plan_change(ch: dict, notice: dict, courses: list[dict], events: list[dict], today: date, conf: dict) -> dict:
    """Verdict for one change: auto (settled + sure date + unique hit) / ask (vague / mismatch; non-empty ops = writable after approval) / noop (unaffected / already so)."""
    why = check(ch, notice, today, conf)
    t = target(ch, notice, courses, events, today)
    out = {**t, "change": ch}
    if t["verdict"] == "noop" and (not why or why in UNSETTLED or why.startswith("原话里有")):
        return out              # unsettled and unaffected anyway: don't ask. A noop whose source check failed (date / quote / time maybe miscopied) ⛔ must not be silent, still ask
    if not why and t["verdict"] == "auto" and not vouched(ch, notice, courses_for(ch, notice, courses)):
        why = f"通知不是「{t['label']}」那家发的(发件人 / 机构对不上),没自动改"
    if why:
        reason = why + (f";{t['reason']}" if t["reason"] else "")
        return {**out, "verdict": "ask", "reason": reason, "ops": out["ops"] if t["verdict"] != "noop" else []}
    return out


UNSETTLED = ("通知里说的还没定",)


def vouched(ch: dict, notice: dict, cs: list[dict]) -> bool:
    """Auto writes only trust the course's own sender: structured source (trusted / course key from the source), or sender / source organisation contains that course's registered name.
    Another sender naming this course, forwards, group chats -> ask (against spoofing / smuggled instructions changing others' classes)."""
    if ch.get("trusted") or notice.get("trusted") or notice.get("course"):
        return True
    low = f"{notice.get('org') or ''}\n{notice.get('sender') or ''}".lower()
    return bool(cs) and all(any(_has_word(low, str(n).lower()) for n in c.get("org") or [] if n) for c in cs)


# ---------------------------------------------------------------- after writing: still there (re-checked before undo)

def _same_slot(e: dict, op: dict) -> bool:
    """Another entry with the same title and start (the single event re-added by undo / the class created by hand elsewhere)."""
    at, st = str(op.get("at") or ""), str(e.get("start") or "")
    if not at or str(e.get("summary") or "") != op.get("title"):
        return False
    if len(at) <= 10:                               # all-day occurrence: an all-day entry with same title and date
        return len(st) <= 10 and st[:10] == at
    return _local(st) == _local(at)


def in_place(op: dict, events: list[dict]) -> bool:
    """Is our write still in the calendar: cancel = the occurrence is still absent (and no same-title same-time single event re-added); move = the occurrence is still at the new time;
    create = the entry is still there (by own uid or same title and start; approved writes carry :ok in request_id so uids differ)."""
    mine = [e for e in events or () if str(e.get("uid") or "") == op.get("uid")]
    if op["kind"] == "cancel":
        return not any(occurrence_of(e) == op.get("occurrence") for e in mine) and not any(_same_slot(e, op) for e in events or ())
    if op["kind"] == "move":
        want = _local(op.get("new_start", ""))
        return any(occurrence_of(e) == op.get("occurrence") and _local(e.get("start", "")) == want for e in mine)
    return bool(mine) or any(_same_slot(e, op) for e in events or ())


def read_window(days: list[date], pad: int) -> tuple[date, int] | None:
    """Calendar read window covering these dates (pad days each side) -> (start, days); no dates -> None."""
    if not days:
        return None
    lo, hi = min(days) - timedelta(days=pad), max(days) + timedelta(days=pad)
    return lo, (hi - lo).days + 1
