# -*- coding: utf-8 -*-
"""Delivery node of the turn graph: pending-confirmation card / plan card / send the body / closing records (the last part of the former `bot._handle`).

Deliver and read back first, only then persist an executable pending confirmation; ⛔ relying on a graph rerun to resend.
"""
from __future__ import annotations

import re
import sys

from feishu_bot import (
    askcard as AC, bot as B, cardconfirm as CC, deepanswer as DA, mailcompose as MC, mailnew as MN,
    mailreply as MR, modelturn, klassoreply as SR, sysbot,
)

from gideon import askwords as AW, plainout
from gideon.agents import mbquality as MQ, mistakebook as MB
from gideon.agents.high import scrub_for_cloud
from gideon.doctor import hook as DH
from gideon.gateway import agent


class DeliverOps:
    def note_correction(turn, candidate: str, reply_mid: str) -> None:
        if turn.correction is None:
            return
        MQ.safely(MQ.record_correction, history=B.mistake_history(turn.fs, turn.ev, turn.mem, turn.key), candidate=candidate,
                  reply_mid=reply_mid, now=turn.now(), **turn.correction)

    def last_id(turn, res) -> str:
        if not isinstance(res, dict) or not res.get("message_id"):
            return ""
        return (res.get("body_message_ids") or res.get("parts") or [res["message_id"]])[-1]


def compose_takeover(turn) -> str | None:
    turn.echo = ""
    # fallback: when an ordinary chat is about to attach a send-mail card, photos carried by this message / this mail thread must not be lost; if the thread is not on the original one, switch to this flow
    if not turn.system and not turn.group and turn.actor.id == CC.OWNER_ACTOR and MR.drafted(turn.held):
        env = B.mail_env(turn.fs, turn.reg, turn.executor, turn.st, turn.now, turn.kind, turn.sender, turn.superseded)
        send = next(h for h in turn.held if h["cap"] == MR.CAP_SEND)
        aside = (MC.has_address(turn.ev["text"]) or MC.intent(turn.ev["text"])    # an address / another name / different recipient = maybe another mail, ⛔ carry old photos
                 or MC.switches_to_someone(turn.ev["text"], send["args"].get("to", "")))
        topic = None if aside or MR.target(sysbot.load_ctx(turn.shared, turn.key)) else MC.topic_request(env, turn.ev, turn.key)
        irt = send["args"].get("in_reply_to")          # not the mail this request found (pinned by the recipient's latest) = wrongly attached
        if topic and not topic["live"] and (not irt or irt != topic.get("message_id")) and len(turn.held) == 1:
            out_text = B.mail_compose_turn(env, turn.ev, turn.key, turn.shared, followed=True, topic=topic)
            if out_text == MC.SUPERSEDED:
                return "superseded"
            if out_text is not None:
                if out_text:
                    turn.say(out_text, raw=True)
                turn.note_correction("", "")                      # this turn goes to the compose flow: record the wrong answer only, no candidate correct one
                DH.turn_done(thread=turn.key, mid=turn.mid, actor=turn.actor.id, reply=out_text or "已发出确认卡 / 选收件人卡",
                             calls=env.calls, path="mail-compose")
                return "mail-compose"
        images = list((topic or {}).get("images") or [])
        earlier = MC.earlier_photos(env, turn.ev)          # "attach the photos from just now": include the ones sent separately earlier
        said_text = str(turn.ev.get("text") or "")              # files in a merged batch: only when asked to attach (⛔ sending out the "for reference only" ones)
        files = (turn.ev.get("files") or []) if MN.ADD_FILES_RE.search(said_text) and not MN.NO_ATTACH_RE.search(said_text) else []
        images += [x for x in [*(turn.ev.get("images") or []), *files, *earlier] if x not in images]
        missing = MC.ensure_images(env, turn.held, images)
        if missing:
            turn.text, turn.r = missing, MR.NoAgent(missing)
        else:
            MC.used_photos(env, earlier)
    return None


