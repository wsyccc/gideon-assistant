# -*- coding: utf-8 -*-
"""The graph's intent-handling nodes: pending confirm, gap, faces, coordinator, system plan, investigation (formerly `bot._handle`).

Each node may claim the message at most once: returning a tag ends it, ⛔ go no further.
"""
from __future__ import annotations

import re
import sys

from feishu_bot import (
    askcard as AC, bot as B, cardconfirm as CC, coordbot, elsainv as EI, gapdecide, gaps, lanhint, mailnew as MN,
    mailreply as MR, modelturn, sysagent as SA, sysbot,
)

from gideon import askwords as AW
from gideon.face import feedback as face_feedback


def owner_only_mail(turn) -> str | None:
    if turn.entry and turn.actor.id != CC.OWNER_ACTOR and MR.sends_mail(turn.entry.get("items") or []) \
            and (B.is_confirm(turn.ev["text"]) or B.is_cancel(turn.ev["text"])):
        turn.say("这封邮件要 Alex 自己点「发送」或「不发」。", raw=True)
        return "pending-owner-only"
    return None


def remap_action(turn) -> str | None:
    turn.action = turn.actions[0] if turn.actions else None
    if (turn.system and turn.owner_turn and turn.action in {"dialogue", "diagnose"} and sysbot.is_whitelist_request(turn.ev["text"])
            and (turn.plan_snapshot or {}).get("status") not in B.LIVE_PLAN):
        # "Whitelist this / stop reporting" in an alert thread: code is sure it is a baseline-changing plan → offer the plan (approved, then "做" files it), ⛔ not just
        # "I can't remember that". Ones that picked sys_fix / sys_do are not changed here: let them check their confirm words and reply target first, fallback_action below drops to a plan if not taken
        print(f"feishu-bot: {turn.mid} action {turn.action} rerouted to propose (whitelist / stop reporting)", flush=True)
        turn.action = "propose"
    # An approved plan still awaiting confirmation (no card attached / old plan): "修 / 做 / 加 / 可以" confirms it, ⛔ going down another action and inventing "not received"
    turn.plan_yes = bool(turn.system and turn.actor.id == CC.OWNER_ACTOR and AW.is_yes(turn.ev["text"]) and not (turn.entry or turn.gap_snapshot or turn.co_snapshot.get("plan"))
                    and (sysbot.load_plans(turn.shared).get(turn.key) or {}).get("status") == "approved")
    if turn.plan_yes:
        turn.action = "sys_do"
    turn.idle_topic =bool((turn.facts.get("listing") or {}).get("in_preview_topic"))     # resale preview thread: things resale can do ⛔ be recorded as gaps
    turn.strong_confirm = AW.is_yes(turn.ev["text"])
    turn.cancel_message = B.is_cancel(turn.ev["text"])
    turn.parent = turn.ev.get("parent_id")
    turn.aimed = B.reply_anchor(turn.ev)        # pending / plan / list are all in the thread: only this counts as the reply target (gap proposals and system notices are thread roots, still parent)
    return None


