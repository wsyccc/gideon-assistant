# -*- coding: utf-8 -*-
"""Deal follow-ups read the context; the same card is not resent in one thread.

Replay of a Southwest thread om_x100b00000000000000000000000069dc (4 sentences, doctor/turns.json):
① 「上次说西南的我买的 109 加币的给报销了 现在我是去退掉然后再 book 一个新的 109 吗」 → routing model picks clarify, fixed sentence
   「请说明你想继续哪一步」 (feishu-bot log model-clarify; reply=null in turns because this path didn't record turns);
② ③ the same 〔M92〕 method card verbatim; ④ an Aeroplan / Uber / VIA Rail / Lego offer list.
Item views / the 4 Southwest sentences reuse test_reply_no_template (real M92 view); fake model / executor / Feishu, no network.
"""
from __future__ import annotations

import importlib

import pytest

from feishu_bot import bot as B
from feishu_bot import repeat as REP
from gideon import plainout as P
from gideon.deals import gate as G
from gideon.gateway import agent

_tb = importlib.import_module("feishu_bot.test_bot")
_nt = importlib.import_module("feishu_bot.test_reply_no_template")
FakeLlm, FakeEx, FakeFs, ev, reg = _tb.FakeLlm, _tb.FakeEx, _tb.FakeFs, _tb.ev, _tb.reg
M_RES, SW_OFFERS, M92_URL = _nt.M_RES, _nt.SW_OFFERS, _nt.M92_URL
SW_Q1 = "上次说西南的我买的 109 加币的给报销了 现在我是去退掉然后再 book 一个新的 109 吗"
SW_Q2 = "你开思考看看我说的是啥 你回答的是啥 你听不懂吗"
SW_Q3, SW_Q4 = _nt.SW_Q3, _nt.SW_Q4
CARD = M_RES["answer"]                      # the M92 method card sent verbatim in ②③ (render)
#: what ④ should answer: change-fee difference ≈ remaining credit -> wait for reimbursement -> then refund the whole booking to the card (the model answers from thread context; general practice without numbers)
SW_A4 = ("# 改签补差价,等报销入账再整单退\n"
         "对,就是把 109 那张改签成贵 90 左右的航班,补的差价刷商白;剩下的额度大约就是这笔差价。\n"
         "## 一般做法\n1. 在 Southwest 网站 My Trips 里找到这张票,点 Change,选一个贵一点的航班,差价用商白付。\n"
         "2. 等差价那笔的报销入账(一般几天到两周)。\n3. 报销到了再整单取消,24 小时内一般原路退回原卡。\n"
         f"〔M92〕最近 11月6日有人说有效,但有人 6 次只报一次 $84,不稳定。\n来源:〔M92〕{M92_URL}")


class DealsEx(FakeEx):
    """deals.search returns the real M92 view, other capabilities as FakeEx."""

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        from gideon.core.executor import Outcome
        from gideon.core.store import Receipt
        if cid != G.CAP:
            return super().execute(cid, args, principal_kind=principal_kind, principal_id=principal_id, request_id=request_id)
        self.calls.append((cid, args, principal_kind, principal_id, request_id))
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result=M_RES)
        return Outcome("succeeded", cid, "ok", receipt=rec)


#: an ordinary answer citing no number (skips the deals gate): tests the dialogue path's own re-answer
PREV = ("# 109 那张不用退\n不用退掉 109 那张,改签补差价就行。\n补的差价按航空杂费报销,剩下的额度大约 91。\n"
        "24 小时内取消一般原路退款,超过 24 小时多半变 Flight Credit。")
NEW = ("# 对,改签补差价\n是的:把 109 那张改签成贵 90 左右的,差价刷商白。\n## 一般做法\n1. My Trips 里点 Change 选贵一点的航班。\n"
       "2. 等差价那笔报销入账。\n3. 入账后再整单退,24 小时内一般原路退回原卡。")


def _gid(text):
    return {"id": "om_bot", "from_bot": True, "text": text}


def _you(text, mid="om_u"):
    return {"id": mid, "from_bot": False, "text": text, "sender": _tb.ALEX}


# ---------------------------------------------------------------- repeats: verbatim resend of the same card in a thread

def test_same_card_resent_is_a_repeat():
    # Red if: the same M92 method card sent again (②③) is not detected; or a small layout difference (headings / list marks) defeats it
    assert REP.repeats(CARD, [CARD])
    assert REP.repeats("# 西南\n" + CARD.replace("\n", "\n- "), [CARD])


