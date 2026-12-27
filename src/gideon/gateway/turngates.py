# -*- coding: utf-8 -*-
"""Exit gates of one butler conversation turn (graph nodes; formerly the bounce-and-retry chain inside one for loop in `agent.handle`).

One node per gate, returning `{"verdict": ...}`: pass = on to the next / bounce = sent back (`turn.bounce` holds what to say, tool list already extended) /
done = turn ends here (`turn.out` set) / plus run_text (parse the calls in the text) and code (deals code fallback answer).
All criteria are in code, gate order is priority; bounce counts live on `Turn`, the round limit is an edge condition in the graph.
"""
from __future__ import annotations

import json
import logging
import re

from .. import plainout as PO
from ..deals import gate as DG
from . import exhaust as EXH
from . import srcprio as SP
from .toolloop import parse_text_calls
from .tools import cap_id
from .turnstate import Reply
from .turntools import report_gap

log = logging.getLogger("gideon.agent")

LEAK_RE = re.compile(r"<\s*/?\s*(tool_call|function\s*=|function_call|parameter\s*=)|\"tool_calls\"\s*:|<\|?(tool_call|python_tag)", re.I)
# Chinese by design: model prompts and phrases that produce or appear in family replies.
LEAK_RETRY = ("你刚才把工具调用写成了普通文本。要用工具就用正规工具调用;"
              "否则直接用中文白话回答,⛔ 不要出现 <tool_call>、<function= 之类的文本。")
BYPASS_NO_LIVE = "缓存里的答案你说可能不对,但我这次没能实时查到学校门户 / Klasso 来核实,先别以之前的答案为准,你可以稍后再问我一次。"
BYPASS_FORCE = "家长已表示缓存答案不对 / 过时:回答前必须先用 school__exs_search 或 school__klasso_search 实时查(英文关键词),⛔ 不能直接沿用之前的答案。"
NOT_YET = "这个我还不会"                  # fixed phrase in replies; containing it without calling the gap tool → recorded by code (not left to the model)
LINK_SEARCH_CAP = "web.search"         # tool added when bouncing for a missing link
#: tools to add when the deals gate bounces on a tracking intent (create / cancel / list)
TRACK_CAPS = ("deals.track", "deals.untrack", "deals.tracks")


def leaks_tool_call(text: str) -> bool:
    """Reply text contains traces of tool calls (XML <tool_call> / <function= / tool_calls JSON) = the model said the call instead of making it; never send it."""
    return bool(LEAK_RE.search(text or ""))


def gate_leak(state) -> dict:
    """Tool call text as reply: no tools left → parse and execute once; tools available → bounce once; repeat offense → degrade."""
    turn = state["turn"]
    if not leaks_tool_call(turn.reply):
        return {"verdict": "pass"}
    log.warning("tool-call text leaked in reply (round %s): %.200s", turn.rnd, turn.reply)
    parsed = parse_text_calls(turn.reply) if (turn.notools and not turn.text_ran) else []
    if parsed:                   # still emitting calls without tools: parse, execute once, then wrap up
        turn.text_ran = turn.force = True
        turn.tcs = parsed
        return {"verdict": "run_text"}
    if not turn.leaked and not turn.notools:
        turn.leaked = True
        turn.say_back(LEAK_RETRY, draft="(上一条输出含工具调用文本,已丢弃)")
        return {"verdict": "bounce"}
    turn.give_up("tool_leak")        # the add-link round emitted tool call text: send the pre-bounce version
    return {"verdict": "done"}


