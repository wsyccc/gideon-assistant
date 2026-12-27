# -*- coding: utf-8 -*-
"""No-template conversational replies: answer what was actually asked.

Replays two Elsa threads: Southwest (4 messages) and the Hilton business card (2 messages). The model had answered the point, but one wording was
rejected by the deals gate, the whole reply was swapped for the code-built M92 method card / Hilton discount list, and the three-part exit added its headings.
Entry views and model replies are sample data; fake executor / fake model, no database, no network.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon import plainout as P
from gideon.connectors import notify as N
from gideon.core.executor import Outcome
from gideon.core.store import Receipt
from gideon.deals import gate as G
from gideon.gateway import agent

ROOT = Path(__file__).resolve().parents[2]
HEADS3 = ("结论:", "发生了什么:", "要你做什么:")
M92_URL = "https://www.uscardforum.com/t/topic/544927"

# ---------------------------------------------------------------- entry views (shape of deals.search method=M92 / offer=O396)

M92 = {
    "ref": "M92", "lib": "method", "node": "card-credit/airline", "title": "西南、商白、航空报销:现在最可行的做法", "reward": "",
    "content": "商白指定 Southwest 后,走小额机票订改退,或单独买座位费触发 $200 报销(实时搜整理,12月12日 00:26,还没核实)",
    "conditions": "拿不准的:说 SW 大法死了,说还行,说法冲突;商白 200 报销是否也看退款记录,材料没写;座位费变 Flight Credit 的有效期规则材料没给",
    "risks": "订改退金额差异被识别,3.15 之后的消费退款可能被 clawback;200 用光后想改 UA 被拒;有人 HUCA 成功,有人换 5 个客服都不给改;"
             "买、改签都试过,6 次只报一次 $84,充进去的 credit 不能退回信用卡",
    "status": "active", "status_reason": "11月6日有人说有效", "regions": [], "trust": "高", "status_day": "2026-11-06",
    "seen_day": "2026-11-06", "first_day": "2026-03-27", "ok_day": "2026-11-06", "bad_day": "2026-03-27", "match": False,
    "sources": [{"url": M92_URL, "kind": "forum", "where": "论坛", "day": "2026-11-06", "verdict": "works", "say": "有人说有效",
                 "evidence": "5 月开商白选西南,用西南大法把 200 报销用光"}],
    "evidence": "Southwest 座位费单独结账;超 24 小时取消有变 Flight Credit 的 DP:现在主要是座位费。24 小时内取消一般原路退款",
    "status_note": "最近 11月6日有人说有效,首次 3月27日提到",
    "steps": {"1": {"name": "第1步", "text": "商白航空报销先指定 Southwest;credit 没用过才好改航司"},
              "2": {"name": "第2步", "text": "走小额机票订、改、退路线(有被识别风险,见 failure)"},
              "3": {"name": "第3步", "text": "或单独买 Southwest 座位费,别和机票一起结账"},
              "4": {"name": "第4步", "text": "24 小时内取消一般原路退款;超 24 小时可能变 Flight Credit"},
              "5": {"name": "第5步", "text": "别买完秒退,Charge 与 Refund 同批处理可能抵消不触发报销"}},
}
M92_SLIM = {k: M92[k] for k in ("ref", "lib", "node", "title", "status", "status_note", "status_reason", "trust")}
M_RES = {"lib": "methods", "today": "2026-12-13", "routed": "method", "methods": [M92_SLIM], "methods_inactive": [], "detail": M92}
M_RES["answer"] = G.render(M_RES)


def _offer(ref, title, status, note, **kw):
    v = {"ref": ref, "node": "travel/southwest", "title": title, "merchant": "Southwest", "reward": kw.pop("reward", ""), "status": status,
         "status_note": note, "start_day": None, "end_day": kw.pop("end_day", None), "seen_day": kw.pop("seen_day", "2026-12-13"),
         "first_day": "2026-12-01", "regions": kw.pop("regions", []), "conditions": "", "ymmv": False, "match": False,
         "sources": [{"url": f"https://example.com/{ref}", "day": "2026-12-01"}]}
    v.update(kw)
    return v


#: for the 4th message the model searched offers: 3 active (all unrelated) + 2 expired (they must not turn an M92-only "follow the steps above" into pushing an expired one)
SW_OFFERS = {"routed": "index", "today": "2026-12-13", "terms": ["southwest"], "nodes": [{"node": "travel/southwest", "title": "旅行 › Southwest"}],
             "offers": [_offer("O122", "Southwest 借记卡送基友票资格积分", "active", "截止 12月31日", end_day="2026-12-31", regions=["US"]),
                        _offer("O479", "西南航空檀香山指定酒店住宿赚积分", "unverified", "没写截止日期,12月13日看到的", regions=["US"])],
             "inactive": [_offer("O338", "VIA Rail 假日经济舱车票限时优惠", "expired", "12月8日已过期", end_day="2026-12-08"),
                          _offer("O157", "加州乐高乐园 Cyber Week 年票优惠", "expired", "12月6日已过期", end_day="2026-12-06", regions=["US"])]}
SW_OFFERS["answer"] = G.render(SW_OFFERS)

O396 = {"ref": "O396", "node": "card-bonus/amex", "title": "美版希尔顿运通卡开卡送积分和免费房晚", "merchant": "American Express",
        "reward": "60K Points 和一张 Free Night Reward，另有 10K Points", "status": "unverified", "status_note": "没写截止日期,12月10日看到的",
        "status_reason": "没写截止日期", "start_day": None, "end_day": None, "seen_day": "2026-12-10", "first_day": "2026-12-10",
        "regions": ["US"], "conditions": "", "ymmv": False, "credibility": 4, "match": False,
        "sources": [{"url": "email:hotmail-alt:0000000000000001", "kind": "email", "day": "2026-12-10"}],
        "content": "Hilton Honors American Express® Card 的开卡奖励分两阶段，首阶段送积分和免费房晚，达成第二阶段消费条件可再拿积分。",
        "steps": {"apply": {"name": "怎么申请", "text": "从 Hilton Honors 邮件的 Learn more 入口进入开卡优惠详情。"},
                  "requirement": {"name": "要满足的消费 / 存款条件", "text": "在 first 3 months 内刷满 $3K，再于 month 13 刷满 $500。"},
                  "time_limit": {"name": "时限", "text": "Offer ends Jan 11/27."}}}
O396_SLIM = {k: v for k, v in O396.items() if k not in ("steps", "content")}


def _hilton(ref, title, note, **kw):
    return {**_offer(ref, title, kw.pop("status", "active"), note, **kw), "node": "travel/hilton", "merchant": "Hilton"}


HILTON = {"routed": "index", "today": "2026-12-13", "terms": ["honors", "business"], "nodes": [{"node": "travel/hilton", "title": "旅行 › Hilton Honors"}],
          "offers": [_hilton("O128", "Hilton 买分加赠 120%", "截止 12月31日", reward="120% 奖励", end_day="2026-12-31"),
                     _hilton("O398", "希尔顿 More Points to Play 入住加赠积分", "没写截止日期,12月10日看到的", status="unverified", seen_day="2026-12-10"),
                     _hilton("O397", "Hilton Sale 希尔顿会员订房八折", "没写截止日期,12月10日看到的", status="unverified", seen_day="2026-12-10")],
          "inactive": []}
HILTON["answer"] = G.render(HILTON)


def _call(res: dict, args: dict) -> dict:
    return {"capability": G.CAP, "args": json.dumps(args, ensure_ascii=False), "status": "succeeded",
            "result": {"status": "succeeded", "receipt": {"result": res}}}


def _ctx(question: str, *results, thread: str = "") -> G.Ctx:
    return G.context(question, [_call(r, {}) for r in results], thread=thread)


# ---------------------------------------------------------------- Southwest, 4 messages: on-point model replies must pass the gate

SW_Q2 = "上次说西南的我买的 109 加币的给报销了 现在我是去退掉然后再 book 一个新的 109 吗"
SW_R2 = ("# 西南大法:退掉再订可以,但别秒退\n"
         "可以,但别马上退掉再原价重订。〔M92〕最近 11月6日有人说有效:109 加币那张已经报销了,24 小时内取消一般原路退款,超过 24 小时多半变成 Flight Credit。\n"
         "## 怎么做\n- 别买完秒退:Charge 和 Refund 同批处理可能互相抵消,不触发报销。\n- 更稳的是单独买 Southwest 座位费,别和机票一起结账。\n"
         "## 风险\n订改退金额差异可能被识别,之后的退款可能被 clawback。\n"
         f"来源:〔M92〕{M92_URL}")
SW_Q3 = "所以是把之前的定的 109 的 改为再多 100 这样吗"
SW_R3 = ("# 109 那单不用退,改签补差价更稳\n"
         "差不多是这个意思:不用退掉 109 那张,把它改签成贵 100 左右的航班,补的差价按航空杂费报销,〔M92〕最近 11月6日有人说有效。\n"
         "## 要注意\n- 按每笔差价报,$200 用完就没了。\n- 有人 6 次只报一次 $84,不稳定;剩下的 credit 不能退回信用卡。\n"
         f"来源:〔M92〕{M92_URL}")
SW_Q4 = "订完 改是怎么改？ 再改成一个再额外多付 100 的那种吗"
SW_R4 = ("# 订完怎么改(西南大法)\n"
         "对,就是在 Southwest 网站上把已订的航班改成贵一点的,补差价。〔M92〕最近 11月6日有人说有效。\n"
         "## 步骤\n1. 登录 Southwest,在 My Trips 里找到这张票,点 Change。\n2. 选一个比原来贵 100 左右的航班,补差价用商白付。\n"
         "3. 要你做的就是按上面的步骤做,然后等报销入账。\n"
         f"来源:〔M92〕{M92_URL}")


@pytest.mark.parametrize("q,reply,results", [
    (SW_Q2, SW_R2, (M_RES,)),
    (SW_Q3, SW_R3, (M_RES,)),
    (SW_Q4, SW_R4, (M_RES, SW_OFFERS)),
], ids=["sw-cancel-rebook", "sw-pay-100-more", "sw-after-booking"])
def test_replay_sw_direct_answers_pass_gate(q, reply, results):
    # Red if: the method line is compared verbatim with the source / repeating "109" and "100" from the question counts as made-up numbers /
    # with only 〔M92〕 cited, "follow the steps above" is taken as pushing an expired offer found by another search → whole reply swapped for the method card
    assert G.problem(reply, _ctx(q, *results)) is None
    assert not any(h in reply for h in HEADS3)


@pytest.mark.parametrize("reply,why", [
    ("# 西南大法\n〔M92〕最近 11月6日有人说有效:改签补 $300 差价,稳赚 $300。\n" + f"来源:〔M92〕{M92_URL}", "$300"),
    ("# 西南大法\n〔M92〕现在照着做就行。\n" + f"来源:〔M92〕{M92_URL}", "11月6日"),
])
def test_sw_gate_still_catches_made_up_numbers_and_status(reply, why):
    # Red if: loosened too far -- an amount they never said ($300 is neither in M92 nor in the question) / a method line without the chat date also passes
    p = G.problem(reply, _ctx(SW_Q3, M_RES))
    assert p and why in p, p


def test_sw_step_advice_still_caught_when_it_points_at_expired_offer():
    # Red if: the "follow the steps above" exemption reaches an answer citing an expired entry (expired O338 + pushing it)
    reply = "〔O338〕VIA Rail 假日经济舱车票限时优惠:12月8日已过期。\n按上面的步骤做就行。"
    assert G.problem(reply, _ctx(SW_Q4, SW_OFFERS))


# ---------------------------------------------------------------- Hilton, 2 messages

H_Q1 = "Hilton Honors Business 我开了 他现在是什么开卡任务来着？"
H_R1 = ("# Hilton 商务卡的开卡任务库里没收录\n"
        "库里没收录 Amex Hilton Honors Business 这张卡的开卡任务。查到的 Hilton 条目都是酒店的促销,跟你问的不是一回事。")
H_Q2 = "我是说我开的 amex 的 信用卡 Hilton business honors 是个 biz 的卡 的开卡奖励"
H_R2 = ("# 库里只有个人版希尔顿卡的开卡奖励\n"
        "你开的 Hilton Honors Business 商务卡库里没收录;库里只有个人版的这条,供你对照:\n"
        "〔O396〕美版希尔顿运通卡开卡送积分和免费房晚(60K Points 和一张 Free Night Reward,另有 10K Points):"
        "在 first 3 months 内刷满 $3K,再于 month 13 刷满 $500;没写截止日期,12月10日看到的。")


# a Hilton question that is not about an already-opened card (generic gate / fallback mechanics below; opened cards: tests/test_deals_owncard.py)
H_QG = "Hilton 现在有什么 offer"
# search result for the original question about an opened card (connector owncard.narrow: none of the hotel promos is this card)
H_OWN = {**HILTON, "intent": "owncard", "offers": [], "inactive": [], "others_n": 3,
         "card": {"label": "Hilton Honors Business", "known": True, "business": True, "key": "business|hilton", "progress": "Amex App 里点这张卡看 Welcome Offer 进度"}}
H_PROG = "\n进度:去 Amex App 里这张卡的页面看 Welcome Offer 进度。"
# 2nd message: the personal-card O396 is not this business card, do not list it (the exit gate only allows citing this card's entries)
H_R2B = ("# 库里没收录你这张 Hilton 商务卡\n"
         "你开的 Hilton Honors Business 商务卡库里没收录;库里只有个人版希尔顿卡,跟你问的不是一回事。")


def test_replay_hilton_says_not_in_kb_without_listing_hotel_promos():
    # Red if: 3 unrelated Hilton promos found, the reply honestly says "not in the knowledge base" yet is rejected for listing none
    # a question about an opened card's welcome task → search with the original question (a rewritten broad search does not count) and say where to see progress
    assert "原话" in (G.problem(H_R1 + H_PROG, _ctx(H_Q1, HILTON)) or "")
    assert G.problem(H_R1 + H_PROG, _ctx(H_Q1, HILTON, H_OWN)) is None
    assert "进度" in (G.problem(H_R1, _ctx(H_Q1, H_OWN)) or "")
    # a welcome bonus filled in from memory is still blocked
    bad = H_R1 + H_PROG + "\n一般是 3 个月刷 $8,000 送 130,000 分。"
    assert "没带知识库编号" in G.problem(bad, _ctx(H_Q1, H_OWN))
    # a broad Hilton offer question: neither says there is none nor mentions one → still rejected
    assert "一条都没列" in G.problem("我不确定,你去官网看看。", _ctx(H_QG, HILTON))


def test_replay_hilton_drilled_detail_not_overwritten_by_later_list():
    # Red if: drill into O396 (with step text), then a search returns the short O396 which overwrites the detail → "$3K" judged absent from the source
    drill = {"routed": "offer", "today": "2026-12-13", "nodes": [], "offers": [O396], "inactive": [], "detail": O396}
    later = {**HILTON, "offers": HILTON["offers"] + [O396_SLIM]}
    c = _ctx("O396 那张希尔顿卡开卡要刷多少", drill, later)
    assert c.offers["O396"].get("steps")
    assert G.problem(H_R2, c) is None
    assert "$9K" in G.problem(H_R2.replace("$3K", "$9K"), c)


# ---------------------------------------------------------------- fallback: never a whole method card / offer list

@pytest.mark.parametrize("q,results", [
    (SW_Q3, (M_RES,)),
    (SW_Q4, (M_RES, SW_OFFERS)),
    (H_QG, (HILTON,)),
    ("Rogers 有什么 iPhone offer", ({"routed": "index", "today": "2026-12-13", "terms": [], "nodes": [], "offers": [], "inactive": []},)),
    ("Rogers 有什么 iPhone offer", ({**SW_OFFERS, "offers": []},)),
], ids=["method", "method+offers", "hilton", "empty", "inactive-only"])
def test_direct_fallback_is_not_the_card_and_passes_gate(q, results):
    # Red if: after several rejections the fallback is still the whole method card / offer list or the three-part form; the fallback must pass the deals gate
    c = _ctx(q, *results)
    out = G.direct_fallback(c)
    assert out != G.render(c.last) and not any(h in out for h in HEADS3)
    assert "步骤:" not in out and "来源对话:" not in out and out.count("〔") <= 2      # no method-card steps / source chat, no multi-item list
    assert G.problem(out, c) is None, (out, G.problem(out, c))
    assert P.answer_problem(out) is None


def test_direct_fallback_says_live_progress():
    # Red if: while a live search runs the fallback does not mention progress
    live = {"state": "started", "minutes_ago": 0, "leads": 0}
    c = _ctx(H_QG, {**HILTON, "live": live})
    out = G.direct_fallback(c)
    assert "搜完" in out and G.problem(out, c) is None


# ---------------------------------------------------------------- end to end: agent replay + bot exit

class LLM:
    def __init__(self, *turns):
        self.turns, self.seen = list(turns), []

    def chat(self, msgs, tools, **kw):
        self.seen.append(list(msgs))
        return self.turns.pop(0)


class Ex:
    def __init__(self, by_args):
        self.reg = CFG.load(ROOT / "config")
        self.by_args, self.calls = by_args, []

    def normalized_hash(self, cid, args):
        return None

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, dict(args)))
        res = self.by_args(dict(args))
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result=res)
        return Outcome("succeeded", cid, "ok", receipt=rec)


def _tc(args):
    return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": G.TOOL, "arguments": json.dumps(args)}}]}


def _thread(*pairs):
    return "【话题上下文】\n" + "\n".join(f"{who}: {t}" for who, t in pairs)


@pytest.mark.parametrize("q,reply,calls,prev", [
    (SW_Q2, SW_R2, [{"method": "M92"}], []),
    (SW_Q3, SW_R3, [{"method": "M92"}], [("Alex", SW_Q2), ("Gideon", SW_R2)]),
    (SW_Q4, SW_R4, [{"method": "M92"}, {"query": "Southwest 改签 change flight 订改退 怎么改"}],
     [("Alex", SW_Q3), ("Gideon", SW_R3)]),
    (H_Q1, H_R1 + H_PROG, [{"query": H_Q1}], []),
    (H_Q2, H_R2B + H_PROG, [{"offer": "O396"}, {"query": H_Q2}], [("Alex", H_Q1), ("Gideon", H_R1)]),
], ids=["sw2", "sw3", "sw4", "hilton1", "hilton2"])
def test_replay_agent_and_exit_answer_directly(q, reply, calls, prev, monkeypatch):
    # Acceptance replay (3 answered Southwest messages + the first one + 2 Hilton): a direct answer passes in one go and reaches the exit unchanged;
    # after the exit (Q&A gate + deals check) no three-part headings, not a method card / offer list.
    # Red if: the deals gate misfires (swapped for render's card) / the bot exit uses the three-part form (answer = not deals)
    monkeypatch.delenv(P.OFF_ENV, raising=False)
    monkeypatch.setattr(P, "default_rewrite", lambda: (lambda _p: ""))       # a failing rewrite must not fall back to the three-part form either

    def by_args(a):
        if a.get("method"):
            return M_RES
        if a.get("offer") == "O396":
            return {"routed": "offer", "today": "2026-12-13", "nodes": [], "offers": [O396], "inactive": [], "detail": O396}
        if "Hilton" in str(a.get("query")):          # searched with the original question → connector returns the owncard result
            # card-name key computed from this query, as the connector does
            from gideon.deals import catalog as DC, owncard as DOC
            return {**H_OWN, "card": {**H_OWN["card"], "key": DOC.key(str(a["query"]), DC.load())}}
        return SW_OFFERS
    llm = LLM(*[_tc(a) for a in calls], {"content": reply})
    text = (_thread(*prev) + f"\n【Alex 的最新一句】{q}") if prev else q
    r = agent.handle(text, principal_kind="cli", principal_id="alex", message_id="m1", llm=llm, executor=Ex(by_args),
                     deals_question=q)
    assert r.text == reply and r.degraded == "", (r.degraded, r.text)
    assert len(llm.seen) == len(calls) + 1                                       # passed first time, never rejected
    from feishu_bot import bot as B
    out = B.exit_text(r.text, answer=True, deals=r.deals)
    assert not any(h in out for h in HEADS3) and out.startswith("# ")
    assert "步骤:①" not in out and "想办哪个就说编号" not in out


def test_alert_card_keeps_three_sections(monkeypatch):
    # proactive alert card format unchanged: notify.owner_push bodies still pass the three-part gate; red if the alert exit becomes Q&A format too
    monkeypatch.delenv(P.OFF_ENV, raising=False)
    monkeypatch.delenv(N.DISPATCH_SESSION_ENV, raising=False)               # dispatch sessions default to dry-run; only the body is checked here
    seen = {}
    monkeypatch.setattr(P, "default_rewrite", lambda: (lambda _p: ""))
    monkeypatch.setattr(N, "send", lambda ctx, title, body, **kw: seen.update(body=body) or {"ok": True})
    monkeypatch.setattr(N, "_recent_duplicate", lambda *a, **k: None)
    body = "结论:NAS 备份失败。\n发生了什么:今晚 2 点的备份没跑完。\n要你做什么:不用你做,我明晚再看。"
    N.owner_push({"title": "NAS 备份", "body": body}, object())
    assert seen["body"] == body and P.problem(seen["body"]) is None


def test_agent_gives_model_two_retries_before_fallback():
    # Red if: the deals gate switches to the code fallback after one rejection -- a corrected third version of the model must be used
    bad = SW_R3.replace("$200 用完", "$300 用完")             # $300 is neither in M92 nor in the question
    llm = LLM(_tc({"method": "M92"}), {"content": bad}, {"content": bad}, {"content": SW_R3})
    r = agent.handle(_thread(("Alex", SW_Q2)) + f"\n【Alex 的最新一句】{SW_Q3}", principal_kind="cli", principal_id="alex",
                     message_id="m1", llm=llm, executor=Ex(lambda a: M_RES), deals_question=SW_Q3)
    assert r.text == SW_R3 and r.degraded == "" and len(llm.seen) == 4


def test_answer_title_drops_refs_and_never_cuts_inside_brackets():
    # Red if: the card title carries the 〔O12〕 id, or is cut inside parentheses
    t = P.title_from("〔O12〕携号转网送 iPhone 16(月供减 $20,限新客户和老客户都可以):截止 11月30日。\n来源:〔O12〕https://x.example/a")
    assert t and "〔" not in t and t.count("(") == t.count(")") and "携号转网" in t


@pytest.mark.parametrize("first,want,ban", [
    ("Alex,我来帮你理清这个 Southwest 报销的操作流程。", "理清", "Alex"),
    ("库里没收录 Hilton Honors Business 的开卡任务。\n要不要我让后台实时搜一下?", "Hilton", "Busi"),
])
def test_answer_title_skips_salutation_and_whole_words(first, want, ban):
    # Red if: the title becomes "# Alex" / is cut to "Hilton Honors Busi"
    t = P.title_from(first + "\n第二行补充说明。")
    assert want in t and not t.endswith(ban) and t != "Alex", t


# ---------------------------------------------------------------- dev-review round 1 regressions

def test_later_list_status_wins_over_earlier_detail():
    # Red if: the drilled detail is kept as is and hides the later "expired" status → an expired entry passes as active
    drill = {"routed": "offer", "today": "2026-12-13", "nodes": [], "offers": [O396], "inactive": [], "detail": O396}
    dead = {**O396_SLIM, "status": "expired", "status_note": "12月11日已过期", "end_day": "2026-12-11"}
    c = _ctx(H_Q2, drill, {**HILTON, "inactive": [dead]})
    assert c.offers["O396"]["status"] == "expired" and c.offers["O396"].get("steps")
    assert G.problem(H_R2, c)


@pytest.mark.parametrize("line", ["黑五那条照着做就行。", "黑五那条也按上面的步骤做。"])
def test_step_advice_naming_another_offer_still_caught(line):
    # Red if: with only 〔M92〕 cited, "follow that one's steps above" for another, expired offer also passes as meaning M92
    reply = f"〔M92〕最近 11月6日有人说有效。\n{line}\n来源:〔M92〕{M92_URL}"
    assert G.problem(reply, _ctx(SW_Q4, M_RES, SW_OFFERS))


@pytest.mark.parametrize("q,line", [
    ("我有 100 积分能换什么", "〔M92〕最近 11月6日有人说有效,补 $100 差价就行。"),
    ("12/13 那张票怎么改", "〔M92〕最近 11月6日有人说有效,补 $13 差价就行。"),
])
def test_asked_numbers_keep_their_units_and_skip_dates(q, line):
    # Red if: numbers in the question exempt bare values ("100 points" passes "$100", date 12/13 passes "$13")
    assert "$1" in (G.problem(line + f"\n来源:〔M92〕{M92_URL}", _ctx(q, M_RES)) or "")


def test_method_line_cannot_promise():
    # Red if: once the method line is no longer compared verbatim, an unsupported guarantee can hang under the method's name
    reply = f"〔M92〕最近 11月6日有人说有效,改签补差价一定会报销。\n来源:〔M92〕{M92_URL}"
    assert "打包票" in G.problem(reply, _ctx(SW_Q3, M_RES))


def test_meta_line_with_conditions_still_checked():
    # Red if: the whole-line exemption for "不是这个意思" also passes an unsupported eligibility condition on the same line
    reply = H_R2.replace("供你对照:", "不是这个意思,所有企业客户均符合资格:")
    drill = {"routed": "offer", "today": "2026-12-13", "nodes": [], "offers": [O396], "inactive": [], "detail": O396}
    assert G.problem(reply, _ctx(H_Q2, drill))


def test_direct_fallback_prefers_the_method_he_asked():
    # Red if: asked about 〔M92〕 but the last search was offers → the fallback gives the unrelated O122 (its own criterion also requires citing M92)
    c = _ctx("〔M92〕订完怎么改", M_RES, SW_OFFERS)
    out = G.direct_fallback(c)
    assert "〔M92〕" in out and "〔O122〕" not in out and G.problem(out, c) is None


def test_answer_gate_uses_caller_fallback_when_template_fails_check(monkeypatch):
    # Red if: after every rewrite fails, the code fallback that check already rejected is sent (not the caller's passing answer)
    monkeypatch.delenv(P.OFF_ENV, raising=False)
    bad = "- 第一条\n- 第二条\n- 第三条\n- 第四条\n- 第五条 坏的"
    out = P.answer_gate(bad, rewrite=lambda _p: "", check=lambda t: "坏" if "坏" in t else None, fallback="库里没核到,先不答。")
    assert "坏" not in out and "库里没核到" in out


# ---------------------------------------------------------------- dev-review round 2 regressions

@pytest.mark.parametrize("line,bad", [
    ("〔M92〕最近 11月6日有人说有效,按这个做不会封号。", True),
    ("〔M92〕最近 11月6日有人说有效,但不能保证报销,有人 6 次只报一次。", False),
])
def test_method_no_risk_claim_caught_but_honest_caveat_passes(line, bad):
    # Red if: "the account will not be closed" on the method line passes; or an honest "reimbursement not guaranteed" is rejected as a guarantee
    assert bool(G.problem(line + f"\n来源:〔M92〕{M92_URL}", _ctx(SW_Q3, M_RES))) is bad


def test_ref_number_in_question_is_not_his_number():
    # Red if: the 396 in "what about O396" counts as a number the user said, passing an unsupported "$396"
    drill = {"routed": "offer", "today": "2026-12-13", "nodes": [], "offers": [O396], "inactive": [], "detail": O396}
    reply = "〔O396〕美版希尔顿运通卡开卡送积分和免费房晚:奖励 $396;没写截止日期,12月10日看到的。"
    assert "$396" in (G.problem(reply, _ctx("O396 怎么办", drill)) or "")


@pytest.mark.parametrize("sep", [",", "\uff0c", "、", "\uff1b"])
def test_step_advice_line_with_extra_claim_still_caught(sep):
    # Red if: after the "follow the steps above" exemption, an appended "the Black Friday deal is still open" passes; or a full-width comma lets the exemption swallow the second half
    reply = f"〔M92〕最近 11月6日有人说有效。\n按上面的步骤做{sep}黑五仍可申请。\n来源:〔M92〕{M92_URL}"
    assert G.problem(reply, _ctx(SW_Q4, M_RES, SW_OFFERS))


def test_not_mentioning_deadline_is_not_a_mismatch():
    # Red if: "no end date mentioned" is taken as "not what you asked" and passes with no active result listed
    assert "一条都没列" in (G.problem("Hilton 这边没有提到截止日期。", _ctx(H_QG, HILTON)) or "")


def test_direct_fallback_prefers_the_offer_he_asked():
    # Red if: asked about O396, last search was something else → the fallback recommends unrelated entries
    drill = {"routed": "offer", "today": "2026-12-13", "nodes": [], "offers": [O396], "inactive": [], "detail": O396}
    c = _ctx("O396 怎么办", drill, HILTON)
    out = G.direct_fallback(c)
    assert "〔O396〕" in out and "〔O128〕" not in out


def test_fallback_answer_gets_no_stray_links(monkeypatch):
    # Red if: after switching to the caller's fallback the old draft's link is appended again
    monkeypatch.delenv(P.OFF_ENV, raising=False)
    bad = "- 第一条 https://x.example/other\n- 第二条\n- 第三条\n- 第四条\n- 第五条 坏的"
    out = P.answer_gate(bad, rewrite=lambda _p: "", check=lambda t: "坏" if "坏" in t else None, fallback="库里没核到,先不答。")
    assert "x.example" not in out


def test_system_bot_keeps_not_a_fault_answer(monkeypatch):
    # Red if: in a system thread asking "is it a fault", the Q&A gate deletes "不是故障" as filler, leaving only "the inspection is over"
    monkeypatch.delenv(P.OFF_ENV, raising=False)
    monkeypatch.setattr(P, "default_rewrite", lambda: (lambda _p: ""))
    from feishu_bot import bot as B
    raw = "结论:不是故障。\n发生了什么:巡检已经结束,数字是旧的。\n要你做什么:不用你做。"
    sysout = B.exit_text(raw, answer=True, system=True)
    assert "不是故障" in sysout and not any(h in sysout for h in HEADS3)
    assert "不是故障" not in B.exit_text(raw, answer=True)            # Elsa Q&A still never mentions "不是故障"


def test_system_recovery_resend_matches_say(monkeypatch, tmp_path):
    # Red if: the system bot's execution receipt keeps "不是故障", but the resend after restart lacks the system flag → different body / dedup key, sent again
    monkeypatch.delenv(P.OFF_ENV, raising=False)
    monkeypatch.setattr(P, "default_rewrite", lambda: (lambda _p: ""))
    from feishu_bot import bot as B
    raw = "结论:不是故障。\n发生了什么:巡检已经结束,数字是旧的。\n要你做什么:不用你做。"
    B.exec_begin(tmp_path, "k", {}, kind="system", pid="u1", mid="om_s", answer=True, system=True)
    B.exec_result(tmp_path, "k", raw, "succeeded")

    class FS:
        sent: list = []

        def reply_text(self, mid, text, key="", in_thread=False):
            self.sent.append(text)
    fs = FS()
    assert B.recover_executions(tmp_path, fs=fs, reg=None, executor=None) == 1
    assert fs.sent == [B.exit_text(raw, answer=True, system=True)] and "不是故障" in fs.sent[0]


@pytest.mark.parametrize("state,say", [("done", "已私信"), ("unsure", "没确认")])
def test_direct_fallback_done_kb_no_contradiction(state, say):
    # Red if: live search judges "the stored entries suffice" yet the fallback first says none of them answers this, contradicting itself
    live = {"state": state, "kb_only": True, "minutes_ago": 3, "leads": 2}
    c = _ctx(H_QG, {**HILTON, "live": live})
    out = G.direct_fallback(c)
    assert G.DIRECT_HEAD not in out and say in out and G.problem(out, c) is None, (out, G.problem(out, c))