def hold_pending(turn) -> str | None:
    if not turn.system and not turn.held and CC.approval_request(turn.text) and not AW.strip_asks(turn.text)[1]:   # typed-reply promises are left for say to turn into a button card
        turn.text = CC.without_approval(turn.text)
        if turn.text == CC.PENDING_MISSING:
            turn.r = MR.NoAgent(turn.text)
    if turn.dropped:
        turn.text = f"{turn.dropped}\n{turn.text}"
    if turn.held:
        if MR.sends_mail(turn.held):
            turn.held.sort(key=lambda h: h["cap"] not in MR.SENDS)
            if hasattr(turn.fs, "reply_card"):
                turn.text = MR.DRAFTED_NOTE
                if any(map(MR.calendar_write, turn.held)):
                    turn.text += "\n" + MR.CALENDAR_AFTER
                elif turn.wants_calendar:
                    turn.text += "\n" + MR.CALENDAR_MISSING
        turn.echo = B.echo_pending(turn.reg, turn.held)
        if len(turn.echo) > B.MAX_ECHO:                      # echo does not fit = Alex cannot see it all, so they must not be asked to confirm
            turn.held, turn.echo = [], ""
            turn.text = "这次要做的操作太多,一条消息回显不完,请拆成几次说(没有执行任何操作)。"
        else:
            if turn.pend.get(turn.key):       # one pending confirmation per thread: the new proposal replaces the old and says so
                old_draft = next(
                    (it for it in (turn.pend[turn.key].get("items") or ())
                     if isinstance(it, dict) and it.get("cap") in (MR.CAP_SEND, SR.CAP)),
                    None,
                )
                new_draft = next(
                    (it for it in turn.held if isinstance(it, dict) and it.get("cap") in (MR.CAP_SEND, SR.CAP)),
                    None,
                )
                if old_draft and new_draft and old_draft.get("cap") == new_draft.get("cap"):
                    old_body = str((old_draft.get("args") or {}).get("body") or "")
                    new_body = str((new_draft.get("args") or {}).get("body") or "")
                    if old_body and new_body and old_body != new_body:
                        MB.safe_record(
                            signal=MB.SIGNAL_DRAFT_EDITED,
                            source=f"feishu_bot.{new_draft['cap']}",
                            messages=[{"role": "assistant", "content": old_body},
                                      {"role": "user", "content": turn.ev.get("text") or ""}],
                            qwen_output=old_body,
                            final_answer=new_body,
                            reason=f"write_draft_edited:{new_draft['cap']}",
                            meta={"thread": turn.key, "message_id": turn.mid, "cap": new_draft["cap"]},
                        )
                MN.tell_requester(turn.fs, turn.pend[turn.key].get("mail"), "cancelled")
                turn.echo = "(上一条待确认作废,以这条为准)\n" + turn.echo
                turn.text = "(上一条待确认作废,以这条为准)\n" + turn.text
            turn.pend[turn.key] = {"ts": turn.now(), "src": turn.mid, "items": turn.held, "pid": CC.pending_id(turn.mid, turn.held), "actor": turn.actor.id,
                         "rid": B.request_id_for(turn.mid, turn.held[0])}
            upgraded = next((h["args"] for h in turn.held if h["cap"] == MR.CAP_NEW), None)
            if upgraded:      # edit / cancel recognize this metadata (cards from the same flow); in_reply_to is not listed on the card, the thread is in the explanation
                line = f"**接这条线程**「{upgraded.get('subject', '')}」"
                turn.text = f"{turn.text}\n{line}"
                turn.pend[turn.key]["mail"] = {"requester": turn.actor.id, "origin": turn.mid, "origin_key": turn.key, "mode": "reply",
                                     "instruction": turn.ev.get("text") or "", "thread_line": line}
            if MR.drafted(turn.held):
                MC.repinned(turn.st, turn.key, turn.pend[turn.key]["pid"], turn.held, turn.ev.get("images") or [])
    turn.turn_meta["calls"] = list(getattr(turn.r, "calls", None) or ())     # the card path below replaces r with the send result: record this turn's capability calls first
    turn.card_sent = False
    turn.details = ""
    return None


def pending_card(turn) -> str | None:
    if turn.held and turn.echo and hasattr(turn.fs, "reply_card") and not turn.superseded():      # card buttons; fall back to the text echo if it cannot be sent
        drafts = plainout.drafts(turn.text)
        turn.text = CC.card_summary(plainout._strip_drafts(turn.text, drafts) if drafts else turn.text)
        summary = modelturn.SIMPLIFIED + "\n" + turn.text if turn.simplified else turn.text
        if len(summary) > CC.SUMMARY_MAX:
            turn.details, summary = turn.text, CC.SUMMARY_FOLLOWS
        try:
            card_res = turn.fs.reply_card(turn.mid, CC.pending_card(turn.reg, turn.pend[turn.key], key=turn.key, summary=summary), key=f"{turn.mid}:card", in_thread=True)
            turn.card_mid = card_res.get("message_id")
            if not turn.card_mid:
                raise RuntimeError("no message id received for the confirm card")
            turn.pend[turn.key]["card_mid"] = turn.card_mid
            turn.pend[turn.key]["shown_ts"] = turn.now()          # record delivery only after the card is out (a "做" received earlier does not count as having seen it)
            turn.card_sent = True
        except Exception as e:  # noqa: BLE001
            print(f"feishu-bot: confirm card send failed {turn.mid}: {type(e).__name__}", file=sys.stderr)
            if any(h["cap"] in (MR.CAP_SEND, SR.CAP) for h in turn.held):
                turn.pend.pop(turn.key, None)
                turn.held, turn.echo = [], ""
                turn.text = "这次没能挂上确认卡，回信未发送。"
    return None