def test_direct_answer_citing_same_method_is_not_a_repeat():
    # Red if: a proper follow-up answer citing the same 〔M92〕 (same date line + source line) is blocked as a resend
    assert not REP.repeats(SW_A4, [CARD, _nt.SW_R2])
    assert not REP.repeats(_nt.SW_R3, [_nt.SW_R2])


def test_he_asks_to_resend_is_not_blocked():
    # Red if: an explicit 「再发一遍」 is blocked too
    assert not REP.repeats(CARD, [CARD], "刚才那个方法卡再发一遍")


def test_mostly_same_lines_is_a_repeat():
    # Red if: adding only one lead-in line while copying the old card passes
    assert REP.repeats("按库里的说法:\n" + CARD, [CARD])


# ---------------------------------------------------------------- follow-up hint / method card only the first time

def test_followup_hint_names_the_shown_method():
    # Red if: no follow-up hint although 〔M92〕 was explained in the thread (the model starts over); or a new thread (no Gideon message) gets one
    ctx = B.build_context(FakeFs(thread=[_you(SW_Q1, "om_q1"), _gid(_nt.SW_R2)]), ev(SW_Q3, mid="om_q3"), "Alex")
    hint = REP.followup_hint(ctx)
    assert "〔M92〕" in hint and "已经做到哪一步" in hint and "一般做法" in hint
    assert REP.followup_hint(B.build_context(FakeFs(), ev("〔O12〕怎么申请", mid="om_q"), "Alex")) == ""


# ---------------------------------------------------------------- follow-up with no hit must not degrade into an unrelated offer list

def test_followup_fallback_gives_shown_method_not_unrelated_offers():
    # Red if (④): the follow-up searched as "Southwest change" finds unrelated offers and the fallback puts the first valid one (O122 debit card points) on top
    c = G.context(SW_Q4, [_nt._call(M_RES, {"method": "M92"}), _nt._call(SW_OFFERS, {"query": "Southwest 改签"})],
                  thread=f"Gideon: {_nt.SW_R2}")
    out = G.direct_fallback(c)
    assert "〔M92〕" in out and G.DIRECT_SHOWN in out and G.DIRECT_PICK not in out
    assert not any(r in out for r in ("O122", "O479", "O338", "O157")), out
    assert G.problem(out, c) is None and P.answer_problem(out) is None


def test_keyword_search_with_no_match_lists_nothing():
    # Red if: searched by keyword with no match at all, the fallback still pushes the first valid one (unrelated)
    res = {**SW_OFFERS, "terms": ["改签"], "offers": [{**v, "match": False} for v in SW_OFFERS["offers"]]}
    c = _nt._ctx("订完改是怎么改", res)
    out = G.direct_fallback(c)
    assert "〔O" not in out and G.DIRECT_HEAD in out and G.DIRECT_DEAD not in out
    assert G.problem(out, c) is None


def test_node_routed_search_still_gives_first_valid():
    # Red if: ones located only by catalog node (no keyword) are also dropped as "unrelated" (that behaviour must stay)
    res = {**SW_OFFERS, "terms": [], "offers": [{**v, "match": False} for v in SW_OFFERS["offers"]]}
    out = G.direct_fallback(_nt._ctx("Southwest 有什么 offer", res))
    assert "〔O122〕" in out


# ---------------------------------------------------------------- rewritten drafts must not carry 「改动:」 / apologies

@pytest.mark.parametrize("meta", ["改动:只补了一处——〔M92〕那行加上对话日期,其余原样。",
                                  "改动:只把「Southwest 官网」补成了可点的订票页链接(https://www.southwest.com/air/booking/),其余内容和格式原样保留。",
                                  "抱歉刚才自己补了数,下面照知识库原文答:", "(修改说明:补了截止日)"])
def test_retry_meta_lines_stripped(meta):
    # Red if: the tail 「改动:只补了一处…」 of replay ④ / 「抱歉刚才自己补了数」 is sent to Alex as is
    # the link is already in the body (replay ③: link in body, the change line only restates) -> drop the whole line
    body = "# 标题\n去 [Southwest 订票页](https://www.southwest.com/air/booking/) 订。"
    assert G.strip_retry_meta(f"{body}\n{meta}") == body


@pytest.mark.parametrize("line", ["说明:这张卡的年费是 $0。", "抱歉,上一条我答偏了,你问的是改签。", "修改:周五的课挪到 3 点。"])
def test_normal_lines_not_stripped(line):
    # Red if: normal content lines / a direct apology to their complaint are removed too
    assert line in G.strip_retry_meta(f"# 标题\n{line}")


