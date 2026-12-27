# -*- coding: utf-8 -*-
"""Fallback tiers when the local model did not answer (formerly inner functions of `bot._handle`): cloud investigation, reading the original mail, knowledge base, cloud delegated run.
"""
from __future__ import annotations

import dataclasses
import sys
from datetime import datetime

from feishu_bot import (
    askcard as AC, bot as B, cardconfirm as CC, coursebreak as CB, deepanswer as DA, downflow as DF, fallback,
    lanhint, mailreply as MR, modelturn, sysagent as SA, sysbot,
)
from feishu_bot.evcheck import keep_proof

from gideon import askwords as AW
from gideon.deals import gate as DG
from gideon.gateway import exhaust as EXH, srcprio, toolpick
from gideon.timeutil import home_tz


class FallbackOps:
    def sys_escalate(turn, reply: str, calls: list, verdict: str = "不合格,要升级") -> str | None:
        """Tiers 2 and 3 of the system-topic investigation chain (Qwen first, then Codex, then Claude): when Qwen did not answer / is unavailable,
        run a Codex -> Claude read-only investigation. Acceptable -> reply with the diagnosis (asked why + judged fixable -> hand to a fix session), return the result tag; no acceptable result -> None."""
        def thread_fn() -> str:
            return B.build_context(turn.fs, turn.ev, turn.actor.name, "")
        try:
            ctx0 = sysbot.load_ctx(turn.shared, turn.key)
            ans = (B.SYS_AGENT or SA.investigate)(
                ctx0, "\n\n".join(x for x in (sysbot.ctx_block(ctx0), turn.lan) if x), thread_fn(), turn.ev["text"], reg=turn.reg,
                read_fn=lambda c, p: B.run_read(turn.executor, c, p, turn.kind, turn.sender), tried=SA.tried_text(reply, calls, verdict))
        except Exception as e:  # noqa: BLE001 —— investigation crashed: fall to Qwen, never block the reply
            print(f"feishu-bot: system-topic investigation failed {turn.mid} {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
            ans = None
        if ans is None:
            return None
        if turn.superseded():
            return "superseded"
        B._save(turn.pend_path, turn.pend)
        auto = not turn.owner_turn and ans.action == "fix" and turn.actor.id == sysbot.APPROVER and SA.wants_fix(turn.ev["text"])
        nl = lanhint.name_line(f"{ans.conclusion} {ans.what_happened}", turn.lanh.names)
        if nl:                           # the reply must name the device from the router (owner wants to know which one); add it in code if the model did not
            ans = dataclasses.replace(ans, what_happened=f"{nl}。{ans.what_happened}")
        if auto:                         # asked why / to handle it + judged fixable: diagnosis + fix result merged into **one** final reply
            # (two replies lost the ticket number when the second was rewritten); if the fix runs long, send a received note first (raw)
            text = sysbot.run_fix(turn.shared, turn.key, turn.mid, turn.ev["text"], turn.backlog_factory, fixer=turn.fixer, thread_fn=thread_fn, finding=ans.fix_note,
                                  diag=(ans.conclusion, ans.what_happened), ack=lambda t: turn.say(t, raw=True), cancelled=turn.superseded)
            if not text:                 # a new message arrived after the received note: don't start the fix / ticket; rerun as a new batch
                return "superseded"
            turn.say(text)
            return "agent-fix"
        out = turn.say(SA.render(ans, auto_fix=False))
        if (ans.action == "fix" and turn.actor.id == sysbot.APPROVER and hasattr(turn.fs, "reply_card") and out is not None
                and turn.read_whole(out) and not turn.superseded()):      # they did not see the whole diagnosis: don't offer a button that can act on devices
            sysbot.drop_open_plan(turn.shared, turn.key)
            change = keep_proof(modelturn.redact(AW.strip_asks(ans.fix_note or ans.conclusion)[0]), 1500)      # this part of the card = everything given to the fix program
            if not AC.offer(turn.ask_env(), root=turn.key, reply_to=turn.mid, kind="fix", title=sysbot.short(ans.conclusion, 40),
                            body=f"要改的是:{change}\n\n确认后我动手修(要改代码就建排期);取消就不修。",
                            version=AC.version_of(ans.fix_note or ans.conclusion),
                            data={"finding": change, "thread": modelturn.redact(thread_fn())[:4000]}):
                turn.say("按钮卡这次没发出来;要修直接说一声。", raw=True)
        return "agent"

    def record_deep_cache(turn) -> None:
        """Fallback deep answer relying on the cache, already sent -> note the topic (the two local-model-unavailable paths skip post_answer)."""
        if getattr(turn, "deep_found", {}).get("cache"):
            B.record_cache_thread(turn.st, turn.key, turn.text, True, turn.now())

    def mail_down(turn, mail: dict, ctx_text: str, category: str = "") -> tuple[str, str]:
        """Qwen unavailable + a factual question about the original mail: never use tool-less cloud_answer (without the mail it takes guesses in the notice summary as fact).
        Use the escalation tier: code reads the pinned original and passes it to Codex -> Claude, mail_accept checks quotes on exit; no acceptable answer = report only the charge facts code extracted,
        or say truthfully whether it was read but unverified / not read (`deepanswer.unanswered_mail_text`). -> (reply, charge facts code took from the original)."""
        found: dict = {}
        seed = EXH.seed_caps(turn.ev["text"], category=category)
        try:
            deep = (B.DEEP_AGENT or DA.escalate)(
                turn.ev["text"], ctx_text, "", [], reg=turn.reg, read_fn=lambda c, p: B.run_read(turn.executor, c, p, turn.kind, turn.sender),
                mail=mail, found=found, **({"seed": seed} if seed != EXH.SEARCH_CAPS else {}),
                accept=DA.mail_accept(None, True, found))
        except Exception as e:  # noqa: BLE001 —— escalation failure never blocks the reply, fall to the truthful statement
            print(f"feishu-bot: original-mail fallback escalation failed {turn.mid} {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
            deep = None
        pay = str(found.get("payment") or "")
        return deep or DA.unanswered_mail_text(found), pay

    def deals_down(turn, thread_ctx: str = "") -> tuple[str, dict | None] | None:
        """A deals question while Qwen is unavailable: code locates it in the catalog from the question (drill down on an O number / 〔O number〕 in a follow-up thread), searches the knowledge base and composes ->
        (answer, deals gate the plain-language rewrite must also pass); not a deals question = None.
        Never hand to tool-less cloud_answer — the cloud has no knowledge base and would answer from memory with expired / invented offers."""
        if turn.system:
            return None
        # follow-ups like 「那个怎么申请」: a 〔O number〕 cited by an earlier answer in the thread counts too; mem restores O numbers from Card 2.0 bodies
        thread = "" if DG.OFFER_REF_RE.search(turn.ev["text"]) else (thread_ctx or B.build_context(turn.fs, turn.ev, turn.actor.name, "", mem=B.memory_for(turn.bot_id), key=turn.key))
        if not DG.is_deals(turn.ev["text"], thread):
            return None
        try:      # follow-up drill-down on a 〔O number〕 in the thread (「第二个的链接」); don't just search the catalog with 「那个怎么申请」
            res = B.run_read(turn.executor, DG.CAP, DG.params_for(turn.ev["text"], thread), turn.kind, turn.sender)
        except (RuntimeError, OSError, ValueError, KeyError) as e:      # run_read raises RuntimeError with no result: say it can't be checked, don't switch to another fallback
            print(f"feishu-bot: deals knowledge-base fallback failed {turn.mid}: {type(e).__name__}", file=sys.stderr)
            return DG.FAIL_TEXT, None
        dctx = DG.ctx_of(res, turn.ev["text"], thread)
        ans = DG.render(res)
        if turn.repeated(ans):
            ans = DG.direct_fallback(dctx)       # follow-up: method cards / lists only the first time, never paste the same card again
        return ans, {"check": DG.check_for(dctx), "answer": ans}

    def course_data(turn) -> dict | None:
        """After-school class holiday / cancellation questions: code checks the family calendar + institution mail first, once per round. Not in system topics;
        not in groups (the whole group sees replies; one question must not paste Alex's mail text into the group)."""
        if not turn.course_memo:
            org = None if turn.system or turn.group else CB.detect(turn.ev["text"])
            turn.course_memo.append(None if org is None else CB.collect(
                org, turn.ev["text"], today=datetime.fromtimestamp(turn.now(), home_tz()).date(), owner=turn.actor.id == CC.OWNER_ACTOR,
                run=lambda cap, p: B.run_read(turn.executor, cap, p, turn.kind, turn.sender)))
        return turn.course_memo[0]

    def local_down(turn, err: str, ctx_text: str, partial: list, *, school: bool = False, category: str = "",
                   high_guard: dict | None = None, cache_bypass: bool = False) -> tuple[str, str]:
        """Local model did not finish: escalation tier runs read-only capabilities for it (with what was found) -> tool-less cloud (with material and images) -> code-written sentence.
        -> (reply, result tag). In system topics the cloud investigation was already tried, so only the fixed sentence."""
        if turn.system:
            return fallback.GIVEUP, "llm-unavailable"
        course = turn.course_data()
        calls = [*(course["calls"] if course else []), *partial]
        step = DF.step_text(err)
        seed = EXH.seed_caps(turn.ev["text"], school=school, category=category)
        if course:
            ctx_text = f"{ctx_text}\n\n{course['block']}"

        def fits(text: str, deep) -> bool:
            if fallback.claims_no_access(text) or (course and not CB.ok(DA.claim_of(deep), course)):
                return False
            high = ("school.exs_search",) if (high_guard or {}).get("need_exs") else DA.HIGH_CAPS
            return high_guard is None or not srcprio.check_reply(text, high_evidence=any(e["cap"] in high for e in deep.evidence))

        with DF.images_of(turn.fs, turn.ev) as images:
            from_cache = []

            def deep_fn() -> str | None:
                out = (B.DEEP_AGENT or DA.escalate)(
                    turn.ev["text"], ctx_text, f"({step},下面是它已经查到的)", calls, reg=turn.reg,
                    read_fn=lambda c, p: B.run_read(turn.executor, c, p, turn.kind, turn.sender), accept=fits,
                    **({"exclude": (B.SCHOOL_CACHE_CAP,)} if cache_bypass else {}),     # the parent questioned the cache: don't use it again
                    **({"images": images} if images else {}), **({"seed": seed} if seed != EXH.SEARCH_CAPS else {}))
                from_cache.append(getattr(out, "from_cache", False))      # downstream strips to plain str, take the mark here
                return out

            def plain_fn() -> str:
                out = fallback.cloud_answer(ctx_text, B.RUN_AGENT, **({"images": images} if images else {}),
                                            **({"gathered": DA.tried_text(calls)} if calls else {}),
                                            **({"no_search": True} if DA.private(calls) else {}))
                return CB.guard(out, course) if out and course else out
            # only questions needing data (something was looked up / domain recognised / tools selectable) are worth delegating; chit-chat is answered without tools.
            # holiday question already fully checked by code (escalation re-check measured at 5 minutes) with no image -> send the code conclusion directly
            needs = bool(calls or seed or toolpick.pick(turn.reg, turn.ev["text"])) and not (course and course["complete"] and not images)
            live_only = bool((high_guard or {}).get("need_exs"))      # they want the portal looked at: tool-less cloud can't read it, don't let it answer
            text, how = DF.run(deep_fn=deep_fn if needs else None, plain_fn=None if live_only else plain_fn, calls=calls, step=step,
                               code_answer=course["answer"] if course else "", settled=bool(course) and not images)
        if how == "deep" and any(from_cache):
            turn.deep_found = {"cache": True}      # the path where the client can't be built skipped first_ask; don't assume it exists
        print(f"feishu-bot: {turn.mid} local model did not finish ({step}), fallback tier {how}", file=sys.stderr)
        return text, {"giveup": "llm-unavailable", "code": "fallback-course"}.get(how, "fallback-cloud")

    def mail_fact(turn, mail: dict) -> bool:
        """Is this a factual question about the original mail (amount / method / time), the thread root has a pinned original, and the asker is Alex."""
        return (not turn.system and bool(mail.get("message_id")) and turn.actor.id == MR.OWNER
                and bool(EXH.mail_unread(turn.ev["text"], [])))
