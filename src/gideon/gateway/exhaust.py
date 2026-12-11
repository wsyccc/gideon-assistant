# -*- coding: utf-8 -*-
"""Exhaust sources before answering (design: docs/design/answer-effort.md).

Requirement: Elsa and the Gideon system bot must try everything, with reasoning, to answer -- never "I don't know".
Example: asked whether a special costume was mandatory tomorrow, Elsa replied "not confirmed yet… check with the school",
while one `school.klasso_search query=Hero Day` returns the teacher's "Students are invited to dress as…" = encouraged, not mandatory.

Enforced in code, not by the prompt:
1. `is_unsure`: the reply has "not sure / not confirmed / check with the school" phrasing, or asks the asker for materials (`ASK_RE`);
2. `missing`: which of the question's domain sources (`config/answer_sources.toml`: school = Klasso / EXS / school cache / family
   calendar all required + English originals + >=2 phrasings; Tesla / network / resale / investments… = at least one source) weren't called this turn;
3. `retry_text`: unsure without exhausting sources -> bounce, naming the unchecked tools + suggested English keywords + reasoning requirements;
   `agent.handle` bounces at most `MAX_RETRIES` times; if still unsure it sets `Reply.unsure`, and the bot escalates to Codex -> Claude (`feishu_bot/deepanswer.py`).

Regexes, gap text and retry prompts below are Chinese by design: they match / steer Chinese replies to the family.
"""
from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

from ..config import REPO_ROOT

#: "not sure / ask the school" phrasing (matched against replies; broad is fine: with sources exhausted it won't bounce, it only triggers one escalation)
UNSURE_RE = re.compile(
    r"不确定|不太确定|不能确定|无法确定|没法确定|拿不准|说不准|不清楚|没查清|没有查清|无法确认|没法确认|不能确认|还没确认|不知道|"
    r"无法判断|不能判断|没法判断|判断不了|没有足够(的)?依据|依据不足|无法推断|不能推断|"
    r"(向|问问?|联系|咨询|跟|和)(一下)?(学校|老师|校方|班主任)(确认|核实|问)?|以学校(的)?(通知|安排)为准|建议(您|你)?(再)?(确认|核实)")
#: Asking the asker for materials (e.g. "please send me the original alert about .248 and when it happened"): the material is in our own
#: logs / evidence and must be read, never pushed back to the owner. Counts as "unsure" (same rule for Elsa and the system bot).
ASK_RE = re.compile(
    r"请(你|您)?(再)?(把|将).{0,40}(发|贴|转|传|截图)(给|过来|一下|上来)|请(你|您)?(再)?提供|麻烦(你|您)?(再)?(提供|发|贴)|"
    r"(发|贴|转|传)(给)?我.{0,6}(原文|截图|告警|日志|内容|时间|记录|邮箱|邮件|地址|发件人|收据|账单)|"
    r"把.{0,40}(原文|原始|截图|告警|日志|内容|记录|发生时间|结果|输出|邮箱|邮件|发件人|地址|收据|账单).{0,10}(发|贴|转|传)(给|过来|我)|"
    r"(截图|截个图|截屏|拍照|拍个照)(后)?(发|贴|传)(给)?我|"
    # "send me the sender's email or forward the email": the original email is in Gmail and must be read
    r"转发.{0,8}(邮件|原邮件|原文|收据|账单)|(邮件|原邮件|收据|账单).{0,6}转(发)?(给|过来)(我|一下)|"
    # "tell me where you saw .248 (router admin? some alert?)": the data is in the audit and must be read
    r"告诉我.{0,8}(在哪|哪里|从哪|什么地方)(儿)?(看到|发现|收到|见到)")
#: Saying "info not stored / not in the notification" while notify context has mail.from_addr / message_id (the email is readable) =
#: tools not exhausted; fails like asking for materials (Elsa bounces -> escalates to Codex -> Claude).
NOINFO_RE = re.compile(
    r"((没|没有|未)(能)?(存|保存|记录|记)(到|下|住|着)?|(通知|记录|上下文)里(没有|没|未)(存|记|写|保存)?(到|下)?)"
    r".{0,4}(发件人|邮箱|地址|金额|卡号|原文|原邮件|扣款|邮件)")

