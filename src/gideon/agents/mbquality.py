# -*- coding: utf-8 -*-
"""Mistake-book quality criteria (guide docs/design/mistakebook.md): what may enter training, how corrections are recorded, how to retract when later overturned.

`samples.jsonl` is append-only; state changes (confirm / retract / exclude / audited) go to `events.jsonl`, folded on read; samples are never deleted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .. import plainout
from . import mbmask as MK
from . import mistakebook as MB

# ---------------------------------------------------------------- buckets (stats report them separately)

TRAINABLE = "trainable"
PENDING = "pending"
INFRA = "infra"
FORMAT = "format_only"
EXCLUDED = "excluded"
GOOD = "good"
GOOD_UNCHECKED = "good_unchecked"
BUCKET_LABELS = {
    TRAINABLE: "trainable mistakes", PENDING: "pending (missing question / wrong answer / confirmed right answer)", INFRA: "only local model queue or timeout (not a wrong answer)",
    FORMAT: "layout / wording only", EXCLUDED: "excluded (old template / incomplete / code problem / overturned good example)", GOOD: "good examples (passed the gate and audited)",
    GOOD_UNCHECKED: "good examples awaiting audit",
}
CONFIRMERS = ("owner", "doctor", "cloud_review", "readback")
MAX_GOOD_RATE = 0.20                      # good examples are at most this share of the training export; the excess is not exported

#: Alex approves the previous answer (the whole message means that; 「好」「做」 and the like don't count). Chinese by design: parsed from messages.
APPROVE_RE = re.compile(r"\s*(?:(?:好的?|嗯|对)[,,]?\s*)?(?:对了|对的|没错|这次对了|这下对了|答对了|正确|就是这样|就是这个|这样就对了)"
                        r"[\s。.!!~👍👌]*")

_LATEST_RE = re.compile(r"【([^】\n]{1,30}?)\s?的最新一句】[ \t]*\n?")
_RECENT_RE = re.compile(r"【最近发言】[ \t]*\n")
_TAIL_RE = re.compile(r"\n\n【[^】\n]+】")
_HOLE_RE = re.compile(r"(?:在|见)[ \t]+[;；]|（\s*）|\(\s+\)|「\s*」|<REDACTED_FALLBACK>")
_CUT_RE = re.compile(r"(?:[,，、:：;；(（「『\[]|…|\.\.\.)\s*$")
_PH_RE = re.compile(r"<[A-Z_]+(?:_\d+)?>")


#: asking someone to type a confirmation (forms outside the button-card rule: 「请回复『可以』」)
_TYPE_TO_CONFIRM_RE = re.compile(r"(?:请|你|麻烦)?回(?:复|我)?(?:一[下句声个])?\s*[「『“‘]\s*[^」』”’\n]{1,8}\s*[」』”’]"
                                 r"|(?:请|麻烦你?)回(?:复|我)?\s*(?:同意|确认|可以|好的?|发|做|OK|yes)(?![\u4e00-\u9fffA-Za-z])", re.I)


def content_sig(text: str, *, keep_ph: bool = False) -> str:
    """Content only: strip formatting marks, placeholders, three-part labels, punctuation and whitespace. Same signature = only layout changed.

    `keep_ph`: keep placeholder numbers when comparing wrong and right within one record (a different person is different content); across records numbering doesn't match, drop them."""
    s = str(text or "")
    s = _PH_RE.sub(lambda m: m.group(0).strip("<>").replace("_", "0") if keep_ph else "", s)
    s = re.sub(r"(?m)^\s*[#>\-*•\d.、)]*\s*[【\[]?(?:结论|发生了什么|要你做什么|细节|详情)[】\]]?\s*[:：]?", "", s)
    s = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)                   # drop thousands separators; decimal point and minus are content ($10.00 ≠ $1,000)
    return re.sub(r"(?!(?<=\d)[./:\-–—~～]\d)(?!-\d)(?![%$¥€£])[\W_]", "", s).lower()


def is_dialogue(source: str) -> bool:
    """Conversation shown to people (the "no three-part template" rule applies); push rewrites / background task output don't count."""
    return str(source or "").startswith(("feishu", "gateway", "cli", "main", "doctor", "high:sysbot"))


