# -*- coding: utf-8 -*-
"""Schedule changes in conversations -> family calendar: pure logic (prompt, model-output checks, target lookup,
write plan, notification text).

Division of labour (workflow.code-over-prose):
- The model (via runner, reasoning tier) does semantics only: read the **whole thread**, list every schedule change in
  it (cancel / move / newly booked lesson), whether each is "the other side decided / both sides agreed" or "still being
  discussed", which message settled it, and quote one line from it.
- Code decides "is it settled": announced = the settling message must come from **them** (and only cancel / move; they
  cannot unilaterally book a "new" lesson for us); agreed = proposal before settlement and the two from **different
  sides**; the quote must really be in that message; the date (month/day) must appear in the cited messages and fall in
  [today, today+window]; new clock times must appear there too. Fails -> no write, just ask in the notification.
- Code finds the target: cancel / move only looks at that day's family-calendar events whose title contains this
  contact's keyword; school-day blocks (gideon-schoolday-*) are never touched. More than one / none -> no write, ask.
  A new lesson first checks for an overlapping same-day event with the same keyword; if present, no new event.
- request_id depends only on event identity (event uid + occurrence + new time), not on the source: when Gmail and
  Klasso both report the same change, the second goes through executor replay and is written once.
See docs/design/convo-cal.md.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from services.gmail_watch import datecheck as DC

TZ = ZoneInfo("America/Vancouver")
KINDS = ("cancel", "move", "new")
STATUSES = ("confirmed", "pending", "withdrawn", "unsure")
SCHOOLDAY_PREFIX = "gideon-schoolday-"          # school-day blocks belong to calendar.school_day_sync; never touched here
WD = "一二三四五六日"

# ---------------------------------------------------------------- source text cleanup

_QUOTE_HEAD = re.compile(r"^\s*(?:On\b.{0,200}\bwrote:|在\s*\d{4}年.{0,120}写道[:：]|-{2,}\s*Original Message\s*-{2,}|From:\s.+)\s*$",
                         re.I | re.M)


def strip_quoted(text: str) -> str:
    """Strip quoted older mail from replies (cut from "On ... wrote:" / iPhone Chinese "在 ... 写道:" / lines starting with >)."""
    t = text or ""
    m = _QUOTE_HEAD.search(t)
    if m:
        t = t[:m.start()]
    out = []
    for ln in t.splitlines():
        if ln.lstrip().startswith(">"):
            break
        out.append(ln)
    return "\n".join(out).strip()


_TIME = re.compile(r"(?<![\d:])(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?|am|pm)?(?![\d:])", re.I)
# Chinese time-phrase parsers (Chinese by design).
_TIME_ZH = re.compile(r"(上午|早上|中午|下午|晚上)?\s*(?<![\d:：])(\d{1,2})\s*([点:：])\s*(半|\d{1,2})?")
_ZH_AP = re.compile(r"(上午|早上|中午|下午|晚上)\s*$")


def source_times(text: str) -> set[tuple[int, int]]:
    """Clock times in the text -> {(hour, minute)}. Only times with a colon (1:45 / 13:45) or am / pm (1 PM) count;
    without am/pm both readings count (1:45 -> 1:45 and 13:45). The Chinese regex only takes 点 ("o'clock") / full-width colon or
    a preceding 上午/下午 (am/pm) marker; an English time with am / pm yields just that one (the Chinese regex must not consume
    English half-width colons)."""
    out: set[tuple[int, int]] = set()
    t = text or ""
    for m in _TIME.finditer(t):
        h, mi, ap = int(m.group(1)), m.group(2), (m.group(3) or "").lower().replace(".", "")
        if mi is None and not ap:
            continue
        if not ap and _ZH_AP.search(t[:m.start()]):
            continue                                          # "上午10:30" (10:30 am): am/pm given in Chinese, handled by the Chinese regex below (no double reading)
        mi = int(mi or 0)
        if h > 23 or mi > 59:
            continue
        if ap:
            if not 1 <= h <= 12:
                continue
            out.add(((h % 12) + (12 if ap.startswith("p") else 0), mi))
        else:
            out.add((h, mi))
            if 1 <= h <= 12:
                out.add(((h % 12) + 12, mi))
    for m in _TIME_ZH.finditer(t):
        if not m.group(1) and m.group(3) == ":":
            continue                                          # English "1:45 pm" belongs to the English regex above (otherwise a spurious 01:45 let a wrong morning time pass the gate)
        h = int(m.group(2))
        mi = 30 if m.group(4) == "半" else int(m.group(4) or 0)
        if h > 23 or mi > 59:
            continue
        pm = m.group(1) in ("下午", "晚上") or (m.group(1) == "中午" and h < 11)
        out.add((h + 12 if pm and h < 12 else h, mi))
    return out


def _norm(s: str) -> str:
    s = (s or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("*", "")
    return re.sub(r"\s+", " ", s).strip().lower()


def quote_in(quote: str, text: str) -> bool:
    q = _norm(quote).strip(" .\"'")
    return len(q) >= 4 and q in _norm(text)


# ---------------------------------------------------------------- prompt
# The LLM prompt is Chinese by design: it produces summary_zh lines that go to the family.

def side_label(side: str) -> str:
    return {"us": "我方", "them": "对方"}.get(side, "不确定")


def build_prompt(label: str, msgs: list[dict], today: date, events: list[dict], applied: list[dict]) -> str:
    lines = [f"[#{m['idx']}] {side_label(m['side'])}({m.get('who') or '?'})· {m['when']}"
             + (f" · 主题:{m['subject']}" if m.get("subject") else "") + "\n" + (m.get("text") or "")
             for m in msgs]
    ev = "\n".join(f"- {e['summary']} {e['start'][:16].replace('T', ' ')}–{e['end'][11:16]}" for e in events[:30]) or "(无)"
    done = "\n".join(f"- {a['kind']} {a['date']} {a.get('new_start') or a.get('orig_start') or ''}" for a in applied) or "(无)"
    return (
        f"今天是 {today.isoformat()}(周{WD[today.weekday()]},本地)。下面是我们家跟「{label}」的一整段往来,按时间顺序,"
        "每封前面标了编号、谁发的(我方 = 我们家;对方 = 老师 / 机构)和发送时间。\n\n"
        + "\n\n".join(lines)
        + f"\n\n家庭日历里跟这位对方有关的近期安排:\n{ev}\n\n这个线程之前已经自动改过的:\n{done}\n\n"
        "任务:按**整段往来**判断,列出里面每一项会影响我们家这位孩子上课 / 见面时间的日程变更,每项给出现在的状态。\n"
        "- kind:cancel(原定的某一次取消)/ move(原定的某一次改到别的时间)/ new(新约一次课,如补课)。\n"
        "- status:\n"
        "  confirmed = 已经定了:对方单方面宣布的(老师说某天上不了 / 取消 / 改时间);或一方提议、另一方明确同意 / 敲定;\n"
        "  pending = 还没定:我方提了还没等到对方回;或双方还在来回、对方给了几个选项我方还没选、我方选了对方还没确认;\n"
        "  withdrawn = 之前定了的,后来又被撤销 / 取代;\n"
        "  unsure = 拿不准。\n"
        "- basis(confirmed 才填):announced = 对方单方面宣布;agreed = 一方提议、另一方同意。\n"
        "- proposal_msg:提议那封的编号(agreed 才填);final_msg:让它定下来的那封的编号(宣布那封 / 同意那封)。\n"
        "- quote:从 final_msg 那封里**逐字**抄一小句能证明的原话(英文照抄,不要翻译)。\n"
        "- date:cancel / move 填原定那一次的日期;new 填新课日期(YYYY-MM-DD)。orig_start:原定那次的开始钟点(知道才填,HH:MM 24 小时)。\n"
        "- new_date / new_start / new_end:move 和 new 填新的日期和钟点(HH:MM 24 小时;原文没说结束就留空)。\n"
        "- replaces:new 这一项如果取代了之前已经定下(上面「已经自动改过的」里)的一节新课,填那节的「YYYY-MM-DD HH:MM」,否则留空。\n"
        "- summary_zh:一句中文说人话,说清结论(如「12 月 5 日(周六)钢琴课取消」)。\n"
        "注意:对方群发给所有家长的停课 / 改时间,也算对方单方面宣布;只列跟我们家有关的;给的选项本身不是变更,我方选了也只是提议。\n"
        '只回 JSON:{"items": [{"kind": "", "status": "", "basis": "", "proposal_msg": null, "final_msg": null, "quote": "", '
        '"date": "", "orig_start": "", "new_date": "", "new_start": "", "new_end": "", "replaces": "", "summary_zh": ""}]};没有变更回 {"items": []}。'
    )


# ---------------------------------------------------------------- model output -> items

def _d(v) -> date | None:
    try:
        return date.fromisoformat(str(v or "").strip()[:10])
    except ValueError:
        return None


def _hm(v) -> str:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(v or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return ""
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _i(v) -> int | None:
    """Message number: the model often copies "#3" / "[#3]" from the prompt; accept only a string that is exactly one number."""
    m = re.fullmatch(r"\s*\[?#?\s*(\d{1,4})\s*\]?\s*", str(v)) if v is not None and not isinstance(v, bool) else None
    return int(m.group(1)) if m else None


def parse_items(data) -> list[dict]:
    """Model JSON -> normalised items; unreadable fields are blanked (then the code gate applies; failing = ask, no write)."""
    raw = data.get("items") if isinstance(data, dict) else None
    out = []
    for it in raw if isinstance(raw, list) else []:
        if not isinstance(it, dict):
            continue
        kind = str(it.get("kind") or "").strip().lower()
        st = str(it.get("status") or "").strip().lower()
        out.append({"kind": kind if kind in KINDS else "", "status": st if st in STATUSES else "unsure",
                    "basis": str(it.get("basis") or "").strip().lower(),
                    "proposal_msg": _i(it.get("proposal_msg")), "final_msg": _i(it.get("final_msg")),
                    "quote": str(it.get("quote") or "")[:300],
                    "date": _d(it.get("date")), "orig_start": _hm(it.get("orig_start")),
                    "new_date": _d(it.get("new_date")), "new_start": _hm(it.get("new_start")), "new_end": _hm(it.get("new_end")),
                    "replaces": str(it.get("replaces") or "").strip()[:16],
                    "summary_zh": str(it.get("summary_zh") or "").strip()[:200]})
    return out


def item_key(it: dict) -> str:
    """Identity of a change (dedupe within a thread / state key): kind + original date/time + new date/time."""
    return "|".join(str(x or "") for x in (it["kind"], it["date"], it["orig_start"], it.get("new_date") or "",
                                            it["new_start"], it["new_end"]))


# ---------------------------------------------------------------- code gate: is it settled?
# Gate / plan reasons and notification text below reach the family notification (Chinese by design).

def _sent_day(m: dict) -> date | None:
    return _d(m.get("when"))


def not_ours(it: dict, contact: dict) -> str:
    """Items that structurally are not this service's to write -> reason (logged silently, never asked: teachers
    broadcast a lot on Klasso and questions would flood the family group; the source watchers already pushed the
    original message): new activities announced unilaterally by them (owned by gmail-watch / klasso-watch
    create_event); cancel / move from a contact without calendar keywords (no event to change)."""
    if it["kind"] == "new" and it["basis"] == "announced":
        return "new activity announced by them: owned by the source watchers"
    if it["kind"] in ("cancel", "move") and not [k for k in contact.get("keywords") or [] if k]:
        return "contact has no calendar keywords registered"
    return ""


def gate(it: dict, msgs: list[dict], today: date, window_days: int) -> str:
    """Can a confirmed item be written: '' = yes; otherwise the reason (one Chinese sentence, shown to the family)."""
    if not it["kind"]:
        return "看不懂是哪种变更"
    by = {m["idx"]: m for m in msgs}
    fin = by.get(it["final_msg"])
    if fin is None:
        return "没指出是哪一封定下来的"
    if fin["side"] not in ("us", "them"):
        return "认不出定下来那封是谁发的"
    cited = [fin]
    if it["basis"] == "announced":
        if fin["side"] != "them":
            return "说是对方宣布的,可那封是我方发的"
        if it["kind"] == "new":
            return "新约的课要双方谈妥,不能只凭对方一封"
    elif it["basis"] == "agreed":
        pro = by.get(it["proposal_msg"])
        if pro is None or pro["idx"] >= fin["idx"]:
            return "没指出在前面的提议那封"
        if pro["side"] == fin["side"] or pro["side"] not in ("us", "them"):
            return "提议和同意是同一方发的,不算谈妥"
        cited.insert(0, pro)
    else:
        return "没说是对方宣布还是双方谈妥"
    if not quote_in(it["quote"], fin.get("text", "")):
        return "引的原话在那封里找不到"
    if it["date"] is None:
        return "没给日期"
    days = [it["date"]] + ([it["new_date"]] if it["kind"] in ("move", "new") and it["new_date"] else [])
    for d in days:
        if not today <= d <= today + timedelta(days=window_days):
            return f"{d.isoformat()} 不在今天起 {window_days} 天内"
        found = False
        for m in cited:
            src = DC.source_dates(f"{m.get('subject') or ''}\n{m.get('text') or ''}", _sent_day(m))
            ref = _sent_day(m) or today                       # no year in the text: accept only the year nearest the send date (model guessing next year is rejected)
            if any(sm == d.month and sd == d.day and (sy == d.year if sy is not None else DC._nearest_year(sm, sd, ref) == d.year)
                   for sy, sm, sd in src):
                found = True
                break
        if not found:
            return f"{d.month} 月 {d.day} 日在定下来的那几封里找不到"
    if it["kind"] in ("move", "new"):
        if not it["new_start"]:
            return "没给新的钟点"
        times = set().union(*(source_times(f"{m.get('subject') or ''}\n{m.get('text') or ''}") for m in cited))
        for hm in (it["new_start"], it["new_end"]):
            if hm and (int(hm[:2]), int(hm[3:])) not in times:
                return f"{hm} 在定下来的那几封里找不到"
        if it["new_end"] and it["new_end"] <= it["new_start"]:
            return "结束钟点不晚于开始"
    return ""


# ---------------------------------------------------------------- target lookup + write plan

def _uid8(uid: str) -> str:
    return hashlib.sha1(uid.encode()).hexdigest()[:10]


def _local(iso: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(iso).replace(" ", "T"))
    except ValueError:
        return None
    return dt.astimezone(TZ) if dt.tzinfo else dt.replace(tzinfo=TZ)


def _ev_day_hm(e: dict) -> list[tuple[date, str]]:
    """Possible (date, time) of an event's original occurrence: the displayed start, plus recurrence_id for a recurring instance (a moved instance is matched by its original day)."""
    out = []
    for v, raw in ((e.get("start"), True), (e.get("recurrence_id"), False)):
        if not v:
            continue
        if len(str(v)) == 10:                   # all-day
            out.append((_d(v), ""))
            continue
        try:
            dt = datetime.fromisoformat(str(v).replace(" ", "T"))
        except ValueError:
            continue
        if raw:                                  # clock time in start's own offset (same as calendar.events start); recurrence_id is UTC, convert to local
            out.append((dt.date(), dt.strftime("%H:%M")))
        if dt.tzinfo:
            ld = dt.astimezone(TZ)
            out.append((ld.date(), ld.strftime("%H:%M")))
    return out