#: Required sources per domain (source of truth: config/answer_sources.toml; no domain is hard-coded here)
SOURCES_FILE = "answer_sources.toml"


@dataclass(frozen=True)
class Domain:
    id: str
    name: str
    sources: tuple[tuple[str, str, str], ...]        # (key, plain name, capability)
    keywords: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    need: str = "any"                                # all = every source; any = at least one
    english: bool = False                            # Chinese questions need English originals and >=2 phrasings
    files: tuple[str, ...] = ()                      # data only available in files (read via read_evidence_file, owner only)

    @property
    def caps(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(c for _, _, c in self.sources))


@lru_cache(maxsize=4)
def load_domains(config_dir: Path | None = None) -> tuple[Domain, ...]:
    p = (config_dir or REPO_ROOT / "config") / SOURCES_FILE
    raw = tomllib.loads(p.read_text(encoding="utf-8")).get("domain", [])
    return tuple(Domain(r["id"], r.get("name") or r["id"], tuple((s["key"], s["name"], s["cap"]) for s in r.get("sources", ())),
                        tuple(r.get("keywords", ())), tuple(r.get("categories", ())), r.get("need", "any"),
                        bool(r.get("english")), tuple(r.get("files", ()))) for r in raw)


def _school() -> Domain:
    return next(d for d in load_domains() if d.id == "school")


#: Sources for school questions: (key, plain name, capability), read from config (legacy name kept for callers)
SCHOOL_SOURCES = _school().sources
SEARCH_CAPS = ("school.klasso_search", "school.exs_search", "school.cache_search")
#: Original email to read when the thread root is a Gmail notification (notify_ctx has mail.message_id / from_addr): (key, plain name, capability)
MAIL_SOURCE = ("mail", "原邮件", "gmail.read_thread")
#: Read-only tool for notification evidence files (= readtools.TOOL_FILE; not imported to keep this check module free of file-reading code)
FILE_TOOL = "read_evidence_file"
MAX_RETRIES = 2
#: In an original-email thread, questions about amount / payment method / card / time are answerable only from the email, so it must be
#: read even when the model answers **confidently** (checking only on "unsure" let a guessed "credit card ending 1234" through).
MAIL_FACT_RE = re.compile(
    r"多少|金额|几块|几元|几刀|钱|费用|学费|价|扣|付|收费|账单|收据|卡|尾号|账户|银行|PAD|信用|借记|"
    r"什么时候|何时|哪天|哪一天|几号|几点|日期|时间|截止|到期|期限|"
    r"how\s+much|amount|price|fee|charge|paid|card|account|when|date|time|deadline", re.I)

#: Common Chinese words in questions -> English phrasing used in school content (keyword suggestions on bounce only; school content is mostly English)
KEYWORDS = (
    (("服装", "穿", "衣服", "装扮", "打扮"), ("dress up", "costume", "wear")),
    (("强制", "必须", "一定要", "要求"), ("required", "must", "invited", "optional")),
    (("带", "准备"), ("bring", "need", "supplies")),
    (("活动", "节"), ("day", "event", "celebration")),
    (("放假", "停课", "不上学", "没课"), ("no school", "closed", "Pro-D")),
    (("家长会", "面谈"), ("conference", "parent-teacher")),
    (("演出", "音乐会"), ("concert", "performance")),
    (("郊游", "出游", "外出"), ("field trip", "trip")),
    (("照相", "拍照"), ("picture day", "photo")),
    (("午餐", "吃饭", "热餐"), ("lunch", "hot lunch")),
)
_EN = re.compile(r"[A-Za-z]{3,}")
_ZH = re.compile(r"[一-鿿]")
WEEKDAYS = "一二三四五六日"


def is_unsure(reply: str) -> bool:
    return bool(UNSURE_RE.search(reply or "") or ASK_RE.search(reply or "") or NOINFO_RE.search(reply or ""))


def asks_material(reply: str) -> bool:
    """The reply asks the asker for materials (original alert / screenshot / time…)."""
    return bool(ASK_RE.search(reply or ""))