def gap_reply(turn) -> str | None:
    gap_text = None
    if not turn.unaddressed and turn.picked("gap_confirm", "gap_cancel"):
        with_note = gaps.yes_with_note(turn.ev["text"])      # same confirm-word table
        gap_yes = turn.strong_confirm or gaps.is_proposal_yes(turn.ev["text"])     # same table as the confirm word written on the card
        gap_ok = gap_yes or (with_note and gaps.classify_reply(turn.ev["text"], False)[0] == "confirm")
        current_gap = gaps.find_by_proposal(gaps.load(turn.shared), turn.key)
        reply_to_proposal = current_gap and ((turn.parent or turn.ev.get("root_id")) == current_gap.get("proposal_mid")
                                             or turn.aimed in (current_gap.get("resent_mids") or ()))
        # Whether the reply targets the plan is judged only by the explicit reply target aimed: typed directly in the thread, parent = thread root = plan message, ⛔ treat non-empty parent
        # as "targeted" — with a pending card / coordination plan / system plan in the same thread, a typed "做" may be for that card (model wrongly picking gap_confirm would file and dispatch the gap)
        ambiguous = not turn.aimed and (turn.entry or turn.co_snapshot.get("plan") or turn.plan_snapshot or AC.live(turn.shared, turn.key))
        if turn.action:
            valid = turn.cancel_message if turn.action == "gap_cancel" else gap_ok
            if not (reply_to_proposal and not ambiguous and current_gap == turn.gap_snapshot and valid):
                gap_text = gaps.why_not_taken(on_proposal=bool(reply_to_proposal), ambiguous=bool(ambiguous),
                                              changed=current_gap != turn.gap_snapshot, word_ok=bool(valid), gap=current_gap)
        if gap_text is None and (not turn.owner_turn or reply_to_proposal and not ambiguous and (gap_ok or turn.cancel_message)):
            gap_text = gaps.handle_reply(turn.shared, turn.key, turn.actor.id, turn.ev["text"], gap_yes if turn.action else B.is_confirm(turn.ev["text"]),
                                         turn.backlog_factory, now=turn.now())
    if gap_text is not None:
        turn.say(gap_text, raw=True)     # final reply assembled by code (with gap id and real status), ⛔ not through the rewrite exit
        still = gaps.find_by_proposal(gaps.load(turn.shared), turn.key)
        if turn.system and still and still.get("status") == "proposed":      # not taken: resend the plan card for them to tap
            gapdecide.resend(turn.shared, still["id"], turn.fs, turn.mid)
        return "gap-reply"
    return None


def face_reply(turn) -> str | None:
    # Face recognition: "this is not Mia" / "1 Mia" in the thread of a Klasso guess push / library montage = correction / naming, handled by code, not the model
    face_text = None
    if not turn.unaddressed and turn.picked("face") and (
        turn.action is None or not any(c in turn.ev["text"] for c in "「」『』“”")
    ):
        face_text = face_feedback.handle_reply(turn.shared, turn.key, turn.actor.id, turn.ev["text"], turn.reg, msg_id=turn.mid)
    if face_text is not None:
        turn.say(face_text, raw=True)    # final reply assembled by code (which gallery item changed), ⛔ not through the rewrite exit
        return "face-reply"
    return None


def idle_revise(turn) -> str | None:
    if not turn.system and not turn.unaddressed and turn.picked("idle_revise"):
        idle_text = B._idle_revise(turn.ev, turn.actor, turn.fs, turn.idle_store)
        if idle_text is not None:
            turn.say(idle_text, keep_words=True)
            return "idle-revise"
    return None


def pending_guard(turn) -> str | None:
    if turn.entry and turn.unaddressed and (B.is_cancel(turn.ev["text"]) or B.is_confirm(turn.ev["text"])) and turn.action is None:
        # Since group messages without @ are also answered, "好 / 做 / 不用了" said to someone else ⛔ confirm / void Elsa's pending write: in groups it needs @Elsa (or the card)
        turn.say("这条待确认还在。请点卡片上的按钮。" if turn.entry.get("card_mid") else
            "这条待确认还在,没有执行。群里要办请 @Elsa 说一声。", raw=True)
        return "pending-needs-at"
    if turn.action in {"pending_confirm", "pending_cancel"} or turn.simplified and turn.entry and (B.is_confirm(turn.ev["text"]) or turn.cancel_message):
        valid_words = ((turn.strong_confirm or turn.cancel_message) if turn.action is None
                       else turn.strong_confirm if turn.action == "pending_confirm" else turn.cancel_message)
        target_mid = (turn.entry or {}).get("card_mid") or (turn.entry or {}).get("reply_mid")
        if (not turn.entry or not valid_words or turn.aimed and turn.aimed != target_mid and turn.aimed not in (turn.entry.get("card_copies") or ())
                or not turn.aimed and (turn.gap_snapshot or turn.co_snapshot.get("plan") or turn.plan_snapshot or AC.live(turn.shared, turn.key))
                or not turn.aimed and turn.action != "pending_cancel" and not (turn.cancel_message and turn.action is None)
                and not B.seen_before(turn.ev, turn.entry.get("shown_ts"))):
            turn.reshow_pending(turn.entry)
            turn.say("请核对最新确认卡，再点卡片上的按钮。没有执行。" if (turn.entry or {}).get("card_mid") else
                "请核对最新的待确认操作。没有执行。", raw=True)
            return "model-blocked"
    return None