def test_agent_strips_meta_from_retried_answer():
    # Red if: after the agent deals gate rejects, the 「改动:…」 line in the rewrite reaches the reply (replay ④)
    bad = _nt.SW_R3.replace("$200 用完", "$300 用完")
    retried = _nt.SW_R3 + "\n改动:只把 $300 改成了 $200,其余原样。"
    llm = _nt.LLM(_nt._tc({"method": "M92"}), {"content": bad}, {"content": retried})
    r = agent.handle(_nt._thread(("Alex", SW_Q1)) + f"\n【Alex 的最新一句】{SW_Q3}", principal_kind="cli", principal_id="alex",
                     message_id="m1", llm=llm, executor=_nt.Ex(lambda a: M_RES), deals_question=SW_Q3)
    assert "改动" not in r.text and r.degraded == "" and "改签" in r.text


# ---------------------------------------------------------------- bot end to end

@pytest.fixture
def no_mem(monkeypatch):
    monkeypatch.setattr(B, "MEMORY_FACTORY", lambda bot_id: None)
    B._MEM_CACHE.clear()
    yield
    B._MEM_CACHE.clear()


def _turn(monkeypatch, actions):
    from gideon.agents.runner import AgentResult
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": list(actions)}))
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: None)


def _done(monkeypatch):
    from gideon.doctor import hook as DH
    got = []
    monkeypatch.setattr(DH, "turn_done", lambda **kw: got.append(kw))
    monkeypatch.setattr(DH, "safe_observe", lambda **kw: None)
    return got


def test_clarify_without_pending_answers_the_question(reg, tmp_path, monkeypatch, no_mem):
    # Red if (①): the router picks clarify with nothing pending / planned / on sale in the thread and still replies 「请说明你想继续哪一步」
    _turn(monkeypatch, ["clarify"])
    turns = _done(monkeypatch)
    llm = FakeLlm(_tb.call(G.TOOL, {"method": "M92"}), {"content": _nt.SW_R2})
    fs = FakeFs()
    tag = B.handle_event(ev(SW_Q1, mid="om_q1"), fs=fs, reg=reg, executor=DealsEx(reg), llm_factory=lambda: llm,
                         state=tmp_path, idle_store=object())
    assert tag == "replied" and llm.seen and B.CLARIFY_TEXT not in fs.replies[-1][1]
    assert turns and turns[-1]["reply"]


