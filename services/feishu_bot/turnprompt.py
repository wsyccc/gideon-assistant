# -*- coding: utf-8 -*-
"""The graph's model-start and prompt-assembly nodes, plus that conversation turn under the pending gate (formerly `bot._handle`).
"""
from __future__ import annotations

from datetime import datetime

from feishu_bot import (
    askcard as AC, bot as B, burst as BU, cardconfirm as CC, deepanswer as DA, mailcompose as MC, mailreply as MR,
    repeat as REP, klassoreply as SR, sysagent as SA, sysbot,
)

from gideon import plainout
from gideon.connectors import school_cache as SCACHE
from gideon.connectors.gmail import NOREPLY_RE
from gideon.gateway import agent, daybrief as DB, escalate, exhaust as EXH, expertask, readtools, srcprio, thinking
from gideon.gateway.llm import LLMUnavailable
from gideon.timeutil import home_tz


class PromptOps:
    def plain_ask(turn, messages) -> str:
        """Ask one question without tools (used to condense conversation memory)."""
        return str(turn.llm.chat(messages, []).get("content") or "")

    def prepare_mail(turn):
        turn.mail_tgt = turn.mail_any
        blk, turn.mail_fix = MR.prefetch(lambda c, p: B.run_read(turn.executor, c, p, turn.kind, turn.sender), turn.mail_tgt)
        turn.prompt_ctx = f"{turn.prompt_ctx}\n\n{blk}"

    def mail_fallback(turn, chain=None):
        """Fallback for replying to mail on their behalf: the runner only drafts the body, code holds it pending; cannot draft = None."""
        body = MR.draft_body(turn.prompt_ctx, B.RUN_AGENT, chain)
        if not body:
            return None
        o = B.ConfirmGate(turn.executor, turn.held, {MR.CAP_SEND: MR.pinned(turn.mail_fix)}).execute(
            MR.CAP_SEND, {"to": turn.mail_fix["to"], "body": body}, principal_kind=turn.kind, principal_id=turn.sender)
        return MR.DRAFTED_NOTE if MR.drafted(turn.held) else MR.pin_note(o.message)

    def missing_mail_card(turn, reply: str) -> bool:
        if not turn.mail_tgt and turn.mail_any and not turn.elsewhere and turn.actor.id == MR.OWNER and not MR.ASK_STATUS_RE.search(turn.ev["text"]):
            if MR.NEG_REPLY_RE.search(turn.ev["text"]) or MR.SELF_SEND_RE.search(turn.ev["text"]):
                return False
            if plainout.drafts(reply) and (CC.approval_request(reply) or plainout.DRAFT_CUE_RE.search(reply)):
                turn.prepare_mail()
        return bool(turn.mail_tgt and not MR.drafted(turn.held) and (CC.approval_request(reply) or plainout.drafts(reply)))

    def ask(turn, model, held_buf=None, allow_gap: bool = True):
        hbuf = turn.held if held_buf is None else held_buf
        return agent.handle(turn.prompt_ctx, principal_kind=turn.kind, principal_id=turn.sender,
                            message_id=turn.mid, llm=model, executor=B.ConfirmGate(turn.executor, hbuf, {**({MR.CAP_SEND: MR.pinned(turn.mail_fix)} if turn.mail_tgt else {}),
                                                                             **({MR.CAP_SEND: turn.draft_pin} if turn.draft_pin else {}),
                                                                             SR.CAP: SR.target(turn.root_ctx)},
                                                                     {MR.CAP_READ: DA.mail_params(turn.mail_q)} if turn.mail_q else ({MR.CAP_READ: {}} if turn.mail_any and not turn.mail_tgt else None)), cache_bypass=turn.bypass, source_guard=turn.guard, lark_style="system" if turn.system else "elsa",
                            expert_asker=(lambda ex, q: expertask.ask_expert(turn.reg, ex, q, turn.prompt_ctx, run_cap=lambda c, a: B.run_read(turn.executor, c, a, turn.kind, turn.sender))) if turn.actor.can_invoke else None,
                            read_tools=readtools.make_tools((turn.ctx or {}).get("evidence_paths") or ()) if turn.system else {**turn.file_tools, **turn.know_tools},
                            # Mail reply (mail_tgt) has its own "bounce if nothing drafted"; ⛔ do not add the check-everything-then-answer bounce on top (it would eat that round)
                            exhaust=None if turn.system or turn.mail_tgt else {"question": turn.ev["text"], "school": turn.school_q, "mail": bool(turn.mail_q), "category": turn.category,
                                                         "files": tuple((turn.root_ctx or {}).get("evidence_paths") or ()),
                                                         "pre": ("cache",) if turn.prefetched or (turn.guard or {}).get("high_evidence") else ()},
                            extra_tools=SA.QWEN_TOOLS if turn.system else ((MR.CAP_READ,) if turn.mail_q and not turn.mail_tgt else ()) + EXH.category_caps(turn.category) + turn.backlog_extra,
                            hidden_caps=B.sell_hidden_caps(turn.ev),
                            deals_question=None if turn.system else turn.ev["text"],      # deal questions pass the knowledge-base exit gate
                            gap_reporter=B.gap_recorder(turn.st, turn.ev, turn.actor, turn.mid, turn.key, turn.idle_topic, turn.now) if allow_gap else None)