def pending_cancel(turn) -> str | None:
    if turn.entry and turn.picked("pending_cancel") and B.is_cancel(turn.ev["text"]):
        with CC.LOCK:
            turn.pend = B._load(turn.pend_path, {})
            cancelled_pending = turn.pend.get(turn.key) == turn.entry and turn.now() - turn.entry["ts"] <= B.text_ttl(turn.entry)
            if cancelled_pending:
                turn.pend.pop(turn.key)
                B._save(turn.pend_path, turn.pend)
        if not cancelled_pending:
            turn.say("待确认操作已变，请核对最新卡片。", raw=True)
            return "model-blocked"
        if turn.entry.get("pid"):
            CC.mark_done(turn.st, turn.entry["pid"], "cancelled")
        B.update_pending_cards(turn.fs, turn.reg, turn.entry, "cancelled")
        MN.tell_requester(turn.fs, turn.entry.get("mail"), "cancelled")
        turn.say("好,上一条待确认已取消,没有执行。", raw=True)
        return "pending-cancelled"
    return None


def pending_confirm(turn) -> str | None:
    if turn.entry and (turn.action == "pending_confirm" or turn.action is None and B.is_confirm(turn.ev["text"])):
        origin = (turn.entry.get("mail") or {}).get("origin_key", "")
        if origin and origin != turn.key and turn.ev.get("busy") and turn.ev["busy"](origin):      # the originator may be cancelling / revising
            turn.say("发起这封信的话题里还有刚收到的话没处理完,没有发;请过几秒再点一次卡上的按钮。", raw=True)
            return "model-blocked"
        with CC.LOCK:
            turn.pend = B._load(turn.pend_path, {})
            already_done = turn.entry.get("pid") in B._load(turn.st / "cards_done.json", {})
            card = turn.entry.get("card_mid") or turn.entry.get("reply_mid")
            current = (turn.pend.get(turn.key) == turn.entry and turn.now() - turn.entry["ts"] <= B.text_ttl(turn.entry)
                       and (turn.aimed in (card, *(turn.entry.get("card_copies") or ())) if turn.aimed else B.seen_before(turn.ev, turn.entry.get("shown_ts"))))
            if current and not already_done:
                B.exec_begin(turn.st, turn.key, turn.entry, kind=turn.kind, pid=turn.sender, mid=turn.mid, simplified=turn.simplified, answer=True,
                           system=turn.system)
            if current:
                turn.pend.pop(turn.key)
                B._save(turn.pend_path, turn.pend)
        if already_done:
            turn.say("这条已经通过卡片处理过了,不会重复执行。", raw=True)
            return "confirmed-dup"
        if not current:
            turn.say("待确认操作已变，请核对最新卡片。没有执行。", raw=True)
            return "model-blocked"
        turn.text, status = B.run_confirmed_status(turn.executor, turn.entry, kind=turn.kind, pid=turn.sender)
        B.exec_result(turn.st, turn.key, turn.text, status)
        told = MN.tell_requester(turn.fs, turn.entry.get("mail"), status)
        B.mark_seen(turn.st, turn.mid)                            # really executed: even if the reply cannot be sent, redelivery must not rerun it
        if turn.entry.get("pid"):
            CC.mark_done(turn.st, turn.entry["pid"], status)
            B.update_pending_cards(turn.fs, turn.reg, turn.entry, status, turn.text)        # after a text confirm, sync the original card and copies to the result
        turn.say(turn.text)
        if told:
            B.exec_clear(turn.st, turn.key)                       # clear only once reply and status card are both written; else keep for startup recovery
        return "confirmed"
    return None


def idle_degraded(turn) -> str | None:
    if not turn.system and not turn.group and turn.action is None:     # idle keyword recognition only when degraded
        sell_text = B._idle_sell(turn.ev, turn.actor, turn.fs, turn.idle_store)
        if sell_text is not None:
            B._save(turn.pend_path, turn.pend)
            if sell_text:
                turn.say(sell_text, raw=True)
            return "idle-sell"
    return None