def test_clarify_with_pending_keeps_question_and_records_turn(reg, tmp_path, monkeypatch, no_mem):
    # Red if: a clarify reply while something is pending is not recorded in doctor turns (reply=null, can't see what was said)
    import json
    import time
    _turn(monkeypatch, ["clarify"])
    turns = _done(monkeypatch)
    (tmp_path / "pending.json").write_text(json.dumps({"om_root": {"ts": time.time(), "src": "om_p", "items": [
        {"cap": "calendar.create_event", "args": {}}], "card_mid": "om_card", "pid": "p1"}}))
    fs = FakeFs()
    tag = B.handle_event(ev("好", mid="om_ok"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm(),
                         state=tmp_path, idle_store=object())
    assert tag == "model-clarify" and fs.replies[-1][1] == B.CLARIFY_TEXT
    assert turns[-1]["reply"] == B.CLARIFY_TEXT and turns[-1]["path"] == "clarify"


def test_followup_prompt_carries_hint(reg, tmp_path, monkeypatch, no_mem):
    # Red if: 〔M92〕 was explained and the follow-up prompt lacks "method card only the first time, answer from the step they reached"
    llm = FakeLlm(_tb.call(G.TOOL, {"method": "M92"}), {"content": SW_A4})
    fs = FakeFs(thread=[_you(SW_Q1, "om_q1"), _gid(_nt.SW_R2)])
    B.handle_event(ev(SW_Q4, mid="om_q4"), fs=fs, reg=reg, executor=DealsEx(reg), llm_factory=lambda: llm, state=tmp_path)
    prompt = "\n".join(str(m.get("content")) for m in llm.seen[0])
    assert "【追问提示】" in prompt and "〔M92〕" in prompt


def test_repeat_gets_one_xhigh_retry_then_new_answer(reg, tmp_path, monkeypatch, no_mem):
    # Red if: the model returns the previous one (same card) and it is sent; the re-answer doesn't use xhigh / lacks the "don't paste again" hint
    efforts = []
    from gideon.gateway import escalate

    class Eff(escalate.EffortLLM):
        def chat(self, msgs, tools, **kw):
            efforts.append(self.effort)
            return super().chat(msgs, tools, **kw)
    monkeypatch.setattr(escalate, "EffortLLM", Eff)
    llm = FakeLlm({"content": PREV}, {"content": NEW})
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(PREV), _you(SW_Q3, "om_q3")])
    tag = B.handle_event(ev(SW_Q3, mid="om_q3"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm, state=tmp_path)
    out = fs.replies[-1][1]
    assert tag == "replied" and not REP.repeats(out, [PREV]) and "整单退" in out
    assert "xhigh" in efforts and "⛔ 再贴方法卡" in str(llm.seen[-1])


def test_repeat_twice_sends_honest_text_not_card(reg, tmp_path, monkeypatch, no_mem):
    # Red if (②③): the re-answer is still the same card and gets sent
    llm = FakeLlm({"content": PREV}, {"content": PREV})
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(PREV), _you(SW_Q3, "om_q3")])
    tag = B.handle_event(ev(SW_Q3, mid="om_q3"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm, state=tmp_path)
    out = fs.replies[-1][1]
    assert tag == "replied" and not REP.repeats(out, [PREV]) and "已经发过" in out


def test_say_blocks_repeat_from_cloud_fallback(reg, tmp_path, monkeypatch, no_mem):
    # Red if: the say exit doesn't block resends — Qwen unavailable takes the cloud fallback (no dialogue re-answer) and the cloud repeating the previous message is sent
    from feishu_bot import fallback
    from gideon.gateway.llm import LLMUnavailable
    monkeypatch.setattr(fallback, "cloud_answer", lambda *a, **k: PREV)

    def down():
        raise LLMUnavailable("qwen down")
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(PREV), _you(SW_Q3, "om_q3")])
    B.handle_event(ev(SW_Q3, mid="om_q3"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=down, state=tmp_path)
    out = fs.replies[-1][1]
    assert not REP.repeats(out, [PREV]) and "已经发过" in out


def test_qwen_down_deals_followup_not_same_card(reg, tmp_path, monkeypatch, no_mem):
    # Red if: code fallback (deals, Qwen unavailable -> render full card) sends the same card again on a follow-up
    from gideon.gateway.llm import LLMUnavailable

    def down():
        raise LLMUnavailable("qwen down")
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(CARD), _you("〔M92〕订完 改是怎么改", "om_q4")])
    tag = B.handle_event(ev("〔M92〕订完 改是怎么改", mid="om_q4"), fs=fs, reg=reg, executor=DealsEx(reg), llm_factory=down,
                         state=tmp_path)
    out = fs.replies[-1][1]
    assert tag == "fallback-deals" and not REP.repeats(out, [CARD]) and "步骤:" not in out


def test_agent_strips_meta_from_link_retry():
    # Red if (replay ③): after the add-link rejection, the trailing 「改动:只把官网补成了可点的链接…」 of the rewrite reaches the reply
    url = "https://www.southwest.com/air/booking/"
    llm = _nt.LLM({"content": "去 Southwest 官网重新订一张就行。"},
                  {"content": f"去 [Southwest 订票页]({url}) 重新订一张就行。\n改动:只把「Southwest 官网」补成了可点的订票页链接,其余原样。"})
    r = agent.handle(f"怎么订西南的票(搜索结果:{url})", principal_kind="cli", principal_id="alex", message_id="mlk",
                     llm=llm, executor=_nt.Ex(lambda a: {}), lark_style="elsa")
    assert url in r.text and "改动" not in r.text


# ---------------------------------------------------------------- a method's conversation date needs writing only once per answer

def test_method_date_once_per_reply():
    # Red if (①④): a second 〔M92〕 citation in one answer also forces copying 「最近 11月6日有人说有效」, one line missing falls to the fallback
    c = _nt._ctx(SW_Q4, M_RES)
    two = (f"# 改签补差价\n〔M92〕最近 11月6日有人说有效:走订、改、退路线。\n〔M92〕里也记着 6 次只报一次 $84,不稳定。\n"
           f"来源:〔M92〕{M92_URL}")
    assert G.problem(two, c) is None
    # first citation without the date -> rejected as before
    late = (f"# 改签补差价\n〔M92〕里记着 6 次只报一次 $84,不稳定。\n〔M92〕最近 11月6日有人说有效。\n来源:〔M92〕{M92_URL}")
    assert "对话日期" in (G.problem(late, c) or "")