def rule_problem(answer: str, source: str) -> str:
    """Whether this answer may serve as a "correct demonstration": current reply rules + completeness. Pass → ""."""
    from ..gateway.agent import leaks_tool_call
    t = str(answer or "").strip()
    if not t:
        return "no answer"
    if plainout.APPROVAL_RE.search(t) or _TYPE_TO_CONFIRM_RE.search(t):
        return "asks the user to type a confirmation (confirmation goes through button cards only)"
    if leaks_tool_call(t):
        return "contains tool call traces"
    if t.count("```") % 2 or _CUT_RE.search(t) or (is_dialogue(source) and _HOLE_RE.search(t)):
        return "incomplete / truncated after rewrite"
    if is_dialogue(source) and any(plainout.HEAD_RE.match(ln) for ln in t.splitlines()):
        return "old three-part template"
    return ""


def good_problem(answer: str, source: str) -> str:
    """One more for good examples: answers that didn't find out / ask the user for material don't demonstrate."""
    bad = rule_problem(answer, source)
    if bad or not is_dialogue(source):
        return bad
    from ..gateway.exhaust import is_unsure
    return "the answer itself did not find out" if is_unsure(str(answer)) else ""


# ---------------------------------------------------------------- split a record into original question / wrong answer / right answer

def parse_prompt_ctx(text: str) -> tuple[list[tuple[str, str]], str] | None:
    """The whole prompt the bot assembled → ([(user|bot, text)…], latest message); not in this format → None."""
    s = str(text or "")
    m = _LATEST_RE.search(s)
    if not m:
        return None
    speaker = m.group(1).strip()
    latest = _TAIL_RE.split(s[m.end():])[0].strip()
    turns: list[tuple[str, str]] = []
    r = _RECENT_RE.search(s, 0, m.start())
    body = s[r.end():m.start()] if r else ""
    if not r:
        k = s.rfind("【话题上下文】", 0, m.start())
        body = s[k + len("【话题上下文】"):m.start()] if k >= 0 else ""
    head = re.compile(rf"(?m)^(Gideon|{re.escape(speaker)}|话题中的其他成员)(?: \[[^\]\n]*\])?: ")
    seg = _TAIL_RE.split(body.strip("\n"))[0]
    marks = list(head.finditer(seg))
    for i, mk in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(seg)
        said = seg[mk.end():end].strip()
        if said:
            turns.append(("bot" if mk.group(1) == "Gideon" else "user", said))
    return turns, latest


def split_exchange(turns: Sequence[tuple[str, str]]) -> tuple[str, str]:
    """Earlier messages in the topic → (original question, corrected wrong answer). Wrong = the last bot reply; if nobody spoke before it (the topic root is a notification,
    not a model answer) → empty. Original question = what people said before the wrong answer."""
    idx = next((i for i in range(len(turns) - 1, -1, -1) if turns[i][0] == "bot"), -1)
    if idx < 0:
        return "", ""
    asked = "\n".join(t for who, t in turns[:idx] if who == "user")
    return (asked, turns[idx][1]) if asked else ("", "")


def derive(row: Mapping[str, Any]) -> dict:
    """One sample → {question, wrong, right, confirmed_by}. Fields missing in old records are split out of the stored prompt."""
    signal, source = str(row.get("signal") or ""), str(row.get("source") or "")
    users = [str(m.get("content") or "") for m in row.get("messages") or () if m.get("role") == "user"]
    first = users[0] if users else ""
    ctx = parse_prompt_ctx(first)
    question = str(row.get("question") or "")
    wrong = str(row.get("qwen_output") or "")
    right = str(row.get("final_answer") or "")
    by = str(row.get("answer_by") or "")
    if ctx:
        turns, latest = ctx
        if signal == MB.SIGNAL_PUSHBACK:
            asked, bad = split_exchange(turns)
            question = question or asked or latest
            wrong = wrong or ("" if "question" in row else bad)     # empty wrong in a new record = judged then that there was no model wrong answer
        question = question or "\n".join([*(t for who, t in turns if who == "user"), latest])
    elif signal == MB.SIGNAL_DRAFT_EDITED and users:
        question = question or f"原稿:{wrong}\n修改要求:{users[-1]}"   # Chinese by design: training data text
    elif signal != MB.SIGNAL_PUSHBACK:
        question = question or first
    if signal == MB.SIGNAL_FEISHU_FLAG and not by and right == str(row.get("reason") or ""):
        right = ""                                                  # old mislabeled records put "why it is wrong" in the right-answer field
    if not by:
        if signal in (MB.SIGNAL_HIGH_REVISE, MB.SIGNAL_BLIND_AUDIT):
            by = "cloud_review"
        elif signal == MB.SIGNAL_EXIT_GATE and source.startswith(("ladder", "muse-popup")):
            by = "readback"
    return {"question": question.strip(), "wrong": wrong.strip(), "right": right.strip(), "confirmed_by": by}


