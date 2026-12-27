# -*- coding: utf-8 -*-
"""Q&A nodes of the graph: local first -> raise to xhigh -> redraft on rejection -> escalate to cloud -> the exit gates (was `bot._handle`).

Writes are only parked under `ConfirmGate`, never executed, so asking again has no side effects.
"""
# Chinese by design: replies to the family, the prompts that produce them and the words matched in them.
from __future__ import annotations

import dataclasses
import re
import sys

from feishu_bot import (
    askcard as AC, bot as B, cardconfirm as CC, coursebreak as CB, deepanswer as DA, fallback, lanhint,
    mailreply as MR, repeat as REP, sysagent as SA, sysbot,
)

from gideon.agents import mistakebook as MB
from gideon.deals import gate as DG
from gideon.gateway import escalate, exhaust as EXH, nextstep as NS, srcprio, thinking
from gideon.gateway.llm import LLMUnavailable


def first_ask(turn) -> str | None:
    turn.deep_found: dict = {}          # payment facts from the original mail read by the escalation tier
    turn.r = turn.ask(turn.llm)
    turn.text = turn.r.text
    if (not turn.system and not turn.llm_down and getattr(turn.r, "degraded", "") in B.DEGRADED_LOCAL_UPGRADE
            and turn.effort != thinking.XHIGH and not (turn.mail_fix and turn.mail_fix.get("to")) and not turn.superseded()):
        # bad call / leaked tool syntax / turn limit: first rerun locally at xhigh (ConfirmGate only parks, nothing is written)
        held_up: list = []
        try:
            r_up = turn.ask(escalate.EffortLLM(turn.base_llm, thinking.XHIGH), held_up, allow_gap=turn.r.gap is None)
        except LLMUnavailable:
            B._merge_held(turn.held, held_up)          # writes parked at xhigh survive a later truncation
            r_up = None
        if r_up is not None:
            turn.turn_meta.update(effort=thinking.XHIGH, why=f"degraded:{turn.r.degraded}")
            B._merge_held(turn.held, held_up)          # second round replaces the same capability, keeps different ones
            merged_calls = list(turn.r.calls) + list(r_up.calls)
            merged_ev = "\n".join(x for x in (turn.r.evidence, r_up.evidence) if x)[-8000:]
            turn.r = dataclasses.replace(r_up, calls=merged_calls, evidence=merged_ev) if dataclasses.is_dataclass(r_up) else r_up
            turn.text = turn.r.text
    return None


def mail_retry(turn) -> str | None:
    if turn.missing_mail_card(turn.text):
        # the model wrote the draft as a chat answer. Code pins args from the original mail, the model only writes the body.
        if turn.mail_fix.get("to"):
            turn.text = turn.mail_fallback() or MR.honest_fail(turn.mail_tgt, turn.mail_fix)
        else:
            turn.text = MR.read_fail_text(turn.mail_fix)
    elif turn.mail_fix and turn.mail_fix.get("to") and not MR.drafted(turn.held):    # an ordinary off-topic answer still gets one correction in the tool round
        turn.prompt_ctx += MR.NUDGE
        first = len(turn.held)
        try:
            turn.r = turn.ask(turn.llm)
            turn.text = turn.r.text
        finally:
            # round two only takes the reply: other writes parked in round one stay; repeats ⛔ are not parked again (they would run twice after confirm);
            # filtered too when round two parks a write first and then raises LLMUnavailable
            turn.held[first:] = [h for h in turn.held[first:] if h["cap"] == MR.CAP_SEND]
        if not MR.drafted(turn.held):
            fb = turn.mail_fallback()
            # still no draft: ⛔ don't use the model's words (it may say "drafted / awaiting confirm" with nothing pending), code says so
            turn.text = fb if fb is not None else MR.honest_fail(turn.mail_tgt, turn.mail_fix)
    if not turn.system and not turn.superseded() and turn.wants_calendar and MR.drafted(turn.held) and not any(map(MR.calendar_write, turn.held)):
        turn.prompt_ctx += ("\n\n【系统提示】回信已经挂起。只准备用户这一句明确要求的日历操作。"
                       "核对现有日程后调用对应日历写工具挂起，已有回信草稿不重拟。")
        calendar_items = []
        try:
            turn.ask(turn.llm, calendar_items, allow_gap=False)
        except LLMUnavailable:
            pass
        turn.held.extend(h for h in calendar_items if MR.calendar_write(h))
    return None


