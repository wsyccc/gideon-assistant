# -*- coding: utf-8 -*-
"""Graph action-selection node: assemble options -> model picks -> code normalises -> login / resale / clarify (formerly `bot._handle`)."""
from __future__ import annotations

import sys

from feishu_bot import bot as B, cardconfirm as CC, coordbot, gaps, mailreply as MR, modelturn, sysbot

from gideon import askwords as AW
from gideon.doctor import hook as DH
from gideon.idle import sell
from gideon.sitelogin import bot as loginbot


def offer_actions(turn) -> str | None:
    turn.actions = None
    turn.fallen: list[str] = []     # actions that could not proceed this round and fell back to dialogue / plan: the prompt must say they were not executed
    turn.facts: dict = {}
    turn.idle_ctx, turn.idle_snapshot = None, None
    turn.co_snapshot, turn.plan_snapshot = {}, None
    turn.gap_snapshot = None
    if not turn.owner_turn:
        return None
    turn.root_ctx = sysbot.load_ctx(turn.shared, turn.key)
    turn.offer = {"dialogue", "clarify"}
    if not turn.group:
        turn.offer.add("site_login")       # 「我登录了 X」: recognised by Elsa / the system bot, Alex only (owner_turn identifies by account)
    # reply_to: present only when "reply" was used on a specific message; just talking in a thread (parent = root) is empty, so the model doesn't think they replied to the root
    turn.facts = {"attachments": len(turn.ev.get("images") or []), "reply_to": B.reply_anchor(turn.ev), "topic_root": turn.ev.get("root_id")}
    if not turn.unaddressed:
        if turn.entry:
            turn.facts["pending"] = {"card": turn.entry.get("card_mid") or turn.entry.get("reply_mid"), "operations": [i.get("cap") for i in turn.entry["items"]],
                                "source_message": turn.entry.get("src"), "status": "awaiting_confirmation"}
            turn.offer.update(("pending_confirm", "pending_cancel"))
        turn.gap_snapshot = gaps.find_by_proposal(gaps.load(turn.shared), turn.key)
        if turn.gap_snapshot and turn.gap_snapshot.get("status") == "proposed":
            turn.facts["gap"] = {"id": turn.gap_snapshot["id"], "status": "proposed", "proposal": turn.gap_snapshot.get("proposal_mid")}
            turn.offer.update(("gap_confirm", "gap_cancel"))
        else:
            turn.gap_snapshot = None
        if str((turn.root_ctx or {}).get("evidence") or "").startswith(("face:", "face-enroll:")):
            turn.offer.add("face")
        if turn.system:
            turn.co_snapshot = coordbot._read(turn.shared).get(turn.key) or {}
            turn.plan_snapshot = B._load(turn.shared / sysbot.PLANS_FILE, {}).get(turn.key)
            turn.facts.update(coordinator={"plan_pending": bool(turn.co_snapshot.get("plan")), "plan_reply": turn.co_snapshot.get("plan_reply_mid"),
                                      "listed": turn.co_snapshot.get("listed")},
                         system_plan={k: (turn.plan_snapshot or {}).get(k) for k in ("status", "reply_mid", "reply_mids")})
            turn.offer.update(k for k in modelturn.TOOLS if k.startswith("coord_"))
            turn.offer.update(("sys_fix", "sys_do", "diagnose", "propose"))
            if turn.plan_snapshot and turn.plan_snapshot.get("status") in {"approved", "unapproved"}:
                turn.offer.add("sys_cancel")
        else:
            if turn.root_ctx:
                turn.offer.update(("investigate", "investigate_file"))
                if MR.target(turn.root_ctx):
                    turn.offer.add("mail_draft")
            turn.offer.add("idle_revise")
            if not turn.group:
                turn.offer.add("idle_start")
                if turn.ev.get("images"):
                    turn.offer.add("idle_inbox")
                try:
                    turn.idle_ctx = B._sell_context(turn.fs, turn.idle_store)
                    if turn.idle_ctx is not None:
                        turn.idle_snapshot, rows, linked = sell.turn_target(turn.idle_ctx.store, turn.ev)
                        turn.facts["inbox_photos"] = len(turn.idle_ctx.inbox.peek(sell.OWNER))     # photos first, words later
                        turn.facts["active_listings"] = [{"id": r["id"], "name": r["name"]} for r in rows]
                        if turn.idle_snapshot:
                            ch = turn.idle_snapshot["draft"]["chat"]
                            turn.facts["listing"] = {"id": turn.idle_snapshot["id"], "status": turn.idle_snapshot["status"],
                                                "version": ch.get("version"), "linked_version": linked,
                                                "preview": ch.get("shown", {}).get("mid"),
                                                "in_preview_topic": linked != 0,     # the thread root / reply target is this item's preview
                                                "preview_delivered": sell._shown(turn.idle_snapshot),
                                                "photo_count": len(ch.get("photos") or [])}
                        if rows or turn.idle_snapshot:
                            turn.offer.update(k for k in modelturn.TOOLS if k.startswith("idle_") and k != "idle_inbox")
                except Exception as e:
                    print(f"feishu-bot: reading resale context failed {turn.mid}: {type(e).__name__}", file=sys.stderr)
                    turn.facts["listing_unavailable"] = True
    return None