def occurrence_of(e: dict) -> str:
    """Original start of a recurring instance (the occurrence the cancel / move capabilities need): recurrence_id in the
    family timezone, else start. A moved instance's start is no longer the original, and the capability rejects it.
    Do not key old values by "uid + date" (two instances moved to the same day would collide)."""
    rid = _local(e.get("recurrence_id") or "") if e.get("recurrence_id") else None
    return rid.isoformat() if rid is not None else e["start"]


def owns(e: dict, keywords) -> bool:
    s = (e.get("summary") or "").lower()
    return any(k.lower() in s for k in keywords if k)


def _fmt(d: date, hm: str = "") -> str:
    return f"{d.month}-{d.day:02d}(周{WD[d.weekday()]})" + (f" {hm}" if hm else "")


def _span(e: dict) -> str:
    return f"{e['start'][11:16]}–{e['end'][11:16]}" if len(e.get("start", "")) > 10 else "全天"


def plan(it: dict, contact: dict, events: list[dict], applied: dict) -> dict:
    """A gated confirmed item -> plan:
    {op: cancel|move|update|create|already|ask, cap, params, rid, line (notification sentence), reason}.
    events = calendar.events result (covering the original and new day); applied = {item_key: rec} already written in this thread."""
    kws = [k for k in contact.get("keywords") or [] if k]
    title = contact.get("label") or "这节课"
    if it["kind"] in ("cancel", "move"):
        if not kws:
            return {"op": "ask", "reason": f"不知道家庭日历里哪个安排是「{title}」的(没登记关键词),没自动改"}
        cands = [e for e in events if owns(e, kws) and not str(e.get("uid", "")).startswith(SCHOOLDAY_PREFIX)
                 and any(d == it["date"] and (not it["orig_start"] or hm == it["orig_start"]) for d, hm in _ev_day_hm(e))]
        if not cands:                                           # events must cover the whole editable window (the original may have been moved far; watch reads wide)
            return {"op": "already" if it["kind"] == "cancel" else "ask",
                    "reason": f"家庭日历 {_fmt(it['date'])} 没有{title}的安排" + ("(可能已经取消过)" if it["kind"] == "cancel" else ",没自动改")}
        if it["kind"] == "move" and it["new_start"]:            # an event already at the new time (moved by hand / earlier) = done, however many there are
            nd0 = it["new_date"] or it["date"]
            at = datetime.combine(nd0, time.fromisoformat(it["new_start"]), tzinfo=TZ)
            hit = next((e for e in cands if _local(e.get("start", "")) == at), None)
            if hit is not None:
                return {"op": "already", "reason": f"「{hit['summary']}」已经是 {_fmt(nd0, it['new_start'])}"}
        if len({(e["uid"], e.get("recurrence_id") or e["start"]) for e in cands}) > 1:
            return {"op": "ask", "reason": f"{_fmt(it['date'])} 有不止一个{title}的安排,不知道改哪个"}
        e = cands[0]
        recurring = bool(e.get("recurrence_id")) or any(o.get("uid") == e["uid"] and str(o.get("start", ""))[:10] != str(e.get("start", ""))[:10]
                                                         for o in events)   # expanded instances sometimes lack recurrence_id: same uid on other days = recurring series
        if it["kind"] == "cancel":
            if not recurring:
                return {"op": "ask", "reason": f"{_fmt(it['date'])} 的「{e['summary']}」是单次安排,没自动删"}
            occ = occurrence_of(e)
            return {"op": "cancel", "cap": "calendar.cancel_occurrence", "params": {"uid": e["uid"], "occurrence": occ},
                    "rid": f"convo-cancel-{_uid8(e['uid'])}-{occ[:16].replace('-', '').replace(':', '')}",
                    "line": f"{_fmt(it['date'])}「{e['summary']}」{_span(e)} 取消 —— 已从家庭日历去掉这一次"}
        nd = it["new_date"] or it["date"]
        ns = datetime.combine(nd, time.fromisoformat(it["new_start"]), tzinfo=TZ)
        ne = datetime.combine(nd, time.fromisoformat(it["new_end"]), tzinfo=TZ) if it["new_end"] else None
        cur = _local(e["start"])
        if cur is not None and cur == ns:
            return {"op": "already", "reason": f"「{e['summary']}」已经是 {_fmt(nd, it['new_start'])}"}
        new_s = ns.isoformat()
        tail = f"{ns:%Y%m%dT%H%M}"
        line = f"{_fmt(it['date'])}「{e['summary']}」{_span(e)} 改到 {_fmt(nd, it['new_start'])}" + (f"–{it['new_end']}" if it["new_end"] else "") + " —— 家庭日历已改"
        if recurring:
            occ = occurrence_of(e)
            params = {"uid": e["uid"], "occurrence": occ, "new_start": new_s, **({"new_end": ne.isoformat()} if ne else {})}
            return {"op": "move", "cap": "calendar.move_occurrence", "params": params,
                    "rid": f"convo-move-{_uid8(e['uid'])}-{occ[:16].replace('-', '').replace(':', '')}-{tail}", "line": line}
        mine = {r.get("uid") for r in applied.values() if r.get("op") in ("create", "update") and r.get("uid")}
        if e["uid"] not in mine:                                # no recurrence_id != single event: scope=series could move the whole series -> only edit events we created
            return {"op": "ask", "reason": f"{_fmt(it['date'])} 的「{e['summary']}」不是 Gideon 按往来建的单次安排,没自动改"}
        params = {"uid": e["uid"], "scope": "series", "start": new_s, **({"end": ne.isoformat()} if ne else {})}
        return {"op": "update", "cap": "calendar.update_event", "params": params, "uid": e["uid"],
                "rid": f"convo-upd-{_uid8(e['uid'])}-{tail}", "line": line}
    # new: a lesson both sides agreed on
    nd = it["new_date"] or it["date"]
    ns = datetime.combine(nd, time.fromisoformat(it["new_start"]), tzinfo=TZ)
    dur = int(contact.get("duration_min") or 60)
    ne = datetime.combine(nd, time.fromisoformat(it["new_end"]), tzinfo=TZ) if it["new_end"] else ns + timedelta(minutes=dur)
    name = contact.get("new_title") or (it["summary_zh"][:30] if it["summary_zh"] else "") or f"{title}(新约)"
    span = f"{ns:%H:%M}–{ne:%H:%M}"
    if it["replaces"]:
        old = next((r for r in applied.values() if r.get("op") in ("create", "update") and r.get("slot") == it["replaces"] and r.get("uid")), None)
        if old is None:
            return {"op": "ask", "reason": f"说取代了之前定的 {it['replaces']},可我们没记着建过那节,没自动改"}
        params = {"uid": old["uid"], "scope": "series", "start": ns.isoformat(), "end": ne.isoformat()}
        return {"op": "update", "cap": "calendar.update_event", "params": params, "uid": old["uid"],
                "slot": f"{nd.isoformat()} {it['new_start']}", "rid": f"convo-upd-{_uid8(old['uid'])}-{ns:%Y%m%dT%H%M}",
                "line": f"「{name}」从 {it['replaces'][5:]} 改到 {_fmt(nd)} {span} —— 家庭日历已改"}
    for e in events:                                           # same day, same contact, overlapping time = already exists (made by hand / by gmail-watch)
        s, en = _local(e.get("start", "")), _local(e.get("end", ""))
        if s is None or en is None or len(e.get("start", "")) <= 10 or s.date() != nd:
            continue
        if (owns(e, kws) or owns(e, [name])) and s < ne and en > ns:
            if s == ns:
                return {"op": "already", "reason": f"家庭日历 {_fmt(nd)} 已有「{e['summary']}」{_span(e)}"}
            return {"op": "ask", "reason": f"家庭日历 {_fmt(nd)} 已有「{e['summary']}」{_span(e)},跟新约的 {span} 重叠但时间不同,"
                                           "可能是同一节改了时间,没自动改"}
    loc = contact.get("location") or next((e.get("location") for e in events if kws and owns(e, kws) and e.get("location")), "")
    params = {"title": name, "date": nd.isoformat(), "start": it["new_start"],
              "duration_min": max(5, int((ne - ns).total_seconds() // 60)), "location": loc or "", "force_new": True,
              "notes": f"{title} 往来里双方谈妥:「{it['quote'][:150]}」(Gideon 按往来自动添加)"}
    return {"op": "create", "cap": "calendar.create_event", "params": params, "slot": f"{nd.isoformat()} {it['new_start']}",
            "rid": f"convo-new-{contact.get('key') or 'x'}-{ns:%Y%m%dT%H%M}",
            "line": f"{_fmt(nd)} {span}「{name}」—— 已加进家庭日历"}


# ---------------------------------------------------------------- notification

def render(label: str, done: list[str], asks: list[str], pending: list[str], source: str) -> tuple[str, str]:
    """Conclusion first: what changed -> what needs a look -> what is still pending (not in the calendar)."""
    title = f"{label}:日程有变" + ("(已改家庭日历)" if done else "(需要你看一下)")
    parts = []
    if done:
        parts.append("已改:\n" + "\n".join(f"- {x}" for x in done))
    if asks:
        parts.append("拿不准,没写日历,请看一下:\n" + "\n".join(f"- {x}" for x in asks))
    if pending:
        parts.append("还在等对方确认(没进日历):\n" + "\n".join(f"- {x}" for x in pending))
    parts.append(f"依据:{source}")
    return title, "\n\n".join(parts)
