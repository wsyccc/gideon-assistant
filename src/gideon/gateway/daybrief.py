# -*- coding: utf-8 -*-
"""Day brief: answers "what's on today / tomorrow".

Motivation: a model-only answer once skipped an event and claimed school was open on a Saturday. So code does four
things and the model only phrases the answer:
1. `target_date`: is this a "what's on <day>" question, and which day (today / tomorrow / the day after);
2. `collect`: code fetches the full-day list = all calendar.events (same title + time NOT merged) + school.day_status +
   that day's entries from the school-content cache;
3. `prompt_block`: renders it in a fixed structure for the model;
4. `check_reply` + `render`: if the reply misses any listed event (or claims school is open on a weekend / closure
   day) -> replace it entirely with the code template. A reply with missing items is never sent.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .. import lark_cards as LC

# Chinese intent / date-word parsers (the family asks in Chinese by design).
DAY_WORDS = {"今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2}
ASK_RE = re.compile(r"做啥|做什么|干啥|干什么|要做|有啥|有什么|什么安排|啥安排|安排|行程|日程|要去哪|去哪|有事")
GENERIC = {"mia", "elsa", "sam", "alex", "gideon", "安排"}
SCHOOL_OPEN_RE = re.compile(r"学校(开|有课|正常)|要上学|得上学|需要上学|(?<![不没])上课|(?<![不没])上学")
NEGATION_RE = re.compile(r"不|没|休|放假|周末|停课|关")
WD = "一二三四五六日"


def target_date(text: str, now: datetime) -> date | None:
    t = text or ""
    if not ASK_RE.search(t):
        return None
    for w, off in DAY_WORDS.items():
        if w in t:
            return now.date() + timedelta(days=off)
    return None


def _hhmm(e: dict) -> str:
    return "全天" if e.get("all_day") or "T" not in (e.get("start") or "") else e["start"].split("T", 1)[1][:5]


def _on_day(e: dict, d: date) -> bool:
    iso = d.isoformat()
    start = (e.get("start") or "")[:10]
    end = (e.get("end") or "")[:10] or start
    if e.get("all_day") and end > start:      # all-day event end is exclusive
        return start <= iso < end
    return start <= iso <= end if end > start else iso == start


def collect(d: date, *, run, lookup=None) -> dict | None:
    """run(cap, params) -> result dict (raises on read failure); calendar unavailable -> None (reply not gated; the model looks it up itself)."""
    try:
        cal = run("calendar.events", {"start": d.isoformat(), "days": 1})
    except Exception:      # noqa: BLE001 -- the list is an enhancement; on failure fall back to the normal flow
        return None
    if not cal:
        return None
    events = sorted((e for e in (cal.get("events") or []) if _on_day(e, d)), key=lambda e: e.get("start") or "")
    school = None
    try:
        school = run("school.day_status", {"date": d.isoformat()})
    except Exception:      # noqa: BLE001
        pass
    notes: list[dict] = []
    if lookup:
        try:
            res = lookup({"since": d.isoformat(), "until": d.isoformat(), "limit": 10}) or {}
            notes = [{"source": r.get("source"), "title": r.get("title"), "published": r.get("published")}
                     for r in (res.get("results") or [])]
        except Exception:      # noqa: BLE001
            pass
    return {"date": d, "events": events, "duplicates": cal.get("duplicates") or [], "school": school, "notes": notes}


# Model prompt block and family-facing timetable text below are Chinese by design.
def _school_line(b: dict) -> str:
    s = b.get("school")
    if not s:
        return "学校:没取到当天状态(⛔ 不得断言学校开不开,说「不确定」)"
    if s.get("open"):
        return "学校:上学(校历没写停课)"
    return "学校:不上学(" + "、".join(s.get("basis") or ["校历停课"]) + ")"


def _lines(b: dict) -> list[str]:
    out = []
    for e in b["events"]:
        loc = f"(地点:{e['location']})" if e.get("location") else ""
        dup = f"【重复 ×{e['duplicate_count']}】" if e.get("duplicate_count") else ""
        out.append(f"{_hhmm(e)} {e.get('summary', '')}{loc}{dup}")
    return out


def prompt_block(b: dict) -> str:
    d: date = b["date"]
    lines = _lines(b) or ["(家庭日历当天没有事件)"]
    notes = [f"- [{n['source']}] {n['title']}(发布 {n['published']})" for n in b["notes"]]
    return (f"【当天全天清单(代码取的,{d.isoformat()} 星期{WD[d.weekday()]})】\n"
            + "\n".join(f"- {x}" for x in lines) + f"\n- {_school_line(b)}\n"
            + ("学校内容缓存里当天的条目:\n" + "\n".join(notes) + "\n" if notes else "")
            + "回答要求:用时间表(Markdown 表格 | 时间 | 事项 | 地点 |)列出,清单里**每一条**都要有一行(时间 + 事),按时间顺序,⛔ 不得漏、不得合并掉、不得编没有的事;"
              "学校是否上学只按上面「学校」那行说。")


def _tokens(summary: str) -> list[str]:
    toks = re.findall(r"[一-鿿]{2,}|[A-Za-z]{4,}", summary or "")
    return [t for t in toks if t.casefold() not in GENERIC]


def _mentions(reply: str, e: dict) -> bool:
    low = reply.casefold()
    summ = (e.get("summary") or "").casefold()
    if summ and summ in low:
        return True
    if any(t.casefold() in low for t in _tokens(e.get("summary", ""))):
        return True
    hm = _hhmm(e)
    if hm != "全天":
        h, m = int(hm[:2]), hm[3:]
        forms = [f"{h}:{m}", f"{h:02d}:{m}", f"{h}点{int(m)}分" if int(m) else f"{h}点"]
        if m == "30":
            forms.append(f"{h}点半")
        return any(f in reply for f in forms)
    return False


def check_reply(reply: str, b: dict) -> list[str]:
    """-> list of problems (empty = pass): missed events, or school closed but the reply says it is open."""
    bad = [f"missing: {_hhmm(e)} {e.get('summary', '')}" for e in b["events"] if not _mentions(reply, e)]
    s = b.get("school")
    if s and not s.get("open"):
        for sent in re.split(r"[。!?!?\n;;]", reply):
            if SCHOOL_OPEN_RE.search(sent) and not NEGATION_RE.search(sent):
                bad.append(f"school closed but reply says open: {sent.strip()[:30]}")
                break
    return bad


def render(b: dict) -> str:
    """Code template (fallback when the model misses items): timetable Markdown; lark_render turns tables into a card."""
    d: date = b["date"]
    rows = []
    for e in b["events"]:
        dup = f"【重复 ×{e['duplicate_count']}】" if e.get("duplicate_count") else ""
        rows.append((_hhmm(e), f"{e.get('summary', '')}{dup}".replace("|", "/"), str(e.get("location") or "").replace("|", "/")))
    note = "(注意:日历里有同名同时间的重复条目,可能要清一下。)" if b.get("duplicates") else ""
    return LC.timetable_md(f"{d.month}月{d.day}日星期{WD[d.weekday()]}", rows, _school_line(b), note)