def commit_pending(turn) -> str | None:
    # text echo: persist the executable pending confirmation only after the echo (the last part of a long reply) is delivered and every part reads back ok —
    # not sent / unknown result / process exit midway may leave Alex with only the first parts, ⛔ leave it so a reply "做" executes an unseen action
    turn.held_entry = turn.pend.pop(turn.key, None) if turn.held and not turn.card_sent else None
    B._save(turn.pend_path, turn.pend)
    turn.delivered, turn.sent_mid = turn.text, (turn.card_mid if turn.card_sent else "")

    if turn.card_sent and turn.details:
        try:
            more = turn.say(turn.details, raw=True)
            whole = isinstance(more, dict) and all(x == "ok" for x in more.get("readback") or ())
            turn.sent_mid, turn.delivered = (turn.last_id(more), turn.delivered) if whole else ("", "")      # extra notes incomplete: ⛔ as a candidate
        except (RuntimeError, OSError, ValueError) as e:  # the card is delivered; if the extra note fails keep the card and pending action
            turn.sent_mid, turn.delivered = "", ""
            print(f"feishu-bot: confirm card follow-up note failed {turn.mid}: {type(e).__name__}", file=sys.stderr)
    return None


def plan_card(turn) -> str | None:
    turn.plan_card = turn.reviewed_plan = ""
    if not turn.card_sent:
        pending_plan = B._load(turn.shared / sysbot.PLANS_FILE, {}).get(turn.key) if turn.system and turn.wants_plan else None
        turn.reviewed_plan = (pending_plan or {}).get("plan", "") if (
            pending_plan and pending_plan.get("src_mid") == turn.mid and pending_plan.get("status") == "awaiting_delivery"
        ) else ""
        if (turn.reviewed_plan and not turn.held and hasattr(turn.fs, "reply_card") and not turn.superseded()
                and not agent.leaks_tool_call(turn.text) and not agent.leaks_tool_call(turn.reviewed_plan)):     # traces: go through say's outlet gate
            # plan card: body + two buttons in one card; only if too long send the body first then the card (⛔ truncating the plan)
            body = turn.text.replace(f"要你做什么:{sysbot.PLAN_CONFIRM}", "").replace(sysbot.PLAN_CONFIRM, "").strip()
            long = len(body) > AC.BODY_MAX
            sent_full = long and turn.say(body, raw=True, exact_delivery=(body,))
            if long and not (sent_full or {}).get("verified_parts"):     # they may not have seen it all: ⛔ attach executable buttons
                turn.say("上面的方案没有完整送达,这次没挂确认按钮、也没执行;要我重发直接说。", raw=True)
                turn.plan_card = turn.reviewed_plan = ""
                turn.card_sent = True                                          # body already sent, do not send again below
            else:
                on_card = f"按这版方案做(开头:{sysbot.short(body, 80)})。全文见本话题里那条。" if long else body
                turn.plan_card = AC.offer(turn.ask_env(), root=turn.key, reply_to=turn.mid, kind="plan", title=sysbot.short(pending_plan.get("title", ""), 40),
                                     body=on_card, version=AC.version_of(turn.reviewed_plan))
            got = turn.card_body(turn.plan_card, scrub_for_cloud(on_card)) if turn.plan_card else ""
            if got == "missing-content":
                AC.lost(turn.ask_env(), turn.key, turn.plan_card)     # card body missing: void the buttons too, ⛔ acting on a click
                turn.say("方案卡读回缺正文,那张卡作废了、没执行;要我重发直接说。", raw=True)
                turn.plan_card = turn.reviewed_plan = ""
                turn.card_sent = True
            elif turn.plan_card:
                if got != "ok" or hasattr(turn.fs, "parts_readback") and turn.fs.parts_readback(turn.plan_card, []) != ["ok"]:
                    AC.unread(turn.ask_env(), turn.key, turn.plan_card)          # card cannot be read back: button clicks only, ⛔ typed confirmation
                else:
                    sysbot.plan_delivered(turn.shared, turn.key, turn.mid, [turn.plan_card, *((sent_full or {}).get("verified_parts") or ())], at=turn.now())
                turn.delivered, turn.sent_mid = body, turn.plan_card
            elif not turn.card_sent:
                turn.text, turn.reviewed_plan = (B.no_button_words(t) for t in (turn.text, turn.reviewed_plan))
    return None