def test_repeat_retry_not_adopted_when_unsure(reg, tmp_path, monkeypatch, no_mem):
    # Red if: an unsure / degraded re-answer (without the full check, original mail unread) is accepted — bypassing the first answer's escalation and criteria
    from gideon.gateway.agent import Reply
    seq = [Reply(text=PREV), Reply(text=NEW, unsure=True)]
    monkeypatch.setattr(agent, "handle", lambda *a, **k: seq.pop(0))
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(PREV), _you(SW_Q3, "om_q3")])
    B.handle_event(ev(SW_Q3, mid="om_q3"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm(), state=tmp_path)
    out = fs.replies[-1][1]
    assert "整单退" not in out and "已经发过" in out


# ---------------------------------------------------------------- regressions, review round 1

def test_repeat_line_compare_keeps_minus_and_allows_one_line_fix():
    # Red if: an inline "-" removed as layout (「差价 -100」 = 「差价 100」); a correction changing 1 of 5 conclusion lines counted as a resend
    old = "# 差价\n改签后差价为 100 加元,会刷到卡上。\n第二行背景说明在这里。\n第三行背景说明在这里。\n第四行背景说明在这里。"
    assert not REP.repeats(old.replace("差价为 100", "差价为 -100"), [old])
    assert REP.repeats(old, [old.replace("\n", "\n- ")])


def test_same_question_twice_is_not_blocked():
    # Red if: they asked the same sentence again and the same answer is blocked as a resend
    assert REP.same_question("今天 做啥?", ["今天做啥", "别的"])
    assert not REP.same_question("明天做啥", ["今天做啥"])


def test_followup_with_new_merchant_not_pinned_to_old_method():
    # Red if: after 〔M92〕 they ask about another merchant (Hilton) and the fallback still gives M92
    c = G.context("那 Hilton 的呢", [_nt._call(M_RES, {"method": "M92"}), _nt._call(_nt.HILTON, {"query": "Hilton"})],
                  thread=f"Gideon: {_nt.SW_R2}")
    assert "〔M92〕" not in G.direct_fallback(c)


def test_later_method_line_with_wrong_date_still_checked():
    # Red if: after a date was written earlier, a later line claiming another day as a feedback day passes
    c = _nt._ctx(SW_Q4, M_RES)
    bad = (f"# 改签\n〔M92〕最近 11月6日有人说有效。\n〔M92〕3月27日有人说有效。\n来源:〔M92〕{M92_URL}")   # 3月27日 is first mentioned here, not a feedback day
    assert "对话日期" in (G.problem(bad, c) or "")


def test_confirmed_receipt_same_as_before_still_sent(reg, tmp_path, monkeypatch, no_mem):
    # Red if: the confirm receipt equals the previous one in the thread (same action twice) and the resend gate replaces it with 「这句我没答上来」
    from feishu_bot import fakeprep as FP
    args = {"title": "x", **FP.NORM}

    def once(tmp, thread):
        fs = FakeFs(thread=list(thread))
        ex = FakeEx(reg)
        B.handle_event(ev("建个日程", mid="om_a"), fs=fs, reg=reg, executor=ex,
                       llm_factory=lambda: FakeLlm(_tb.call("calendar__create_event", args), {"content": "我打算建个日程"}), state=tmp)
        tag = B.handle_event(ev("做", mid="om_b"), fs=fs, reg=reg, executor=ex, llm_factory=lambda: FakeLlm(), state=tmp)
        return tag, fs.replies[-1][1]
    (tmp_path / "a").mkdir()
    tag, receipt = once(tmp_path / "a", [])
    (tmp_path / "b").mkdir()
    tag2, again = once(tmp_path / "b", [_you("建个日程,确认执行", "om_prev"), _gid(receipt), _you("做", "om_b")])
    assert tag == tag2 == "confirmed" and again == receipt


def test_own_reply_to_this_message_not_counted(reg, tmp_path, monkeypatch, no_mem):
    # Red if: replay of a delivered but not-yet-marked-seen message treats its own reply as old -> the rewritten body changes the idempotency key, two messages
    llm = FakeLlm({"content": PREV})
    fs = FakeFs(thread=[_you(SW_Q3, "om_q3"), _gid(PREV)])
    B.handle_event(ev(SW_Q3, mid="om_q3"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm, state=tmp_path)
    assert fs.replies[-1][1] == PREV


def test_other_app_messages_not_counted(reg, tmp_path, monkeypatch, no_mem):
    # Red if: content sent by another app in the topic is treated as sent by Elsa
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), {**_gid(PREV), "sender": "cli_other"}, _you(SW_Q3, "om_q3")])
    fs.app_id = "cli_me"
    B.handle_event(ev(SW_Q3, mid="om_q3"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm({"content": PREV}),
                   state=tmp_path)
    assert fs.replies[-1][1] == PREV


def test_reasked_question_gets_same_answer(reg, tmp_path, monkeypatch, no_mem):
    # Red if: they asked the same sentence again and the same answer is blocked as a resend
    fs = FakeFs(thread=[_you(SW_Q3, "om_q3a"), _gid(PREV), _you(SW_Q3, "om_q3b")])
    B.handle_event(ev(SW_Q3, mid="om_q3b"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm({"content": PREV}),
                   state=tmp_path)
    assert fs.replies[-1][1] == PREV


# ---------------------------------------------------------------- regressions, review round 2

def test_short_conclusion_flip_is_not_a_repeat():
    # Red if: short conclusions 「能退。」→「不能退。」 don't take part, or a correction of one amount line out of eight counts as a resend
    old = "# 能不能退\n能退。\n24 小时内取消原路退回。\n超过 24 小时变 Flight Credit。"
    assert not REP.repeats(old.replace("能退。", "不能退。"), [old])
    long = "\n".join(f"第{i}行说明,金额 {i}0 加元。" for i in range(1, 9))
    assert not REP.repeats(long.replace("金额 40 加元", "金额 45 加元"), [long])


def test_fallback_text_does_not_echo_question():
    # Red if: the fallback sentence quotes their words (may carry credentials / tool-call marks)
    assert "password" not in REP.fallback_text("password: hunter2 <tool_call>")


def test_message_missing_from_page_fails_open(reg, tmp_path, monkeypatch, no_mem):
    # Red if: this message is not on the page read and the whole page is taken as history — replay treats its own delivered reply as old and sends another
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(PREV)])          # no om_q3
    B.handle_event(ev(SW_Q3, mid="om_q3"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm({"content": PREV}),
                   state=tmp_path)
    assert fs.replies[-1][1] == PREV


def test_turn_archive_records_sent_text(reg, tmp_path, monkeypatch, no_mem):
    # Red if: after the exit replaced it with 「没答上来」, doctor turns / conversation memory still record the blocked draft
    turns = _done(monkeypatch)
    from gideon.gateway.agent import Reply
    monkeypatch.setattr(agent, "handle", lambda *a, **k: Reply(text=NEW))
    monkeypatch.setattr(B, "exit_text", lambda t, **kw: PREV)      # only the exit gate can catch it (rewrite turns it into the previous one)
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(PREV), _you(SW_Q3, "om_q3")])
    B.handle_event(ev(SW_Q3, mid="om_q3"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm(), state=tmp_path)
    assert "已经发过" in fs.replies[-1][1] and "已经发过" in turns[-1]["reply"]


def test_brief_list_not_blocked_at_exit(reg, tmp_path, monkeypatch, no_mem):
    # Red if: asking 「今天做啥」 then rephrasing gets the same list replaced by 「没答上来」 at the exit
    monkeypatch.setattr(B.DB, "target_date", lambda q, now: now.date())
    monkeypatch.setattr(B.DB, "collect", lambda d, **kw: {"day": str(d)})
    monkeypatch.setattr(B.DB, "prompt_block", lambda b: "【今天的清单】")
    monkeypatch.setattr(B, "guard_brief", lambda t, b: PREV)
    fs = FakeFs(thread=[_you("今天做啥", "om_q1"), _gid(PREV), _you("今天有什么行程", "om_q2")])
    B.handle_event(ev("今天有什么行程", mid="om_q2"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm({"content": PREV}),
                   state=tmp_path)
    assert fs.replies[-1][1] == PREV


def test_second_item_drilled_wins_over_first_cited():
    # Red if: this turn drilled into the second one for 「第二个的链接」 and the fallback still gives the first historical citation
    o122, o479 = SW_OFFERS["offers"]
    drill = {"routed": "offer", "today": "2026-12-13", "nodes": [], "offers": [o479], "inactive": [], "detail": o479}
    thread = "Gideon: 〔O122〕Southwest 借记卡:截止 12月31日。〔O479〕檀香山酒店:没写截止日期,12月13日看到的。"
    c = G.context("第二个的链接", [_nt._call(SW_OFFERS, {"query": "Southwest"}), _nt._call(drill, {"offer": "O479"})], thread=thread)
    out = G.direct_fallback(c)
    assert "〔O479〕" in out and "〔O122〕" not in out


def test_correction_line_not_stripped_as_meta():
    # Red if: direct answers like 「更正:只接受网上提交。」 are removed as revision notes
    assert "更正" in G.strip_retry_meta("# 报名\n更正:只接受网上提交。")


def test_hint_ignores_his_own_refs():
    # Red if: they raised 〔O12〕 and Gideon only asked to clarify, yet the hint takes 〔O12〕 as explained by Gideon
    assert REP.followup_hint("【话题上下文】\nAlex: 〔O12〕怎么申请\nGideon: 你说的是哪张卡?\n【Alex 的最新一句】Rogers 那个") == ""


def test_history_read_error_fails_open(reg, tmp_path, monkeypatch, no_mem):
    # Red if: an error reading thread history (Feishu API) kills the turn / no reply sent; it should just count as no history (one less block)
    from gideon.connectors.feishu import FeishuError

    class Flaky(FakeFs):
        def thread_messages(self, tid, limit=40):
            if self.calls:
                raise FeishuError("99991400 rate limited")
            self.calls += 1
            return self.thread
    fs = Flaky(thread=[_you(SW_Q2, "om_q2"), _gid(PREV), _you(SW_Q3, "om_q3")])
    fs.calls = 0
    tag = B.handle_event(ev(SW_Q3, mid="om_q3"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm({"content": NEW}),
                         state=tmp_path)
    assert tag == "replied" and fs.replies[-1][1].count("整单退") == 1


# ---------------------------------------------------------------- pre-push re-review
def test_first_line_correction_is_not_a_repeat():
    # Red if: replies of 3+ lines always skip the first line: correcting 「能退」 to 「不能退」 with the same grounds is blocked as a resend
    body = "24 小时内取消原路退回。\n超过 24 小时变 Flight Credit。\n差价按航空杂费报销。"
    old = "# 可以退款\n" + body
    assert not REP.repeats("# 不能退款\n" + body, [old])
    assert not REP.repeats("不用退,改签就行。\n" + body, [old])       # a conclusion isn't a heading / lead-in: compared
    assert REP.repeats("# 西南机票\n" + body, [old])                  # new heading: still a resend


def test_superseded_during_history_read_is_not_marked_handled(reg, tmp_path, monkeypatch, no_mem):
    # Red if: the degraded reply is superseded while reading history, say not sent, yet the caller returns fallback-deals (marks seen, the new batch is skipped)
    from gideon.gateway.llm import LLMUnavailable
    flag = []
    real = REP.repeats

    def repeats(*a, **k):
        flag.append(1)
        return real(*a, **k)
    monkeypatch.setattr(REP, "repeats", repeats)

    def down():
        raise LLMUnavailable("qwen down")
    e = ev("〔M92〕订完 改是怎么改", mid="om_q4", cancelled=lambda: bool(flag))
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(CARD), _you("〔M92〕订完 改是怎么改", "om_q4")])
    tag = B.handle_event(e, fs=fs, reg=reg, executor=DealsEx(reg), llm_factory=down, state=tmp_path)
    assert tag == "superseded" and not fs.replies


def test_superseded_cloud_fallback_is_not_marked_handled(reg, tmp_path, monkeypatch, no_mem):
    # Red if: as above, for the cloud fallback path
    from feishu_bot import fallback
    from gideon.gateway.llm import LLMUnavailable
    monkeypatch.setattr(fallback, "cloud_answer", lambda *a, **k: NEW)
    flag = []
    real = REP.repeats

    def repeats(*a, **k):
        flag.append(1)
        return real(*a, **k)
    monkeypatch.setattr(REP, "repeats", repeats)

    def down():
        raise LLMUnavailable("qwen down")
    e = ev(SW_Q3, mid="om_q3", cancelled=lambda: bool(flag))
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(PREV), _you(SW_Q3, "om_q3")])
    assert B.handle_event(e, fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=down, state=tmp_path) == "superseded"
    assert not fs.replies


