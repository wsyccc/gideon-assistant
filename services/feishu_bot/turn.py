# -*- coding: utf-8 -*-
"""State and shared actions while handling one Feishu message (were locals and inner functions of `bot._handle`).

Every node of the graph (`turnflow.py`) reads and writes the same `Turn`; values crossing nodes hang on it, node-only ones stay local.
"""
# Chinese by design: replies to the family and the prompts that produce them.
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from feishu_bot import (
    askcard as AC, bot as B, cardconfirm as CC, coordbot, deepanswer as DA, gapdecide, gaps, mailreply as MR,
    modelturn, repeat as REP, sysbot,
)
from feishu_bot.turndeliver import DeliverOps
from feishu_bot.turnfallback import FallbackOps
from feishu_bot.turnprompt import PromptOps

from gideon import askwords as AW, lark_long, plainout
from gideon.agents import mistakebook as MB
from gideon.connectors.feishu import Feishu
from gideon.gateway import agent, promise as PM


class Turn(PromptOps, FallbackOps, DeliverOps):
    def __init__(turn, ev: dict, st: Path, *, fs, reg, executor, llm_factory, now, cleanup, backlog_factory=None,
                 bot_id: str = "elsa", shared: Path | None = None, refine=None, idle_store=None, coord_analyze=None, fixer=None):
        turn.ev, turn.st, turn.fs, turn.reg, turn.executor, turn.llm_factory = ev, st, fs, reg, executor, llm_factory
        turn.now, turn.cleanup, turn.backlog_factory, turn.bot_id, turn.shared = now, cleanup, backlog_factory, bot_id, shared
        turn.refine, turn.idle_store, turn.coord_analyze, turn.fixer = refine, idle_store, coord_analyze, fixer
        turn.course_memo: list = []      # extracurricular holiday lookups (once per turn)
        turn.prior_cache: list = []      # topic history (read once per turn)
        turn.swapped: list = []          # what was actually sent after an exit gate replaced the draft

    def superseded(turn) -> bool:
        c = turn.ev.get("cancelled")
        return bool(c and c())

    def thread_history(turn) -> tuple[list[str], list[str]]:
        """Before this message in the topic: (replies Gideon sent, things the family said). Card 2.0 read-backs with only a title are completed from conversation memory;
        later messages (on replay, our own delivered reply) and other apps don't count. Unreadable = ([], []) (only less blocking, ⛔ never block a reply). Read once per turn."""
        if not turn.prior_cache:
            try:
                msgs = list(turn.fs.thread_messages(turn.ev["thread_id"]) or ()) if turn.ev.get("thread_id") and hasattr(turn.fs, "thread_messages") else []
                mine = {turn.mid, *(turn.ev.get("merged_ids") or ())}
                # this message isn't in the page read (topic too long / not stored yet): can't tell what precedes it, ⛔ no guessing: don't block (on replay our own reply would count as old)
                cut = next((i for i, m in enumerate(msgs) if m.get("id") in mine), 0)
                own = B._own_app_senders(turn.fs)
                msgs = B._hydrate_bot_replies(msgs[:cut], B.memory_for(turn.bot_id), turn.key, skip=mine, own_senders=own)
                bots = [str(m.get("text") or "") for m in msgs
                        if m.get("from_bot") and not (own and m.get("sender") and str(m["sender"]) not in own)]
                turn.prior_cache.append((bots, [str(m.get("text") or "") for m in msgs if not m.get("from_bot")]))
            except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:     # FeishuError is a RuntimeError
                print(f"feishu-bot: cannot read old replies in the topic {turn.mid}: {type(e).__name__}", file=sys.stderr)
                turn.prior_cache.append(([], []))
        return turn.prior_cache[0]

    def repeated(turn, text: str) -> bool:
        """Is the reply a verbatim re-send of one Gideon already sent in this topic; he asked the same again -> the same answer doesn't count."""
        bots, users = turn.thread_history()
        q = turn.ev.get("text") or ""
        return not REP.same_question(q, users) and REP.repeats(text, bots, q)

    def ask_env(turn) -> AC.Env:
        return AC.Env(turn.shared, fs=turn.fs, bl_factory=turn.backlog_factory, fixer=turn.fixer, executor=turn.executor, pkind=turn.kind, sender=turn.sender, clock=turn.now)

    def reshow(turn) -> bool:
        """Re-send one undecided card of the topic (what he typed wasn't recognised / pointed elsewhere; ⛔ don't just answer "not received")."""
        shown = any([AC.resend(turn.ask_env(), ask, turn.mid) for ask, _ in AC.live(turn.shared, turn.key)])
        gap = gaps.find_by_proposal(gaps.load(turn.shared), turn.key) if turn.system else None
        if gap and gap.get("status") == "proposed":
            shown = gapdecide.resend(turn.shared, gap["id"], turn.fs, turn.mid) or shown
        co = coordbot._read(turn.shared).get(turn.key) or {} if turn.system and not shown else {}
        if co.get("plan") and co.get("plan_reply_mids") and hasattr(turn.fs, "reply_card"):      # last time the card was rejected and never posted
            shown = turn.coord_card(co["plan"])
        return shown

    def coord_card(turn, plan: dict) -> bool:
        if not hasattr(turn.fs, "reply_card"):
            return True
        about = sysbot.short(plan.get("conclusion", ""), 200)
        return bool(AC.offer(turn.ask_env(), root=turn.key, reply_to=turn.mid, kind="coord",
                             body=f"按这版方案建单入队:{about}\n全文见本话题里那版方案。要改直接说怎么改。",
                             version=AC.coord_version({**(coordbot._read(turn.shared).get(turn.key) or {}), "plan": plan}), title=sysbot.short(plan.get("conclusion", ""), 40)))

    def reshow_plan(turn, plan: dict | None) -> None:
        if not turn.reshow() and (plan or {}).get("status") == "approved":
            AC.show_promised(turn.ask_env(), "plan", root=turn.key, reply_to=turn.mid, plan=plan)

    def reshow_pending(turn, entry: dict) -> None:
        if not (entry or {}).get("card_mid") or not hasattr(turn.fs, "reply_card"):
            return
        try:
            copy = (turn.fs.reply_card(turn.mid, CC.pending_card(turn.reg, entry, key=turn.key), key=f"{turn.mid}:card-again", in_thread=True) or {}).get("message_id")
        except Exception as e:  # broad catch on purpose: re-send failed, the original is still there
            print(f"feishu-bot: confirm card re-send failed {turn.mid}: {type(e).__name__}", file=sys.stderr)
            return
        with CC.LOCK:
            cur = B._load(turn.pend_path, {})
            if copy and (cur.get(turn.key) or {}).get("pid") == entry.get("pid"):     # taps on the copy count too
                cur[turn.key]["card_copies"] = [*(cur[turn.key].get("card_copies") or []), copy][-5:]
                B._save(turn.pend_path, cur)

    def promise_to_card(turn, text: str) -> tuple[str, tuple | None]:
        """The model's "reply X and I'll...": delete it; if it can become a button card, return the card to post."""
        keep = tuple(plainout.drafts(text))
        cleaned, asked = AW.strip_asks(text, keep=keep)
        if not asked:
            return text, None
        plan = sysbot.load_plans(turn.shared).get(turn.key) if turn.system else None
        how = AC.promise_card(turn.ask_env(), turn.key, asked, owner=not turn.group and turn.actor.id == CC.OWNER_ACTOR, plan=plan)
        if how:      # when the card is exactly this matter only "reply X" becomes "tap the button", steps stay; a re-sent card may be another matter, delete the sentence
            cleaned = AW.strip_asks(text, keep=keep, replace="点下面卡片上的按钮。", buttons=how != "resend")[0]
        print(f"feishu-bot: {turn.mid} removed a promise asking him to type, card={how or 'none'}", flush=True)
        return cleaned or CC.NOT_PENDING, (how, plan, text, asked) if how else None

    def show_card(turn, how: str, plan: dict | None, orig: str, asked: list, cleaned: str) -> None:
        ctx = sysbot.load_ctx(turn.shared, turn.key) or {}
        said = modelturn.redact(turn.ev.get("text") or "")      # goes into checkpoint and backlog notes: redact first
        words = ctx.get("title") or sysbot.alex_words(said=said) or "这个话题里说好的那件事"
        if not AC.show_promised(turn.ask_env(), how, root=turn.key, reply_to=turn.mid, plan=plan, title=sysbot.short(words, 60),
                                detail=modelturn.redact(cleaned), asked=asked,
                                notes=f"Alex 的话:{said[:200]}\n机器人的回复:{AC.clip_mid(modelturn.redact(orig), 1400)}"):
            turn.fs.reply_text(turn.mid, "按钮卡这次没发出来(万一看到了,点它也行),什么都没做;要做直接说一声。", key=f"{turn.mid}:ask-failed", in_thread=True)

    def content_shown(turn, mids: list, text: str) -> bool:
        """Read back, the sent message still has its whole body (precondition for executable confirms: existence alone let missing lines / swapped bodies through)."""
        if not hasattr(turn.fs, "content_readback"):
            return True
        return turn.fs.content_readback(mids, text) == ["ok"] * len(mids)

    def card_body(turn, mid: str, text: str) -> str:
        """This card's read-back body -> ok / missing-content (really less) / unverified (unreadable, "button only"). Card body only."""
        if not hasattr(turn.fs, "content_readback"):
            return "ok"
        return turn.fs.content_readback([mid], text, body_only=True)[0]

    def read_whole(turn, out: dict) -> bool:
        """The sent body reads back whole (precondition for executable buttons)."""
        back = out.get("readback")
        if back is None and out.get("message_id") and hasattr(turn.fs, "parts_readback"):
            back = turn.fs.parts_readback(out["message_id"], [])
        return not any(x != "ok" for x in back or ())

    def say(turn, text: str, raw: bool = False, keep: str = "", deals: dict | None = None, *,
            exact_delivery: tuple[str, ...] = (), fresh: bool = False, keep_words: bool = False) -> dict | None:
        if turn.superseded():                     # a new message arrived while generating: this version is void, don't send
            return
        if agent.leaks_tool_call(text):      # exit gate (backstop): no reply with traces of tool calls goes out by any path
            text = agent.LEAK_FALLBACK
        if fresh and not turn.system and MR.SELF_SEND_RE.search(turn.ev["text"]) and plainout.drafts(CC.without_approval(text)):
            raw = True                 # quoted verbatim for manual copy, without the plain-speech gate's send-on-your-behalf hint
        promised = None
        if not raw and not exact_delivery and not keep_words:
            text, promised = turn.promise_to_card(text)      # before confirm phrases are removed: "reply 做 and I'll file it" must become a card, ⛔ not be deleted first
        if fresh and not turn.system:
            text = CC.without_approval(text)
        if not raw:
            orig = text
            # every reply of both bots goes through one plain-speech exit gate; rewrites of deals answers also pass the deals gate,
            # else use the KB answer built by code (it passes the plain-speech check itself); ⛔ a rewrite must not make expired look valid or drop deadlines
            # Elsa answering a question is not an alert -> Q&A gate (# title + one summary + detail sections, ⛔ no three-part form / "细节:" fold / "不是故障");
            # deals answers and the system bot's chat replies too (answer what was asked, ⛔ no "结论 / 发生了什么 / 要你做什么" template);
            # only system plans that must arrive verbatim (exact_delivery) keep the three-part exit
            answer = not exact_delivery
            judge = plainout.answer_problem if answer else plainout.problem
            text = B.exit_text(text, answer=answer, deals=deals, system=turn.system)
            if text != orig and judge(orig):
                MB.safe_record(
                    signal=MB.SIGNAL_EXIT_GATE,
                    source="feishu_bot.plainout",
                    messages=[{"role": "user", "content": turn.ev.get("text") or ""}],
                    qwen_output=orig,
                    final_answer=text,
                    reason=f"plainout_gate: {judge(orig)}",
                    meta={"thread": turn.key, "message_id": turn.mid},
                )
        if fresh and not raw and not turn.system:
            # the same how-to card / list re-sent in a topic = the follow-up wasn't answered; code blocks it (the model already re-answered once upstream);
            # only freshly answered ones (fresh), ⛔ not execution receipts / investigation conclusions (identical receipts are normal)
            again = turn.repeated(text)
            if turn.superseded():                 # a new message arrived while reading topic history (remote): this version is void
                return
            if again:
                promised = None              # that answer isn't sent, nor the filing card from it
                text = REP.fallback_text(turn.ev.get("text") or "")
                turn.swapped.append(text)         # turn loop / conversation memory record the sentence sent, ⛔ not the blocked draft
        if fresh and not exact_delivery:
            # a "later / I'll add it" promise with no queued task behind it is removed and said not done; with one it gets "queued, will report in this topic"
            guarded = PM.guard(text, turn.turn_meta.get("calls") or ())
            if guarded != text:
                text = guarded
                turn.swapped.append(text)         # turn loop / conversation memory record the sentence sent
        complete = exact_delivery and all(part in text for part in exact_delivery)
        if exact_delivery and not complete:
            text = "这次没能发出完整的回复。请让我重新列一次，目前没有可确认的版本。"
        text = DA.keep_payment(text, keep)   # original payment facts: add a line if the rewrite lost amount / last digits
        if fresh and not turn.system:
            text = CC.without_approval(text)
        if turn.simplified:
            text = B.with_simplified(text)
        # in groups, reply in the topic of the message, ⛔ never on the group timeline; return the send result (long replies with per-part read-back)
        options = {"cancelled": turn.superseded} if turn.system and isinstance(turn.fs, Feishu) else {}
        out = turn.fs.reply_text(turn.mid, text, key=f"{turn.mid}:{hashlib.sha256(text.encode()).hexdigest()[:8]}", in_thread=True, **options)
        if isinstance(out, dict):
            out["sent_text"] = text          # body actually sent after rewrite / fallback: the pending-confirm echo checks delivery against it
        if complete and isinstance(out, dict) and out.get("message_id"):

            first = out["message_id"]
            count = len(lark_long.split(text))
            parts = out.get("parts") or [first]
            body_ids = out.get("body_message_ids", parts)
            readback = out.get("readback")
            if count == 1 and readback is None and hasattr(turn.fs, "parts_readback"):
                readback = turn.fs.parts_readback(first, [])
            if (len(parts) == count and parts[0] == first and all(parts) and len(set(parts)) == count
                    and len(body_ids) == count and all(body_ids) and len(set(body_ids)) == count
                    and readback == ["ok"] * count and turn.content_shown(body_ids, text) and not turn.superseded()):
                out["verified_parts"] = body_ids
        bad = [x for x in ((out or {}).get("readback") or ()) if x != "ok"] if isinstance(out, dict) else []
        if bad:                              # every part got a message_id, only read-back mismatched: note it, ⛔ no re-send (could duplicate)
            print(f"feishu-bot: long reply parts read back incomplete {turn.mid} {bad[:3]}", file=sys.stderr)
        if promised and out is not None and not bad and turn.read_whole(out) and not turn.superseded():      # ⛔ don't attach to a body not read back / void
            turn.show_card(*promised, text)
        return out

    def picked(turn, *names) -> bool:
        return turn.action is None or turn.action in names
