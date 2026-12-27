# -*- coding: utf-8 -*-
"""Regression locks for follow-ups fixed along the way: the single next-step decision point, two misses of the deals gate,
escalated-draft evidence lines / template fallback drafts passing the deals gate. See also test_gateway_flow.py. Fake data, no network."""
from __future__ import annotations

import itertools
import re
import sys
from pathlib import Path

import pytest

from gideon import plainout
from gideon.deals import gate as G
from gideon.gateway import agent, nextstep as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

M_URL = "https://www.uscardforum.com/t/topic/544927"
OFFER = {"ref": "O12", "node": "card-bonus/amex", "title": "Amex Cobalt 开卡奖励", "merchant": "American Express",
         "reward": "$200 返现", "conditions": "头三个月刷满 $3,000", "status": "active", "end_day": "2026-12-31",
         "seen_day": "2026-12-01", "status_note": "截止 12月31日", "regions": ["CA"],
         "sources": [{"url": "https://example.com/O12", "day": "2026-12-01"}]}
METHOD = {"ref": "M92", "lib": "method", "node": "card-credit/airline", "title": "西南、商白、航空报销:现在最可行的做法",
          "content": "走小额机票订改退,或单独买座位费触发 $200 报销", "conditions": "说法冲突", "risks": "订改退金额差异被识别",
          "status": "active", "status_note": "最近 11月6日有人说有效", "status_day": "2026-11-06", "ok_day": "2026-11-06", "seen_day": "2026-11-06",
          "sources": [{"url": M_URL, "day": "2026-11-06"}], "steps": {"1": {"name": "第1步", "text": "先指定 Southwest"}}}


WIDE = {",": "\uff0c", ";": "\uff1b", "?": "\uff1f", ":": "\uff1a", "!": "\uff01"}


def wide(text: str) -> str:
    """Half-width punctuation to full-width (URLs and thousands separators untouched): model replies are mostly full-width, the criteria must accept both."""
    return re.sub(r"https?://\S+|(?<=\d),(?=\d)|[,;?:!]", lambda m: WIDE.get(m.group(0), m.group(0)) if m.start() == 0 or not (
        m.group(0) == "," and m.string[m.start() - 1].isdigit() and m.string[m.end():m.end() + 1].isdigit()) else m.group(0), text)


@pytest.fixture(autouse=True, params=["half", "full"])
def width(request, monkeypatch):
    """Run the deals gate regressions in full-width and half-width each (review: the new criteria accepted only half-width while half-width tests stayed green)."""
    if request.param == "full":
        real = G.problem
        # the "来源:" line is not converted: `gate.DETAIL_RE` accepting only a half-width colon predates this (tracked separately)
        monkeypatch.setattr(G, "problem", lambda text, c: real("\n".join(
            ln if ln.startswith("来源") else wide(ln) for ln in text.split("\n")), c))


def ctx(question, *, offers=(), methods=()):
    res = {"today": "2026-12-13"}
    if methods:
        res |= {"lib": "methods", "methods": list(methods), "methods_inactive": [], "detail": methods[0]}
    else:
        res |= {"offers": list(offers), "inactive": [], "nodes": []}
    return G.ctx_of(res, question)


def offer_line(lead):
    return f"〔O12〕{lead},截止 12月31日。\n来源:〔O12〕https://example.com/O12"


# ---------------------------------------------------------------- ① numbers from the question

@pytest.mark.parametrize("q,lead", [
    ("Amex Cobalt 开卡奖励是 $500 吗", "开卡奖励 $500 返现"),
    ("Amex Cobalt 开卡奖励是 $500 吗", "对,奖励是 $500"),
    ("Amex Cobalt 开卡要刷 5000 吗", "开卡奖励要刷 $5,000"),
    ("我有 2 张票,Amex Cobalt 开卡奖励呢", "开卡返 $2"),
])
def test_number_from_the_question_is_not_a_verified_fact(q, lead):
    # Red if: any number that appeared in the question is exempt -> with $200 in the KB the model sends $500 as a verified reward
    why = G.problem(offer_line(lead), ctx(q, offers=[OFFER]))
    assert why and "原文里没有" in why, why