def test_mail_reply_repeat_not_retried_into_drafted_claim(reg, tmp_path, monkeypatch, no_mem):
    # Red if: the reply draft failure was told truthfully, same as before -> dedup re-answers, and "drafted, awaiting confirm" covers it (no draft exists)
    import json
    _mr = importlib.import_module("feishu_bot.test_mailreply")
    monkeypatch.setattr(B, "RUN_AGENT", _mr.Runner())
    monkeypatch.setattr(B, "PIN_HOOKS", {B.MR.CAP_SEND: "feishu_bot.test_mailreply:fake_pin"})

    def once(state, thread):
        state.mkdir()
        (state / "notify_ctx.json").write_text(json.dumps({"om_root": _mr.CTX}))
        llm = FakeLlm({"content": "这次会话没接上 Gmail"}, {"content": "Gmail 没连上,把她邮箱给我"},
                      {"content": "已经起草好了,等你确认就发。"})
        fs = FakeFs(thread=thread)
        B.handle_event(ev(_mr.SAY, mid="om_m2"), fs=fs, reg=reg, executor=_mr.MailEx(reg), llm_factory=lambda: llm, state=state)
        return fs.replies[-1][1]
    first = once(tmp_path / "a", [])
    assert "没起草出来" in first
    out = once(tmp_path / "b", [_you("帮我回她", "om_m1"), _gid(first), _you(_mr.SAY, "om_m2")])
    assert "起草好了" not in out