def coordinator(turn) -> str | None:
    if turn.system and (turn.action is None or turn.action.startswith("coord_")):
        coord_change = turn.action in {"coord_confirm", "coord_cancel"} or (
            turn.simplified and turn.co_snapshot.get("plan") and (turn.strong_confirm or turn.cancel_message or sysbot.is_fix(turn.ev["text"])
                                                        or coordbot.CONFIRM_RE.fullmatch(sysbot.norm(turn.ev["text"])))
        )
        if coord_change and turn.co_snapshot.get("plan"):
            replies = turn.co_snapshot.get("plan_reply_mids") or []
            if not replies or (turn.aimed not in replies if turn.aimed else (turn.entry or turn.plan_snapshot or turn.gap_snapshot
                                                                     or not B.seen_before(turn.ev, turn.co_snapshot.get("plan_shown_ts")))):
                turn.reshow()
                turn.say("当前没有执行;请点最新那张方案卡上的按钮。", raw=True)
                return "model-blocked"
        if turn.action in {"coord_confirm", "coord_cancel", "coord_add"} and (coordbot._read(turn.shared).get(turn.key) or {}) != turn.co_snapshot:
            turn.say("排期列表或方案已变，请核对最新版再确认。", raw=True)
            return "model-blocked"
        co_text = coordbot.handle(turn.shared, turn.key, turn.mid, turn.actor.id, turn.ev["text"], ex=turn.executor, kind=turn.kind, sender=turn.sender, bl_factory=turn.backlog_factory,
                                  ctx_fn=lambda: B.build_context(turn.fs, turn.ev, turn.actor.name, sysbot.ctx_block(sysbot.load_ctx(turn.shared, turn.key))),
                                  dispatch_text=lambda: coordbot.dispatch_digest(turn.backlog_factory()), analyze=turn.coord_analyze,
                                  action=turn.action.removeprefix("coord_") if turn.action else None, strict_writes=turn.owner_turn,
                                  # List ordinal without a reply target: another pending / plan in the thread → ambiguous reference, ⛔ enqueue from the old list
                                  parent=turn.aimed, seen=lambda shown: (B.seen_before(turn.ev, shown)
                                                                    and not (turn.entry or turn.plan_snapshot or turn.gap_snapshot)))
        if co_text is not None:
            B._save(turn.pend_path, turn.pend)
            co_now = (coordbot._read(turn.shared).get(turn.key) or {}) if turn.owner_turn else {}
            needs_receipt = (co_now.get("plan") and co_now.get("plan_mid") == turn.mid) or co_now.get("listed_mid") == turn.mid
            out = turn.say(co_text, exact_delivery=(co_text,) if needs_receipt else ())
            if needs_receipt and out and out.get("verified_parts"):
                coordbot.reply_delivered(turn.shared, turn.key, turn.mid, out["verified_parts"], at=turn.now())
            stored = coordbot._read(turn.shared).get(turn.key) or {}
            if not stored.get("plan"):
                AC.settle(turn.ask_env(), turn.key, "coord", co_text)      # plan filed / voided: card changes to the result
            else:
                # New plan: attach buttons only when the body reads back complete. Typed confirm failed and the reply asks to tap the card (old text plan had none): attach one
                fresh_plan = stored.get("plan_mid") == turn.mid and out and out.get("verified_parts")
                if stored.get("plan_mid") == turn.mid and not fresh_plan:
                    turn.say("上面的方案没有确认完整送达,这次没挂确认按钮、也没建单;要我重发直接说。", raw=True)
                retry = stored["plan"] == turn.co_snapshot.get("plan") and "卡上的「确认」" in co_text
                if (fresh_plan or retry) and not turn.coord_card(stored["plan"]):
                    turn.say("按钮卡这次没发出来(万一看到了,点它也行),还没建单;要做直接说一声。", raw=True)
            return "coord"
    return None


def sys_fix(turn) -> str | None:
    if turn.system and turn.picked("sys_fix"):
        if turn.owner_turn and sysbot.is_fix(turn.ev["text"]) and (
            (turn.aimed and turn.aimed != turn.key) or (not turn.aimed and (turn.entry or turn.gap_snapshot or turn.co_snapshot.get("plan") or turn.plan_snapshot))
        ):
            turn.say("请直接回复要修复的那条系统通知。这次没有启动修复。", raw=True)
            return "model-blocked"
        if turn.owner_turn and sysbot.is_fix(turn.ev["text"]) and AC.fix_started(turn.shared, turn.key):     # started from the card with no recorded result: ⛔ rerun from the old entry
            turn.say("这个话题的修复程序跑过或跑到一半(可能已改过设备),不会自动再跑;要继续请另说要建什么排期。", raw=True)
            return "model-blocked"
        fix_text = sysbot.handle_fix(turn.shared, turn.key, turn.mid, turn.actor.id, turn.ev["text"], turn.backlog_factory, fixer=turn.fixer,
                                      thread_fn=lambda: B.build_context(turn.fs, turn.ev, turn.actor.name, ""), ack=lambda t: turn.say(t, raw=True))
        if fix_text is not None:
            B._save(turn.pend_path, turn.pend)
            turn.say(fix_text)
            return "fix-scheduled"
    return None


