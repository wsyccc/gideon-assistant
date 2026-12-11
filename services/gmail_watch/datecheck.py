# -*- coding: utf-8 -*-
"""Summary date check: every date the model puts in a push must be found in the source mail (subject + body + send
date). Design: docs/design/gmail-datecheck.md.

Motivation: a mail said "November 30, 2026" and the card said "before November 30 next year" — a deadline 25 days
away became a year away. Decided in code, not in the prompt:
- Each summary date (ISO / "YYYY年M月D日" / "明年M月D日" (next year M/D) / "这个月30号" (the 30th this month) / M/D /
  English month names) is checked
  against the source: month-day found → year corrected from the source (no year in the source → the year closest
  to today), relative phrases (next year / next month / this month) become absolute dates; month-day not found →
  a problem (the caller re-asks once; still failing → block: drop the deadline, no calendar write, flag the push).
- Relative phrases in the source (today / tomorrow / weekdays / 明天 "tomorrow" / 周五 "Friday") expand from the send date into candidate
  dates so valid model conversions are not blocked; the send date itself does not count.
- 明天 / 后天 (tomorrow / the day after) in the summary are resolved against today before checking ("sent today" is not an event date);
  weekday phrases like 周五 are not checked (no absolute date to compare).
Chinese regexes parse Chinese date phrases; problem strings, the retry feedback and UNVERIFIED go into the Chinese
model prompt / family push and are Chinese by design.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

_MON = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_MON_RE = (r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|"
           r"Nov(?:ember)?|Dec(?:ember)?)\.?")
_ORD = r"(?:st|nd|rd|th)?"
EN_MD = re.compile(_MON_RE + r"\s+(\d{1,2})" + _ORD + r"\b(?:,?\s+(\d{4})\b)?", re.I)          # November 30, 2026 / Nov 30
EN_DM = re.compile(r"\b(\d{1,2})" + _ORD + r"\s+(?:of\s+)?" + _MON_RE + r"\b(?:,?\s+(\d{4})\b)?", re.I)   # 30 November 2026
ISO = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
SLASH = re.compile(r"(?<![\d/:.])(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?(?![\d/])")
ZH_REL_Y = {"去年": -1, "今年": 0, "明年": 1, "后年": 2}
ZH_MD = re.compile(r"(?:(\d{4})\s*年\s*|(去年|今年|明年|后年)\s*)?(\d{1,2})\s*月份?\s*(\d{1,2})\s*[日号]")
ZH_REL_M = re.compile(r"(?<![上下])([上下]+个?月|这个?月|本月)\s*(\d{1,2})\s*[日号]")


def _rel_n(s: str) -> int:
    """Month offset of a Chinese relative month: 「下下个月」(month after next) → 2, 「上个月」(last month) → -1,
    「这个月 / 本月」(this month) → 0."""
    return s.count("下") - s.count("上")
EN_WD = re.compile(r"(?:\b(next)\s+)?\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)s?\b", re.I)
EN_DAY = re.compile(r"\b(today|tonight|tomorrow)\b", re.I)
ZH_WD = re.compile(r"(?<![上下])([上下]*)个?(?:周|星期|礼拜)([一二三四五六日天])")
ZH_DAY = re.compile(r"(今天|今晚|明天|后天)")
ZH_FUT = re.compile(r"(明天|后天)")                           # summary side only checks future days ("sent today" is not an event date)
_WD = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}
_ZWD = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def _ok(y: int, m: int, d: int) -> bool:
    try:
        date(y, m, d)
        return True
    except ValueError:
        return False


def _yr(s: str | None) -> int | None:
    if not s:
        return None
    y = int(s)
    return y + 2000 if y < 100 else y


def source_dates(text: str, sent: date | None = None) -> set[tuple[int | None, int, int]]:
    """Dates in the source → {(year or None, month, day)}; relative phrases expand from the send date."""
    out: set[tuple[int | None, int, int]] = set()

    def add(y, m, d):
        if 1 <= m <= 12 and 1 <= d <= 31 and _ok(y or 2000, m, d):
            out.add((y, m, d))
    for mo in EN_MD.finditer(text):
        add(_yr(mo.group(3)), _MON[mo.group(1)[:3].lower()], int(mo.group(2)))
    for mo in EN_DM.finditer(text):
        add(_yr(mo.group(3)), _MON[mo.group(2)[:3].lower()], int(mo.group(1)))
    for mo in ISO.finditer(text):
        add(int(mo.group(1)), int(mo.group(2)), int(mo.group(3)))
    for mo in SLASH.finditer(text):                          # 11/30: both orders are candidates (North American M/D, elsewhere D/M)
        a, b, y = int(mo.group(1)), int(mo.group(2)), _yr(mo.group(3))
        add(y, a, b)
        add(y, b, a)
    for mo in ZH_MD.finditer(text):                          # source "明年11月30日" ("next year Nov 30") is computed from the send year (not treated as yearless)
        y = int(mo.group(1)) if mo.group(1) else (sent.year + ZH_REL_Y[mo.group(2)] if mo.group(2) and sent else None)
        add(y, int(mo.group(3)), int(mo.group(4)))
    if sent is not None:                                     # the send date itself is not a source date (else an invented same-day event would pass)
        rel: list[date] = []
        for mo in list(EN_DAY.finditer(text)) + list(ZH_DAY.finditer(text)):
            w = mo.group(1).lower()
            rel.append(sent + timedelta(days={"tomorrow": 1, "明天": 1, "后天": 2}.get(w, 0)))
        wds = [(_WD[mo.group(2).lower()], bool(mo.group(1))) for mo in EN_WD.finditer(text)]
        for wd, nxt in wds:                                  # a weekday matches only the nearest one; English "next Friday" is ambiguous, so the following week too
            rel += [sent + timedelta(days=i) for i in range(0, 14 if nxt else 7) if (sent + timedelta(days=i)).weekday() == wd]
        for mo in ZH_WD.finditer(text):                      # Chinese 下周五 / 下下周五 / 上周五 = that day in the k-th calendar week (Mon start), unambiguous
            wd, k = _ZWD[mo.group(2)], _rel_n(mo.group(1))
            rel.append(sent + timedelta(days=7 * k - sent.weekday() + wd) if mo.group(1)
                       else next(sent + timedelta(days=i) for i in range(7) if (sent + timedelta(days=i)).weekday() == wd))
        for mo in ZH_REL_M.finditer(text):                   # source "下个月30日" ("the 30th next month") is computed from the send month
            mm = sent.month + _rel_n(mo.group(1))
            y, m = sent.year + (mm - 1) // 12, (mm - 1) % 12 + 1
            if _ok(y, m, int(mo.group(2))):
                rel.append(date(y, m, int(mo.group(2))))
        for d in rel:
            add(d.year, d.month, d.day)
    return out


def _nearest_year(m: int, d: int, today: date) -> int | None:
    ys = [y for y in (today.year - 1, today.year, today.year + 1) if _ok(y, m, d)]
    return min(ys, key=lambda y: abs((date(y, m, d) - today).days)) if ys else None     # Feb 29 with no nearby leap year → undecidable


def _resolve(y: int | None, m: int, d: int, src, today: date) -> tuple[int | None, str]:
    """→ (corrected year, problem); year None = month-day not found in the source."""
    years = {sy for sy, sm, sd in src if (sm, sd) == (m, d)}
    if not years:
        return None, f"{y or ''}{'-' if y else ''}{m:02d}-{d:02d} 在原文里找不到"
    explicit = {x for x in years if x is not None}
    if y in explicit:                   # the summary copied a year stated in the source (subject "July 7" + body "July 7, 2027" → 2027)
        return y, ""
    ny = _nearest_year(m, d, today)
    if explicit and None in years:      # the same month-day appears both with and without a year (e.g. a preview later in a long mail)
        if ny is None:                  # the yearless one cannot be resolved (Feb 29): ⛔ do not borrow the year stated elsewhere
            return None, f"{m} 月 {d} 日 原文有不带年份、附近又没有这一天的一处,定不了是哪一年"
        cands = explicit | {ny}                         # the yearless one takes the nearest year
        if len(cands) == 1:                             # subject "12月7日" + body "2026年12月7日" = same year
            return ny, ""
        # "Dec 7 concert" + "Dec 7, 2027 parent meeting", summary says 2026 or no year: cannot tell which, ⛔ never pick a year → ambiguous (re-ask; still failing → no calendar)
        return None, f"{m} 月 {d} 日 原文里不带年份的(按 {ny} 年)和 {sorted(explicit)} 年的都有,分不出总结写的是哪一年"
    if len(explicit) == 1:
        return next(iter(explicit)), ""
    if explicit:
        return None, f"{m} 月 {d} 日 原文有多个年份 {sorted(explicit)},总结写 {y}"
    return (ny, "") if ny else (None, f"{m} 月 {d} 日 原文没写年份,附近没有这一天")


def fix_text(text: str, src, today: date) -> tuple[str, list[str], list[str]]:
    """Correct the dates in one summary text → (new text, problems, change notes)."""
    probs: list[str] = []
    fixes: list[str] = []

    def sub(pat, conv, fmt):
        nonlocal text
        def rep(mo):
            got = conv(mo)
            if got is None:
                return mo.group(0)
            y, m, d = got
            ry, p = _resolve(y, m, d, src, today)
            if ry is None:
                probs.append(f"「{mo.group(0)}」:{p}")
                return mo.group(0) + UNVERIFIED
            new = fmt(mo, ry, m, d)
            if new != mo.group(0):
                fixes.append(f"「{mo.group(0)}」→「{new}」")
            return new
        text = pat.sub(rep, text)

    sub(ISO, lambda mo: (int(mo.group(1)), int(mo.group(2)), int(mo.group(3))) if _ok(int(mo.group(1)), int(mo.group(2)), int(mo.group(3))) else None,
        lambda mo, y, m, d: f"{y}-{m:02d}-{d:02d}")
    sub(ZH_MD, lambda mo: ((int(mo.group(1)) if mo.group(1) else (today.year + ZH_REL_Y[mo.group(2)] if mo.group(2) else None)),
                           int(mo.group(3)), int(mo.group(4))) if 1 <= int(mo.group(3)) <= 12 else None,
        lambda mo, y, m, d: f"{y} 年 {m} 月 {d} 日")

    def rel_m(mo):
        k = re.sub(r"\s", "", mo.group(1))
        mm = today.month + _rel_n(k)
        y = today.year + (mm - 1) // 12
        return y, (mm - 1) % 12 + 1, int(mo.group(2))
    sub(ZH_REL_M, rel_m, lambda mo, y, m, d: f"{y} 年 {m} 月 {d} 日")
    sub(EN_MD, lambda mo: (_yr(mo.group(3)), _MON[mo.group(1)[:3].lower()], int(mo.group(2))),
        lambda mo, y, m, d: f"{y} 年 {m} 月 {d} 日")
    sub(EN_DM, lambda mo: (_yr(mo.group(3)), _MON[mo.group(2)[:3].lower()], int(mo.group(1))),
        lambda mo, y, m, d: f"{y} 年 {m} 月 {d} 日")
    def rel_d(mo):
        d = today + timedelta(days={"明天": 1, "后天": 2}[mo.group(1)])
        return d.year, d.month, d.day
    sub(ZH_FUT, rel_d, lambda mo, y, m, d: f"{y} 年 {m} 月 {d} 日")
    def slash(mo):                                           # M/D; first part > 12 means D/M (30/11/2026)
        a, b = int(mo.group(1)), int(mo.group(2))
        if a > 12 and 1 <= b <= 12:
            a, b = b, a
        return (_yr(mo.group(3)), a, b) if 1 <= a <= 12 else None
    sub(SLASH, slash,
        lambda mo, y, m, d: mo.group(0) if not mo.group(3) else f"{y}-{m:02d}-{d:02d}")
    return text, probs, fixes


UNVERIFIED = "(⚠ 原文里没有这个日期)"
TEXT_KEYS = ("title", "summary")
LIST_KEYS = ("key", "todo")


def check(s: dict, source: str, today: date, sent: date | None = None) -> tuple[dict, list[str], list[str]]:
    """Correct every human-facing date in the model output → (new s, problems, changes). Non-empty problems = a date
    not found in the source / year undecidable."""
    src = source_dates(source, sent)
    out = dict(s)
    probs: list[str] = []
    fixes: list[str] = []

    def one(v):
        t, p, f = fix_text(str(v), src, today)
        probs.extend(p)
        fixes.extend(f)
        return t
    for k in TEXT_KEYS:
        if isinstance(out.get(k), str) and out[k].strip():
            out[k] = one(out[k])
    dl = str(out.get("deadline") or "").strip()
    if dl:
        n = len(probs)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dl):            # YYYY-MM-DD only; 20261130 cannot be checked
            probs.append(f"截止「{dl}」不是 YYYY-MM-DD")
        dl = one(dl)
        out["deadline"] = "" if len(probs) > n else dl          # deadline fails the check → not pushed as a deadline, no reminder
    for k in LIST_KEYS:
        if isinstance(out.get(k), list):
            out[k] = [one(x) for x in out[k]]
    cal = out.get("calendar")
    if isinstance(cal, dict) and str(cal.get("action") or "none").lower() != "none":
        cal = dict(cal)
        n = len(probs)
        cd = str(cal.get("date") or "").strip()
        if cd and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cd):       # YYYY-MM-DD only; fromisoformat accepts 20261130 but it cannot be checked
            probs.append(f"日历日期「{cd}」不是 YYYY-MM-DD")
        for k in ("date", "title", "notes"):
            if isinstance(cal.get(k), str) and cal[k].strip():
                cal[k] = one(cal[k])
        if len(probs) > n:
            cal["confidence"] = "low"                             # calendar date fails the check → suggestion only, ⛔ no auto write
        out["calendar"] = cal
    return out, list(dict.fromkeys(probs)), list(dict.fromkeys(fixes))


def feedback(probs: list[str]) -> str:
    """Note appended to the prompt for the single re-ask (Chinese model prompt)."""
    return ("\n\n上一次输出的日期核对没过(代码逐字对原文):\n" + "\n".join(f"· {p}" for p in probs) +
            "\n请重新输出整个 JSON:日期只用原文里出现的日期,年份照原文写成绝对日期(YYYY-MM-DD 或 YYYY 年 M 月 D 日),"
            "⛔ 不写「明年 / 下个月」这类相对说法,原文没有的日期不要写。")
