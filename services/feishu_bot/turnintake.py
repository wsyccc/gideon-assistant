# -*- coding: utf-8 -*-
"""The graph's front nodes: identify, receive, code shortcuts that skip the model (first half of the former `bot._handle`). Returns a tag = message handled, None = next node.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime

from feishu_bot import (
    askcard as AC, bot as B, cardconfirm as CC, clashwire as CW, coordbot, coursebreak as CB, deepanswer as DA,
    familyread as FR, gapdecide, gaps, mailcompose as MC, mailnew as MN, mailreply as MR, sysbot,
)

from gideon import askwords as AW, replyto as RT
from gideon.agents import mbquality as MQ, mistakebook as MB
from gideon.connectors.feishu import FeishuError
from gideon.core import identity
from gideon.dev.backlog import Backlog
from gideon.doctor import hook as DH
from gideon.timeutil import home_tz


def gate(turn) -> str | None:
    turn.system = turn.bot_id == "system"
    turn.group = turn.ev.get("chat_type") == "group"
    if B.group_ignored(turn.ev, turn.fs, turn.bot_id):
        return "ignored-group"
    turn.mid, turn.key = turn.ev["message_id"], B.thread_key(turn.ev)
    # every capability call this turn carries the thread of this message: background tasks (live deals search) reply here, not in a new DM;
    # group chat / an explicit "DM me" -> not carried (falls back to DM)
    turn.executor = RT.WithOrigin(turn.executor, RT.from_event(turn.ev, turn.bot_id))
    if turn.group:
        turn.executor = CB.GroupExecutor(turn.executor)
    turn.kind = sysbot.SYSTEM_KIND if turn.system else B.PRINCIPAL_KIND
    turn.sender = (turn.ev.get("union_id") or turn.ev["sender"]) if turn.system else turn.ev["sender"]
    turn.shared = turn.shared or turn.st
    turn.simplified = False
    turn.turn_meta = {"effort": "", "why": ""}      # thinking level / escalation reason this turn: handed to the doctor turn loop at the end

    try:
        turn.actor = identity.actor_for_principal(turn.reg, turn.kind, turn.sender, readonly_ok=not turn.system)
    except identity.IdentityError:
        with (turn.st / "unknown_senders.jsonl").open("a") as f:
            f.write(json.dumps({"ts": int(turn.now()), "open_id": turn.ev["sender"], "union_id": turn.ev.get("union_id", ""), "bot": turn.bot_id}) + "\n")
        if not turn.group:
            turn.say("未授权:这个机器人只接受家里已登记的人。", raw=True)
        return "unauthorized"
    return None


def family(turn) -> str | None:
    if not turn.actor.can_invoke:    # read-only family tier: separate path, never reaching any write / confirm / inbox / memory branch
        profile = turn.reg.profile(turn.actor.profile)
        if not FR.admitted(turn.ev, profile, B._self_ids(turn.fs)):
            return "family-ignored"
        try:
            turn.fs.react(turn.mid, "OnIt")
        except FeishuError as e:
            print(f"react failed {turn.mid}: {e}", file=sys.stderr)
        if not turn.superseded():      # unhappy with an answer -> hand to doctor: only file it, the correction is sent by a scheduled step
            DH.safe_observe(thread=turn.key, mid=turn.mid, text=MN.said(turn.ev).get("text") or "", actor=turn.actor.id, bot=turn.bot_id, pkind=turn.kind,
                            sender=turn.sender, thread_id=turn.ev.get("thread_id") or "", root_id=turn.ev.get("root_id") or "",
                            chat_type=turn.ev.get("chat_type") or "", chat_id=turn.ev.get("chat_id") or "", aimed=B.said_to(turn.ev),
                            now=float(turn.ev.get("recv_ts") or turn.now()))      # as of when it was sent: replies delivered while queued were not seen
        return FR.handle(FR.Turn(
            ev=turn.ev, text=MN.said(turn.ev).get("text") or "", speaker=turn.actor.name, profile=profile, reg=turn.reg, executor=turn.executor, kind=turn.kind,
            sender=turn.sender, say=turn.say, superseded=turn.superseded, llm_factory=turn.llm_factory, run_read=B.run_read,
            context=lambda: B.build_context(turn.fs, turn.ev, turn.actor.name, "", include_root=True).replace(B.GUARD, FR.GUARD, 1),
            deep=B.DEEP_AGENT or DA.escalate, run_agent=B.RUN_AGENT, now=datetime.fromtimestamp(turn.now(), home_tz()),
            polish=B.family_text,
            record=lambda reply, calls: DH.turn_done(thread=turn.key, mid=turn.mid, actor=turn.actor.id, reply=reply, calls=calls,
                                                     path=FR.FLOW)))
    return None


def intake(turn) -> str | None:
    turn.owner_turn = B.TURN_RUNNER is not False and turn.actor.id == CC.OWNER_ACTOR and bool(turn.ev.get("text"))
    if turn.owner_turn:
        turn.ev = {**turn.ev, "require_preview_reply": True}
    # never send a "received, processing with the context above" message again: the reaction below is "processing", and only one card is sent when done
    try:       # react as soon as received
        turn.fs.react(turn.mid, "OnIt")
    except FeishuError as e:
        print(f"react failed {turn.mid}: {e}", file=sys.stderr)
    if turn.ev.get("images") and not turn.system and not turn.group and turn.superseded():
        return "superseded"          # superseded by a newer message in the thread: merged into the new batch; don't register a resale item first (the new batch handles it)
    attached = [*(turn.ev.get("images") or []), *(turn.ev.get("files") or [])]
    if attached and not str(turn.ev.get("text") or "").strip() and not turn.system and turn.actor.id in B.MAIL_PEOPLE \
            and (turn.group or turn.actor.id != CC.OWNER_ACTOR or turn.ev.get("files")):
        # lone image / file: note it so a later "send the mail" from the same person picks it up; pure images still go to the resale inbox below
        MC.note_images(turn.st, attached, turn.now(), MC.thread_of(turn.ev), who=turn.ev.get("sender", ""), where=MC.place_of(turn.ev))
        if turn.ev.get("files"):
            if not turn.group:
                turn.say(B.NOTED_FILE, raw=True)
            return "mail-attachment"
    if turn.ev.get("images") and not str(turn.ev.get("text") or "").strip() and not turn.system and not turn.group and turn.actor.id == CC.OWNER_ACTOR:
        # lone image: merge into the unconfirmed mail send if any; also note it for a later "send the mail" (the resale inbox still takes it)
        late = MC.late_images(B.mail_env(turn.fs, turn.reg, turn.executor, turn.st, turn.now, turn.kind, turn.sender), turn.ev)
        if late is None:
            MC.note_images(turn.st, attached, turn.now(), MC.thread_of(turn.ev), who=turn.ev.get("sender", ""), where=MC.place_of(turn.ev))
        else:
            B._idle_sell(turn.ev, turn.actor, turn.fs, turn.idle_store)      # pure image: the resale inbox still keeps a copy (it doesn't reply)
            if late:
                turn.say(late, raw=True)
            return "mail-compose"
    if turn.ev.get("images") and not turn.system and not turn.group and not turn.owner_turn:   # a lone image has no sentence: straight into the inbox
        sell_text = B._idle_sell(turn.ev, turn.actor, turn.fs, turn.idle_store)
        if sell_text is not None:
            if sell_text:
                turn.say(sell_text, raw=True)     # code-composed final reply (ids / version / sendability), no rewrite exit
            return "idle-sell"
    if turn.ev.get("msg_type") != "text" and not (turn.ev.get("msg_type") == "post" and turn.ev.get("text")):   # rich messages with text: treated as text
        turn.say("目前只能处理文字消息。", raw=True)
        return "non-text"

    if turn.backlog_factory is None:
        turn.backlog_factory = Backlog
    return None


def observe(turn) -> str | None:
    # capability gap proposal thread (sent by the system bot; recognised in system and Elsa threads): Alex replying in the gapwatch DM thread = approve / don't, handled in code, no model
    # since group messages without @ are taken too: without @Elsa they may be for someone else, so no code shortcuts (approve / reject proposal, face correct / name,
    # resale draft revision, confirm / void pending); only normal dialogue
    # merged batch: every message must @Elsa (burst.merge_events part_mention_ids), an earlier one without @ can't borrow a later @ for the shortcut
    parts = turn.ev.get("part_mention_ids") or [turn.ev.get("mention_ids") or ()]
    turn.unaddressed = turn.group and not turn.system and not all(set(p) & set(B._self_ids(turn.fs)) for p in parts)
    if turn.superseded():        # superseded by a newer message: merged into the new batch; don't take code shortcuts with side effects first
        return "superseded"
    # Alex (same for Sam) unhappy -> hand to gideon-doctor: only code criteria + filing, a scheduled step re-checks / steps in; never blocks the reply.
    # don't move after the shortcuts below (gap reply / resale revision / confirm): shortcuts answering first are exactly what needs correcting
    if not turn.unaddressed:
        DH.safe_observe(thread=turn.key, mid=turn.mid, text=turn.ev.get("text") or "", actor=turn.actor.id, bot=turn.bot_id, pkind=turn.kind,
                        sender=turn.sender, thread_id=turn.ev.get("thread_id") or "", root_id=turn.ev.get("root_id") or "",
                        chat_type=turn.ev.get("chat_type") or "", chat_id=turn.ev.get("chat_id") or "", aimed=B.said_to(turn.ev),
                        now=float(turn.ev.get("recv_ts") or turn.now()))
    # Feishu quick "mark wrong" entry (Alex only, no model cost): 「标错 …」「/错题 …」「记错题 …」
    if not turn.unaddressed:
        if MB.parse_feishu_flag(turn.ev["text"])[0]:
            tmsgs = B.mistake_history(turn.fs, turn.ev, B.memory_for(turn.bot_id), turn.key)
            target_reply = next((str(m.get("text") or "") for m in tmsgs
                                 if m.get("id") == B.reply_anchor(turn.ev) and m.get("from_bot")), "")
            _, flag_msg, _ = MB.flag_from_feishu(
                actor_id=turn.actor.id, text=turn.ev["text"], thread_messages=tmsgs,
                target_reply=target_reply, thread_key=turn.key, message_id=turn.mid, parent_id=B.reply_anchor(turn.ev), now=turn.now(),
            )
            turn.say(flag_msg, raw=True)
            return "mistakebook-flagged"
        if turn.actor.id == CC.OWNER_ACTOR and MB.enabled() and MQ.APPROVE_RE.fullmatch(turn.ev["text"]):    # 「对了」 = approve the previous one
            MQ.safely(MQ.confirm_reply, thread=turn.key, mid=turn.mid, text=turn.ev["text"], aimed=B.reply_anchor(turn.ev),
                      history=B.mistake_history(turn.fs, turn.ev, B.memory_for(turn.bot_id), turn.key), now=turn.now())
    return None


def clash_reply(turn) -> str | None:
    # typed reply in a course conflict card thread: code takes it first (find id -> parse -> resume the waiting decision), never dialogue;
    # not a conflict thread / unclear which choice (asking why they clash) / superseded -> None, carry on.
    # CW.reply_app decides who may reply where: system DM only Alex; the class group Alex / Sam, without @Elsa
    replied = turn.ev.get("root_id") or turn.ev.get("parent_id")
    clash_app = CW.reply_app(turn.ev, bot_id=turn.bot_id, actor_id=turn.actor.id) if replied else ""
    if clash_app:
        def clash_patch(card_mid, card) -> bool:
            try:
                turn.fs.update_card(card_mid, card)
                return True
            except Exception as e:  # broad catch on purpose — a failed card update doesn't change what was executed
                print(f"feishu-bot: conflict card update failed {card_mid}: {type(e).__name__}", file=sys.stderr)
                return False
        clash = CW.try_reply(turn.ev, patch=clash_patch, cancelled=turn.superseded, app_name=clash_app, by=turn.actor.id, run=lambda cap, params, rid: turn.executor.execute(
            cap, params, principal_kind=turn.kind, principal_id=turn.sender, request_id=rid))
        if clash is not None:
            if turn.superseded():           # decision already applied (calendar may be changed): don't drop the result because a new message arrived
                turn.fs.reply_text(turn.mid, clash, key=f"{turn.mid}:clash", in_thread=True)
            else:
                turn.say(clash, raw=True)   # code-composed sentence (result / why the date doesn't work), no rewrite exit
            return "course-clash-reply"
        if turn.superseded():
            return "superseded"
    return None


def stale_cancel(turn) -> str | None:
    turn.pend_path = turn.st / "pending.json"
    turn.pend = B._load(turn.pend_path, {})
    turn.entry = turn.pend.get(turn.key)
    if turn.entry and turn.now() - turn.entry["ts"] > B.text_ttl(turn.entry):     # typed 「做」 no longer accepted; card buttons still work until CARD_TTL (don't delete)
        stale, turn.entry = turn.entry, None
        # a typed 「取消」 only does less: while the card is still tappable (24h) void it; never refuse the text while the button can still run what they want stopped
        # only a 「取消」 clearly pointing at this card: replied to it; or no reply target and nothing else in the thread awaits them (gap / coordination / system plan)
        # —— don't void an old confirm card when they cancelled a plan; an already tapped one (cards_done) is not changed to cancelled
        if (not turn.unaddressed and B.is_cancel(turn.ev["text"]) and turn.now() - stale["ts"] <= CC.CARD_TTL
                and turn.actor.id in (CC.OWNER_ACTOR, stale.get("actor", ""))
                and B._stale_cancel_aimed(turn.ev, stale, turn.shared, turn.key, turn.system)):
            with CC.LOCK:
                cur = B._load(turn.pend_path, {})
                gone = cur.get(turn.key) == stale and stale.get("pid") not in B._load(turn.st / "cards_done.json", {})
                if gone:
                    cur.pop(turn.key)
                    B._save(turn.pend_path, cur)
            if gone:
                CC.mark_done(turn.st, stale.get("pid", ""), "cancelled")
                B.update_pending_cards(turn.fs, turn.reg, stale, "cancelled")
                MN.tell_requester(turn.fs, stale.get("mail"), "cancelled")
                turn.say("好,上一条待确认已取消,没有执行(卡上的按钮也作废了)。", raw=True)
                return "pending-cancelled"
    return None


def typed_ask(turn) -> str | None:
    # untapped button cards in the thread: typing 「修 / 做 / 加 / 可以 / 撤」 counts once, resuming the same card (tapped / typed runs once)
    if not turn.unaddressed and not turn.group and turn.actor.id == CC.OWNER_ACTOR and (AW.is_yes(turn.ev["text"]) or AW.is_no(turn.ev["text"])):
        gap_open = gaps.find_by_proposal(gaps.load(turn.shared), turn.key)
        plan_open = sysbot.load_plans(turn.shared).get(turn.key) or {}
        co_open = coordbot._read(turn.shared).get(turn.key) or {}
        carded = {e.get("kind") for _, e in AC.live(turn.shared, turn.key)}
        plan_bare = turn.system and plan_open.get("status") == "approved" and "plan" not in carded     # delivered, no card attached
        co_bare = turn.system and bool(co_open.get("plan")) and "coord" not in carded
        gap_waits = bool(gap_open and gap_open.get("status") == "proposed")
        stale_card = B._load(turn.pend_path, {}).get(turn.key)          # typed replies after 30 minutes not accepted while buttons still work: still counts as one for reference
        old_waits = bool(not turn.entry and stale_card and turn.now() - stale_card["ts"] <= CC.CARD_TTL)
        hit = AC.typed(turn.ask_env(), turn.key, turn.ev["text"], aimed=B.reply_anchor(turn.ev), event=turn.mid,
                       also={"plan": plan_open.get("reply_mids") or (), "coord": co_open.get("plan_reply_mids") or ()},
                       competing=bool(turn.entry or old_waits or gap_waits or plan_bare or co_bare),
                       seen=lambda shown: B.seen_before(turn.ev, shown))
        if hit is not None:
            turn.say(hit[0], raw=True)
            for ask in hit[1]:
                AC.resend(turn.ask_env(), ask, turn.mid)
            if (turn.entry or old_waits or gap_waits or plan_bare or co_bare) and hit[1]:      # also lay out the other ones to tap
                turn.reshow_pending(turn.entry or (stale_card if old_waits else None))
                if gap_waits and turn.system:
                    gapdecide.resend(turn.shared, gap_open["id"], turn.fs, turn.mid)
                if plan_bare:
                    AC.show_promised(turn.ask_env(), "plan", root=turn.key, reply_to=turn.mid, plan=plan_open)
                if co_bare and co_open.get("plan_reply_mids"):      # no button for a plan whose body wasn't read back complete
                    turn.coord_card(co_open["plan"])
            return "ask-reply"
    return None


def mail_compose(turn) -> str | None:
    # sending mail on behalf (any new mail, and Sam): graph mail-compose reads the original / finds recipients / drafts / sends a confirm card;
    # with a send card in the thread, 「改一下:…」 goes through the same graph for a new card. The local model doesn't judge; same path if it is down
    if not turn.system and turn.actor.id in B.MAIL_PEOPLE and not turn.unaddressed:
        mine = turn.actor.id == CC.OWNER_ACTOR and not turn.group
        root_mail = MR.target(sysbot.load_ctx(turn.shared, turn.key)) if mine else {}
        env = B.mail_env(turn.fs, turn.reg, turn.executor, turn.st, turn.now, turn.kind, turn.sender, turn.superseded, requester=turn.actor.id, away=not mine)
        said = MN.said(turn.ev)                       # strip the header from merged bursts
        done = B.mail_revision(env, said, turn.key)
        if done is None:
            done = B.mail_request(env, said, turn.key, turn.shared, root_mail)
        if done is not None:
            out_text, tag = done
            if out_text == MC.SUPERSEDED:
                return "superseded"
            if out_text:
                turn.say(out_text, raw=True)     # code-written sentence, no rewrite exit
            DH.turn_done(thread=turn.key, mid=turn.mid, actor=turn.actor.id, reply=out_text or "已发出确认卡 / 选收件人卡",
                         calls=env.calls, path=tag)
            return "mail-compose"
    return None
