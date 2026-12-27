# -*- coding: utf-8 -*-
"""Check of "I'll do it later" promises in replies (doc: docs/design/writeretry.md, no empty promises).

Why: after a data-source timeout the bot could promise to create the calendar entry later, with nothing in the system
that would do it. The criteria live in code (⛔ relying on a prompt telling the model not to promise):

- the reply promises that **I will do it later** (稍后 / 等会儿 / 缓过来 / 我会补上 / 不用你再说) and this turn queued no task
  (call result `pending`: a failure before writing is queued and retried at 1/5/10/15/20 minutes, an unreadable read-back is queued for re-check; both answer in the original thread)
  → remove the promise and say honestly 「这次没写上,你可以稍后再叫我一次」;
- this turn did queue a task → the reply carries 「已排队,会在原话题告诉你结果」 (a task backs the promise; even without one, say the result will come back).

Pure functions, no DB or network; the exit is `Turn.say` in `services/feishu_bot/turn.py` (every newly answered reply passes it).
"""
from __future__ import annotations

import re

#: added to the reply when a task was queued (wording from acceptance). Chinese by design: family-facing replies and phrases matched in them.
QUEUED_TEXT = "已排队,会在原话题告诉你结果。"
#: said after removing a "do it later" promise that nothing was queued for (write promise / other)
HONEST_WRITE = "这次没写上,你可以稍后再叫我一次。"
HONEST_OTHER = "这次没办成,你可以稍后再叫我一次。"

#: "do it later" time words (缓过来 / 恢复 = once the other side is back)
TIME = re.compile(r"稍后|稍等|等会儿|等会|等一会儿|等一会|等一下|等下|待会儿|待会|过会儿|过会|一会儿|回头|晚点|缓过来|缓一缓|恢复(?:后|了|正常)|通了(?:之后|就)")
#: after a time word, "I / will / for you" + an action = I will do it ("try again later", asking the user, doesn't count)
ACTION = re.compile(r"(?:我|就|会|给你|帮你|替你|给您|帮您)[^,,。!?!?;;\n]{0,14}?"
                    r"(?:建|写|补|加|发|做|办|查|试|提醒|通知|告诉|处理|重试|跟进|更新|同步|安排|记|改|删|核|确认|回复|联系|重新)")
#: phrases that are empty promises even without a time word
STRONG = re.compile(r"(?:我|会|就|帮你|给你|替你)[^,,。!?!?;;\n]{0,6}?补(?:上|做|建|写|发|办)"
                    r"|不用(?:你)?(?:再)?(?:麻烦)?(?:你)?(?:重复|再说|重说|说一遍|说)")
#: "you / please / suggest" before the time word in the same clause = asking the user to come back, not a promise by Elsa
USER_DIRECTED = re.compile(r"(?:你|您|请|建议|麻烦)[^,,。!?!?;;\n]{0,6}$")
#: the time word's own clause asks the user to come back: don't join the next clause's "I + action"
ASKS_USER = re.compile(r"再(?:来)?(?:问|叫|找|喊|跟|发给)我|你再|你来|请")
#: the reply already says it is queued (don't add it twice)
QUEUED_MARK = re.compile(r"已排队|已经排队|排队重试|已排上队")
WRITE_VERBS = re.compile(r"建|写|补|加|记|删|改|发|安排")

_SENT = re.compile(r"[^。!?!?\n;;]*[。!?!?;;]?\n?|\n")
_CLAUSE = re.compile(r"[^,,、]*[,,、]?")


def _clause_promises(clause: str) -> bool:
    if STRONG.search(clause):
        return True
    for m in TIME.finditer(clause):
        if USER_DIRECTED.search(clause[:m.start()]):
            continue
        tail = clause[m.end():]
        a = ACTION.search(tail)
        if a and "你" not in tail[:a.start()] and "您" not in tail[:a.start()]:
            return True
    return False


def _promise_pos(sentence: str) -> int:
    """Start of the first promising clause in the sentence; -1 if none. A promise may span clauses (「等会儿缓过来,我就建上」): judge the time word's clause together with the next one."""
    clauses = [c for c in _CLAUSE.findall(sentence) if c]
    pos = 0
    for i, c in enumerate(clauses):
        if _clause_promises(c) or (i + 1 < len(clauses) and TIME.search(c) and not ASKS_USER.search(c) and _clause_promises(c + clauses[i + 1])):
            return pos
        pos += len(c)
    return -1


def promise_sentences(text: str) -> list[str]:
    """Promise sentences in the reply (original text)."""
    return [s for s in _SENT.findall(text or "") if s.strip() and _promise_pos(s) >= 0]


def queued_tasks(calls) -> list[str]:
    """Ids (request numbers) of tasks really queued this turn: call result unknown + pending (retry queued after a pre-write failure / re-check queued after an unreadable read-back)."""
    out = []
    for c in calls or ():
        if not isinstance(c, dict):
            continue
        res = c.get("result") if isinstance(c.get("result"), dict) else {}
        if res.get("pending") is True and res.get("status") == "unknown":
            tid = str(c.get("task") or (res.get("receipt") or {}).get("request_id") or c.get("capability") or "queued")
            if tid not in out:
                out.append(tid)
    return out


def _strip(text: str) -> tuple[str, bool]:
    """Remove the promising clause (and later clauses of the sentence); → (what is left, the removed one was a write promise)."""
    kept, wrote = [], False
    for s in _SENT.findall(text):
        pos = _promise_pos(s) if s.strip() else -1
        if pos < 0:
            kept.append(s)
            continue
        wrote = wrote or bool(WRITE_VERBS.search(s[pos:]))
        head = s[:pos].rstrip(",,、 ")
        if head:
            kept.append(head + "。")
    return "".join(kept).strip(), wrote


def guard(text: str, calls=()) -> str:
    """Exit gate: a promise with no queued task behind it → remove it and say so honestly; with a queued task → add 「已排队,会在原话题告诉你结果」. Idempotent."""
    text = text or ""
    tasks = queued_tasks(calls)
    if tasks:
        return text if QUEUED_MARK.search(text) else (text.rstrip() + "\n" + QUEUED_TEXT).strip()
    if not promise_sentences(text):
        return text
    rest, wrote = _strip(text)
    note = HONEST_WRITE if wrote else HONEST_OTHER
    return (rest + "\n" + note).strip() if rest else note