def choose_actions(turn) -> str | None:
    if not turn.owner_turn:
        return None
    turn.context = B.build_context(turn.fs, turn.ev, turn.actor.name, sysbot.ctx_block(turn.root_ctx) if turn.root_ctx else "", mem=B.memory_for(turn.bot_id), key=turn.key, include_root=True)
    try:
        turn.actions = modelturn.choose(turn.context, turn.facts, turn.offer, runner=B.TURN_RUNNER)
    except Exception as e:
        print(f"feishu-bot: reading dialogue actions failed {turn.mid}: {type(e).__name__}", file=sys.stderr)
    if turn.superseded():
        return "superseded"
    turn.actions = B.idle_fallback(turn.ev, turn.actions, turn.idle_snapshot, turn.facts, turn.entry, turn.gap_snapshot)
    # log the actions chosen this round (only "model-blocked" was recorded once, so the dead-end action was unknown)
    print(f"feishu-bot[{turn.bot_id}]: {turn.mid} selected actions {','.join(turn.actions) if turn.actions else '-(model unavailable, degraded)'}", flush=True)
    return None


def normalize_actions(turn) -> str | None:
    if not turn.owner_turn:
        return None
    turn.pend = B._load(turn.pend_path, {})
    fresh_entry = turn.pend.get(turn.key)
    if fresh_entry and turn.now() - fresh_entry["ts"] > CC.ttl_for(fresh_entry, CC.CARD_TTL):
        turn.pend.pop(turn.key, None)
    if not turn.actions:
        turn.entry = turn.pend.get(turn.key)
        if turn.entry and turn.now() - turn.entry["ts"] > B.text_ttl(turn.entry):   # typed replies older than 30 minutes are not accepted (card buttons still work)
            turn.entry = None
    if turn.actions and any(a not in turn.offer for a in turn.actions):
        # an action not offered here was chosen: no dead-end fixed sentence; fall back to dialogue / system plan; dialogue writes still use confirm cards
        fb = B.fallback_action(turn.ev["text"], system=turn.system, owner_turn=turn.owner_turn, plan=turn.plan_snapshot)
        print(f"feishu-bot: {turn.mid} actions {','.join(turn.actions)} not available in this thread, falling back to {fb}", flush=True)
        turn.fallen.extend(a for a in turn.actions if a not in turn.offer)     # the offered one doesn't count as not executed
        turn.actions = (fb,)
    turn.simplified = turn.actions is None
    if turn.simplified and not turn.system and not turn.group and turn.ev.get("images"):
        sell_text = B._idle_sell(turn.ev, turn.actor, turn.fs, turn.idle_store)
        if sell_text is not None:
            if sell_text:
                turn.say(sell_text, raw=True)
            return "idle-sell"
    if turn.simplified and sell.VAGUE_RE.fullmatch(sell.norm(turn.ev["text"])) and (
        turn.entry or turn.idle_snapshot or turn.gap_snapshot or turn.co_snapshot.get("plan") or turn.plan_snapshot
    ):
        turn.actions = ("clarify",)
    if turn.actions in {("clarify",), ("dialogue",)} and not turn.fallen and turn.idle_ctx is not None and turn.ev.get("images"):   # a fallen-back dialogue doesn't take images
        turn.idle_ctx.inbox.put(turn.actor.id, list(turn.ev["images"]))
    if turn.actions == ("clarify",) and not B.clarifiable(turn.entry, turn.idle_snapshot if (turn.facts.get("listing") or {}).get("in_preview_topic") else None,
                                                      turn.gap_snapshot, turn.co_snapshot, turn.plan_snapshot, turn.ev):
        # nothing in the thread (pending / plan / gap proposal / resale) to "continue": the fixed 「请说明你想继续哪一步」 misses the question
        # -> hand to dialogue; the model answers from context or asks itself
        turn.actions = ("dialogue",)
    if turn.actions == ("clarify",) and turn.system and turn.actor.id == CC.OWNER_ACTOR and AW.is_yes(turn.ev["text"]) and (
            turn.plan_snapshot or {}).get("status") == "approved" and not (turn.entry or turn.gap_snapshot or turn.co_snapshot.get("plan")):
        turn.actions = ("sys_do",)           # 「好」 confirms that plan (when no card was attached), don't fall back to asking
    if turn.actions == ("clarify",):
        turn.say(B.CLARIFY_TEXT, raw=True)
        turn.reshow()
        DH.turn_done(thread=turn.key, mid=turn.mid, actor=turn.actor.id, reply=B.CLARIFY_TEXT, path="clarify")   # the doctor turn loop must see this line (was reply=null)
        return "model-clarify"
    return None


