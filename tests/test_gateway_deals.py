# -*- coding: utf-8 -*-
"""Wiring of the deals exit gate inside the agent:
(1) a non-deals question where the model also called deals.search: the deals gate only checks offer claims and must not
    return early, skipping source priority / search-everything-first;
(2) the code-side lookup (model never looked anything up) drills into the [O<n>] of the previous reply in the thread,
    not into the catalog with just "那个怎么申请" (how do I apply for that one).
Fake model / fake executor (deals.search returns a fixed result); no DB, no network. Inputs are Chinese by design."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from gideon import config as CFG
from gideon.core.executor import Outcome
from gideon.core.store import Receipt
from gideon.deals import gate as G
from gideon.gateway import agent
from gideon.gateway import srcprio as SP

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 21, 18, 0, tzinfo=timezone.utc)
EMPTY = {"routed": "none", "today": "2026-11-21", "terms": [], "nodes": [], "offers": [], "inactive": []}
EMPTY["answer"] = G.render(EMPTY)
_O12 = {"ref": "O12", "node": "telecom/rogers", "title": "携号转网送 iPhone 16", "reward": "月供减 $20", "status": "active",
        "start_day": None, "end_day": "2026-11-30", "seen_day": "2026-11-18", "first_day": "2026-11-18", "regions": ["CA"],
        "conditions": "", "ymmv": False, "match": True, "sources": [{"url": "https://forums.redflagdeals.com/rogers-iphone-1", "day": "2026-11-18"}],
        "status_note": "截止 11月30日"}
VALID = {**EMPTY, "routed": "index", "nodes": [{"node": "telecom/rogers", "title": "电信 › Rogers"}], "offers": [_O12]}
VALID["answer"] = G.render(VALID)
SCHOOL_Q = "今天要上学吗"
#: Ids cited by two deals replies (the previous Gideon reply in the thread context)
THREAD2 = ("【话题上下文】\nGideon: 结论:Rogers 有 2 个 offer。\n①〔O12〕携号转网送 iPhone 16(月供减 $20):截止 11月30日。\n"
           "②〔O9〕Bell 送 $100 礼卡:没写截止日期,11月18日看到的。\n细节:〔O12〕https://forums.redflagdeals.com/rogers-iphone-1")
THREAD1 = "【话题上下文】\nGideon: 结论:有 1 个 offer。\n①〔O12〕携号转网送 iPhone 16(月供减 $20):截止 11月30日。"


class LLM:
    def __init__(self, *turns):
        self.turns, self.seen = list(turns), []

    def chat(self, msgs, tools, **kw):
        self.seen.append(list(msgs))
        return self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]  # the last sentence keeps repeating


class Ex:
    """deals.search always returns `res`; other capabilities must not be called (calls are recorded and checked)."""

    def __init__(self, res=EMPTY):
        self.reg = CFG.load(ROOT / "config")
        self.res, self.calls = res, []

    def normalized_hash(self, cid, args):
        return None

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, dict(args)))
        if cid != G.CAP:
            return Outcome("failed", cid, "测试里没有这个能力")
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result=self.res)
        return Outcome("succeeded", cid, "ok", receipt=rec)


def search(args=None):
    return {"content": "", "tool_calls": [{"id": "c1", "type": "function",
                                           "function": {"name": G.TOOL, "arguments": json.dumps(args or {"query": SCHOOL_Q})}}]}


def ask(llm, ex, text=SCHOOL_Q, question=SCHOOL_Q, **kw):
    return agent.handle(text, principal_kind="cli", principal_id="alex", message_id="m1", llm=llm, executor=ex,
                        now=NOW.astimezone(), deals_question=question, **kw)


def test_school_question_stray_deals_search_still_source_guarded():
    # Fails if: passing the deals gate returns early -> in a school question where the model also called deals.search,
    # a "no class" answer with no teacher message / portal evidence is sent as is (source priority bypassed)
    llm = LLM(search(), {"content": "今天有家长会,所以没课。"}, {"content": "今天不用上学。"})
    r = ask(llm, Ex(), source_guard={"high_evidence": False})
    assert any(m.get("content") == SP.RETRY["unsupported"] for m in llm.seen[-1])  # rejected once by source priority
    assert r.text == SP.load().unsure and r.degraded == "source_unsupported" and "没课" not in r.text


def test_school_question_stray_search_with_source_passes_and_keeps_deals_check():
    # Fails if: a school answer that queried the KB and passed both gates is blocked / the rewrite no longer passes the deals
    # gate (r.deals lost) / a failing rewrite falls back to the deals code reply
    # (non-empty answer -> the bot would replace the school answer with "no such offer in the catalog")
    good = "今天 8:10 到校,据 10-28 Klasso 老师消息。"
    r = ask(LLM(search(), {"content": good}), Ex(), source_guard={"high_evidence": True})
    assert r.text == good and r.degraded == "" and not r.unsure
    assert r.deals is not None and r.deals["check"](good) is None and r.deals["check"]("〔O99〕Rogers 送 iPhone,截止 12月31日")
    assert r.deals["answer"] == ""


def test_school_question_stray_search_unsure_still_escalates_with_deals_check():
    # Fails if: an early deals-gate return also skips search-everything-first -> a school question that queried the KB and
    # says "not sure" never escalates (unsure always false);
    # or escalation doesn't hand the deals criteria to the bot (an escalated draft smuggling off-KB offers would be sent)
    llm = LLM(search(), {"content": "不确定,已去查,稍后告诉你。"})
    r = ask(llm, Ex(), source_guard={"high_evidence": False}, exhaust={"question": SCHOOL_Q, "school": True, "pre": ()})
    assert r.unsure and r.text == "不确定,已去查,稍后告诉你。"
    assert r.deals is not None and r.deals["answer"] == "" and r.deals["check"]("〔O99〕Rogers 送 iPhone,截止 12月31日")


def test_school_question_stray_search_hitting_valid_offers_not_forced_to_list_them():
    # Fails if: "valid offers found but none listed" ignores whether the reply talks about offers -> a school question that hit
    # valid offers in the KB,
    # answered purely about school with teacher-message evidence, is rejected and ends up as "no clear evidence yet"
    good = "今天 8:10 到校,据 10-28 Klasso 老师消息。"
    r = ask(LLM(search(), {"content": good}), Ex(VALID), source_guard={"high_evidence": True})
    assert r.text == good and r.degraded == ""
    q = "Rogers 有什么 iPhone offer"  # deals questions unchanged: valid ones found but none listed -> rejected / code reply
    r = ask(LLM(search({"query": q}), {"content": "我不确定,建议去官网看看。"}), Ex(VALID), text=q, question=q)
    assert r.degraded == "deals_gate" and "〔O12〕" in r.text


def test_school_question_stray_search_offer_reply_becomes_unsure_not_deals_answer():
    # Fails if: a school answer smuggling an off-KB offer ("Rogers has a deal now, go sign up"), still so after rejection, is
    # replaced by the deals code reply ("no such offer in the catalog")
    # and sent to the parent off-topic; it should honestly say "not sure" per source priority and let the bot escalate as a
    # school question, with the escalated draft also passing the deals gate (deals must not be lost)
    say = "今天 8:10 到校,据 Klasso 老师消息;另外 Rogers 现在有优惠,可以去办。"
    r = ask(LLM(search(), {"content": say}), Ex(), source_guard={"high_evidence": True},
            exhaust={"question": SCHOOL_Q, "school": True, "pre": ()})
    assert r.text == SP.load().unsure and r.unsure and r.degraded == "deals_gate" and "撸毛" not in r.text
    assert r.deals is not None and r.deals["answer"] == "" and r.deals["check"](say)


def test_school_answer_with_everyday_words_passes_stray_or_failed_search():
    # Fails if: for a non-deals question where the model queried the KB (or the lookup failed),
    # a reply not about offers at all is blocked by the deals gate - school drop-off, "school activity still open", dates,
    # "$20", school-portal links treated as off-KB offers, or a failed lookup demanding a KB query first
    for say in ("今天 8:10 送到学校,据 Klasso 老师消息。", "Family Morning 活动家长可以参加,据 11月20日 Klasso 老师消息。",
                "周五 field trip 要交 $20,据 Klasso 老师消息 https://app.klasso.example/x"):
        r = ask(LLM(search(), {"content": say}), Ex(), source_guard={"high_evidence": True})
        assert r.text == say and r.degraded == "", say

    class Down(Ex):
        def execute(self, cid, args, **kw):
            self.calls.append((cid, dict(args)))
            return Outcome("failed", cid, "没连上群晖 gideon 库")
    good = "今天 8:10 到校,据 10-28 Klasso 老师消息。"
    r = ask(LLM(search(), {"content": good}), Down(), source_guard={"high_evidence": True})
    assert r.text == good and r.degraded == ""


def test_source_unsupported_return_keeps_deals_check():
    # Fails if: returning "not sure" after a source-priority rejection drops Reply.deals -> the escalated draft skips the deals gate
    r = ask(LLM(search(), {"content": "今天有家长会,所以没课。"}), Ex(), source_guard={"high_evidence": False},
            exhaust={"question": SCHOOL_Q, "school": True, "pre": ()})
    assert r.degraded == "source_unsupported" and r.unsure
    assert r.deals is not None and r.deals["answer"] == "" and r.deals["check"]("〔O99〕Rogers 送 iPhone,截止 12月31日")


def test_deals_question_unsure_answer_not_escalated():
    # Fails if: fixing source priority also puts deals questions into search-everything-first (passed the deals gate, says
    # "not sure" -> rejected / unsure set -> bot escalates to the cloud,
    # which has no KB and would answer offers from memory)
    q = "Rogers 有什么 iPhone offer"
    say = "我不确定,知识库里没收录这类 offer。"
    llm = LLM(search({"query": q}), {"content": say})
    r = ask(llm, Ex(), text=q, question=q, exhaust={"question": q, "school": False, "pre": ()})
    assert r.text == say and not r.unsure and r.deals is not None and len(llm.seen) == 2


def _code_searched(question, thread):
    guess = "去门店说要转网,送你 $500 礼卡。"
    ex = Ex()
    r = ask(LLM({"content": guess}), ex, text=f"{thread}\n\n【Alex 的最新一句】\n{question}", question=question)
    assert r.degraded == "deals_gate" and "$500" not in r.text and [c for c in r.calls if c.get("by") == "deals_gate"]
    return [a for c, a in ex.calls if c == G.CAP]


def test_code_search_drills_into_offer_ref_from_thread():
    # Fails if: the agent's code-side lookup calls params_for without thread context -> "第二个的链接" / "那个怎么申请" (the second one's
    # link / how do I apply for that one) are looked up in the catalog verbatim (finding nothing) instead of drilling into the [O<n>] of the previous reply
    assert _code_searched("第二个的链接", THREAD2) == [{"offer": "O9"}]
    assert _code_searched("那个怎么申请", THREAD1) == [{"offer": "O12"}]
    assert _code_searched("那个怎么申请", THREAD2) == [{"query": "那个怎么申请"}]  # two cited and no ordinal given: don't guess