# ---------------------------------------------------------------- event ledger

def events_path(path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> Path:
    return MB.store_path(path, env=env).parent / "events.jsonl"


def load_events(path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> list[dict]:
    p = events_path(path, env=env)
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8", errors="replace").split("\n"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("op") and isinstance(e.get("ids"), list):
            out.append(e)
    return out


def add_event(op: str, ids: Iterable[str], *, path=None, env=None, now: float | None = None, **kw: Any) -> list[str]:
    """op: confirm(by) / void (earlier candidates and good examples void) / reject (candidate failed review) / exclude(reason) / audit_ok."""
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return []
    ts = int(time.time() if now is None else now)
    row = {"ts": ts, "at": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "op": op, "ids": ids, **kw}
    if kw.get("reason"):
        row["reason"] = MB.redact_text(str(kw["reason"]))         # redact the reason only: digits in sample ids must not be mistaken for phone numbers
    MB._append_line(events_path(path, env=env), row)
    return ids


def views(path: Path | str | None = None, *, env: Mapping[str, str] | None = None,
          rows: Sequence[Mapping[str, Any]] | None = None) -> list[dict]:
    """Samples + ledger → current state (each with question / wrong / right / confirmed_by / voided / excluded / audit_ok)."""
    rows = MB.load_samples(path, env=env) if rows is None else rows
    out = {str(r.get("id")): {**r, **derive(r), "voided": "", "excluded": "", "audit_ok": False} for r in rows}
    for e in load_events(path, env=env):
        for i in e["ids"]:
            v = out.get(str(i))
            if v is None:
                continue
            op = e["op"]
            if op == "confirm":
                if e.get("by") != "owner" and (v["voided"] or v["confirmed_by"] == "owner"):
                    continue                                        # a late review never revives a corrected one nor overrides what he approved
                v["confirmed_by"], v["voided"] = str(e.get("by") or ""), ""
            elif op == "void":
                v["voided"], v["confirmed_by"], v["audit_ok"] = str(e.get("reason") or "corrected later"), "", False
            elif op == "reject":
                if v["confirmed_by"] == "owner":                    # he approved it during review: he wins
                    continue
                v["voided"], v["confirmed_by"], v["rejected"] = str(e.get("reason") or "failed review"), "", True
            elif op == "exclude":
                v["excluded"] = str(e.get("reason") or "excluded")
            elif op == "audit_ok":
                v["audit_ok"] = True
    return list(out.values())


def classify(v: Mapping[str, Any]) -> tuple[str, str]:
    """→ (bucket, note). Trainable = original question + original wrong answer + confirmed right answer, all three present, really different, right answer passing current rules."""
    signal, source = v.get("signal"), str(v.get("source") or "")
    if v.get("excluded"):
        return EXCLUDED, v["excluded"]
    if v.get("clipped"):
        return EXCLUDED, "too long, truncated when stored"
    if signal == MB.SIGNAL_POSITIVE:
        if v.get("voided"):
            return EXCLUDED, v["voided"]
        bad = good_problem(v.get("right", ""), source)
        if bad:
            return EXCLUDED, bad
        return (GOOD, "") if v.get("audit_ok") else (GOOD_UNCHECKED, "")
    if signal == MB.SIGNAL_BG_DEGRADED and not v.get("wrong"):
        return INFRA, "local model produced no result"
    if signal == MB.SIGNAL_TOOL_LOOP and v.get("reason") == "deadline" and not v.get("right"):
        return INFRA, "timeout"
    if source == "feishu_bot.plainout":
        return FORMAT, "rewritten by the output format gate"
    if v.get("wrong") and v.get("right") and content_sig(v["wrong"], keep_ph=True) == content_sig(v["right"], keep_ph=True):
        return FORMAT, "same content"
    missing = [name for name, ok in (("original question", v.get("question")), ("wrong answer", v.get("wrong")),
                                     ("confirmed right answer", v.get("right") and v.get("confirmed_by") in CONFIRMERS
                                      and not v.get("voided"))) if not ok]
    if missing:
        return PENDING, "missing " + ", ".join(missing)
    bad = rule_problem(v["right"], source)
    return (EXCLUDED, bad) if bad else (TRAINABLE, "")


def bucket_counts(vs: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    out = dict.fromkeys(BUCKET_LABELS, 0)
    for v in vs:
        out[classify(v)[0]] += 1
    return out


def confirmed_mistakes(path: Path | str | None = None, *, env=None) -> list[dict]:
    """Confirmed mistakes (shared by the training export and the answer eval set; don't store another copy)."""
    return [v for v in views(path, env=env) if classify(v)[0] == TRAINABLE]


# ---------------------------------------------------------------- correct / retract / approve

def safely(fn: Callable, *a: Any, **kw: Any) -> Any:
    """Side call: whatever goes wrong in the mistake book never takes down the live conversation / an executed write."""
    try:
        return fn(*a, **kw)
    except Exception as e:  # deliberate broad catch — side path
        print(f"mistakebook: {getattr(fn, '__name__', 'call')} failed {type(e).__name__}", file=sys.stderr)
        return None


def related_ids(rows: Sequence[Mapping[str, Any]], *, thread: str = "", mids: Iterable[str] = (),
                answers: Iterable[str] = ()) -> list[str]:
    """Samples of the same topic: topic key or message id match; a good example whose answer was said in this topic counts too (it has no topic key)."""
    mids = {m for m in mids if m and not str(m).startswith("<")}      # a redacted placeholder matches anything, never match with it
    thread = "" if str(thread).startswith("<") else thread
    sigs = {s for s in map(content_sig, answers) if len(s) >= 12}
    out = []
    for r in rows:
        meta = r.get("meta") or {}
        if ((thread and meta.get("thread") == thread) or meta.get("message_id") in mids
                or (r.get("signal") == MB.SIGNAL_POSITIVE and not meta.get("thread")       # the same sentence in another topic is not retracted
                    and content_sig(r.get("final_answer", "")) in sigs)):
            out.append(str(r.get("id")))
    return out


def record_correction(*, thread: str, mid: str, history: Sequence[Mapping[str, Any]], pushback: str, candidate: str,
                      prompt_ctx: str = "", why: str = "pushback", source: str = "feishu_bot.escalate",
                      calls: Sequence[Any] = (), reply_mid: str = "", aimed: str = "", path=None, env=None,
                      now: float | None = None) -> dict | None:
    """Alex corrected the previous answer: record it as wrong (with the original question), the new answer is only a candidate; void the candidates and good examples collected earlier in this topic.
    history = messages in the topic before this one (`id`/`from_bot`/`text`, by time); split from prompt_ctx if unreadable."""
    if not MB.enabled(env):
        return None
    hit = next((i for i, m in enumerate(history) if aimed and m.get("id") == aimed and m.get("from_bot")), None)
    said = history if hit is None else history[:hit + 1]           # whichever reply he pointed at is the wrong one
    turns = [("bot" if m.get("from_bot") else "user", str(m.get("text") or "")) for m in said if str(m.get("text") or "").strip()]
    if aimed and not any(m.get("id") == aimed for m in history):
        turns = []                                  # the one he pointed at is unreadable: don't substitute the latest, leave wrong empty
    elif not turns and (ctx := parse_prompt_ctx(prompt_ctx)):
        turns = ctx[0]
    asked, wrong = split_exchange(turns)
    before = MB.load_samples(path, env=env)
    rec = MB.record_sample(
        signal=MB.SIGNAL_PUSHBACK, source=source, messages=[{"role": "user", "content": prompt_ctx or pushback}],
        tool_results=calls, question=asked or pushback, qwen_output=wrong, final_answer=candidate,
        reason=f"owner_escalate:{why}",
        meta={"thread": thread, "message_id": mid, "reply_mid": reply_mid, "escalate_why": why, "pushback": pushback},
        path=path, env=env, now=now)
    if rec is None:
        return None
    lost = bool(aimed) and not any(m.get("id") == aimed for m in history)      # unknown which one was corrected: don't retract the whole topic
    old = [] if lost else related_ids(before, thread=thread, mids=[mid, *(m.get("id") for m in history)],
                      answers=[t for who, t in turns if who == "bot"])
    add_event("void", [i for i in old if i != rec["id"]], path=path, env=env, now=now, reason="corrected again later in the same topic")
    if why == "after-gap":
        add_event("exclude", [rec["id"]], path=path, env=env, now=now, reason="capability gap, not a wrong model answer")
    return rec


def confirm_reply(*, thread: str, mid: str, text: str, history: Sequence[Mapping[str, Any]], aimed: str = "",
                  path=None, env=None, now: float | None = None) -> list[str]:
    """Alex approves in the topic (「对了」) → the adjacent candidate becomes the right answer. The approval must be for it: he said nothing else after the correction,
    and the reply he points at (`aimed`) or the last bot message in the topic is exactly that candidate."""
    if not thread or not APPROVE_RE.fullmatch(str(text or "")):
        return []
    ids = [m.get("id") for m in history]
    hits = []
    for v in views(path, env=env):
        meta = v.get("meta") or {}
        pushed, reply = meta.get("message_id"), meta.get("reply_mid")
        if (v["signal"] != MB.SIGNAL_PUSHBACK or meta.get("thread") != thread or not reply or pushed not in ids
                or not v["right"] or (v["voided"] and not v.get("rejected")) or v["confirmed_by"] == "owner"):
            continue
        tail = history[ids.index(pushed) + 1:]
        bots = [m.get("id") for m in tail if m.get("from_bot")]
        if any(not m.get("from_bot") and m.get("id") != mid for m in tail) or not bots or (aimed or bots[-1]) != reply:
            continue
        hits.append(v["id"])
    return add_event("confirm", hits, path=path, env=env, now=now, by="owner")


def confirm_sent(body: str, *, src: str, path=None, env=None, now: float | None = None) -> list[str]:
    """He tapped confirm on a revised draft and it was sent = approves the new draft. `src` = the message that produced this confirm card: only that one, never match the whole store by text."""
    sig = content_sig(MB.redact_text(body))
    if not src or not sig:
        return []
    hits = [v["id"] for v in views(path, env=env)
            if v["signal"] == MB.SIGNAL_DRAFT_EDITED and (v.get("meta") or {}).get("message_id") == src
            and not v["voided"] and not v["confirmed_by"] and content_sig(v["right"]) == sig]
    return add_event("confirm", hits, path=path, env=env, now=now, by="owner")


def sync_doctor(cases: Mapping[str, Mapping[str, Any]], *, path=None, env=None, now: float | None = None) -> dict[str, int]:
    """gideon-doctor case closing: it judges "the later one already answered right" → that candidate becomes the right answer; root cause a code / capability bug → not a wrong model answer, exclude."""
    vs = views(path, env=env)
    ok: list[str] = []
    code: list[str] = []
    for c in (cases or {}).values():
        res = c.get("result") or {}
        if c.get("status") != "filed" or not c.get("mid"):
            continue
        for v in vs:
            if v["signal"] == MB.SIGNAL_POSITIVE or (v.get("meta") or {}).get("message_id") != c["mid"]:
                continue
            if res.get("cause") == "capability_bug":
                if not v["excluded"]:
                    code.append(v["id"])
            elif res.get("reply_ok") and v["right"] and not v["voided"] and not v["confirmed_by"]:
                ok.append(v["id"])
    return {"confirmed": len(add_event("confirm", ok, path=path, env=env, now=now, by="doctor")),
            "excluded": len(add_event("exclude", code, path=path, env=env, now=now, reason="code / capability problem, not a wrong model answer"))}


# ---------------------------------------------------------------- record one from the main session

def record_manual(*, question: str, wrong: str, why: str, right: str = "", cause: str = "model", confirmed_by: str = "",
                  thread: str = "", message_id: str = "", path=None, env=None, now: float | None = None) -> dict:
    """Alex points out a wrong model answer in the main session: original question + wrong answer + why + right answer recorded at once (redacted before writing)."""
    if cause != "model":
        raise ValueError("the mistake book only takes wrong model answers; file code rule / capability problems as backlog items instead")
    lack = [n for n, x in (("original question", question), ("wrong answer", wrong), ("why it is wrong", why)) if not str(x or "").strip()]
    if lack:
        raise ValueError("missing " + ", ".join(lack))
    if confirmed_by and (confirmed_by not in CONFIRMERS or not str(right or "").strip()):
        raise ValueError(f"the confirmation source must be one of {'/'.join(CONFIRMERS)}, and the right answer must be given too")
    old = related_ids(MB.load_samples(path, env=env), thread=thread, mids=[message_id], answers=[MB.redact_text(wrong)])
    rec = MB.record_sample(
        signal=MB.SIGNAL_MANUAL, source="main", messages=[{"role": "user", "content": question}], question=question,
        qwen_output=wrong, final_answer=right, answer_by=confirmed_by, reason=why,
        meta={"thread": thread, "message_id": message_id}, path=path, env=env, now=now)
    if rec is None:
        raise ValueError("the mistake book is off, not recorded")
    add_event("void", [i for i in old if i != rec["id"]], path=path, env=env, now=now, reason="corrected again later in the same topic")
    return rec


# ---------------------------------------------------------------- training export

# Chinese by design: prompt run by the local model over the family's Chinese conversations.
NER_PROMPT = """下面是一段私人管家的对话数据。列出里面出现的**真实人名**(老师、朋友、对方联系人等任何具体的人,中英文都要),
以及具体的学校名、班级名。占位符(如 <PERSON_1>)、品牌 / 商家 / 产品 / 机器名不算。只输出 JSON:{{"names": ["原文里逐字出现的写法"]}},没有就给空数组。
【数据】
{text}
"""


def local_names(text: str, run_agent_fn: Callable | None = None) -> list[str] | None:
    """Local model double-check for missed person names: the local model at home only, never the cloud (chain is qwen only, no consults). Cannot run → None (not "none found")."""
    from .base import AgentTask
    from .runner import run_agent
    found: list[str] = []
    for i in range(0, len(text), 5000):
        task = AgentTask(name="mistakebook-ner", prompt=NER_PROMPT.format(text=text[i:i + 5200]), expect="json",
                         required_keys=("names",), tools="none", priority="background", consults=0)
        res = (run_agent_fn or run_agent)(task, chain=("qwen",))
        names = res.data.get("names") if res.ok and isinstance(res.data, dict) else None
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):      # bad format ≠ no names
            return None
        bare = _PH_RE.sub(" ", text)
        for n in names:                                 # collect spellings as in the source even if copied with different spacing / case
            words = n.split()
            if words:
                found += re.findall(r"\s*".join(map(re.escape, words)), bare, re.I)       # collect every spelling, not just the first
    return list(dict.fromkeys(found))


def privacy_problems(items: Sequence[Mapping[str, Any]], *, ner: Callable[[str], list[str] | None], path=None,
                     env=None) -> list[dict]:
    """Re-check the whole export: code rules + local model. → [{id, kinds}] (without original values); newly found names go to the list, to be scrubbed and exported again."""
    names_file = MB.names_path(path, env=env)
    known, ignore = MK.load_names(names_file), set(MK.load_names(names_file.with_name("names-ignore.json")))
    family = MB._load_dynamic_pii()[0]
    out, learned = [], []
    for it in items:
        text = "\n".join([*(str(m.get("content") or "") for m in it.get("messages") or ()), str(it.get("rejected") or "")])
        kinds = [*MB.leak_categories(text), *MK.residue(text, known=known, family=family, ignore=ignore)]
        extra = ner(text)
        if extra is None:
            kinds.append("unchecked(local model unavailable)")
        else:
            extra = [n for n in extra if n not in ignore and not MK.is_common(n)]      # ones too long for the list still count as residue
            if extra:
                kinds.append("person(found by local model)")
                learned += extra
        if kinds:
            out.append({"id": it.get("id"), "kinds": list(dict.fromkeys(kinds))})
    MK.save_names(names_file, learned)
    return out


def _pick(vs: Sequence[Mapping[str, Any]]) -> list[dict]:
    seen: set = set()
    out = []
    for v in sorted(vs, key=lambda v: hashlib.sha256(str(v["id"]).encode()).hexdigest()):
        key = tuple(content_sig(v[k], keep_ph=True) for k in ("question", "wrong", "right"))
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def export_items(vs: Sequence[Mapping[str, Any]]) -> list[dict]:
    """All trainable mistakes (deduplicated); good examples at most twenty percent of the total."""
    mistakes = _pick([v for v in vs if classify(v)[0] == TRAINABLE])
    goods = _pick([v for v in vs if classify(v)[0] == GOOD])[:int(len(mistakes) * MAX_GOOD_RATE / (1 - MAX_GOOD_RATE))]
    return [{"id": v["id"], "kind": kind,
             "messages": [{"role": "user", "content": v["question"]}, {"role": "assistant", "content": v["right"]}],
             **({"rejected": v["wrong"]} if kind == "mistake" else {})}
            for kind, group in (("mistake", mistakes), ("good", goods)) for v in group]


def export(out: Path, *, path=None, env=None, ner: Callable[[str], list[str] | None] | None = None) -> dict:
    store = MB.store_path(path, env=env)
    target = Path(out).resolve()
    dirs = {store.parent.resolve(), store.resolve().parent}                 # sample file may be a symlink: count both
    if target.parent in dirs or any(d / "backup" in target.parents for d in dirs):      # holds samples, ledger, name list, lock files
        raise ValueError("--out points at the mistake book's own files, choose another path")
    items = export_items(views(path, env=env))
    n_good = sum(i["kind"] == "good" for i in items)
    report = {"ok": False, "mistakes": len(items) - n_good, "goods": n_good, "problems": [], "out": str(out)}
    if not items:
        return {**report, "why": "no trainable mistakes"}
    bad = privacy_problems(items, ner=ner or local_names, path=path, env=env)
    if bad:
        return {**report, "problems": bad, "why": f"{len(bad)} entries still have private data, not exported; run mistakebook reclassify --apply and export again"}
    still = {i["id"] for i in export_items(views(path, env=env))}       # the check takes a while: don't write ones retracted / excluded meanwhile
    items = [i for i in items if i["id"] in still]
    n_good = sum(i["kind"] == "good" for i in items)
    report.update(mistakes=len(items) - n_good, goods=n_good)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")           # swap in a new file: always 0600, no half-written file
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for it in items:
            fh.write(json.dumps(it, ensure_ascii=False) + "\n")
    os.replace(tmp, out)
    return {**report, "ok": True}


# ---------------------------------------------------------------- clean up existing data (back up first, never delete)

def _old_voids(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Replay by time: each correction in a topic voids the samples collected in that topic before it (including a corrected sentence once kept as a good example)."""
    out: list[str] = []
    for i, r in enumerate(rows):
        meta = r.get("meta") or {}
        if r.get("signal") not in (MB.SIGNAL_PUSHBACK, MB.SIGNAL_FEISHU_FLAG, MB.SIGNAL_MANUAL):
            continue
        wrong = derive(r)["wrong"]
        if r.get("signal") == MB.SIGNAL_FEISHU_FLAG and "question" in r and not wrong:
            continue                                      # online it couldn't tell which one: replay doesn't retract the whole topic either
        earlier = rows[:i]                                # append order is time order; two corrections in the same second don't void each other
        out += related_ids(earlier, thread=meta.get("thread") or "", mids=[meta.get("message_id")], answers=[wrong])
    return out


def reclassify(*, apply: bool = False, path=None, env=None, now: float | None = None,
               cases: Mapping[str, Mapping[str, Any]] | None = None) -> dict:
    """Clean up existing data: back up → re-redact by current rules (ids unchanged) → replay topic correction chains → merge doctor case closings → report bucket counts."""
    before = bucket_counts(views(path, env=env))
    rows = MB.load_samples(path, env=env)
    report: dict[str, Any] = {"total": len(rows), "applied": apply, "before": before}
    if not apply:
        return {**report, "after": before}
    report["backup"], report["redacted"] = MB.rewrite_redacted(path, env=env, now=now)
    rows = MB.load_samples(path, env=env)
    done = {i for e in load_events(path, env=env) if e["op"] == "void" for i in e["ids"]}
    report["voided"] = len(add_event("void", [i for i in _old_voids(rows) if i not in done], path=path, env=env, now=now,
                                     reason="corrected again later in the same topic"))
    if cases:
        report["doctor"] = sync_doctor(cases, path=path, env=env, now=now)
    return {**report, "after": bucket_counts(views(path, env=env))}