def pushes_back(reply: str) -> bool:
    """Pushes work back to the asker: asks for materials or says "info not stored". An Elsa escalation answer with this fails."""
    return bool(ASK_RE.search(reply or "") or NOINFO_RE.search(reply or ""))


def _query(call: dict) -> str:
    try:
        a = json.loads(call.get("args") or "{}")
    except (json.JSONDecodeError, TypeError):
        return ""
    return str(a.get("query") or "").strip() if isinstance(a, dict) else ""


def _ran(call: dict) -> bool:
    """Actually called (success or failure both count as tried); rejected for invalid args doesn't count. A cache call blocked as stale by the bot (bypassed) is a code decision and counts."""
    return call.get("status") not in ("rejected", None)


def mail_unread(question: str, calls: list[dict], pre_covered=()) -> list[str]:
    """Original-email thread, question about amount / card / time, and the email (gmail.read_thread) wasn't read this turn ->
    [email gap] (same plain wording as `missing`); otherwise []. Used to bounce **regardless of whether the reply says unsure**."""
    if not MAIL_FACT_RE.search(question or "") or MAIL_SOURCE[0] in pre_covered:
        return []
    if any(mail_read_ok(c) for c in calls):
        return []
    return [f"{MAIL_SOURCE[1]}({_tool(MAIL_SOURCE[2])})"]


def mail_read_ok(call: dict) -> bool:
    """gmail.read_thread really read the email: success + the email is in the result (found / messages non-empty).
    Failure / not found never counts as read (otherwise the model could still confidently guess amount / method); once ConfirmGate pins it, only the target email remains."""
    if call.get("capability") != MAIL_SOURCE[2] or call.get("status") not in ("succeeded", "ok"):
        return False
    res = call.get("result") if isinstance(call.get("result"), dict) else {}
    got = (res.get("receipt") or {}).get("result") if isinstance(res.get("receipt"), dict) else None
    return isinstance(got, dict) and bool(got.get("messages")) and got.get("found") is not False


def domains_for(question: str, *, school: bool = False, category: str = "") -> list[Domain]:
    """Question / thread-root notification category -> domains to check. School only via the school flag (bot decides) or school notifications;
    other domains when the question (not the whole context) matches their keywords, or the root notification category is registered there."""
    q = (question or "").lower()
    out = []
    for d in load_domains():
        hit = (category and category in d.categories) or (d.id == "school" and school) or \
            (d.id != "school" and any(k.lower() in q for k in d.keywords))
        if hit:
            out.append(d)
    return out


def _tool(cap: str) -> str:
    return cap.replace(".", "__")


def missing(question: str, calls: list[dict], *, school: bool, pre_covered=(), mail: bool = False,
            category: str = "", files: tuple[str, ...] | None = None) -> list[str]:
    """-> what's still missing (plain Chinese, for the bounce prompt and logs); empty = exhausted.
    Domains (`domains_for`): need=all requires every source called (school also needs English originals + two phrasings); need=any at least one.
    No domain recognized: only requires at least one tool called. pre_covered: source keys the bot already checked for the model (e.g. prefetched school cache).
    mail=True: thread root is a Gmail notification, so the email (gmail.read_thread) must have been read.
    files: when the model has a file-reading tool = the root notification's evidence files (none = ()); None = no file tool. Successfully reading the
    **matching** file counts for the domain: the domain's registered files, or (for category-resolved domains) the notification evidence files;
    other allowlisted files don't count."""
    ran = [c for c in calls if _ran(c)]
    caps = {c.get("capability") for c in ran}
    # need=any domains count only **successful** reads (otherwise a failed invest.trades call would count as checked and skip the bounce);
    # school need=all keeps "success or failure both count as tried"
    got = {c.get("capability") for c in ran if c.get("status") in ("succeeded", "ok")}
    head = [f"{MAIL_SOURCE[1]}({_tool(MAIL_SOURCE[2])})"] \
        if mail and MAIL_SOURCE[2] not in caps and MAIL_SOURCE[0] not in pre_covered else []
    doms = domains_for(question, school=school, category=category)
    if not doms:
        return head or ([] if ran else ["一个工具都没调过"])
    read = _files_read(ran) if files is not None else []
    out = list(head)
    for d in doms:
        if d.need == "all":
            out += [f"{name}({_tool(cap)})" for key, name, cap in d.sources if cap not in caps and key not in pre_covered]
            if d.english:
                out += _query_gaps(question, ran, d.caps)
        elif not (got & set(d.caps)) and not any(k in pre_covered for k, _, _ in d.sources) \
                and not any(_under(p, d.files) or (category in d.categories and _under(p, files or ())) for p in read):
            tools = " / ".join(_tool(c) for c in d.caps)
            out.append(f"{d.name}的数据({tools}{' 至少调一个' if len(d.caps) > 1 else ''},先查再答)")
    return list(dict.fromkeys(out))