def approval_retry(turn) -> str | None:
    if not turn.system and not turn.held and not turn.mail_fix and not turn.superseded() and CC.approval_request(turn.text):
        turn.prompt_ctx += CC.RETRY_WRITE
        try:
            r_write = turn.ask(turn.llm, allow_gap=False)
        except LLMUnavailable:
            if not CC.keep_first_answer(turn.r, None, turn.held):      # nothing worth keeping from round one: degrade as usual
                raise
            r_write = turn.r
        if not CC.keep_first_answer(turn.r, r_write, turn.held):
            turn.r, turn.text = r_write, r_write.text
    return None


def deep_escalate(turn) -> str | None:
    degraded_esc = getattr(turn.r, "degraded", "") in NS.DEGRADED_ESCALATE
    deg_deals = DG.context(turn.ev["text"], turn.r.calls, thread=turn.prompt_ctx) if (not turn.system and degraded_esc and getattr(turn.r, "deals", None) is None) else None
    step = NS.next_step(turn.r, system=turn.system, pending_writes=bool(turn.held),     # the single next-step decision point
                        mail_pinned=bool(turn.mail_fix and turn.mail_fix.get("to")),
                        deals_asked=deg_deals is not None and deg_deals.asked, superseded=turn.superseded)
    if step == NS.DEALS_CODE:
        # a degraded deals question ⛔ skips cloud review (cloud has no knowledge base and invents offers): code answers from the KB; with held writes keep the confirm card
        if turn.held:
            turn.text = B._held_fallback_text(turn.reg, turn.held)
        else:
            dd = turn.deals_down(turn.prompt_ctx)
            if dd is not None:
                turn.text = dd[0]
                turn.r = dataclasses.replace(turn.r, text=turn.text, deals=dd[1]) if dataclasses.is_dataclass(turn.r) else turn.r
    elif step == NS.ESCALATE:      # check thoroughly before answering + degraded escalation: rejected / bad call / turn limit still failing -> Codex -> Claude
        seed = EXH.seed_caps(turn.ev["text"], school=turn.school_q, category=turn.category)
        high_caps = ("school.exs_search",) if (turn.guard or {}).get("need_exs") else DA.HIGH_CAPS
        src_ok = ((lambda t, d: not srcprio.check_reply(t, high_evidence=any(e["cap"] in high_caps for e in d.evidence)))
                  if turn.guard is not None else None)      # only words from high-priority school sources count as evidence (portal questions: the EXS portal only)
        dck = (getattr(turn.r, "deals", None) or {}).get("check") or (DG.check_for(deg_deals) if deg_deals and deg_deals.applies else None)
        # check only the claim part (claim_of); the attached "依据:Klasso 11-09 …" is a quote, ⛔ not a date of an unknown offer
        base_ok = (lambda t, d: not dck(DA.claim_of(d)) and (src_ok is None or src_ok(t, d))) if dck else src_ok
        # with pending writes in the turn the cloud summary must not report them as cancelled / executed
        deep_ok = ((lambda t, d: not B._FALSE_DONE_RE.search(DA.claim_of(d)) and (base_ok is None or base_ok(t, d)))
                   if turn.held else base_ok)
        deep_reply = (f"(已有待确认写操作:{'、'.join(h['cap'] for h in turn.held)},尚未执行;请说明其余请求如何处理,禁止说已执行)\n{turn.text}"
                      if turn.held else turn.text)
        try:
            deep = (B.DEEP_AGENT or DA.escalate)(
                turn.ev["text"], turn.prompt_ctx, deep_reply, turn.r.calls, reg=turn.reg, read_fn=lambda c, p: B.run_read(turn.executor, c, p, turn.kind, turn.sender),
                exclude=(B.SCHOOL_CACHE_CAP,) if turn.bypass else (),        # the parent doubted the cache: the escalation tier ⛔ must not use it either
                **({"mail": turn.mail_q, "found": turn.deep_found} if turn.mail_q else {}),   # original mail: the tier runs gmail.read_thread for it, this mail only;
                # payment facts read that way go back into deep_found for keep_payment at the exit
                **({"seed": seed} if seed != EXH.SEARCH_CAPS else {}),   # guaranteed searches by question domain
                accept=DA.mail_accept(deep_ok,
                                      bool(turn.mail_q) and bool(EXH.mail_unread(turn.ev["text"], [])), turn.deep_found))   # mail-fact question: needs a quote from the original mail and must not contradict it
        except Exception as e:  # noqa: BLE001 —— a failed escalation doesn't block the reply; fall through to an honest list of what was checked
            print(f"feishu-bot: answer escalation failed {turn.mid} {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
            deep = None
        if getattr(deep, "from_cache", False):          # a deep answer from cache is recorded in the topic cache too
            turn.deep_found["cache"] = True
        if deep:
            MB.safe_record(
                signal=MB.SIGNAL_EXIT_GATE,
                source="feishu_bot.deepanswer",
                messages=[{"role": "user", "content": turn.prompt_ctx}],
                tool_results=turn.r.calls,
                qwen_output=turn.text,
                final_answer=deep,
                reason="qwen_unsure_or_gate_reject -> cloud_deepanswer_pass",
                meta={"thread": turn.key, "message_id": turn.mid, "mail_unread": bool(getattr(turn.r, "mail_unread", False))},
            )
        # mail-fact question without the original mail read: if escalation failed too, the model's words are unchecked guesses, ⛔ don't send
        # the tier read the original (deep_found): report code facts only, ⛔ never say "not read"
        if deep:
            if (deals := getattr(turn.r, "deals", None)) and dataclasses.is_dataclass(turn.r):
                # only the claim was checked (claim_of); when the plain-speech exit checks the whole text, checked quotes ⛔ are not unknown offers
                turn.r = dataclasses.replace(turn.r, deals={**deals, "check": DG.check_without_quotes(deals["check"], deep)})
            turn.text = (f"【尚未执行,等你确认】待确认操作:{B._held_names(turn.reg, turn.held)}(见下方确认卡)。\n{deep}"
                    if turn.held and degraded_esc else deep)
        elif getattr(turn.r, "mail_unread", False):
            turn.text = DA.unanswered_mail_text(turn.deep_found)
        elif turn.held and degraded_esc:
            turn.text = B._held_fallback_text(turn.reg, turn.held)
        else:
            turn.text = DA.honest(turn.text, turn.r.calls)
    elif step == NS.UNREAD:
        # mail-fact question, not read and not escalated (pending writes / interrupted): ⛔ don't send a guess as card summary / reply
        turn.text = DA.MAIL_UNREAD_TEXT
    return None


def sys_gate(turn) -> str | None:
    if (turn.system and not turn.held and turn.allow_diagnosis and not turn.superseded()
            and SA.qwen_escalates(turn.ev["text"], turn.text, turn.r.calls, unsure=getattr(turn.r, "unsure", False))):
        # system-topic exit gate: Qwen failed / unsure / asked Alex for material / no checkable evidence -> Codex -> Claude
        turn.escalated = True
        tag = turn.sys_escalate(turn.text, turn.r.calls)
        if tag is not None:
            return tag
        if not turn.text.strip() or EXH.is_unsure(turn.text):      # no acceptable result from any tier: ⛔ don't send "can't tell / send me the alert", say so honestly
            turn.text = SA.honest(turn.text, turn.r.calls)
        elif not SA.has_evidence(turn.r.calls):                # Qwen gathered no evidence with any tool: send it, marked as inference
            turn.text = re.sub(r"(发生了什么\s*[:\uff1a])", lambda m: m.group(1) + SA.UNVERIFIED, turn.text, count=1) \
                if re.search(r"发生了什么\s*[:\uff1a]", turn.text) else f"{turn.text}\n{SA.UNVERIFIED}"
    elif (turn.system and not turn.held and turn.allow_diagnosis and not turn.superseded()
          and turn.actor.id == sysbot.APPROVER and SA.qwen_needs_fix(turn.ev["text"], turn.text)):
        # Qwen answered, Alex asked why and the reply says it needs fixing -> cloud decides action=fix, then the fix session (auto in sys_escalate);
        # no acceptable cloud result -> send Qwen's answer
        turn.escalated = True
        tag = turn.sys_escalate(turn.text, turn.r.calls, SA.FIX_VERDICT)
        if tag is not None:
            return tag
    return None


def repeat_gate(turn) -> str | None:
    if turn.brief:
        turn.text = B.guard_brief(turn.text, turn.brief)
    if turn.course and not turn.held:
        turn.text = CB.guard(turn.text, turn.course)
    if (not turn.system and not turn.held and not turn.llm_down and not turn.brief and not turn.course and not turn.mail_fix and not turn.superseded()
            and turn.repeated(turn.text) and not turn.superseded()):      # superseded while reading (remote) history ⛔ no xhigh; mail drafting ⛔ no re-answer: it would hide the honest draft failure (exit `say` still blocks repeats)
        # nearly identical to something already sent in this topic (follow-ups got the same card again) -> re-answer once at xhigh with a hint;
        # still the same / busy -> code says so, ⛔ never send it again verbatim
        turn.prompt_ctx += REP.NUDGE
        held_rep: list = []
        try:
            r_rep = turn.ask(escalate.EffortLLM(turn.base_llm, thinking.XHIGH), held_rep, allow_gap=False)
        except LLMUnavailable:
            r_rep = None
        turn.turn_meta.update(effort=thinking.XHIGH, why="repeat")
        # the re-answer must be a normal answer that passed the gates: guesses without the mail / unsure / degraded ⛔ are not used (no more escalation or rewrite checks)
        if (r_rep is not None and r_rep.text.strip() and not turn.repeated(r_rep.text)
                and not getattr(r_rep, "mail_unread", False) and not getattr(r_rep, "unsure", False)
                and not getattr(r_rep, "degraded", "")):
            B._merge_held(turn.held, held_rep)
            turn.r = dataclasses.replace(r_rep, calls=list(turn.r.calls) + list(r_rep.calls)) if dataclasses.is_dataclass(r_rep) else r_rep
            turn.text = B.guard_brief(turn.r.text, turn.brief) if turn.brief else turn.r.text
        else:
            turn.text = REP.fallback_text(turn.ev["text"])
            turn.r = dataclasses.replace(turn.r, text=turn.text, deals=None) if dataclasses.is_dataclass(turn.r) else turn.r
        turn.deep_found.pop("cache", None)      # what goes out is no longer that cached deep answer (whether the re-answer used cache is in its own r.cache_used)
    return None


def llm_down(turn) -> str | None:
    down = turn.down
    tag = ""
    fb = turn.mail_fallback(fallback.CLOUD_CHAIN) if (turn.mail_fix and turn.mail_fix.get("to") and not MR.drafted(turn.held)) else None
    if fb is None and MR.drafted(turn.held):      # busy only on the rejected round: the draft parked in round one still goes to confirm
        fb = MR.DRAFTED_NOTE
    if fb is None and turn.held and not turn.system:   # busy / truncated after writes were parked: keep the card, state it from code (⛔ no tool-less cloud inventing facts)
        fb = B._held_fallback_text(turn.reg, turn.held)
    if fb is None:                           # the cloud fallback has no tools: mail drafting only via the draft fallback above, else say so
        if turn.mail_fix and turn.mail_fix.get("to"):
            turn.text = MR.honest_fail(turn.mail_tgt, turn.mail_fix)
        elif turn.mail_fix and turn.mail_fix.get("error"):
            turn.text = MR.read_fail_text(turn.mail_fix)
        elif turn.system:                          # system topic: Qwen busy -> Codex -> Claude read-only investigation
            tag = turn.sys_escalate("", []) if turn.allow_diagnosis else None
            if tag is not None:
                return tag
            turn.text = fallback.GIVEUP
        elif turn.mail_fact(turn.mail_q):                # mail-fact question: code reads the mail before asking cloud, ⛔ no tool-less cloud_answer
            turn.text, pay = turn.mail_down(turn.mail_q, turn.prompt_ctx, turn.category)
            B._save(turn.pend_path, turn.pend)
            turn.say(turn.text, keep=pay)
            return "fallback-cloud"
        elif (dd := turn.deals_down()) is not None:     # deals question: code answers from the KB, ⛔ no tool-less cloud_answer
            B._save(turn.pend_path, turn.pend)
            turn.say(dd[0], deals=dd[1], fresh=True)
            return "superseded" if turn.superseded() else "fallback-deals"
        else:       # carry what was found this turn and the pictures; if data is needed, the escalation tier runs the reads
            turn.text, tag = turn.local_down(str(down), turn.prompt_ctx, getattr(down, "partial_calls", []), school=turn.school_q,
                                   category=turn.category, high_guard=turn.guard, cache_bypass=turn.bypass)
        B._save(turn.pend_path, turn.pend)
        turn.say(turn.text, fresh=True)
        if turn.superseded():
            return "superseded"
        turn.record_deep_cache()
        return tag or ("fallback-cloud" if turn.text != fallback.GIVEUP else "llm-unavailable")
    turn.text, turn.r = fb, MR.NoAgent(fb)
    return None


def post_answer(turn) -> str | None:
    if not turn.system:
        # cache doubted but no real check succeeded: keep the record (next message still counts as doubt), don't count it as rechecked
        B.record_cache_thread(turn.st, turn.key, turn.text, bool(turn.r.cache_used or turn.prefetched or turn.deep_found.get("cache")
                                                               or (turn.bypass and not turn.r.live_checked)), turn.now())
    if turn.system and not turn.held:       # level=high: system-topic replies go through draft review first; ones with pending writes use the confirm flow as usual
        turn.text = sysbot.review_reply(turn.shared, turn.key, turn.mid, sysbot.load_ctx(turn.shared, turn.key), turn.ev["text"], turn.text, turn.refine, turn.r.evidence,
                                   wants_plan=turn.wants_plan, cancelled=turn.superseded)
        asked_plan = turn.wants_plan if turn.wants_plan is not None else sysbot.is_plan_question(turn.ev["text"])
        if asked_plan and not turn.superseded():       # he wants a new approach: cards from the old diagnosis / version ⛔ must not stay tappable
            AC.void(turn.ask_env(), turn.key, ("plan", "fix"))
        if (not turn.escalated and turn.allow_diagnosis and SA.sys_unsure(turn.text) and not turn.superseded()):
            # exit gate again (seen live: Qwen sounded sure, the plain-speech rewrite became "still unclear") -> Codex -> Claude
            tag = turn.sys_escalate(turn.text, turn.r.calls)
            if tag is not None:
                return tag
            if EXH.is_unsure(turn.text):          # no cloud result either: replace "unclear / need material" with an honest account; send Qwen's most likely answer if it has one
                turn.text = SA.honest(turn.text, turn.r.calls)
        nl = lanhint.name_line(turn.text, turn.lanh.names)      # name the hosts found on the router (code adds them if the model didn't, as in the cloud tier)
        if nl and not turn.wants_plan and re.search(r"发生了什么\s*[:\uff1a]", turn.text):
            turn.text = re.sub(r"(发生了什么\s*[:\uff1a])", lambda m: f"{m.group(1)}{nl}。", turn.text, count=1)
    if turn.superseded():
        return "superseded"
    turn.correction = None       # mistake book: he corrected the last answer -> record after this one actually goes out (with the sent text and message id)
    if turn.why and turn.actor.id == "alex":
        turn.correction = {"thread": turn.key, "mid": turn.mid, "pushback": turn.ev["text"], "prompt_ctx": turn.prompt_ctx, "why": turn.why,
                      "calls": getattr(turn.r, "calls", ()), "aimed": B.reply_anchor(turn.ev)}
    return None


def failed(turn) -> str | None:
    e = turn.error
    B._save(turn.pend_path, turn.pend)
    print(f"feishu-bot: handling failed {turn.mid} {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
    turn.say(fallback.GENERIC_FAIL, raw=True)
    return "error"