def sys_do(turn) -> str | None:
    if turn.system and turn.picked("sys_do"):
        if turn.owner_turn and (sysbot.takes_do(turn.shared, turn.key, turn.ev["text"]) or turn.plan_yes):
            reply_mids = (turn.plan_snapshot or {}).get("reply_mids") or [(turn.plan_snapshot or {}).get("reply_mid")]
            competing = turn.entry or turn.gap_snapshot or turn.co_snapshot.get("plan")
            if ((turn.aimed and turn.aimed not in reply_mids) or not turn.aimed and competing
                    or not turn.aimed and not B.seen_before(turn.ev, (turn.plan_snapshot or {}).get("shown_ts"))
                    or B._load(turn.shared / sysbot.PLANS_FILE, {}).get(turn.key) != turn.plan_snapshot):
                turn.reshow_plan(turn.plan_snapshot)
                turn.say("当前没有执行;请点话题里那张卡上的按钮确认。", raw=True)
                return "model-blocked"
        do_text = sysbot.handle_do(turn.shared, turn.key, turn.mid, turn.actor.id, turn.ev["text"], turn.backlog_factory)   # approved plan + Alex replies "做" before filing a backlog item
        if do_text is not None:
            B._save(turn.pend_path, turn.pend)
            turn.say(do_text, raw=True)
            if (sysbot.load_plans(turn.shared).get(turn.key) or {}).get("status") == "scheduled":
                AC.settle(turn.ask_env(), turn.key, "plan", do_text)
            return "do-scheduled"
    return None


def sys_cancel(turn) -> str | None:
    if turn.system and (turn.action == "sys_cancel" or turn.simplified and turn.plan_snapshot and turn.cancel_message):
        clauses = [t for t in re.split(r"[，,。；;]", turn.ev["text"].strip()) if t.strip()]
        cancelled_plan = False
        reply_mids = (turn.plan_snapshot or {}).get("reply_mids") or [(turn.plan_snapshot or {}).get("reply_mid")]
        right_target = turn.aimed in reply_mids if turn.aimed else not (turn.entry or turn.gap_snapshot or turn.co_snapshot.get("plan"))
        # A plan already filed (scheduled) cannot be unfiled here: ⛔ delete the record then reply "cancelled" (the item still gets dispatched)
        pending_plan = (turn.plan_snapshot or {}).get("status") in {"approved", "unapproved", "awaiting_delivery"}
        if clauses and right_target and pending_plan and all(B.is_cancel(t) for t in clauses):
            with sysbot.txn(turn.shared, sysbot.PLANS_FILE) as plans:
                if turn.plan_snapshot and plans.get(turn.key) == turn.plan_snapshot:
                    plans.pop(turn.key, None)
                    cancelled_plan = True
            if cancelled_plan:
                AC.settle(turn.ask_env(), turn.key, "plan", "已取消,没建单、没执行。")
        if not cancelled_plan and turn.plan_snapshot and turn.plan_snapshot.get("status") == "scheduled":
            turn.say(f"这个方案已经建成排期 {turn.plan_snapshot.get('backlog_id', '')}，在这里取消不了。要撤请说撤哪条排期。这次没有改动。",
                raw=True)
            return "model-blocked"
        if not cancelled_plan:
            turn.reshow_plan(turn.plan_snapshot)
        turn.say("已取消待执行的方案。" if cancelled_plan else "这次没有改动;要撤请点方案卡上的「取消」。", raw=True)
        return "do-cancelled" if cancelled_plan else "model-blocked"
    return None


