# -*- coding: utf-8 -*-
"""Extracurricular holiday / cancellation questions: code checks the family calendar + provider mail first (docs/design/course-notices.md).

A local model reading mail threads one by one can blow its context and fall to a tool-less cloud model that answers
"I cannot access mail or calendar". Which two places to check is fixed for these questions, so the model does not pick tools:

1. `detect`: a class with registered provider mail is named (芭蕾 / EDC) + asks about holidays / cancellation (or names the provider to check its mail);
2. `collect`: via the executor, read this class's events in the family calendar for that holiday window + `gmail.course_notices` (Alex only) → code writes the conclusion;
3. `block` goes into the prompt; `ok` / `guard` check the model reply: contradicting it / claiming no mailbox access = replaced by the code conclusion.

Family-facing replies, message regexes and prompt text are Chinese by design.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from feishu_bot import fallback
from gideon.connectors import course_find as CF
from gideon.connectors import course_notices as CN

BREAK_RE = re.compile(r"(?i)放假|放不放|停课|停不停|没课|不上课|不用上课|还上课|上不上课|上课吗|假期|寒假|春假|秋假|暑假|圣诞|感恩节|"
                      r"christmas|thanksgiving|holiday|winter\s+break|spring\s+break|\bclosed\b|no\s+class")
MAIL_RE = re.compile(r"(?i)邮件|邮箱|\be-?mail\b|\bmail\b")
#: (wording in the question, plain name, (start month, day), (end month, day)); end earlier than start = spans the new year
SEASONS = (
    (r"(?i)圣诞|寒假|christmas|xmas|winter|元旦|新年", "圣诞假期间", (12, 18), (1, 5)),
    (r"(?i)春假|spring\s+break|复活节|easter", "春假期间", (3, 6), (4, 6)),
    (r"(?i)秋假|fall\s+break", "秋假期间", (11, 6), (11, 16)),
    (r"(?i)感恩节|thanksgiving", "感恩节期间", (10, 7), (10, 15)),
    (r"(?i)暑假|summer", "暑假期间", (7, 1), (8, 31)),
)
AHEAD_DAYS = 60
SPAN_MAX = 62                 # max days one calendar.events query covers
NOTICE_LEAD = 150             # how many days ahead a winter notice counts: earlier ones are last year's
#: Relative dates: (wording, from days after today, to); a week ends on Sunday
RELATIVE = ((r"下(?:个)?(?:周|星期)", "下周"), (r"(?:这|本)(?:个)?(?:周|星期)", "这周"), (r"后天", "后天"), (r"明天", "明天"), (r"今天", "今天"))
#: With a notice, never claim classes go on during the holiday; without one, never assert they are cancelled
SAYS_ON_RE = re.compile(r"(圣诞|寒假|假期|期间)[^。;\n]{0,8}(照常上课|正常上课)|不停课|不放假")
SAYS_OFF_RE = re.compile(r"(?<!不)(肯定|一定|确定)(会)?(停课|放假)")
#: Specific dates in a question: 「12月20日」「2027年1月2号」「12/20」
DATE_RE = re.compile(r"(?:(\d{4})\s*年\s*)?(?<!\d)(\d{1,2})\s*(?:月\s*(\d{1,2})\s*[日号]?|/(\d{1,2})(?!\d))")
_NO = r"(?:还没|还未|尚未|没有|没|未|暂无|暂时没)"
#: Ways of saying "the provider has not sent a notice yet"; 「没有停课,照常上课」 is a different conclusion and does not count
NOT_SENT_RE = re.compile(rf"{_NO}(?!.{{0,2}}停课(?!通知)).{{0,14}}(通知|邮件|消息|公告)|{_NO}.{{0,4}}(发|提到|提).{{0,10}}(放假|停课)|"
                         rf"(通知|邮件|公告)里?.{{0,10}}(还没|还未|尚未|没有|没提|没发|未)")
CAL_CAP, MAIL_CAP = "calendar.events", "gmail.course_notices"
GROUP_REFUSE = "群里不查 Alex 的邮件(回复全群看得见),要看机构通知请他私聊问。"
SEARCH_CAP, SEARCH_REFUSE = "gmail.search", "群里不搜 Alex 的邮箱(回复全群看得见),请他私聊问。"     # bl-d177e243


class GroupExecutor:
    """Wraps the executor in group chats: the local model / escalation / investigation tiers calling provider mail or mail search themselves are refused (skipping the pre-read alone would not stop them), everything else is passed through.
    The code-run send-mail flow uses `code_side` (the inner executor); recipient candidates only go to Alex's private confirm card."""

    def __init__(self, ex):
        self._ex = ex

    @property
    def code_side(self):
        return self._ex

    def __getattr__(self, name):
        return getattr(self._ex, name)

    def execute(self, cid, args, **kw):
        if cid in (MAIL_CAP, SEARCH_CAP):
            from gideon.core.executor import Outcome
            return Outcome("failed", cid, GROUP_REFUSE if cid == MAIL_CAP else SEARCH_REFUSE)
        return self._ex.execute(cid, args, **kw)