def create_llm(turn) -> str | None:
    try:
        turn.llm = turn.llm_factory()
    except LLMUnavailable as e:
        turn.llm = None
        if turn.mail_intent and MR.target(sysbot.load_ctx(turn.shared, turn.key)):
            turn.llm = MR.DownLLM(e)                  # mail reply: pre-read as usual, LLMUnavailable raised on ask → draft fallback
    return None


def llm_missing(turn) -> str | None:
    if turn.llm is None:
        dd = turn.deals_down()
        if dd is not None:                       # deal question: code answers from the knowledge base, ⛔ no tool-less cloud_answer
            B._save(turn.pend_path, turn.pend)
            turn.say(dd[0], deals=dd[1], fresh=True)
            return "superseded" if turn.superseded() else "fallback-deals"   # voided while reading thread history: ⛔ record seen; the new batch reruns
        if turn.system and turn.allow_diagnosis:
            tag = turn.sys_escalate("", [])
            if tag is not None:
                return tag
        B._save(turn.pend_path, turn.pend)
        root0 = sysbot.load_ctx(turn.shared, turn.key) if not turn.system else None
        mail0 = MR.target(root0) if not turn.system else {}
        if turn.mail_fact(mail0):                     # facts about the original mail: code reads it for them before the cloud, ⛔ no tool-less cloud_answer
            turn.text, pay = turn.mail_down(mail0, B.build_context(turn.fs, turn.ev, turn.actor.name, "", B.elsa_ctx_block(root0, True, False)),
                                  str((root0 or {}).get("category") or ""))
            turn.say(turn.text, keep=pay)
            return "fallback-cloud"
        # Cannot even build a client: system / family threads alike drop to Codex → Claude (standard chain whether or not family content is involved)
        turn.text, tag = turn.local_down("", B.build_context(turn.fs, turn.ev, turn.actor.name, ""), [])   # system thread: Codex / Claude were just tried in the investigation
        turn.say(turn.text, fresh=True)
        if turn.superseded():
            return "superseded"
        turn.record_deep_cache()
        return tag
    return None