def test_meta_line_with_link_keeps_link():
    # Red if: the add-link rewrite puts the link and 「改动:补了来源」 on one line, whole line removed -> no link again (add-link retries once)
    url = "https://www.southwest.com/air/booking/"
    assert url in G.strip_retry_meta(f"# 订票\n去官网订。\n改动:只补了来源 {url}")


def test_relative_day_line_still_needs_date():
    # Red if: an earlier line had the 〔M92〕 date and a later 「昨天又有人反馈做成了」 passes (relative dates aren't library days)
    c = _nt._ctx(SW_Q4, M_RES)
    t = (f"# 改签补差价\n〔M92〕最近 11月6日有人说有效:走订、改、退路线。\n〔M92〕昨天又有人反馈做成了。\n来源:〔M92〕{M92_URL}")
    assert "对话日期" in (G.problem(t, c) or "")


# ---------------------------------------------------------------- re-review round 2
def test_heading_number_change_is_not_a_repeat():
    # Red if: a number in the heading changed (31 -> 30) with the same body and is blocked as a heading change; a heading with 〔M92〕 still counts as a heading change
    body = "24 小时内取消原路退回。\n超过 24 小时变 Flight Credit。\n差价按航空杂费报销。"
    assert not REP.repeats("# 截止 12 月 30 日\n" + body, ["# 截止 12 月 31 日\n" + body])
    assert REP.repeats("# 〔M92〕西南机票\n" + body, ["# 西南\n" + body])