def gate_bypass(state) -> dict:
    """Cache judged wrong: answering without a live lookup = reusing the old answer, not allowed."""
    turn = state["turn"]
    need_exs = (turn.req.source_guard or {}).get("need_exs")
    if not turn.req.cache_bypass or (turn.exs_live if need_exs else turn.live_checked):
        return {"verdict": "pass"}
    if not turn.forced_live and not turn.notools:
        turn.forced_live = True
        turn.say_back(BYPASS_FORCE)
        return {"verdict": "bounce"}
    turn.out = Reply(text=BYPASS_NO_LIVE, calls=turn.calls, rounds=turn.rnd, degraded="bypass_no_live", gap=turn.gap)
    turn.out_logged = False
    return {"verdict": "done"}


def gate_mail(state) -> dict:
    """Fact question about an original email without reading it: bounce even a confident answer."""
    turn = state["turn"]
    exhaust = turn.req.exhaust
    turn.unread = (EXH.mail_unread(str(exhaust.get("question") or turn.req.prompt), turn.calls, exhaust.get("pre") or ())
                   if exhaust is not None and exhaust.get("mail") else [])
    if not turn.unread or EXH.is_unsure(turn.reply) or turn.exhaust_tries >= EXH.MAX_RETRIES or turn.notools:
        return {"verdict": "pass"}
    turn.exhaust_tries += 1
    log.info("exhaust retry %s (mail unread): %s", turn.exhaust_tries, turn.unread[0])
    turn.add_tools(EXH.tools_to_add(turn.unread))
    turn.say_back(EXH.mail_retry_text(str(exhaust.get("question") or turn.req.prompt)))
    return {"verdict": "bounce"}


def deals_retry_caps(turn, dctx) -> list[str]:
    """Which tools to add when the deals gate bounces: the store lookup; a tracking intent also gets list tracking, create / cancel each add only its one write capability (merely asking "what are we watching" never gets writes).
    Writes already done / queued this turn are not offered again; after the add-link bounce only lookups, never put writes back into the tool list."""
    caps = [DG.CAP]
    if not dctx.track:
        return caps
    # needs_clarification counts too: that is what a write suspended for Lark confirmation returns
    done = {c.get("capability") for c in turn.calls if c.get("status") in ("succeeded", "pending", "unknown", "needs_clarification")}
    wanted = ("deals.tracks",) + {"create": ("deals.track",), "cancel": ("deals.untrack",)}.get(dctx.track[0], ())
    for c in (c for c in TRACK_CAPS if c in wanted):
        cap = turn.reg.capability(c)
        if cap is None or (cap.kind == "write" and (c in done or turn.link_retried)):
            continue
        caps.append(c)
    return caps


def gate_deals(state) -> dict:
    """Deals gate: offers in the reply answer only from the knowledge base; checked by code at the exit."""
    turn = state["turn"]
    req = turn.req
    turn.deals_out, turn.deals_why = None, None
    turn.dctx = dctx = DG.context(req.deals_question, turn.calls, thread=req.thread)    # thread carries topic context: follow-ups like "what about that one"
    if not dctx.applies:
        return {"verdict": "pass"}
    why = DG.problem(turn.reply, dctx)
    if why and turn.deals_retries < DG.RETRIES and not turn.notools:
        turn.deals_retries += 1
        turn.add_tools(deals_retry_caps(turn, dctx))
        log.info("deals gate retry: %s", why)
        turn.say_back(DG.RETRY.format(why=why))
        return {"verdict": "bounce"}
    if why and not dctx.asked and req.source_guard is not None:
        # school question where the model also called deals.search and the bounced reply still has claims the deals gate rejects: never swap in the deals code answer
        # (off topic and skips source priority) → say honestly it is uncertain per source priority; the bot escalates it as a school question
        log.warning("deals gate on school question (%s): %.200s", why, turn.reply)
        turn.out = Reply(text=SP.load().unsure, calls=turn.calls, rounds=turn.rnd, degraded="deals_gate", gap=turn.gap,
                         cache_used=turn.cache_used, live_checked=turn.live_checked, unsure=req.exhaust is not None,
                         evidence=turn.evidence, mail_unread=bool(turn.unread),
                         deals={"check": DG.check_for(dctx), "answer": ""})    # escalation-tier drafts must pass the deals gate too
        turn.out_logged = False
        return {"verdict": "done"}
    turn.deals_why = why
    if why or dctx.asked:                   # deals question / code answer: stop here, no exhaustive re-answer / escalation (cloud would answer offers from memory)
        return {"verdict": "code"}
    # not a deals question, the model just looked in the store: the deals gate only checks offer claims; after passing, exhaustive re-answer / source priority / gap rules still apply;
    # rewrites / escalation drafts must still pass the deals gate, but never fall back to the deals code answer (off topic)
    turn.deals_out = {"check": DG.check_for(dctx), "answer": ""}
    return {"verdict": "pass"}