def send_text(turn) -> str | None:
    if not turn.card_sent and not turn.plan_card:
        confirm_line = B.PLAN_NO_CARD if B.PLAN_NO_CARD in turn.text else sysbot.PLAN_CONFIRM
        out = turn.say(B.fit_reply(turn.text, turn.echo), raw=bool(turn.echo),
                  keep="" if turn.system or turn.held else (DA.mail_payment(turn.r.calls, DA.mail_params(turn.mail_q) if turn.mail_q else None)
                                                     or (turn.deep_found.get("payment", "") if turn.mail_q else "")),
                  deals=getattr(turn.r, "deals", None) if not turn.echo else None, keep_words=turn.idle_topic,     # keep the "发吧" wording in resale threads (buttons are scheduled separately)
                  exact_delivery=(turn.reviewed_plan, confirm_line) if turn.reviewed_plan else (),
                  fresh=not turn.echo and not turn.brief)    # today's to-do list: asked again the same day (reworded), the same list is the answer
        if turn.swapped:
            turn.text = turn.swapped[-1]
        if turn.superseded():
            return "superseded"
        turn.delivered = (out.get("sent_text") or turn.text) if isinstance(out, dict) else turn.text
        whole = not isinstance(out, dict) or all(x == "ok" for x in out.get("readback") or ())
        turn.sent_mid = turn.last_id(out) if whole else ""
        turn.delivered = turn.delivered if whole else ""             # one part not read back: they did not see it all, ⛔ the whole text as a candidate correct answer
        if turn.reviewed_plan and out and out.get("verified_parts"):
            sysbot.plan_delivered(turn.shared, turn.key, turn.mid, out["verified_parts"], at=turn.now())
        if turn.held_entry is not None:
            if isinstance(out, dict) and any(x != "ok" for x in out.get("readback") or ()):
                turn.say(B.PENDING_UNSEEN, raw=True)    # one part of the echo not read back: void it and say so
            elif isinstance(out, dict) and turn.echo not in str(out.get("sent_text", turn.echo)):
                turn.say(B.PENDING_NOT_SHOWN, raw=True)  # echo replaced wholesale by the outlet gate (never shown to Alex): ⛔ persist pending / record delivery
            elif out is not None or not turn.superseded():
                if isinstance(out, dict) and out.get("message_id"):
                    turn.held_entry["reply_mid"] = (out.get("body_message_ids") or out.get("parts") or [out["message_id"]])[-1]
                turn.held_entry["shown_ts"] = turn.now()
                turn.pend[turn.key] = turn.held_entry
                B._save(turn.pend_path, turn.pend)
    return None


def finish(turn) -> str | None:
    if (not turn.plan_card and not turn.card_sent and turn.actor.id == CC.OWNER_ACTOR and len(AW.norm(turn.ev["text"])) <= 6
            and not re.search(r"[吗么呢?？]$", turn.ev["text"].strip())):
        turn.reshow()      # a short sentence recognized neither as confirm nor decline: resend the undecided card to click
    turn.note_correction(turn.delivered, turn.sent_mid)
    DH.turn_done(thread=turn.key, mid=turn.mid, actor=turn.actor.id, reply=turn.text if turn.actor.id == CC.OWNER_ACTOR else turn.delivered,   # for family members record only what they actually saw
                 calls=turn.turn_meta.get("calls") or (), effort=turn.turn_meta["effort"],
                 why=turn.turn_meta["why"], path="held" if turn.held else "chat", actions=turn.actions or (), held=turn.held)
    if turn.mem is not None:
        B.remember(turn.mem, turn.fs, turn.ev, turn.key, turn.actor.name, turn.text, turn.turn_meta.get("calls") or (), turn.used_facts, turn.plain_ask)
    return "replied-pending" if turn.held else "replied"