def investigate(turn) -> str | None:
    if not turn.system and not turn.unaddressed and turn.picked("investigate", "investigate_file"):
        inv_ctx = sysbot.load_ctx(turn.shared, turn.key)
        if inv_ctx and (turn.action or EI.wants(turn.ev["text"], inv_ctx, turn.actor.id)):
            allow_backlog = turn.action in (None, "investigate_file") and EI.authorizes_backlog(turn.ev["text"])
            if turn.action == "investigate_file" and not allow_backlog:
                # Whether to file a backlog item: let them tap the button, ⛔ ask them to type some word
                asked = turn.owner_turn and AC.show_promised(
                    turn.ask_env(), "backlog", root=turn.key, reply_to=turn.mid,
                    notes=(f"通知话题 {turn.key};Alex 原话:{modelturn.redact(turn.ev['text'])[:200]}\n建单时还没读过这条通知的日志:先读证据、查实根因再改。"
                           f"\n来源服务:{inv_ctx.get('service') or '-'};通知证据:{modelturn.redact(str(inv_ctx.get('evidence') or '-'))[:600]};"
                           f"证据文件:{'、'.join(map(str, inv_ctx.get('evidence_paths') or ())) or '无登记'}"),
                    title=f"[查原因] {sysbot.short(inv_ctx.get('title') or inv_ctx.get('category') or '', 40)}")
                turn.say("我可以只读查原因,这次没有建单。要登记排期请点话题里那张卡上的「确认」。" if asked
                    else "我可以只读查原因,这次没有建单。要登记排期请直接说要登记。", raw=True)
                return "model-blocked"
            tag = B._elsa_investigate(turn.ev, inv_ctx, key=turn.key, actor=turn.actor, fs=turn.fs, reg=turn.reg, executor=turn.executor, kind=turn.kind, sender=turn.sender,
                                    shared=turn.shared, backlog_factory=turn.backlog_factory, say=turn.say, superseded=turn.superseded,
                                    allow_backlog=allow_backlog if turn.owner_turn else turn.action is None)
            if tag is not None:
                B._save(turn.pend_path, turn.pend)
                return tag
    return None


def reopen_action(turn) -> str | None:
    if turn.action and turn.action not in B.OPEN_ACTIONS:
        # The branch did not take it (not a confirm word / no matching plan or context): ⛔ reply a dead "step could not be executed"; fall back to chat / system plan,
        # where the model answers from context or says what can be done; writes still go through confirm cards, plans are still reviewed then await "做"
        fb = B.fallback_action(turn.ev["text"], system=turn.system, owner_turn=turn.owner_turn, plan=turn.plan_snapshot)
        print(f"feishu-bot: {turn.mid} action {turn.action} not possible here, falling back to {fb}", flush=True)
        turn.fallen.append(turn.action)
        turn.action = fb
    turn.lanh = lanhint.Hint()
    if turn.system:       # asking about a home device / LAN IP: code checks the device table + inspection data first; all three tiers get it
        try:
            turn.lanh = (B.LAN_HINT or lanhint.lookup)(turn.ev["text"])
        except (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError) as e:   # lookup itself does not raise; clues only speed up, never block the answer (Infinity → OverflowError)
            print(f"feishu-bot: device clue failed {turn.mid} {type(e).__name__}", file=sys.stderr)
    turn.lan = turn.lanh.text
    # Same when degraded (action None): "whitelist" ⛔ overwrite a plan still awaiting "做" / already filed
    turn.wants_plan = (turn.action == "propose" if turn.action else sysbot.is_plan_question(turn.ev["text"]) or (
        sysbot.is_whitelist_request(turn.ev["text"]) and (turn.plan_snapshot or {}).get("status") not in B.LIVE_PLAN)) if turn.owner_turn else None
    turn.allow_diagnosis = not SA.wants_action(turn.ev["text"]) if turn.action is None else not turn.wants_plan
    turn.mail_intent = (not turn.system and turn.actor.id == MR.OWNER and not MR.SELF_SEND_RE.search(turn.ev["text"])
                   and (turn.action == "mail_draft" or turn.action in (None, "dialogue") and MR.intent(turn.ev["text"], turn.actor.id)))
    turn.held: list = []
    turn.dropped = ""                     # old send card voided this turn (tell them)
    turn.mail_q: dict = {}                # original mail of a thread-root Gmail notification; filled below after identifying the person
    turn.escalated = False                # system thread: already escalated to Codex → Claude this turn (the exit gate escalates only once)
    return None