def tool_actions(turn) -> str | None:
    if not turn.owner_turn:
        return None
    if turn.actions and turn.actions[0] == "idle_inbox":
        if turn.idle_ctx is None:
            turn.say("图片暂时没存入收件箱，物品库无法读取。", raw=True)
        else:
            turn.idle_ctx.inbox.put(turn.actor.id, list(turn.ev["images"]))
        turn.actions = ("dialogue",)
    if turn.actions == ("site_login",):
        try:
            login_text = loginbot.handle(turn.ev["text"], modelturn.redact(turn.context), ex=turn.executor, kind=turn.kind, sender=turn.sender,
                                         mid=(turn.ev.get("merged_ids") or [turn.mid])[0],      # after batching use the earliest message id: a re-run merged with new messages keeps the same request_id (no re-fetch)
                                         actor_id=turn.actor.id, superseded=turn.superseded)
            if login_text is None:      # superseded by a new message while identifying the source, nothing done yet: redo with the new batch
                return "superseded"
        except Exception as e:  # report the class name only: the exception text may contain remote output
            print(f"feishu-bot: fetching login credentials failed {turn.mid}: {type(e).__name__}", file=sys.stderr)
            login_text = "取登录凭证这一步出错了,我没有重试。"
        turn.say(login_text, raw=True)       # say sends nothing if superseded; the new batch replays this result with the same request_id and replies
        DH.turn_done(thread=turn.key, mid=turn.mid, actor=turn.actor.id, reply=login_text, path="site-login")
        return "site-login"
    if turn.actions and turn.actions[0].startswith("idle_") and turn.actions != ("idle_revise",):
        if turn.idle_ctx is None:
            sell_text = "这次读不到物品库，请稍后再确认。"
        else:
            try:
                sell_text = sell.model_turn(turn.idle_ctx, turn.ev, turn.actions, turn.idle_snapshot, cancelled=turn.superseded)
            except Exception as e:
                print(f"feishu-bot: resale action failed {turn.mid}: {type(e).__name__}", file=sys.stderr)
                sell_text = "代卖操作中断，结果以最新预览和状态为准。请先核对，我不会自动重跑。"
        if sell_text:
            turn.say(sell_text, raw=True)
        return "idle-sell" if sell_text or not turn.superseded() else "superseded"
    return None