def build_prompt(turn) -> str | None:
    turn.llm_down = isinstance(turn.llm, MR.DownLLM)       # EffortLLM wraps it below, so note it first
    turn.base_llm = turn.llm
    turn.ctx = sysbot.load_ctx(turn.shared, turn.key) if turn.system else None
    notify_ctx = sysbot.ctx_block(turn.ctx) if turn.system else ""
    turn.why = B.escalate_reason(turn.fs, turn.ev)
    turn.effort, _ = thinking.decide(turn.ev["text"], escalate_why=turn.why)      # think level decided by code (thinking card), decide logs itself; minimum medium, never off
    turn.llm = escalate.EffortLLM(turn.llm, turn.effort)
    turn.turn_meta.update(effort=turn.effort, why=turn.why or "")
    turn.mem = B.memory_for(turn.bot_id)
    turn.used_facts: list = []
    # Thread root is a Gmail notification (notify_ctx carries mail): the answering tools also get gmail.read_thread, and escalated runs are pinned to this mail; read-only ability is Alex only
    turn.root_ctx = sysbot.load_ctx(turn.shared, turn.key) if not turn.system else None
    turn.mail_any = MR.target(turn.root_ctx) if not turn.system else {}
    turn.mail_q = turn.mail_any if turn.mail_any.get("message_id") and turn.actor.id == MR.OWNER else {}   # sender only = not sure which mail
    # Thread root is a notification: domain from the notification category → preselect its tools and its check-everything rule; the evidence-file read tool is Alex only
    turn.category = str((turn.root_ctx or {}).get("category") or "")
    dom_files = EXH.domain_files(turn.ev["text"], category=turn.category) if not turn.system else ()     # only in data files (device name table…)
    file_paths = [*((turn.root_ctx or {}).get("evidence_paths") or ()), *dom_files]
    turn.file_tools = ({k: v for k, v in readtools.make_tools(file_paths).items() if k == readtools.TOOL_FILE}
                  if file_paths and turn.actor.id == MR.OWNER else {})
    # Knowledge search reads all expert knowledge cards (local cache), Alex only like evidence files; not for Sam
    turn.know_tools = readtools.know_tools() if not turn.system and turn.actor.id == MR.OWNER else {}
    turn.prompt_ctx = B.build_context(turn.fs, turn.ev, turn.actor.name, notify_ctx, "" if turn.system else B.elsa_ctx_block(turn.root_ctx, bool(turn.mail_q), bool(turn.file_tools)),
                               mem=turn.mem, key=turn.key, used_facts=turn.used_facts)
    if turn.file_tools and dom_files:
        turn.prompt_ctx += ("\n\n【可只读的数据文件】" + "、".join(dom_files)
                       + "(用 read_evidence_file 读;设备名 / IP / 巡检明细在里面,先读再答,⛔ 不要问家长在哪看到的)")
    hint = BU.edit_hint(turn.ev["text"])
    if hint:
        turn.prompt_ctx += "\n\n" + hint
    fu_hint = "" if turn.system else REP.followup_hint(turn.prompt_ctx)     # deals follow-up: the method card is given only the first time; answer on from the step they reached
    if fu_hint:
        turn.prompt_ctx += "\n\n" + fu_hint
    if turn.lan:
        turn.prompt_ctx += "\n\n" + turn.lan
    if turn.system and turn.wants_plan and sysbot.is_whitelist_request(turn.ev["text"]):     # plan for "whitelist / stop reporting": give the system's way
        turn.prompt_ctx += "\n\n" + sysbot.whitelist_hint(turn.ctx)
    waiting = [e.get("title") or "" for _, e in AC.live(turn.shared, turn.key)]
    if waiting or (turn.system and (sysbot.load_plans(turn.shared).get(turn.key) or {}).get("status") == "approved"):
        turn.prompt_ctx += ("\n\n【系统提示】这个话题里有一件等 Alex 确认的事,确认按钮卡在话题里。⛔ 说没收到 / 通道没接住 / 系统没记下,"
                       "⛔ 让他打字回某个词;直接回答他这句,需要确认就请他点卡上的按钮。")
    if turn.fallen:          # action fallen back to chat was not executed: ⛔ let the model say "cancelled / confirmed / done"
        turn.prompt_ctx += (f"\n\n【系统提示】这轮按「{'、'.join(turn.fallen)}」处理没有成功,什么都没改、没执行;⛔ 说已取消 / 已确认 / 已执行。"
                       "直接回答 Alex 这句,或说清现在能怎么做(比如回复哪条、说什么)。")
    return None