def _search_for_him(turn) -> None:
    """Not one successful lookup: code looks it up once (a referenced number / 〔O number〕 in a follow-up topic → drill down, else locate by the question in the index)."""
    req = turn.req
    p = DG.params_for(str(req.deals_question or req.prompt), thread=req.thread)
    out = req.executor.execute(DG.CAP, p, principal_kind=req.principal_kind, principal_id=req.principal_id)
    res = out.as_dict()
    if out.receipt:
        res["receipt"] = {"status": out.receipt.status, "result": out.receipt.result, "replayed": out.receipt.replayed}
    turn.calls.append({"capability": DG.CAP, "args": json.dumps(p, ensure_ascii=False),
                       "status": res.get("status"), "result": res, "by": "deals_gate"})
    turn.dctx = DG.context(req.deals_question, turn.calls, thread=req.thread)


def deals_answer(state) -> dict:
    """End of a deals question: send the model draft if it passed; still failing after several bounces → code answer instead (never the whole method card / offer list)."""
    turn = state["turn"]
    why = turn.deals_why
    reply = turn.reply
    if why:
        if not turn.dctx.searched:
            _search_for_him(turn)
        log.warning("deals gate fallback (%s): %.200s", why, reply)
        reply = DG.direct_fallback(turn.dctx)
    turn.out = Reply(text=reply, calls=turn.calls, rounds=turn.rnd, gap=turn.gap, evidence=turn.evidence,
                     cache_used=turn.cache_used, live_checked=turn.live_checked, degraded="deals_gate" if why else "",
                     mail_unread=bool(turn.unread),       # original email unread: still hand to the bot
                     deals={"check": DG.check_for(turn.dctx), "answer": DG.direct_fallback(turn.dctx)})
    turn.out_logged = False
    return {"verdict": "done"}


def gate_exhaust(state) -> dict:
    """Exhaust before answering: says unsure without having searched the required sources → bounce."""
    turn = state["turn"]
    exhaust = turn.req.exhaust
    if exhaust is None or not EXH.is_unsure(turn.reply):
        return {"verdict": "pass"}
    q = str(exhaust.get("question") or turn.req.prompt)          # original question (prompt is the whole assembled context)
    miss = EXH.missing(q, turn.calls, school=bool(exhaust.get("school")), pre_covered=exhaust.get("pre") or (),
                       mail=bool(exhaust.get("mail")), category=str(exhaust.get("category") or ""),
                       files=tuple(exhaust.get("files") or ()) if EXH.FILE_TOOL in turn.read_tools else None)
    if not miss or turn.exhaust_tries >= EXH.MAX_RETRIES or turn.notools:
        return {"verdict": "pass"}
    turn.exhaust_tries += 1
    log.info("exhaust retry %s: %s", turn.exhaust_tries, "; ".join(miss))
    turn.add_tools(EXH.tools_to_add(miss))
    turn.say_back(EXH.retry_text(q, miss))
    return {"verdict": "bounce"}