@pytest.mark.parametrize("lead", ["开卡奖励不是 $500,是 $200 返现", "你问的 $500 查不到,开卡奖励是 $200 返现",
                                  "开卡奖励是 $200 返现,你那单 $500 另算"])
def test_denying_or_contrasting_the_asked_number_still_passes(lead):
    # Red if: too strict: correcting them (negation / same line quoting the source number) is rejected too
    assert G.problem(offer_line(lead), ctx("Amex Cobalt 开卡奖励是 $500 吗", offers=[OFFER])) is None


def test_asked_number_on_a_line_without_entry():
    # Red if: in a line without an id (two cited, unclear which), the number they asked about is still stated as fact
    q = "这张卡奖励是 $500 吗"
    other = OFFER | {"ref": "O9", "reward": "$100 返现", "sources": [{"url": "https://example.com/O9", "day": "2026-12-01"}]}
    listed = (offer_line("开卡奖励 $200 返现") + "\n" + offer_line("开卡奖励 $100 返现").replace("O12", "O9")
              + "\n")
    why = G.problem(listed + "所以奖励就是 $500。", ctx(q, offers=[OFFER, other]))
    assert why and "编号" in why, why
    assert G.problem(listed + "你问的 $500 查不到。", ctx(q, offers=[OFFER, other])) is None


# ---------------------------------------------------------------- ② operations in methods that are not in the KB

def method_reply(advice):
    return f"〔M92〕最近 11月6日有人说有效:{advice}\n来源:〔M92〕{M_URL}"


@pytest.mark.parametrize("advice", ["退票后把余额转给同行人就能保住报销资格。", "先把机票转给第三方代理再报销。",
                                    "报销完把卡注销就行。"])
def test_method_line_cannot_add_operations_not_in_source(advice):
    # Red if: with method lines no longer compared verbatim, steps outside the KB pass when they hit no guarantee / no-risk words
    why = G.problem(method_reply(advice), ctx("西南怎么报销", methods=[METHOD]))
    assert why and "原文里没有" in why, why


@pytest.mark.parametrize("advice", ["别把机票转给第三方,按座位费走。", "原文没提能不能转给别人,按座位费走。",
                                    "不用退掉那张,改签补差价更稳。"])
def test_method_warnings_and_replayed_advice_pass(advice):
    # Red if: dissuading / saying it is not mentioned / "改签补差价更稳" (rebooking and paying the difference is safer) is rejected as outside the KB
    assert G.problem(method_reply(advice), ctx("西南怎么报销", methods=[METHOD])) is None


# ---------------------------------------------------------------- adversarial review round 1: criteria too loose / too strict

@pytest.mark.parametrize("advice", ["原文没写手续费但可以先把卡注销。", "原文只说找客服,直接发起拒付也行。", "原文没写手续费,注销卡就行。"])
def test_method_exemptions_do_not_cover_other_operations(advice):
    # Red if: one "没写" exempts the whole sentence; complaint and chargeback treated as the same (source mentions complaint, so chargeback passes)
    m = METHOD | {"content": METHOD["content"] + ";可以联系商家投诉"}
    assert G.problem(method_reply(advice), ctx("西南怎么报销", methods=[m]))


def test_unrelated_question_after_the_number_does_not_excuse_it():
    # Red if: asking about something else after a comma following the number (",你想看步骤吗?") makes the number in the question count as verified
    q = "Amex Cobalt 开卡奖励是 $500 吗"
    why = G.problem(offer_line("开卡返现 $200") + "\n这张卡 $500,你想看步骤吗?", ctx(q, offers=[OFFER]))
    assert why and "「$500」" in why, why
    assert G._echoes("这张卡是 $500 吗?", "$500", False)                    # exactly the number asked about: pass


def test_denial_after_a_comma_passes():
    # Red if: a correction like "你问的 $500,库里没查到" is rejected
    q = "Amex Cobalt 开卡奖励是 $500 吗"
    assert G.problem(offer_line("开卡返现 $200") + "\n你问的 $500,库里没查到。", ctx(q, offers=[OFFER])) is None


def test_quote_embedded_in_another_sentence_is_still_checked():
    # Red if: evidence lines are erased by substring, so the same text embedded in a claim is no longer checked
    seen = []
    checked = G.check_without_quotes(lambda t: seen.append(t), "依据:原话 $500")
    checked("实际金额是依据:原话 $500\n依据:原话 $500")
    assert seen == ["实际金额是依据:原话 $500"]