def gather_evidence(turn) -> str | None:
    turn.bypass =(not turn.system) and not turn.llm_down and B.cache_challenged(turn.st, turn.key, turn.ev["text"], turn.llm, turn.now())      # semantic check: cached answer challenged → force live this turn
    if turn.bypass:
        turn.prompt_ctx += "\n\n【系统提示】家长表示缓存里的答案不对 / 过时:本轮必须先实时查学校门户 / Klasso 再回答,⛔ 不要沿用上一条答案。"
    turn.prefetched = False
    turn.school_q = False                                               # check everything then answer: school questions must have checked Klasso / EXS / cache / calendar
    if turn.group and not turn.system and not turn.bypass:
        if SCACHE.group_domain(turn.ev.get("chat_id", "")) == "school":      # group bound to the school domain: prefetch related cache entries first
            turn.school_q = True
            blk = SCACHE.prefetch_block(turn.ev["text"])
            if blk:
                turn.prefetched = True
                turn.prompt_ctx = f"{turn.prompt_ctx}\n\n【{blk}】"
        else:
            B.note_group(turn.st, turn.ev.get("chat_id", ""), turn.now())

    turn.guard = None
    if not turn.system and srcprio.is_school_question(turn.ev["text"]):      # school-schedule questions: code fetches higher-priority sources before the model
        turn.school_q = True
        blk, got = srcprio.evidence_block(turn.ev["text"], lookup=SCACHE.lookup, events=B.today_events(turn.executor, turn.kind, turn.sender))
        turn.prompt_ctx = f"{turn.prompt_ctx}\n\n{blk}"
        turn.guard = {"high_evidence": got}
        if srcprio.wants_portal(turn.ev["text"]):                       # "check the portal, not the calendar" = force a live portal read this turn (EXS must really be read)
            turn.bypass = True
            turn.guard["need_exs"] = True
            turn.prompt_ctx += "\n\n【系统提示】家长明说要看门户:本轮必须先用 school__exs_search 实时读门户(预约 / 个人页),据门户回答。"

    turn.course = turn.course_data()                                         # after-school class closures: code checks calendar + provider mail first
    if turn.course:
        turn.prompt_ctx = f"{turn.prompt_ctx}\n\n{turn.course['block']}"

    turn.brief = None                                                   # "what's on today / tomorrow": code gets the whole-day list; a reply missing items is replaced by the code template
    if not turn.system:
        bd = DB.target_date(turn.ev["text"], datetime.fromtimestamp(turn.now(), home_tz()))
        if bd:
            turn.brief = DB.collect(bd, run=lambda cap, p: B.run_read(turn.executor, cap, p, turn.kind, turn.sender), lookup=B._safe_lookup)
            if turn.brief:
                turn.prompt_ctx = f"{turn.prompt_ctx}\n\n{DB.prompt_block(turn.brief)}"
    return None


def mail_prep(turn) -> str | None:
    turn.mail_tgt, turn.mail_fix = {}, None
    turn.wants_calendar = bool(MR.CALENDAR_REQUEST_RE.search(turn.ev["text"]))
    # Notification sender takes no mail, or this message explicitly says to send elsewhere = ⛔ pin the recipient back to the notification sender
    turn.elsewhere = bool(turn.mail_any) and bool(NOREPLY_RE.match(turn.mail_any.get("from_addr", ""))
                                       or MC.retargets(turn.ev["text"], turn.mail_any.get("from_addr", "")))
    if turn.mail_intent and turn.mail_any and not turn.elsewhere:
        turn.prepare_mail()
    # What awaits confirmation in the thread is a mail to send: on revision the model changes only the body; code pins recipient / reply target / attachments
    draft_entry = (B._load(turn.pend_path, {}).get(turn.key)
                   if not turn.system and not turn.group and turn.actor.id == CC.OWNER_ACTOR and not turn.mail_tgt else None)
    if draft_entry and turn.now() - draft_entry["ts"] > CC.ttl_for(draft_entry, CC.CARD_TTL):
        draft_entry = None
    # This message redirects to another address: void the old card first (whether or not the new draft attaches, ⛔ leave the old-recipient one clickable)
    old_to = next((str(h["args"].get("to", "")) for h in (draft_entry or {}).get("items") or [] if h.get("cap") in MR.SENDS), "")
    if old_to and (MC.retargets(turn.ev["text"], old_to) or MC.switches_to_someone(turn.ev["text"], old_to)):
        env = B.mail_env(turn.fs, turn.reg, turn.executor, turn.st, turn.now, turn.kind, turn.sender, turn.superseded)
        if MC.void_pending(env, turn.key, draft_entry.get("pid", "")):
            turn.pend.pop(turn.key, None)
            draft_entry, turn.dropped = None, f"发给 {old_to} 的那张旧确认卡已作废。"
    turn.draft_pin = MC.pinned_from(draft_entry, turn.ev["text"])
    if turn.draft_pin:
        turn.prompt_ctx = f"{turn.prompt_ctx}\n\n{MC.revise_block(draft_entry, turn.ev["text"])}"
    turn.backlog_extra = ("backlog.add", "backlog.search") if (not turn.system and turn.actor.id == CC.OWNER_ACTOR and B.BACKLOG_INTENT_RE.search(turn.ev["text"])) else ()
    return None