def detect(text: str) -> CN.Org | None:
    """Is this asking about a class's holidays / cancellation (or asking me to check that provider's mail) → provider; otherwise None."""
    t = text or ""
    orgs = CN.load_orgs()
    keys = {g.key for g in CF.parse_question(t).groups}
    named = next((o for o in orgs if any(CN.alias_hit(t, a) for a in (o.org, *o.aliases))), None)
    org = named or next((o for o in orgs if o.key in keys), None)
    if org is None:
        return None
    return org if BREAK_RE.search(t) or (named and MAIL_RE.search(t)) else None


def window(text: str, today: date) -> tuple[date, date, str, bool]:
    """Which period is asked about → (from, to inclusive, what to call it, is it the winter break). Specific dates are checked as such (past ones too)."""
    days = []
    for year, month, d1, d2 in DATE_RE.findall(text or ""):
        near = []
        for y in ([int(year)] if year else [today.year - 1, today.year, today.year + 1]):
            try:
                near.append(date(y, int(month), int(d1 or d2)))
            except ValueError:
                pass
        if near:
            days.append(min(near, key=lambda x: abs((x - today).days)))
    if days:
        lo, hi = min(days), max(days)
        winter = any((d.month, d.day) >= (12, 18) or (d.month, d.day) <= (1, 5) for d in days)
        return lo, min(hi, lo + timedelta(days=SPAN_MAX - 1)), "你问的日子", winter
    for rx, label, lo_md, hi_md in SEASONS:
        if not re.search(rx, text or ""):
            continue
        wrap = 1 if hi_md < lo_md else 0
        for year in (today.year - 1, today.year, today.year + 1):
            hi = date(year + wrap, *hi_md)
            if hi >= today:
                return max(date(year, *lo_md), today), hi, label, wrap == 1
    for rx, word in RELATIVE:
        if re.search(rx, text or ""):
            sunday = today + timedelta(days=6 - today.weekday())
            lo = hi = today + timedelta(days={"今天": 0, "明天": 1, "后天": 2}.get(word, 0))
            if word == "这周":
                hi = sunday
            elif word == "下周":
                lo, hi = sunday + timedelta(days=1), sunday + timedelta(days=7)
            return lo, hi, word, any((d.month, d.day) >= (12, 18) or (d.month, d.day) <= (1, 5) for d in (lo, hi))
    return today, today + timedelta(days=AHEAD_DAYS), f"往后 {AHEAD_DAYS} 天", False


def _call(run, calls: list[dict], cap: str, params: dict, keep=None) -> tuple[dict | None, str]:
    """One read, recorded as a tool call (escalation / round logs recognise this shape) → (result, failure reason). keep = retain only the needed part of the result."""
    try:
        res = run(cap, params)
    except (RuntimeError, OSError, ValueError, KeyError) as e:       # run_read raises RuntimeError without a result: record the failure and say so in the conclusion
        calls.append({"capability": cap, "args": json.dumps(params, ensure_ascii=False), "status": "failed",
                      "result": {"status": "failed", "message": f"{type(e).__name__}: {str(e)[:160]}"}})
        return None, str(e)[:160] or type(e).__name__
    res = keep(res) if keep else res
    calls.append({"capability": cap, "args": json.dumps(params, ensure_ascii=False), "status": "succeeded",
                  "result": {"status": "succeeded", "receipt": {"status": "succeeded", "result": res}}})
    return res, ""


def _md(iso: str) -> str:
    d = date.fromisoformat(iso[:10])
    return f"{d.month}-{d.day}"