# ---------------------------------------------------------------- adversarial review round 2

def test_operation_only_warned_against_in_source_cannot_be_advised():
    # Red if: "不要注销卡" in the source counts as the source having that operation -> a risk warning turns into advice
    m = METHOD | {"risks": "不要注销卡"}
    assert G.problem(method_reply("这一步要注销卡。"), ctx("西南怎么报销", methods=[m]))
    assert G.problem(method_reply("别注销卡。"), ctx("西南怎么报销", methods=[m])) is None


def test_advice_against_paying_through_a_third_party_passes():
    assert G.problem(method_reply("不要通过第三方支付。"), ctx("西南怎么报销", methods=[METHOD])) is None


@pytest.mark.parametrize("lead", ["开卡奖励见下。$500 是可报销金额。原文只写了 $200", "$500 是可报销金额,原文只写了 $200"])
def test_original_number_elsewhere_does_not_cover_a_reward_claim(lead):
    # Red if: any source amount on the same line exempts the number they asked about
    why = G.problem(offer_line(lead), ctx("Amex Cobalt 能报销 $500 吧", offers=[OFFER]))
    assert why and "「$500」" in why, why


def test_amount_is_matched_on_number_boundaries():
    # Red if: amounts found by substring count "$500" inside "$5000" as an occurrence -> a correct correction is rejected
    assert G._echoes("不是 $500,门槛是 $5000", "$500", ["$5000"])


def test_original_number_only_covers_its_own_sentence():
    # Red if: the next sentence carrying a source number exempts the number asked about in the previous one
    assert not G._echoes("$500 能拿到。原文是 $200", "$500", ["$200"])
    assert G._echoes("$500 那项,原文是 $200", "$500", ["$200"])


# ---------------------------------------------------------------- ① evidence lines of the escalated draft

def test_accepted_deep_quotes_not_rechecked_as_offers():
    # Red if: escalation checked only the claims, and the exit check over the whole text takes bonus / dates in the teacher's own words and replaces the school answer
    check = G.check_for(G.context("明天要带什么", [{"capability": "deals.search", "status": "succeeded",
                                                   "result": {"status": "succeeded", "receipt": {"result": {"offers": [OFFER]}}}}]))
    deep = "明天带一本书。\n依据:Klasso 11-09「Bonus points for bringing a book by November 12, apply now」"
    assert check(deep)                                   # the old criterion would reject it (root cause)
    assert G.check_without_quotes(check, deep)(deep) is None
    forged = deep + "\n依据:网上「Rogers bonus 今天还能申请」"
    assert G.check_without_quotes(check, deep)(forged)   # only evidence lines that appear verbatim in the adopted draft are exempt


# ---------------------------------------------------------------- ② the template fallback draft passes the gate too

def _never(_text):
    return "模板不认"


@pytest.mark.parametrize("gate", ["answer", "three"])
def test_template_fallback_must_pass_the_check(monkeypatch, gate):
    # Red if: every rewrite fails, the generic template is used and sent although it fails deals.check (merges two offers / cuts end date and link)
    monkeypatch.setattr(plainout, "enabled", lambda: True)
    text = "结论:〔O12〕〔O9〕两条都能办\n细节:/tmp/a.json"
    fn = plainout.answer_gate if gate == "answer" else plainout.gate
    out = fn(text, rewrite=lambda *a, **k: None, check=_never, unverified=plainout.unverified(gate == "answer"))
    assert "〔O12〕" not in out and "核" in out
    problem = plainout.answer_problem if gate == "answer" else plainout.problem
    assert problem(out) is None


def test_sent_version_is_the_one_checked():
    # Red if: only the version before adding links is checked: id-less links added make the text actually sent fail the same gate; or the code answer is replaced by "核不过"
    check = lambda t: "链接没标是哪条" if "链接:" in t or "坏" in t else None
    assert plainout._verified("原", "正文\n链接: http://a", "正文", check, "如实说") == "正文"
    assert plainout._verified("原", "正文\n链接: http://a", "坏稿", check, "如实说") == "如实说"
    assert plainout._verified("原", "坏稿", "坏稿", check, "如实说", code="用正确网址重问") == "用正确网址重问"
    assert plainout._verified("坏清单", "坏清单模板", "坏清单模板", check, "如实说", code="坏清单") == "坏清单"
    assert plainout._verified("原", "正文\n链接: http://a", "正文", check, "") == "正文\n链接: http://a"