def test_superseded_during_repeat_check_skips_xhigh(reg, tmp_path, monkeypatch, no_mem):
    # Red if: a new message arrives while reading history (remote), yet an xhigh re-answer still runs and holds the new batch in the queue
    from gideon.gateway.agent import Reply
    calls = []
    flag = []
    real = REP.repeats

    def repeats(*a, **k):
        flag.append(1)
        return real(*a, **k)
    monkeypatch.setattr(REP, "repeats", repeats)

    def handle(*a, **k):
        calls.append(1)
        return Reply(text=PREV)
    monkeypatch.setattr(agent, "handle", handle)
    e = ev(SW_Q3, mid="om_q3", cancelled=lambda: bool(flag))
    fs = FakeFs(thread=[_you(SW_Q2, "om_q2"), _gid(PREV), _you(SW_Q3, "om_q3")])
    B.handle_event(e, fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm(), state=tmp_path)
    assert len(calls) == 1 and not fs.replies


@pytest.mark.parametrize("rel", ["两天前又有人反馈做成了", "3 天前有人说做成了", "上星期有人做成了"])
def test_relative_day_variants_still_need_date(rel):
    # Red if: relative days like 「两天前 / 3 天前 / 上星期」 are not recognised and pass via "date written earlier"
    c = _nt._ctx(SW_Q4, M_RES)
    t = f"# 改签补差价\n〔M92〕最近 11月6日有人说有效:走订、改、退路线。\n〔M92〕{rel}。\n来源:〔M92〕{M92_URL}"
    assert "对话日期" in (G.problem(t, c) or "")


def test_apology_with_content_not_stripped():
    # Red if: an apology with content like 「抱歉,官网原文要求家长本人签名」 is removed as a revision note
    line = "抱歉,官网原文要求家长本人签名。"
    assert line in G.strip_retry_meta(f"# 报名\n{line}")