def this_season(mail: dict, lo: date) -> dict:
    """This winter is asked about: a winter notice from too early is last year's; drop it and recompute the conclusion."""
    floor = (lo - timedelta(days=NOTICE_LEAD)).isoformat()
    kept = [n for n in mail.get("notices") or [] if "winter" not in n["topics"] or n["date"] >= floor]
    if len(kept) == len(mail.get("notices") or []):
        return mail
    mail = {**mail, "notices": kept, "winter_notice": any("winter" in n["topics"] for n in kept)}
    return {**mail, "hint": CN.hint(mail)}


def collect(org: CN.Org, text: str, *, today: date, run, owner: bool) -> dict:
    """run(cap, params) reads via the executor (raises on failure). → {org, winter, mail, dates, calls, answer, block}."""
    lo, hi, label, winter = window(text, today)
    group = next((g for g in CF.load().groups if g.key == org.key), None)
    names = group.names if group else (org.key,)
    q = CF.parse_question(f"{names[0]}课")
    calls: list[dict] = []

    def only_course(res: dict) -> dict:
        return {"events": [e for e in res.get("events") or [] if CF.matches(e, q)], "from": lo.isoformat(), "to": hi.isoformat()}

    cal, cal_err = _call(run, calls, CAL_CAP, {"calendar": "family", "start": lo.isoformat(),
                                               "days": (hi - lo).days + 1}, only_course)
    events = (cal or {}).get("events") or []
    dates = list(dict.fromkeys(str(e.get("start") or "")[:10] for e in events if e.get("start")))
    mail, mail_err = (None, "")
    if owner:
        mail, mail_err = _call(run, calls, MAIL_CAP, {"course": org.key})
    if mail and winter:
        mail = this_season(mail, lo)
    if mail:
        mail_line = f"据邮件:{mail['hint']}"
    elif owner:
        mail_line = f"机构邮件这一步没查成({mail_err}),放不放假我还不能从邮件确认。"
    else:
        mail_line = "机构邮件在 Alex 的邮箱里,只有他问时才查,这次没查。"
    span = f"{label}({_md(lo.isoformat())} 到 {_md(hi.isoformat())})"
    if cal is None:
        cal_line = f"家庭日历这一步没查成({cal_err})。"
    elif dates:
        titles = "、".join(dict.fromkeys(str(e.get("summary") or "") for e in events))
        still = "" if mail and mail.get("winter_notice") else "仍"
        cal_line = f"据家庭日历:{span}「{titles}」{still}排着 {'、'.join(_md(d) for d in dates)}。"
    else:
        cal_line = f"据家庭日历:{span}没有排{names[0]}课。"
    tail = ""
    if winter and mail and mail.get("complete") and not mail.get("winter_notice") and dates:
        tail = "读到的邮件里没有圣诞停课通知,这几次停不停以机构通知为准,可以直接问机构。"
    answer = "\n".join(x for x in (f"# {names[0]}课放假查证", mail_line, cal_line, tail) if x)      # first line = card title
    lines = [f"- {n['date']}「{n['subject']}」{' / '.join(n['lines'][:2])}" for n in (mail or {}).get("notices") or []][:6]
    block = (f"{fallback.MAIL_MARK}(代码已查家庭日历和机构邮件)】\n{answer}\n" + ("通知原句:\n" + "\n".join(lines) + "\n" if lines else "")
             + "照这个答,带上来源(据邮件 / 据家庭日历);⛔ 不要说读不到邮箱 / 日历,⛔ 不要自己推停课日期。")
    # everything needed was checked (mail read completely) = the code conclusion suffices, no need for the cloud
    complete = cal is not None and (bool(mail and mail.get("complete")) or not owner)
    return {"org": org, "winter": winter, "mail": mail, "dates": dates, "calls": calls, "answer": answer, "block": block,
            "complete": complete}


def ok(reply: str, data: dict) -> bool:
    """May the model reply be sent: never claim mail / calendar is unreadable; for a winter-break question with no provider notice the reply must say "no notice yet"."""
    if fallback.claims_no_access(reply):
        return False
    mail = data.get("mail")
    if not (data.get("winter") and mail):
        return True
    if mail.get("winter_notice"):
        return not SAYS_ON_RE.search(reply or "")
    if not mail.get("complete"):
        return True
    return bool(NOT_SENT_RE.search(reply or "")) and not SAYS_OFF_RE.search(reply or "")


def guard(reply: str, data: dict) -> str:
    return reply if ok(reply, data) else data["answer"]