def test_exit_text_says_it_could_not_verify(monkeypatch):
    # Red if: the Feishu exit is not wired to "say so honestly if it fails the check"
    from feishu_bot import bot as B
    monkeypatch.setattr(plainout, "enabled", lambda: True)
    monkeypatch.setattr(plainout, "default_rewrite", lambda: (lambda *a, **k: None))
    for answer in (True, False):
        out = B.exit_text("〔O12〕〔O9〕两条都能办。", answer=answer, deals={"check": _never, "answer": ""})
        assert "〔O12〕" not in out and "核" in out, out


# ---------------------------------------------------------------- the single next-step decision point

def test_next_step_matches_the_old_branches():
    # Red if: any combination of degraded / unsure / pending write goes somewhere other than the four branches of `deep_escalate` before it was split
    for degraded, unsure, unread, held, system, pinned, asked, gone in itertools.product(
            ("", "deadline", "max_rounds", "tool_leak", "malformed_tool", "deals_gate"), (False, True), (False, True),
            (False, True), (False, True), (False, True), (False, True), (False, True)):
        r = agent.Reply(text="x", degraded=degraded, unsure=unsure, mail_unread=unread)
        esc = degraded in NS.DEGRADED_ESCALATE
        deals = asked and esc and not system
        if not system and esc and deals:
            want = NS.DEALS_CODE
        elif not system and (unsure or esc) and not pinned and (not held or esc) and not gone:
            want = NS.ESCALATE
        elif not system and unread:
            want = NS.UNREAD
        else:
            want = NS.CONFIRM if held else NS.SEND
        got = NS.next_step(r, system=system, pending_writes=held, mail_pinned=pinned, deals_asked=deals,
                           superseded=lambda: gone)
        assert got == want, (degraded, unsure, unread, held, system, pinned, asked, gone, got, want)


def test_result_kind_and_lazy_superseded():
    # Red if: the kind is classified wrong (degraded taken as pending confirmation / unsure); or every reply reads the remote to ask "is it outdated"
    assert NS.result_kind(agent.Reply(text="x", degraded="deadline", unsure=True), True) == NS.DEGRADED
    assert NS.result_kind(agent.Reply(text="x", unsure=True), True) == NS.PENDING_WRITE
    assert NS.result_kind(agent.Reply(text="x", unsure=True), False) == NS.UNSURE
    assert NS.result_kind(agent.Reply(text="x"), False) == NS.ANSWERED

    def boom():
        raise AssertionError("答完的回复不该问")
    assert NS.next_step(agent.Reply(text="x"), system=False, pending_writes=False, superseded=boom) == NS.SEND


def test_escalation_hands_the_exit_gate_the_accepted_quotes(monkeypatch):
    # Red if: after taking the escalated draft `r.deals`' check is not swapped -> the exit check treats the quoted evidence as an offer outside the KB and replaces the whole reply
    from types import SimpleNamespace as N

    from feishu_bot import bot as B
    from feishu_bot import turnanswer as TA
    check = G.check_for(G.context("明天要带什么", [{"capability": "deals.search", "status": "succeeded",
                                                   "result": {"status": "succeeded", "receipt": {"result": {"offers": [OFFER]}}}}]))
    deep = "明天带一本书。\n依据:Klasso 11-09「Bonus points for bringing a book by November 12, apply now」"
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: deep)
    monkeypatch.setattr(TA.MB, "safe_record", lambda **k: None)
    turn = N(ev={"text": "明天要带什么"}, r=agent.Reply(text="不确定", unsure=True, deals={"check": check, "answer": "清单"}),
             text="不确定", system=False, held=[], mail_fix=None, mail_q="", deep_found={}, superseded=lambda: False,
             guard=None, school_q=False, category="", prompt_ctx="", bypass=False, reg=None, executor=None, kind="feishu",
             sender="u", mid="om_1", key="omt_1", escalated=False)
    TA.deep_escalate(turn)
    assert turn.text == deep and turn.r.deals["check"](deep) is None