def _files_read(ran: list[dict]) -> list[str]:
    """Paths successfully read (read_evidence_file path arg, ~ expanded)."""
    out = []
    for c in ran:
        if c.get("capability") != FILE_TOOL or c.get("status") != "ok":
            continue
        try:
            a = json.loads(c.get("args") or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(a, dict) and a.get("path"):
            out.append(os.path.normpath(os.path.expanduser(str(a["path"]))))
    return out


def _under(path: str, roots) -> bool:
    for r in roots:
        r = os.path.normpath(os.path.expanduser(r))
        if path == r or path.startswith(r.rstrip("/") + "/"):
            return True
    return False


def _query_gaps(question: str, ran: list[dict], search_caps) -> list[str]:
    out = []
    qs = {_query(c).lower() for c in ran if c.get("capability") in search_caps} - {""}
    if _ZH.search(question or "") and not any(_EN.search(q) for q in qs):
        out.append("用英文原词搜(学校内容多为英文)")
    if len(qs) < 2:
        out.append("换至少两种关键词 / 同义词再搜")
    return out


_TOOL_RE = re.compile(r"\b([a-z][a-z0-9]*__[a-z0-9_]+)\b")


def tools_to_add(gaps: list[str]) -> list[str]:
    """Tools (capability ids) to add on bounce: toolpick may not have picked them, and the model can't call them otherwise. Taken from tool names in the gap text."""
    out: list[str] = []
    for g in gaps:
        for t in _TOOL_RE.findall(g):
            cap = t.replace("__", ".", 1)
            if cap not in out:
                out.append(cap)
    return out


def seed_caps(question: str, *, school: bool = False, category: str = "") -> tuple[str, ...]:
    """Capabilities code always runs in escalation round 1: all sources of the resolved domains (school = the three search sources; calendar not seeded).
    No domain recognized = () (never search Klasso with an arbitrary question -- "which card was charged" would otherwise open Klasso)."""
    out: list[str] = []
    for d in domains_for(question, school=school, category=category):
        out += [c for c in (SEARCH_CAPS if d.id == "school" else d.caps) if c not in out]
    return tuple(out)


def category_caps(category: str) -> tuple[str, ...]:
    """Root notification category -> all source capabilities of that domain (preselected into the tool list by the bot, even if toolpick keywords miss)."""
    out: list[str] = []
    for d in domains_for("", category=category) if category else ():
        out += [c for c in d.caps if c not in out]
    return tuple(out)


def domain_files(question: str, *, school: bool = False, category: str = "") -> tuple[str, ...]:
    """Data files registered for the question's domains (data only in files with no capability, e.g. the router device-name table)."""
    out: list[str] = []
    for d in domains_for(question, school=school, category=category):
        out += [f for f in d.files if f not in out]
    return tuple(out)


def source_name(cap: str) -> str:
    """Capability -> plain source name (as registered in config; unregistered = capability id)."""
    for d in load_domains():
        for _, name, c in d.sources:
            if c == cap:
                return name
    return MAIL_SOURCE[1] if cap == MAIL_SOURCE[2] else cap


def suggest_keywords(question: str) -> list[str]:
    """English words already in the question + English phrasing from KEYWORDS matches (deduped, at most 8)."""
    out: list[str] = []
    for w in re.findall(r"[A-Za-z][A-Za-z .'-]*[A-Za-z]", question or ""):
        if len(w) >= 3 and w not in out:
            out.append(w)
    for zh, en in KEYWORDS:
        if any(z in (question or "") for z in zh):
            out += [e for e in en if e not in out]
    return out[:8]


def date_line(now: datetime) -> str:
    """"Today / tomorrow" computed by code (household time zone) for the model, so it can't be off by a day. Output is a Chinese prompt line."""
    def d(n: int) -> str:
        x = now + timedelta(days=n)
        return f"{x:%Y-%m-%d} 星期{WEEKDAYS[x.weekday()]}"
    return f"日期对照(家庭时区):昨天 {d(-1)};今天 {d(0)};明天 {d(1)};后天 {d(2)}。问句里的「今天 / 明天」按这张表换算。"


REASONING = ("带推理作答:先引老师 / 学校原话(带来源 + 日期,如「据 11-09 Klasso Ms. Morgan:…」),再说这句话意味着什么"
             "(invited / encouraged / welcome / optional = 鼓励、自愿,不强制;must / required / mandatory / please make sure = 要求)。")


#: Reasoning requirement for non-school domains: the data is in Gideon's own tools; never push back to the asker
REASONING_ANY = ("带推理作答:先引工具真读到的原文 / 数值(带来源 + 时间,如「据 HA sensor.tesla_battery_level 18:15:80%」),"
                 "再说这意味着什么;数据都在 Gideon 的工具里,⛔ 不许向家长要材料 / 截图 / 原文。")


def retry_text(question: str, gaps: list[str]) -> str:
    school = any(_tool(cap) in g for g in gaps for _, _, cap in SCHOOL_SOURCES) or any("英文" in g for g in gaps)
    kw = suggest_keywords(question) if school else []
    mail = ("原邮件就在 Gmail 里:按话题上下文给的 Message-ID 调 gmail__read_thread(message_id=…)读原文(金额 / 扣款方式 / 时间都在里面),"
            "⛔ 不许向家长要发件人 / 邮箱 / 转发邮件,⛔ 不许说「没存到」。") if any(g.startswith(MAIL_SOURCE[1]) for g in gaps) else ""
    return (mail + "你的回答说不确定" + (" / 要去问学校" if school else " / 要材料") + ",但还没查全:" + ";".join(gaps) + "。"
            + ("⛔ 不许只回「不确定 / 去问学校」。" if school else "⛔ 不许只回「不确定」。")
            + "先用工具把这些查了" + (f"(关键词试试:{' / '.join(kw)},再加问句里活动的英文名)" if kw else "") + ";"
            + (REASONING if school else REASONING_ANY) + "都查过仍有拿不准的点,就说清楚哪一点查不到,同时给出最可能的答案和理由。")


def mail_retry_text(question: str) -> str:
    """Bounce prompt when answering confidently without reading the email (`mail_unread`): doesn't say "you said unsure" (it didn't); just demands reading the email first."""
    return ("这个话题的根是一封 Gmail 通知,问的是金额 / 扣款方式 / 卡 / 时间这类原邮件里的事实,你还没读原邮件就作答了。"
            "先按话题上下文给的 Message-ID 调 gmail__read_thread(message_id=…)读原文,再按原文回答;"
            "扣款方式照原文说(PAD = 银行账户直接扣,⛔ 说成卡),⛔ 凭通知摘要猜。问句:" + (question or "")[:200])


def searched_summary(calls: list[dict]) -> str:
    """What was actually checked this turn (plain Chinese), so the final fallback can honestly say "I checked …"."""
    names = {cap: name for d in reversed(load_domains()) for _, name, cap in d.sources}      # first registered name wins for a capability
    names[MAIL_SOURCE[2]] = MAIL_SOURCE[1]
    seen: list[str] = []
    for c in calls:
        label = names.get(str(c.get("capability") or ""))
        if not label or not _ran(c):
            continue
        q = _query(c)
        item = f"{label}「{q}」" if q else label
        if item not in seen:
            seen.append(item)
    return "、".join(seen)
