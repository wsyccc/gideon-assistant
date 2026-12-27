# -*- coding: utf-8 -*-
"""Welcome-bonus task / progress of an already opened card.

Replays two messages: Alex asks about the welcome-bonus task of an Amex Hilton Honors Business card already opened; both times the reply was a Hilton
points sale / 20% off / stay bonus list ("现在有 3 个有效 offer", two of them without an end date); the KB had only the US personal card O396
(unverified), no business card, yet no live search. Real DB (test PG, no network) + real executor + fake job start / fake model.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon import plainout
from gideon.core.executor import Executor, Outcome
from gideon.core.store import Receipt, Store
from gideon.deals import catalog as C
from gideon.deals import gate as G
from gideon.deals import kb as K
from gideon.deals import live as L
from gideon.deals import owncard as OC
from gideon.dev import backlogdb as BD

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 13, 21, 0, tzinfo=timezone.utc)          # the day of the question (local afternoon)
D = timedelta(days=1)
Q1 = "Hilton Honors Business 我开了 他现在是什么开卡任务来着？"
Q2 = "我是说我开的 amex 的 信用卡 Hilton business honors 是个 biz 的卡 的开卡奖励"
#: what the model rewrote it to that day (one of the 6 deals.search calls)
QR = "Hilton Honors Business 开卡奖励 消费任务"
PROMO = ("买分", "八折", "入住加赠", "O128", "O397", "O398")
BIZ_URL = "https://www.americanexpress.com/us/credit-cards/card/hilton-honors-business/"

sys.path.insert(0, str(ROOT / "services"))
spec = importlib.util.spec_from_file_location("deals_answer_t", ROOT / "services" / "deals_kb" / "answer.py")
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)


@pytest.fixture
def kb(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return K.KB(c.pg("gideon_rw", name))


class Spawn:
    def __init__(self):
        self.jobs = []

    def __call__(self, job: str) -> None:
        self.jobs.append(job)


def _src(url, at=NOW - 3 * D, kind="web"):
    return {"url": url, "kind": kind, "title": "t", "fetched_at": at.isoformat(), "posted_at": at.isoformat()}


def seed(kb, *, business: bool):
    """The Hilton-related entries: 3 hotel promos (1 with an end date, 2 without) + US personal card O396 (no end date); business = add the
    public business card offer digested by live search (150K + 1 Free Night, $8,000 in 6 months, ends 2027-01-13)."""
    kb.put({"node": "travel/hilton", "merchant": "Hilton", "title": "Hilton 买分加赠 120%", "reward": "120% 奖励", "end_day": "2026-12-31"},
           _src("https://www.hilton.com/en/hilton-honors/points/"), now=NOW - 3 * D)
    kb.put({"node": "travel/hilton", "merchant": "Hilton", "title": "Hilton Sale 希尔顿会员订房八折", "reward": "Save 20%"},
           _src("https://www.hilton.com/en/offers/sale/"), now=NOW - 3 * D)
    kb.put({"node": "travel/hilton", "merchant": "Hilton", "title": "希尔顿 More Points to Play 入住加赠积分", "reward": "up to 3,000 Bonus Points"},
           _src("https://www.hilton.com/en/offers/more-points/"), now=NOW - 3 * D)
    kb.put({"node": "card-bonus/amex", "merchant": "American Express", "title": "美版希尔顿运通卡开卡送积分和免费房晚", "regions": ["US"],
            "reward": "60K Points 和一张 Free Night Reward,另有 10K Points",
            "content": "Hilton Honors American Express® Card 的开卡奖励分两阶段",
            "steps": {"requirement": "在 first 3 months 内刷满 $3K,再于 month 13 刷满 $500。"}},
           _src("email:hotmail-alt:0000000000000a01", kind="email"), now=NOW - 3 * D)
    if business:
        kb.put({"node": "card-bonus/amex", "merchant": "American Express", "regions": ["US"],
                "title": "Hilton Honors American Express Business Card 开卡送积分和免费房晚", "reward": "150,000 Points + 1 Free Night",
                "conditions": "年费 $195", "end_day": "2027-01-13",
                "steps": {"requirement": "开卡 6 个月内消费 $8,000", "time_limit": "开卡后 6 个月"}},
               _src(BIZ_URL, kind="official"), now=NOW - D)


def _exec(monkeypatch, kb, sp, tmp_path):
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(K, "default_kb", lambda: kb)
    monkeypatch.setattr(L, "default_starter", lambda: sp)
    return Executor(CFG.load(ROOT / "config"), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW)


def _ask(ex, q):
    out = ex.execute("deals.search", {"query": q}, principal_kind="cli", principal_id="alex")
    assert out.status == "succeeded", out
    return out.receipt.result


def _clean_answer(res, q):
    ans = res["answer"]
    assert G.problem(ans, G.ctx_of(res, q)) is None, (ans, G.problem(ans, G.ctx_of(res, q)))
    assert not any(h in ans for h in ("结论:", "发生了什么:", "要你做什么:"))
    assert not any(w in ans for w in PROMO), ans
    return ans


# ---------------------------------------------------------------- acceptance ①: replay the two messages

@pytest.mark.parametrize("q", [Q1, Q2])
def test_replay_1213_answers_business_card_threshold_and_progress(q, kb, monkeypatch, tmp_path):
    # Red if (as it happened): answers with the Hilton points sale / 20% off / stay bonus list; no threshold (points / spend / term) of the business card or where to see progress;
    # substitutes the personal card O396 for the business card; starts a live search although a verified business card offer is in the KB
    seed(kb, business=True)
    sp = Spawn()
    res = _ask(_exec(monkeypatch, kb, sp, tmp_path), q)
    ans = _clean_answer(res, q)
    assert res["intent"] == "owncard" and [v["title"][:16] for v in res["offers"]] == ["Hilton Honors Am"]
    assert "150,000 Points" in ans and "$8,000" in ans and "6 个月" in ans and "截止 1月13日" in ans
    assert "进度" in ans and "Amex App" in ans and BIZ_URL in ans
    assert "60K" not in ans and "live" not in res and sp.jobs == []


# ---------------------------------------------------------------- acceptance ②: target card not in the KB → live search

@pytest.mark.parametrize("q", [Q1, Q2])
def test_kb_without_target_card_starts_live_search(q, kb, monkeypatch, tmp_path):
    # Red if (as it happened): the KB has only the personal card O396 (unverified) and hotel promos, taken as answered, no live search; lists promos / doesn't say it is searching / where to see progress
    seed(kb, business=False)
    sp = Spawn()
    res = _ask(_exec(monkeypatch, kb, sp, tmp_path), q)
    assert res["offers"] == [] and res["others_n"] >= 1 and res["live"]["state"] == "started" and len(sp.jobs) == 1
    ans = _clean_answer(res, q)
    assert "库里没收录" in ans and "实时搜" in ans and "进度" in ans and "O396" not in ans


def test_reworded_card_question_also_searches_when_only_promos_match(kb, monkeypatch, tmp_path):
    # Red if: the model rewrites into "Hilton Honors Business 开卡奖励 消费任务" and Hilton, Honors wording in hotel promos / the personal card blocks the live search
    seed(kb, business=False)
    sp = Spawn()
    res = _ask(_exec(monkeypatch, kb, sp, tmp_path), QR)
    assert res["live"]["state"] == "started" and len(sp.jobs) == 1


def test_same_card_reworded_and_original_share_one_job(kb, monkeypatch, tmp_path):
    # Red if: the model first searches the rewritten generic query, then (or code) the original question in the same round, token sets not contained → two jobs, two DMs; other cards still get their own
    seed(kb, business=False)
    sp = Spawn()
    ex = _exec(monkeypatch, kb, sp, tmp_path)
    _ask(ex, QR)
    res = _ask(ex, Q1)
    assert res["live"]["state"] == "running" and len(sp.jobs) == 1
    _ask(ex, "我开了 Amex Cobalt,开卡任务是什么")
    assert len(sp.jobs) == 2


def test_unverified_target_card_still_searches_and_says_not_verified(kb, monkeypatch, tmp_path):
    # Red if: counted as answered when the target card only has entries with no end date (⛔ live search) / the answer doesn't say unverified
    seed(kb, business=False)
    kb.put({"node": "card-bonus/amex", "merchant": "American Express", "title": "Hilton Business 商务卡开卡送 130K 积分",
            "reward": "130K Points"}, _src("https://www.uscardforum.com/t/topic/9", kind="forum"), now=NOW - D)
    sp = Spawn()
    res = _ask(_exec(monkeypatch, kb, sp, tmp_path), Q1)
    assert res["live"]["state"] == "started" and len(sp.jobs) == 1
    ans = _clean_answer(res, Q1)
    assert "没核实" in ans and "没写截止日期" in ans and "130K" in ans


# ---------------------------------------------------------------- acceptance ③: unverified ⛔ called "valid"

def _hilton_list():
    def v(ref, title, status, note, **kw):
        return {"ref": ref, "node": "travel/hilton", "title": title, "merchant": "Hilton", "reward": kw.pop("reward", ""), "status": status,
                "status_note": note, "start_day": None, "end_day": kw.pop("end_day", None), "seen_day": "2026-12-10", "regions": [],
                "conditions": "", "match": True, "sources": [{"url": f"https://example.com/{ref}", "day": "2026-12-10"}]}
    return {"routed": "index", "today": "2026-12-13", "terms": ["honors"], "nodes": [{"node": "travel/hilton", "title": "旅行 › Hilton Honors"}],
            "offers": [v("O128", "Hilton 买分加赠 120%", "active", "截止 12月31日", reward="120% 奖励", end_day="2026-12-31"),
                       v("O398", "希尔顿 More Points to Play", "unverified", "没写截止日期,12月10日看到的"),
                       v("O397", "Hilton Sale 八折", "unverified", "没写截止日期,12月10日看到的")], "inactive": []}


def test_list_answer_does_not_count_unverified_as_valid():
    # Red if (as it happened): "Hilton Honors现在有 3 个与你问的相关的有效 offer" with two that have no end date counted as "valid"
    res = _hilton_list()
    head = G.render(res).splitlines()[0]
    assert "现在有 1 个" in head and "2 个没写截止日期、没核实" in head and "3 个" not in head
    assert G.problem(G.render(res), G.ctx_of(res, "Hilton 现在有什么 offer")) is None
    only_unv = {**res, "offers": res["offers"][1:]}
    head = G.render(only_unv).splitlines()[0]
    assert "没有核实过有效期" in head and "有效 offer" not in head


def test_gate_rejects_model_counting_unverified_as_valid():
    # Red if: the model writes "现在有 3 个有效 offer" itself (two without end date) and it passes
    res = _hilton_list()
    body = "\n".join(G.render(res).splitlines()[1:])
    bad = "结论:Hilton Honors现在有 3 个与你问的相关的有效 offer。\n" + body
    assert "条数" in (G.problem(bad, G.ctx_of(res, "Hilton 现在有什么 offer")) or "")


def test_live_background_prompt_does_not_call_unverified_valid():
    # Red if: the background digest prompt hands the model "N 条有效" counting ones with no end date
    brief = L.kb_brief(_hilton_list())
    assert brief["active_n"] == 1 and brief["unverified_n"] == 2
    t = A.kb_text(brief)
    assert "1 条有效、2 条没写截止日期(没核实)" in t and "3 条有效" not in t


def test_live_prompt_focuses_on_the_card_for_owncard():
    # Red if: asked about an opened card, the background digest doesn't know it is about this card's threshold / progress, writes a generic "best approach now" mixed with promos
    res = {"today": "2026-12-13", "offers": [], "inactive": [], "intent": "owncard",
           "card": {"label": "Hilton Honors Business", "known": True, "progress": OC.PROGRESS_DEFAULT}}
    t = A.kb_text(L.kb_brief(res))
    assert "Hilton Honors Business" in t and "门槛" in t and "进度" in t and "促销" in t
    assert "这次问的是" not in A.kb_text(L.kb_brief(_hilton_list()))


# ---------------------------------------------------------------- intent / card identification

@pytest.mark.parametrize("q,yes", [
    (Q1, True), (Q2, True), ("我上个月批了 Amex Cobalt,开卡要刷多少", True), ("Chase Sapphire 开卡任务进度怎么看", True),
    (QR, False), ("Hilton 现在有什么 offer", False), ("Amex Cobalt 开卡奖励多少", False), ("我开的 Rogers 套餐什么时候到期", False),
])
def test_asks_owncard(q, yes):
    # Red if: "我开了 X 开卡任务" not recognized (taken as looking for offers) / general offer questions, opened non-card services dragged in
    assert OC.asks(q) is yes


def test_business_and_personal_cards_not_confused():
    # Red if: business card question answered with the personal O396; personal with business; a hotel promo (no card mentioned) counted as this card
    cat = C.load()
    personal = {"node": "card-bonus/amex", "title": "美版希尔顿运通卡开卡送积分和免费房晚", "merchant": "American Express"}
    biz = {"node": "card-bonus/amex", "title": "Hilton Honors American Express Business Card 开卡", "merchant": "American Express"}
    promo = {"node": "travel/hilton", "title": "Hilton 买分加赠 120%", "merchant": "Hilton", "conditions": "Hilton Honors 会员"}
    ib, ip = OC.identity(Q1, cat), OC.identity("我开了 Hilton Honors 卡,开卡任务是什么", cat)
    assert [OC.matches(v, ib) for v in (personal, biz, promo)] == [False, True, False]
    assert [OC.matches(v, ip) for v in (personal, biz, promo)] == [True, False, False]
    assert OC.label(Q1, ib) == "Hilton Honors Business"
    assert OC.identity("我开的 amex 开卡任务是什么", cat) == []


def test_unknown_card_asks_which_and_no_search(kb, monkeypatch, tmp_path):
    # Red if: unable to tell which card (only says amex) yet lists all Amex offers / live searches amex
    seed(kb, business=True)
    sp = Spawn()
    res = _ask(_exec(monkeypatch, kb, sp, tmp_path), "我开的 amex 开卡任务是什么")
    assert res["offers"] == [] and "live" not in res and sp.jobs == []
    assert "哪张卡" in res["answer"] and "进度" in res["answer"]


# ---------------------------------------------------------------- exit gate + agent end to end

def _call(res, args):
    return {"capability": G.CAP, "args": json.dumps(args, ensure_ascii=False), "status": "succeeded",
            "result": {"status": "succeeded", "receipt": {"result": res}}}


def test_gate_requires_original_question_and_bans_promos(kb, monkeypatch, tmp_path):
    # Red if: a promo list passes after only the rewritten generic search; hotel promo ids still quotable after searching the original question; passes without saying where to see progress
    seed(kb, business=False)
    ex = _exec(monkeypatch, kb, Spawn(), tmp_path)
    generic, own = _ask(ex, QR), _ask(ex, Q1)
    promo_ref = next(v["ref"] for v in generic["offers"] if "买分" in v["title"])
    promo = f"〔{promo_ref}〕Hilton 买分加赠 120%(120% 奖励):截止 12月31日。\n进度:去 Amex App 看。"
    assert "原话" in G.problem(promo, G.context(Q1, [_call(generic, {"query": QR})]))
    assert G.params_for(Q1) == {"query": Q1}
    c = G.context(Q1, [_call(generic, {"query": QR}), _call(own, {"query": Q1})])
    assert "不是这张卡" in G.problem(promo, c)
    assert "进度" in G.problem("库里没收录 Hilton Honors Business 的开卡奖励,我正在实时搜,搜完私信你。", c)
    assert G.direct_fallback(c) == own["answer"]


class LLM:
    def __init__(self, *turns):
        self.turns, self.seen = list(turns), []

    def chat(self, msgs, tools, **kw):
        self.seen.append(list(msgs))
        return self.turns.pop(0)


class Ex:
    def __init__(self, real):
        self.reg, self.real, self.calls = CFG.load(ROOT / "config"), real, []

    def normalized_hash(self, cid, args):
        return None

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append(dict(args))
        out = self.real.execute(cid, args, principal_kind="cli", principal_id="alex")
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result=out.receipt.result)
        return Outcome("succeeded", cid, "ok", receipt=rec)


def _tc(args):
    return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": G.TOOL, "arguments": json.dumps(args)}}]}


def test_agent_replay_1213_promo_list_replaced_by_card_answer(kb, monkeypatch, tmp_path):
    # end-to-end replay of message 1 (as it happened: model searches the rewritten query, replies a promo list): rejected twice, still unchanged → code searches the original question → this card's answer
    # (not in the KB → live searching + where to see progress), ⛔ the points sale / 20% off list. Red if: the list goes out as is / the fallback is still the promo list
    from gideon.gateway import agent
    seed(kb, business=False)
    sp = Spawn()
    real = _exec(monkeypatch, kb, sp, tmp_path)
    promo = "Hilton Honors现在有 3 个有效 offer:买分加赠 120%、八折、入住加赠。"
    llm = LLM(_tc({"query": QR}), {"content": promo}, {"content": promo}, {"content": promo})
    ex = Ex(real)
    r = agent.handle(Q1, principal_kind="cli", principal_id="alex", message_id="m1", llm=llm, executor=ex, deals_question=Q1)
    assert r.degraded == "deals_gate" and {"query": Q1} in ex.calls
    assert not any(w in r.text for w in PROMO) and "进度" in r.text and "实时搜" in r.text, r.text
    assert len(sp.jobs) == 1
    assert plainout.answer_problem(r.text) is None


# ---------------------------------------------------------------- dev-review round 1

def test_label_keeps_only_card_words():
    # Red if: the label copies the English from the question verbatim and the application number goes into the answer and the cloud digest prompt
    cat = C.load()
    q = "我开了 Hilton Honors Business AX12345678 开卡任务是什么"
    lab = OC.label(q, OC.identity(q, cat))
    assert lab == "Hilton Honors Business" and "AX" not in lab


def test_issuer_and_business_jargon_matter():
    # Red if: a TD Aeroplan card question answered with CIBC's; "商白" (Amex Business Platinum) not recognized as a business card, excluding the right entry titled Business
    cat = C.load()
    td = OC.identity("我开了 TD Aeroplan Visa Infinite,开卡任务是什么", cat)
    cibc = {"node": "card-bonus/cibc", "title": "CIBC Aeroplan Visa Infinite 开卡送 10K", "merchant": "CIBC"}
    tdo = {"node": "card-bonus/td", "title": "TD Aeroplan Visa Infinite 开卡送 10K", "merchant": "TD"}
    assert not OC.matches(cibc, td) and OC.matches(tdo, td)
    abp = OC.identity("我开了商白,开卡任务是什么", cat)
    good = {"node": "card-bonus/amex", "title": "Amex Business Platinum 开卡 150K", "merchant": "American Express"}
    assert abp and OC.business(abp) and OC.matches(good, abp)


def test_gate_ignores_owncard_result_for_another_card_and_ref_questions():
    # Red if: a Hilton Business question accepts an opened-card result of Amex Cobalt; "我开的 O396 开卡任务" still says not checked correctly after drilling down by id
    cobalt = {"intent": "owncard", "today": "2026-12-13", "offers": [], "inactive": [], "others_n": 0,
              "card": {"label": "Amex Cobalt", "known": True, "key": OC.key("我开了 Amex Cobalt 开卡任务", C.load()),
                       "progress": OC.PROGRESS_DEFAULT}}
    c = G.context(Q1, [_call(cobalt, {"query": "我开了 Amex Cobalt 开卡任务"})])
    assert c.owncard is None and c.owncard_missing
    drill = {"routed": "offer", "today": "2026-12-13", "nodes": [], "offers": [], "inactive": [], "detail": None}
    c = G.context("我开的 O396 开卡任务是什么", [_call(drill, {"offer": "O396"})])
    assert not c.owncard_missing and c.searched


def test_plain_count_without_conclusion_label_is_checked():
    # Red if: "现在有 3 个有效 offer" without "结论:" (two without end date) passes
    res = _hilton_list()
    body = "\n".join(G.render(res).splitlines()[1:])
    assert "条数" in (G.problem("Hilton 现在有 3 个有效 offer:\n" + body, G.ctx_of(res, "Hilton 现在有什么 offer")) or "")
    assert G.problem("Hilton 现在有 1 个有效 offer,另外两个没写截止日期:\n" + body, G.ctx_of(res, "Hilton 现在有什么 offer")) is None


def test_upcoming_verified_not_called_unverified_and_conditions_shown():
    # Red if: a verified, not-yet-started one is called "only this unverified one"; the code answer omits annual fee / spend that appear only in conditions
    v = {"ref": "O9", "node": "card-bonus/amex", "title": "Hilton Honors Business 开卡", "merchant": "American Express",
         "reward": "150K", "status": "active", "status_note": "1月5日才开始,截止 1月13日", "start_day": "2027-01-05",
         "end_day": "2027-01-13", "conditions": "年费 $195", "regions": [], "sources": []}
    res = {"intent": "owncard", "today": "2026-12-13", "offers": [v], "inactive": [], "others_n": 0,
           "card": {"label": "Hilton Honors Business", "known": True, "key": "business|hilton", "progress": OC.PROGRESS_DEFAULT}}
    ans = G.render(res)
    assert "没核实" not in ans and "还没到开始日" in ans and "年费 $195" in ans
    assert G.problem(ans, G.ctx_of(res, Q1)) is None


def test_owncard_live_reuses_running_generic_job_with_focus(tmp_path):
    # Red if: the same card first got a job from the rewritten generic query, then the opened-card original question reuses it without handing it "这次问的是"
    cat = C.load()
    st = L.Store(tmp_path / "live")
    biz = {"ref": "O9", "node": "card-bonus/amex", "title": "Hilton Business 商务卡开卡送 130K", "merchant": "American Express",
           "status": "unverified", "reward": "130K"}
    v1 = L.start(QR, {"routed": "index", "today": "2026-12-13", "offers": [biz], "inactive": []}, actor="alex",
                 principal="feishu:x", now=NOW, store=st, spawn=lambda j: None, cat=cat)
    own = OC.narrow({"routed": "category", "today": "2026-12-13", "offers": [biz], "inactive": []}, Q1, cat)
    v2 = L.start(Q1, own, actor="alex", principal="feishu:x", now=NOW, store=st, spawn=lambda j: None, cat=cat)
    assert v2["state"] == "running" and v2["job"] == v1["job"]
    r = st.load(v1["job"])
    assert r["intent"] == "owncard" and r["kb"]["card"] == "Hilton Honors Business"


def test_owncard_unverified_kb_item_does_not_skip_live_search(tmp_path):
    # Red if: asked about an opened card with only no-end-date entries, background validity says yes / enough → answers from the KB only, skips the live search
    from tests import test_deals_answer as TA
    from tests import test_deals_flow as TF
    cat = C.load()
    st = L.Store(tmp_path / "live")
    biz = {"ref": "O9", "node": "card-bonus/amex", "title": "Hilton Business 商务卡开卡送 130K", "merchant": "American Express",
           "status": "unverified", "reward": "130K", "status_note": "没写截止日期,12月12日看到的", "seen_day": "2026-12-12",
           "sources": [{"url": "https://www.uscardforum.com/t/topic/9"}]}
    own = OC.narrow({"routed": "category", "today": "2026-12-13", "offers": [biz], "inactive": []}, Q1, cat)
    job = L.start(Q1, own, actor="alex", principal="feishu:x", now=TF.NOW, store=st, spawn=lambda j: None, cat=cat)["job"]
    net, push = TA.Net({}), TA.Push()
    rn = TF.Runner(judge=lambda p: TF.judged([(1, "yes")], True), answer=TF.kb_answer)
    TF._run(st, job, net, push, rn, TF.FakeMKB([]))
    assert st.load(job)["path"] == "live" and net.urls


def test_worker_rereads_intent_and_kb_before_summarizing():
    # Red if: "这次问的是" handed over only after the job was claimed (reuse), the digest still uses the copy from claim time
    import importlib.util as IU
    sp = IU.spec_from_file_location("deals_live_job_oc", ROOT / "services" / "deals_kb" / "live.py")
    J = IU.module_from_spec(sp)
    sp.loader.exec_module(J)
    rec = {"intent": "", "kb": {"valid": []}}
    J._fresh(rec, {"fresh": lambda: {"intent": "owncard", "kb": {"valid": [], "intent": "owncard"}}})
    assert rec["intent"] == "owncard" and rec["kb"]["intent"] == "owncard"
    J._fresh(rec, {"fresh": lambda: (_ for _ in ()).throw(OSError("坏"))})
    assert rec["intent"] == "owncard"


# ---------------------------------------------------------------- dev-review round 2

def test_card_key_issuer_and_type_only_question():
    # Red if: TD / CIBC Aeroplan cards share a key (gate accepts the other, live search reuses the other card's job); just "Amex Business 卡" counted as identifying a card
    cat = C.load()
    assert OC.key("我开了 TD Aeroplan 卡,开卡任务", cat) != OC.key("我开了 CIBC Aeroplan 卡,开卡任务", cat)
    assert OC.identity("我开了张 Amex Business 卡,开卡任务是什么", cat) == []


def test_cobrand_perk_is_not_a_welcome_offer():
    # Red if: under a travel node "Hilton co-brand cardholders get 20% off" counts as a welcome bonus because of the "卡" character, blocking the live search
    cat = C.load()
    ident = OC.identity("Hilton Honors 卡 开卡奖励多少", cat)
    perk = {"node": "travel/hilton", "title": "Hilton 联名卡持卡人订房八折", "merchant": "Hilton", "status": "active",
            "end_day": "2026-12-31", "conditions": "持卡人"}
    assert ident and not OC.matches(perk, ident)


def test_active_offer_without_terms_still_searches():
    # Red if: an entry for this card with a verified end date but no threshold / time limit counts as answering the task and blocks the live search
    cat = C.load()
    v = {"node": "card-bonus/amex", "title": "Hilton Honors Business 开卡送 150K", "merchant": "American Express", "status": "active",
         "end_day": "2027-01-13"}
    res = {"today": "2026-12-13", "offers": [v]}
    assert OC.need_live(res, Q1, cat)
    assert not OC.need_live({**res, "offers": [{**v, "conditions": "6 个月内消费 $8,000"}]}, Q1, cat)


def test_card_name_only_in_content_still_found(kb, monkeypatch, tmp_path):
    # Red if: the full card name is only in the body, filtered out by the list view without body, and the answer wrongly says not in the KB
    kb.put({"node": "card-bonus/amex", "merchant": "American Express", "title": "运通联名商务卡开卡送 150K 积分", "end_day": "2027-01-13",
            "content": "Hilton Honors American Express Business Card 新户", "conditions": "6 个月内消费 $8,000"},
           _src(BIZ_URL, kind="official"), now=NOW - D)
    res = _ask(_exec(monkeypatch, kb, Spawn(), tmp_path), Q1)
    assert [v["title"] for v in res["offers"]] == ["运通联名商务卡开卡送 150K 积分"] and "live" not in res


def test_progress_must_say_where():
    # Red if: "progress unknown" counts as saying where to see progress
    assert not OC.PROGRESS_RE.search("库里没收录这张卡的开卡奖励,进度未知。")
    assert OC.PROGRESS_RE.search("进度去 Amex App 里看") and OC.PROGRESS_RE.search(OC.PROGRESS_DEFAULT)
    assert all(OC.PROGRESS_RE.search(how) for _w, how in OC.PROGRESS)


def test_coverage_note_does_not_call_unverified_valid():
    # Red if: the DM source summary counts no-end-date ones as "N 条有效"
    import importlib.util as IU
    sp = IU.spec_from_file_location("deals_live_job_oc2", ROOT / "services" / "deals_kb" / "live.py")
    J = IU.module_from_spec(sp)
    sp.loader.exec_module(J)
    assert J.kb_result(L.kb_brief(_hilton_list()))["note"] == "1 条有效、2 条没写截止日期"
    assert J.kb_result({"valid_n": 2, "inactive_n": 1})["note"] == "2 条有效、1 条已失效"


def test_owncard_upgrade_during_judge_still_searches(tmp_path):
    # Red if: while the generic job judges validity, Alex asks the original opened-card question and the job is upgraded; not re-read after judging, answered from the KB on unverified entries
    from tests import test_deals_answer as TA
    from tests import test_deals_flow as TF
    cat = C.load()
    st = L.Store(tmp_path / "live")
    biz = {"ref": "O9", "node": "card-bonus/amex", "title": "Hilton Business 商务卡开卡送 130K", "merchant": "American Express",
           "status": "unverified", "reward": "130K", "status_note": "没写截止日期,12月12日看到的", "seen_day": "2026-12-12",
           "sources": [{"url": "https://www.uscardforum.com/t/topic/9"}]}
    gen = {"routed": "index", "today": "2026-12-13", "offers": [biz], "inactive": []}
    job = L.start(QR, gen, actor="alex", principal="feishu:x", now=TF.NOW, store=st, spawn=lambda j: None, cat=cat)["job"]
    own = OC.narrow({"routed": "category", "today": "2026-12-13", "offers": [biz], "inactive": []}, Q1, cat)

    def judge(p):
        v = L.start(Q1, own, actor="alex", principal="feishu:x", now=TF.NOW, store=st, spawn=lambda j: None, cat=cat)
        assert v["job"] == job
        return TF.judged([(1, "yes")], True)
    net, push = TA.Net({}), TA.Push()
    TF._run(st, job, net, push, TF.Runner(judge=judge, answer=TF.kb_answer), TF.FakeMKB([]))
    assert st.load(job)["intent"] == "owncard" and st.load(job)["path"] == "live" and net.urls


def test_same_card_keys():
    # Red if: same card with and without the issuer named starts two jobs; the gate asked about TD Aeroplan accepts an issuer-less lookup
    assert OC.same_card("business|hilton", "business|card-bonus/amex|hilton")
    assert not OC.same_card("aeroplan|card-bonus/td", "aeroplan|card-bonus/cibc")
    assert not OC.same_card("aeroplan|card-bonus/td", "aeroplan", covers=True)
    assert OC.same_card("aeroplan", "aeroplan|card-bonus/td", covers=True)
    assert not OC.same_card("", "") and not OC.same_card("hilton", "marriott")


def test_gate_needs_the_issuer_the_question_named():
    # Red if: asked TD Aeroplan, the tool only looked up issuer-less Aeroplan (would mix in CIBC's) and the gate accepts it
    cat = C.load()

    def res(q):
        return {"intent": "owncard", "today": "2026-12-13", "offers": [], "inactive": [], "others_n": 0,
                "card": {"label": "Aeroplan", "known": True, "key": OC.key(q, cat), "progress": OC.PROGRESS_DEFAULT}}
    qtd, qall = "我开了 TD Aeroplan 卡,开卡任务", "我开了 Aeroplan 卡,开卡任务"
    assert G.context(qtd, [_call(res(qall), {"query": qall})]).owncard_missing
    assert G.context(qtd, [_call(res(qtd), {"query": qtd})]).owncard is not None
    assert G.context(qall, [_call(res(qtd), {"query": qtd})]).owncard is not None


# ---------------------------------------------------------------- dev-review round 3

def test_unknown_card_answer_passes_gate(kb, monkeypatch, tmp_path):
    # Red if: with the card unidentified, question and query are both empty keys, the gate treats it as not looked up and the fallback reports the KB unavailable
    seed(kb, business=True)
    q = "我开的 amex 开卡任务是什么"
    res = _ask(_exec(monkeypatch, kb, Spawn(), tmp_path), q)
    c = G.context(q, [_call(res, {"query": q})])
    assert c.owncard is res and not c.owncard_missing
    assert G.problem(res["answer"], c) is None


@pytest.mark.parametrize("q, yes", [
    ("我申请了护照,进度怎么查", False),
    ("我刚办了驾照,还差什么", False),
    ("我申请了 Amex Cobalt,进度怎么看", True),
    ("我开了张 Hilton 卡,还差多少", True),
])
def test_asks_needs_card_context(q, yes):
    # Red if: "我申请了护照,进度怎么查" also recognized as an opened-card task question
    assert OC.asks(q) is yes


def test_annual_fee_only_conditions_are_not_terms():
    # Red if: conditions stating only annual fee / end date count as stating a threshold and block the live search
    assert not OC.has_terms({"conditions": "年费 $195,2027-01-13 截止"})
    assert not OC.has_terms({"conditions": "annual fee $195"})
    assert OC.has_terms({"conditions": "6 个月内消费 $8,000;年费 $195"})
    assert OC.has_terms({"steps": {"requirement": {"text": "Spend $8,000 within 6 months"}}})
    assert not OC.has_terms({"steps": {"requirement": {"text": K.NOT_FOUND}}})


def test_brief_does_not_count_upcoming_as_valid():
    # Red if: background context / DM source summary counts not-yet-started ones as valid now
    up = {"ref": "O1", "title": "x", "status": "active", "start_day": "2026-12-20", "end_day": "2027-01-13"}
    now_ = {"ref": "O2", "title": "y", "status": "active", "end_day": "2027-01-13"}
    b = L.kb_brief({"today": "2026-12-13", "offers": [up, now_], "inactive": []})
    assert b["active_n"] == 1 and b["upcoming_n"] == 1
    assert "还没到开始日" in A.kb_text(b) and "1 条有效" in A.kb_text(b)


# ---------------------------------------------------------------- post-commit review round 2 (dev-review 4th pass)

def test_eligibility_wording_is_not_terms():
    # Red if: eligibility notes like "消费须为合资格交易" + end date count as a threshold and block the live search
    assert not OC.has_terms({"conditions": "消费须为合资格交易,截止 2027-01-13"})
    assert OC.has_terms({"conditions": "首 3 个月刷满 $3K"}) and OC.has_terms({"conditions": "消费满 3000 刀"})


def test_narrow_puts_answerable_first_and_drops_content():
    # Red if: a started one with no threshold ranks first, connector drill-down / answer uses it while the live search is skipped for another with a threshold; bodies left in the tool result blow up output
    cat = C.load()
    base = {"node": "card-bonus/amex", "merchant": "American Express", "status": "active", "end_day": "2027-01-13",
            "content": "Hilton Honors American Express Business Card " * 20}
    bare = {**base, "ref": "O1", "title": "Hilton Honors Business 商务卡开卡奖励"}
    full = {**base, "ref": "O2", "title": "Hilton Honors Business 商务卡开卡送 150K", "conditions": "6 个月内消费 $8,000"}
    res = OC.narrow({"routed": "category", "today": "2026-12-13", "offers": [bare, full], "inactive": []}, Q1, cat)
    assert [v["ref"] for v in res["offers"]] == ["O2", "O1"]
    assert not any("content" in v for v in res["offers"])


def test_same_card_reused_across_question_types(tmp_path):
    # Red if: the same card got a job from the generic search (list), then the original "开卡奖励怎么拿" (method) starts another
    cat = C.load()
    st = L.Store(tmp_path / "live")
    gen = {"routed": "index", "today": "2026-12-13", "offers": [], "inactive": []}
    v1 = L.start("Hilton Honors Business 开卡奖励 消费任务", gen, actor="alex", principal="feishu:x", now=NOW, store=st,
                 spawn=lambda j: None, cat=cat)
    q = "我开了 Hilton Honors Business 卡,开卡奖励怎么拿"
    v2 = L.start(q, OC.narrow(dict(gen), q, cat), actor="alex", principal="feishu:x", now=NOW, store=st,
                 spawn=lambda j: None, cat=cat)
    assert v1["job"] == v2["job"] and v2["state"] == "running"


def test_gate_checks_owncard_even_if_not_deals_by_catalog():
    # Red if: the catalog criterion doesn't see a deals question and a vague opened-card reply without any KB lookup passes
    q = "我开了 Amex Cobalt,刷多少"
    c = G.context(q, [])
    c.asked = False
    assert c.owncard_missing and "原话" in (G.problem("应该要刷几千块吧,你去 App 看看。", c) or "")


def test_plain_count_does_not_cross_fullwidth_comma():
    # Red if: "现在有 3 个 offer，只有 1 个有效 offer" read as claiming 3 valid
    m = G.PLAIN_COUNT_RE.search("现在有 3 个 offer，只有 1 个有效 offer")
    assert m and m.group(1) == "1"


def test_coverage_note_mentions_upcoming():
    # Red if: with only not-yet-started ones in the KB, the DM source note is empty
    import importlib.util as IU
    sp = IU.spec_from_file_location("deals_live_job_oc3", ROOT / "services" / "deals_kb" / "live.py")
    J = IU.module_from_spec(sp)
    sp.loader.exec_module(J)
    assert J.kb_result({"valid_n": 1, "active_n": 0, "unverified_n": 0, "upcoming_n": 1, "inactive_n": 0})["note"] == "1 条还没到开始日"