def gate_source(state) -> dict:
    """Source priority: conclusions need a source; no "no class" without evidence."""
    turn = state["turn"]
    if turn.req.source_guard is None:
        return {"verdict": "pass"}
    bad = SP.check_reply(turn.reply, high_evidence=turn.high_seen)
    if not bad:
        return {"verdict": "pass"}
    if not turn.guard_retried and not turn.notools:
        turn.guard_retried = True
        turn.say_back(SP.RETRY[bad])
        return {"verdict": "bounce"}
    turn.out = Reply(text=SP.load().unsure, calls=turn.calls, rounds=turn.rnd, degraded="source_unsupported", gap=turn.gap,
                     cache_used=turn.cache_used, live_checked=turn.live_checked, unsure=turn.req.exhaust is not None,
                     evidence=turn.evidence, deals=turn.deals_out)    # store was looked up: escalation drafts must pass the deals gate too
    turn.out_logged = False
    return {"verdict": "done"}


def _unsure(turn) -> bool:
    return turn.req.exhaust is not None and (EXH.is_unsure(turn.reply) or bool(turn.unread))


def _as_reply(turn, calls: list) -> Reply:
    """The reply version that passed the gates (if the store was looked up: plain-language rewrites and the bot's escalation drafts must pass the deals gate = deals_out)."""
    return Reply(text=turn.reply, calls=calls, rounds=turn.rnd, gap=turn.gap, evidence=turn.evidence,
                 cache_used=turn.cache_used, live_checked=turn.live_checked, unsure=_unsure(turn),
                 mail_unread=bool(turn.unread), deals=turn.deals_out)


def gate_link(state) -> dict:
    """Mentions a website / page / form without a clickable link (e.g. "how to donate to EXS" answered with only "click DONATE on the site"):
    Elsa answers only (lark_style=elsa): bounce once and add the search tool; still none → send as is. Any new address must appear verbatim in content read this turn
    (question / context / tool results); a made-up address → fall back to the pre-bounce version."""
    turn = state["turn"]
    if turn.link_prev is not None:
        read = [str(m.get("content") or "") for m in turn.msgs if m.get("role") != "assistant"]
        bad = PO.unseen_urls(turn.reply, turn.link_prev.text, read) or PO.retry_drift(turn.link_prev.text, turn.reply, read)
        if bad:      # made-up address / first version's amounts or dates changed while adding the link
            log.warning("link retry rejected: %s", bad[:3])
            turn.out = turn.link_prev
            return {"verdict": "done"}
    wanted = turn.req.lark_style == "elsa" and not turn.link_retried and not turn.notools and turn.rnd < turn.req.max_rounds
    cue = PO.link_missing(turn.reply) if wanted else ""
    if not cue:
        return {"verdict": "pass"}
    turn.link_retried = True
    turn.link_prev = _as_reply(turn, list(turn.calls))
    # add-link round is lookup only: drop writes (never suspend a second action with different params after the first), add search
    turn.tools[:] = [t for t in turn.tools
                     if (c := turn.reg.capability(cap_id(t["function"]["name"]))) is None or c.kind != "write"]
    turn.add_tools((LINK_SEARCH_CAP,))
    log.info("link retry: %s", cue)
    turn.say_back(PO.LINK_RETRY.format(cue=cue))
    return {"verdict": "bounce"}


def gate_gap(state) -> dict:
    """Said "I can't do this yet" without reporting a gap → record it by code; said so without looking → send back to look first (once)."""
    turn = state["turn"]
    if not turn.gap_reporter or turn.gap is not None or NOT_YET not in turn.reply:
        return {"verdict": "pass"}
    r = report_gap(turn, turn.req.prompt, "(模型回复「还不会」但没报缺口,按回复补记)")
    if r.get("status") == "rejected" and not turn.notools:
        turn.say_back(r["message"])
        return {"verdict": "bounce"}
    return {"verdict": "pass"}


def deliver(state) -> dict:
    """Passed every gate: hand it over."""
    turn = state["turn"]
    turn.out = _as_reply(turn, turn.calls)
    return {"verdict": "done"}
