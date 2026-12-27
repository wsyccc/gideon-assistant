# -*- coding: utf-8 -*-
"""Deals exit gate: offers in Elsa's replies are checked in code - no KB lookup / off-KB ids / several offers per line /
valid ones missing deadline or link /
inactive ones not called expired / dates, links or amounts not from that offer's KB entry -> rejected once, still failing
-> replaced by the code reply; deals questions are not escalated.
Criteria unit tests use hand-built results; end-to-end replays use a real KB in a throwaway PG + real deals.search + a
scripted fake model (no network). Reply texts are Chinese by design."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon import plainout
from gideon.connectors import deals as CD
from gideon.core.executor import Executor
from gideon.core.store import Store
from gideon.deals import gate as G
from gideon.deals import kb as K
from gideon.dev import backlogdb as BD
from gideon.gateway import agent

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 20, 20, 0, tzinfo=timezone.utc)
D = timedelta(days=1)
URL12 = "https://forums.redflagdeals.com/rogers-iphone-1"
URL7 = "https://forums.redflagdeals.com/rogers-bf"
Q = "Rogers 有什么 iPhone offer"


def view(ref, status, **kw):
    v = {"ref": ref, "node": "telecom/rogers", "title": "携号转网送 iPhone 16", "reward": "月供减 $20", "status": status,
         "start_day": None, "end_day": None, "seen_day": "2026-11-18", "first_day": "2026-11-18", "regions": ["CA"],
         "conditions": "2 年合约", "ymmv": False, "match": True, "sources": [{"url": URL12, "day": "2026-11-18"}]}
    v.update(kw)
    v["status_note"] = K.status_note({**v, "last_seen": v["seen_day"] + "T20:00:00+00:00"}, NOW.date())
    return v


A12 = view("O12", "active", end_day="2026-11-30")
U9 = view("O9", "unverified", title="Bell 送 $100 礼卡", reward="$100 礼卡", sources=[{"url": "https://x.example/bell", "day": "2026-11-18"}])
E7 = view("O7", "expired", title="黑五 iPhone 15 半价", reward="半价", end_day="2026-11-15", sources=[{"url": URL7, "day": "2026-11-10"}])
RES = {"routed": "index", "today": "2026-11-20", "terms": ["iphone"], "nodes": [{"node": "telecom/rogers", "title": "电信 › Rogers"}],
       "offers": [A12, U9], "inactive": [E7]}


def ctx(res=RES, question=Q):
    return G.context(question, [{"capability": G.CAP, "status": "succeeded",
                                 "result": {"status": "succeeded", "receipt": {"result": res}}}])


GOOD = ("结论:Rogers 现在有 1 个 iPhone 相关的有效 offer。\n"
        "发生了什么:〔O12〕携号转网送 iPhone 16(月供减 $20):截止 11月30日。\n"
        "〔O7〕黑五 iPhone 15 半价:11月15日已过期,不能用了。\n"
        "要你做什么:想办就说编号,我给你步骤。\n"
        f"细节:〔O12〕{URL12}")


# ---------------------------------------------------------------- criteria

def test_good_reply_passes_and_code_answer_passes_both_gates():
    # Fails if: valid replies are wrongly blocked; or the code-built fallback itself fails the deals gate / plain-language
    # checks (the fallback would be rewritten again)
    c = ctx()
    assert G.problem(GOOD, c) is None
    ans = G.render(RES)
    assert G.problem(ans, c) is None and plainout.problem(ans) is None
    assert "〔O9〕" in ans and "没写截止日期,11月18日看到的" in ans and "已过期" in ans
    for res in ({**RES, "offers": [], "inactive": []}, {**RES, "routed": "none", "offers": [], "inactive": [], "nodes": []},
                {**RES, "offers": []}, {**RES, "offers": [view(f"O{i}", "active", end_day="2026-12-01",
                                                                  sources=[{"url": f"https://x.example/{i}", "day": "2026-11-18"}])
                                                             for i in range(20, 29)]}):
        a = G.render(res)
        assert plainout.problem(a) is None and G.problem(a, ctx(res)) is None, a
    det = {**RES, "detail": {**A12, "steps": {k: {"name": K.STEP_NAMES[k], "text": K.NOT_FOUND, "from": ""} for k in K.STEP_KEYS}}}
    a = G.render(det)
    assert plainout.problem(a) is None and G.problem(a, ctx(det)) is None and "未找到" in a


@pytest.mark.parametrize("label,claim", [
    ("结论:", "黑五那条目前有效。"),
    ("要你做什么：", "黑五那条目前有效。"),
    ("结论:", "黑五那条是 1 个有效 offer。"),
    ("结论:", "Rogers 现在有 1 个有效 offer，黑五那条目前有效。"),
    ("结论:", "Rogers 现在有 1 个有效 offer（黑五那条）。"),
])
def test_gate_unnumbered_validity_in_summary(label, claim):
    # Fails if: summary labels or numbers let an un-cited line call another, expired offer valid.
    active, details = GOOD.splitlines()[1], GOOD.splitlines()[-1]
    c = ctx({**RES, "offers": [A12]})
    bad = G.problem(f"{label}{claim}\n{active}\n{details}", c)
    assert bad and "没带编号" in bad and "有效" in bad, bad


def test_gate_count_summary_uses_current_matching_offers():
    # Fails if: the count exemption trusts any number or search word, counting not-yet-started or unrelated entries as valid now.
    active, details = GOOD.splitlines()[1], GOOD.splitlines()[-1]
    upcoming = {**U9, "start_day": "2026-11-25"}
    c = ctx({**RES, "offers": [A12, upcoming]})
    for count in (2, 99):
        bad = G.problem(f"结论:Rogers 现在有 {count} 个有效 offer。\n{active}\n{details}", c)
        assert bad and "没带编号" in bad, bad

    c = ctx({**RES, "offers": [{**A12, "title": "Rogers Galaxy 套餐", "match": False}]})
    galaxy = "发生了什么:〔O12〕Rogers Galaxy 套餐:截止 11月30日。"
    bad = G.problem(f"结论:Rogers 现在有 1 个跟 iphone 相关的有效 offer。\n{galaxy}\n{details}", c)
    assert bad and "没带编号" in bad, bad


def test_gate_count_summary_uses_latest_lookup():
    # Fails if: an earlier lookup showed the Black Friday offer valid and a later one listed it inactive, yet the old lookup
    # still exempts the conclusion.
    previous = {**RES, "offers": [{**E7, "status": "active"}], "inactive": [], "nodes": [{"title": "黑五"}]}
    current = {**RES, "offers": [A12]}
    c = G.context(Q, [*ctx(previous).calls, *ctx(current).calls])
    previous_head = G.render(previous).splitlines()[0]
    active, details = GOOD.splitlines()[1], GOOD.splitlines()[-1]
    bad = G.problem(f"{previous_head}\n{active}\n{details}", c)
    assert bad and "没带编号" in bad, bad


def test_gate_rendered_count_summary_allows_chinese_comma():
    # Fails if: the verbatim code conclusion passes but replacing the comma before "另有" (also) with a full-width one is blocked.
    answer = G.render(RES)
    localized = answer.replace("offer,另有", "offer，另有", 1)
    assert localized != answer and G.problem(localized, ctx()) is None


def test_gate_rejects_wrong_count_when_all_offers_are_active():
    # Fails if: with no inactive entries, an unverifiable count conclusion still passes.
    active, details = GOOD.splitlines()[1], GOOD.splitlines()[-1]
    c = ctx({**RES, "offers": [A12], "inactive": []})
    assert "有效条数" in (G.problem(f"结论:Rogers 现在有 99 个有效 offer。\n{active}\n{details}", c) or "")


def test_gate_count_summary_survives_drilldown_on_unchanged_offer():
    # Fails if: the latest receipt is only a drill-down with no status change, yet the verified list conclusion is rejected.
    listing = {**RES, "offers": [A12]}
    detail = {**listing, "detail": A12, "inactive": []}
    c = G.context(Q, [*ctx(listing).calls, *ctx(detail).calls])
    assert G.problem(G.render(listing), c) is None


def test_gate_zero_count_with_upcoming_and_expired_offers():
    # Fails if: an exact count of zero is taken as claiming a not-yet-started offer is valid now.
    upcoming = {**A12, "start_day": "2026-11-25"}
    c = ctx({**RES, "offers": [upcoming]})
    reply = f"结论:Rogers 现在有 0 个有效 offer。\n〔O12〕携号转网送 iPhone 16:11月25日开始,截止 11月30日。\n细节:〔O12〕{URL12}"
    assert G.problem(reply, c) is None


def test_gate_count_summary_does_not_assign_match_to_only_first_two_terms():
    # Fails if: the KB only matched the third term, but the code / self-written conclusion attributes it to the first two.
    res = {**RES, "terms": ["pixel", "galaxy", "iphone"], "offers": [A12]}
    answer = G.render(res)
    parts = answer.splitlines()
    assert "pixel、galaxy" not in parts[0] and G.problem(answer, ctx(res)) is None
    wrong = "\n".join(["结论:Rogers 现在有 1 个跟 pixel、galaxy 相关的有效 offer。", *parts[1:]])
    assert G.problem(wrong, ctx(res))


def test_gate_method_count_distinguishes_total_from_display_limit():
    # Fails if: a receipt with only 12 details reports 13 actual entries, and the detail cap is accepted as the total.
    visible = [{"ref": f"M{i}", "lib": "method", "status": "active", "title": "礼品卡玩法"} for i in range(1, 13)]
    res = {"lib": "methods", "where": "礼品卡", "methods": visible, "valid_n": 13, "today": RES["today"]}
    c = ctx(res, "礼品卡有什么玩法")
    answer = G.render(res)
    assert G.problem(answer, c) is None
    body = "\n".join(answer.splitlines()[1:4])
    assert "有效条数" in (G.problem(f"结论:礼品卡现在有 12 个有效的方法。\n{body}", c) or "")


@pytest.mark.parametrize("reply,why", [
    ("Rogers 现在有 iPhone 16 携号转网月供减 $20,截止 11月30日。", "没带知识库编号"),  # off-KB / no id
    ("〔O99〕Rogers 送 iPhone:截止 11月30日。", "不在这次查到"),  # id not in the results
    ("〔O12〕携号转网送 iPhone 16,还有〔O7〕半价:截止 11月30日。", "单独一行"),  # several offers per line
    (f"〔O12〕携号转网送 iPhone 16。\n细节:〔O12〕{URL12}", "要写截止日"),  # valid one missing its deadline
    (f"〔O12〕携号转网送 iPhone 16:截止 12月5日。\n细节:〔O12〕{URL12}", "对不上"),  # invented deadline
    ("〔O7〕黑五 iPhone 15 半价,赶紧去办。", "已失效"),  # expired one recommended as valid
    ("〔O7〕黑五 iPhone 15 半价。", "已过期"),  # inactive one not called expired
    ("〔O7〕黑五 iPhone 15 半价:还没过期。", "已过期"),  # "没过期" (not expired) negation
    ("〔O9〕Bell 送 $100 礼卡。\n细节:〔O9〕https://x.example/bell", "没写截止日期"),  # unverified not stated
    (f"〔O12〕携号转网送 iPhone 16(月供减 $50):截止 11月30日。\n细节:〔O12〕{URL12}", "$50"),  # invented amount
    (f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n细节:〔O12〕https://evil.example/x", "不是它在知识库里的来源链接"),
    (f"〔O12〕携号转网送 iPhone 16:截止 11月30日,详情 https://evil.example/x\n细节:〔O12〕{URL12}", "不是它在知识库里的来源链接"),
    ("〔O12〕携号转网送 iPhone 16:截止 11月30日。", "要带来源链接"),  # valid one missing its source link
    ("我不确定,建议你去 Rogers 官网看看。", "一条都没列"),  # valid ones found but reply says unsure
    (f"Rogers 有优惠。\n细节:〔O12〕{URL12}", "一条都没列"),  # valid one only on the detail line
    ("〔O7〕黑五 iPhone 15 半价:已过期,但现在仍可申请。", "再劝他去办"),  # says expired yet urges applying
    ("〔O7〕黑五 iPhone 15 半价:11月15日已过期。", "一条都没列"),
    (f"〔O12〕携号转网送 iPhone 16,返现 $16:截止 11月30日。\n细节:〔O12〕{URL12}", "$16"),  # model number posing as an amount
    (f"〔O12〕携号转网送 iPhone 16,免费送手机、无需合约:截止 11月30日。\n细节:〔O12〕{URL12}", "原文里没有的说法"),  # invented content
    (f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O7〕黑五 iPhone 15 半价:11月15日已过期。\n它现在仍可申请。\n"
     f"细节:〔O12〕{URL12}", "劝办"),  # mixed reply: another line urges an inactive one
    (f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\nRogers 还免费送耳机。\n〔O9〕Bell 送 $100 礼卡:没写截止日期,11月18日看到的。\n"
     f"细节:〔O12〕{URL12} 〔O9〕https://x.example/bell", "没带知识库编号"),  # no id, no amount - still invented
    ("〔O7〕黑五 iPhone 15 半价:11月15日已过期。", "一条都没列"),  # only mentions the expired one, omits the valid one
    (f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\nBell 那边也送 $200 礼卡。\n细节:〔O12〕{URL12}", "$200"),  # smuggles an off-KB offer
    (f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O9〕Bell 送 $100 礼卡:没写截止日期,11月18日看到的。\n另外 Telus 送 $300。\n"
     f"细节:〔O12〕{URL12} 〔O9〕https://x.example/bell", "没带知识库编号"),
])
def test_bad_replies_are_caught(reply, why):
    # Fails if: the matching criterion is deleted / inverted - expired / invented / off-KB offers reach the owner as is
    p = G.problem(reply, ctx())
    assert p and why in p, p


def test_not_searched_and_not_deals():
    # Fails if: deals questions pass without a KB lookup; or family questions are pulled into the deals gate
    c = G.context(Q, [])
    assert c.applies and G.problem("Rogers 现在送 iPhone。", c) == G.NOT_SEARCHED
    home = G.context("明天几点接 Mia", [])
    assert not home.applies and G.problem("下午 3 点,截止 11月30日 $20", home) is None
    assert G.context(None, [{"capability": G.CAP, "status": "failed", "result": {"status": "failed"}}]).applies
    # the "cannot search the KB" line is a chat reply, checked in the Q&A format (never the three-part one)
    assert G.fallback(c) == G.FAIL_TEXT and plainout.answer_problem(G.FAIL_TEXT) is None and "结论" not in G.FAIL_TEXT


# ---------------------------------------------------------------- agent end to end (real KB + real deals.search)

class LLM:
    def __init__(self, *turns):
        self.turns, self.seen = list(turns), []

    def chat(self, msgs, tools, **kw):
        self.seen.append((list(msgs), [t["function"]["name"] for t in tools]))
        last = msgs[-1] if msgs else {}
        if last.get("role") == "tool" and '"read_card_first"' in str(last.get("content")):
            prev = next(m for m in reversed(msgs) if m.get("role") == "assistant" and m.get("tool_calls"))
            return {"content": "", "tool_calls": prev["tool_calls"]}
        return self.turns.pop(0)


def call(args):
    return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": G.TOOL, "arguments": json.dumps(args)}}]}


@pytest.fixture
def live(pgdb, tmp_path, monkeypatch):
    """Real KB in a throwaway PG: one entry past its deadline (valid when ingested), one valid; the scheduled scan has run.
    The executor is real; deals.search reads this DB."""
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    kb = K.KB(c.pg("gideon_rw", name))
    old = kb.put({"node": "telecom/rogers", "merchant": "Rogers", "title": "黑五 iPhone 15 半价", "reward": "半价", "end_day": "2026-11-15"},
                 {"url": URL7, "kind": "forum", "posted_at": (NOW - 12 * D).isoformat()}, now=NOW - 12 * D)["offer"]
    good = kb.put({"node": "telecom/rogers", "merchant": "Rogers", "title": "携号转网送 iPhone 16", "reward": "月供减 $20",
                   "end_day": "2026-11-30"}, {"url": URL12, "kind": "forum", "posted_at": (NOW - 2 * D).isoformat()}, now=NOW - D)["offer"]
    kb.sweep(now=NOW)
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(K, "default_kb", lambda: kb)
    ex = Executor(CFG.load(ROOT / "config"), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW)
    return ex, K.ref(old), K.ref(good)


def ask(ex, llm, q=Q):
    return agent.handle(q, principal_kind="cli", principal_id="alex", message_id="m1", llm=llm, executor=ex,
                        now=NOW.astimezone(), deals_question=q)


def test_replay_expired_offer_never_given_as_valid(live):
    # Acceptance replay: Elsa keeps recommending the expired entry as valid -> rejected RETRIES times -> still wrong ->
    # replaced by the code reply: the expired one is never given as valid, the valid one carries deadline + link
    # The fallback is never the whole offer list / three-part format: it says nothing in the KB was verified to answer
    # directly, plus the most relevant entry
    ex, old, good = live
    bad = f"结论:Rogers 有两个 iPhone offer。\n发生了什么:〔{old}〕黑五 iPhone 15 半价,赶紧办。\n要你做什么:去门店。"
    llm = LLM(call({"query": "Rogers iPhone"}), *[{"content": bad}] * (G.RETRIES + 1))
    r = ask(ex, llm)
    assert "没过撸毛知识库出口核对" in str(llm.seen[2][0][-1]["content"])  # rejected
    assert len(llm.seen) == G.RETRIES + 2
    assert r.degraded == "deals_gate" and not r.unsure
    assert all("已过期" in ln for ln in r.text.splitlines() if f"〔{old}〕" in ln) and "赶紧办" not in r.text
    good_line = next(ln for ln in r.text.splitlines() if f"〔{good}〕" in ln and not ln.startswith(("细节", "来源")))
    assert "截止 11月30日" in good_line and URL12 in r.text and URL7 not in r.text
    assert not any(h in r.text for h in ("结论:", "发生了什么:", "要你做什么:"))
    assert r.deals and r.deals["check"](r.text) is None and r.deals["check"](bad)


def test_model_copying_answer_passes_first_time(live):
    # Fails if: copying deals.search's answer verbatim is rejected (an extra round / replaced)
    ex, old, good = live
    res = ex.execute(G.CAP, {"query": "Rogers iPhone"}, principal_kind="cli", principal_id="alex").receipt.result
    llm = LLM(call({"query": "Rogers iPhone"}), {"content": res["answer"]})
    r = ask(ex, llm)
    assert r.text == res["answer"] and r.degraded == "" and len(llm.seen) == 2


def test_never_searching_gets_code_searched_answer(live):
    # Fails if: a model that never queries the KB and answers offers from memory is sent as is; or "not sure" is escalated
    # to the cloud (which has no KB)
    ex, old, good = live
    guess = "Rogers 现在 iPhone 16 携号转网月供减 $40,截止 12月31日。"
    llm = LLM({"content": guess}, *[{"content": "我不确定,建议去官网看看"}] * G.RETRIES)
    r = ask(ex, llm)
    assert G.TOOL in str(llm.seen[1][1]) and "deals__search" in str(llm.seen[1][0][-1]["content"])
    assert r.degraded == "deals_gate" and not r.unsure and "$40" not in r.text and f"〔{good}〕" in r.text
    assert [c for c in r.calls if c.get("by") == "deals_gate"]


def test_non_deals_question_untouched(live):
    # Fails if: family questions are taken over by the deals gate
    ex, _, _ = live
    r = ask(ex, LLM({"content": "明天下午 3 点接 Mia。"}), q="明天几点接 Mia")
    assert r.text == "明天下午 3 点接 Mia。" and r.deals is None


def test_inactive_only_answer_must_not_push_and_detail_says_dont():
    # Fails if: with only inactive entries, a later line still urges applying; the code drill-down for an inactive entry
    # still says "follow the steps above"
    res = {**RES, "offers": []}
    assert "劝他去办" in G.problem("〔O7〕黑五 iPhone 15 半价:11月15日已过期。\n现在仍可申请,赶紧。", ctx(res))
    det = {**res, "detail": {**E7, "steps": {k: {"name": K.STEP_NAMES[k], "text": "门店办理", "from": ""} for k in K.STEP_KEYS}}}
    a = G.render(det)
    assert "按上面的步骤办" not in a and "不能办" in a and G.problem(a, ctx(det)) is None and plainout.problem(a) is None


def test_followups_and_broken_catalog_still_gated(monkeypatch):
    # Fails if: "O12 怎么申请" (how to apply for O12) / follow-ups in a thread that cited [O<n>] aren't deals questions (with Qwen down, the cloud
    # would invent); a broken catalog lets them through
    assert G.is_deals("O12 怎么申请") and G.params_for("O12 怎么申请") == {"offer": "O12"}
    assert G.is_deals("那个怎么申请", thread="Gideon: ①〔O12〕携号转网送 iPhone 16:截止 11月30日")
    assert not G.is_deals("那个怎么申请", thread="Gideon: 明天下午 3 点接")
    from gideon.deals import catalog as C

    def broken(*a, **k):
        raise C.CatalogError("坏了")
    monkeypatch.setattr(C, "load", broken)
    assert G.is_deals("最近有什么撸毛 offer") and not G.is_deals("明天几点接 Mia")


def test_followup_in_deals_thread_is_gated(live):
    # Fails if: the agent doesn't pass thread context to the deals gate -> follow-ups like "那个怎么申请" (how to apply for that one) with steps invented
    # from memory are sent as is
    ex, old, good = live
    ctx_text = f"话题上下文:\nGideon: ①〔{good}〕携号转网送 iPhone 16:截止 11月30日。\nAlex 的最新一句:那个怎么申请"
    guess = "去门店说要转网,送你 $500 礼卡。"
    r = agent.handle(ctx_text, principal_kind="cli", principal_id="alex", message_id="m2", llm=LLM(*[{"content": guess}] * (G.RETRIES + 1)),
                     executor=ex, now=NOW.astimezone(), deals_question="那个怎么申请")
    assert r.deals is not None and r.degraded == "deals_gate" and "$500" not in r.text


def test_end_date_year_and_followup_targeting():
    # Fails if: deadlines compare only month/day (start 2026-11-30 posing as end 2027-11-30); switching topics in the same
    # thread is pulled into the deals gate; the follow-up lookup loses the id
    v = view("O12", "active", start_day="2026-11-30", end_day="2027-11-30")
    c = ctx({**RES, "offers": [v], "inactive": []})
    assert "2027" in G.problem(f"〔O12〕携号转网送 iPhone 16:截止 2026-11-30。\n细节:〔O12〕{URL12}", c)
    assert "2027" in G.problem(f"〔O12〕携号转网送 iPhone 16:2026年11月30日到期。\n细节:〔O12〕{URL12}", c)
    # start 2026-11-30 is after today (11-20): the line must also give the start date
    assert G.problem(f"〔O12〕携号转网送 iPhone 16:2026年11月30日开始,截止 2027年11月30日。\n细节:〔O12〕{URL12}", c) is None
    w = view("O12", "active", start_day="2026-11-25", end_day="2026-11-30")
    cw = ctx({**RES, "offers": [w], "inactive": []})
    assert G.problem(f"〔O12〕携号转网送 iPhone 16:截止 11月25日(11月30日开始)。\n细节:〔O12〕{URL12}", cw)
    assert G.problem(f"〔O12〕携号转网送 iPhone 16:11月25日开始,截止 11月30日。\n细节:〔O12〕{URL12}", cw) is None
    th = "Gideon: ①〔O12〕携号转网送 iPhone 16:截止 11月30日\n②〔O9〕Bell 送 $100 礼卡"
    assert not G.is_deals("明天几点接 Mia", thread=th) and G.is_deals("第二个怎么申请", thread=th)
    assert G.params_for("第二个怎么申请", th) == {"offer": "O9"} and G.params_for("②的链接", th) == {"offer": "O9"}
    assert G.params_for("那个怎么申请", "Gideon: ①〔O12〕携号转网送 iPhone 16") == {"offer": "O12"}
    assert G.params_for("那个怎么申请", th) == {"query": "那个怎么申请"}  # two cited and no ordinal given: don't guess


def test_gate_keeps_mail_unread_for_bot(live):
    # Fails if: an early deals-gate return drops mail_unread -> an offer-amount question about mail is answered without
    # reading the original email
    ex, old, good = live
    res = ex.execute(G.CAP, {"query": "Rogers iPhone"}, principal_kind="cli", principal_id="alex").receipt.result

    class Same(LLM):
        def chat(self, msgs, tools, **kw):
            return super().chat(msgs, tools, **kw) if self.turns else {"content": res["answer"]}
    q = "这封邮件说的 Rogers iPhone offer 多少钱"
    r = agent.handle(q, principal_kind="cli", principal_id="alex", message_id="m3", llm=Same(call({"query": "Rogers iPhone"})),
                     executor=ex, now=NOW.astimezone(), deals_question=q, exhaust={"question": q, "mail": True, "pre": ()})
    assert r.deals is not None and r.mail_unread


# ---------------------------------------------------------------- exit-gate follow-ups (code review round 3)

INACTIVE_ONLY = {**RES, "offers": []}  # only expired O7 left in the KB
EMPTY = {**RES, "offers": [], "inactive": []}


@pytest.mark.parametrize("res,reply,why", [
    # (1) only expired entries in the KB: an un-cited "still open / apply on the official site" with no amount / date / offer
    # word is still saying the expired one is doable
    (INACTIVE_ONLY, "该活动仍可申请,去官网办理。", "劝他去办"),
    (INACTIVE_ONLY, "结论:该活动仍可申请。\n要你做什么:去官网办理。", "劝他去办"),
    (INACTIVE_ONLY, "这个活动去官网办理就行。", "劝他去办"),
    (INACTIVE_ONLY, "Rogers 那个 iPhone 活动可以的,放心。", "都已过期"),  # no urging word, but no mention of expiry either
    (EMPTY, "该活动仍可申请,去官网办理。", "劝他去办"),  # nothing in the KB: "still doable" is not allowed either
    (EMPTY, "Amex 那个新户活动可以的,放心。", "没有收录"),  # empty KB, never mentions "not recorded"
    # an inactive line with an expiry word that also says restored-valid (recommendation word list incomplete)
    (RES, f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O7〕黑五 iPhone 15 半价:已过期,现已恢复有效。\n细节:〔O12〕{URL12}", "已失效"),
    (INACTIVE_ONLY, "〔O7〕黑五 iPhone 15 半价:11月15日已过期,现在恢复上线了。", "已失效"),
    # old step text said "可以申请" (can apply): only source text in code label slots ("怎么申请:…" = how to apply)
    # isn't urging; never delete source
    # text from the whole line
    ({**INACTIVE_ONLY, "inactive": [{**E7, "steps": {"apply": {"name": "怎么申请", "text": "可以申请", "from": ""}}}]},
     "〔O7〕黑五 iPhone 15 半价:11月15日已过期,但现在可以申请。", "已失效"),
    (EMPTY, "这是个没有名额限制的活动,放心。", "没有收录"),  # "没有……活动" (event with no ...) isn't saying "not recorded"
    (EMPTY, "没找到截止日期,Amex 新户奖励有的。", "没有收录"),  # "没找到" (not found) not about offers
    # round 2: citing only the valid one while the next line says an inactive entry in the result "still works"; double negation
    (RES, f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n黑五那条仍可用。\n细节:〔O12〕{URL12}", "劝办"),
    (RES, f"结论:黑五那条仍然有效。\n〔O12〕携号转网送 iPhone 16:截止 11月30日。\n细节:〔O12〕{URL12}", "劝办"),
    (INACTIVE_ONLY, "〔O7〕黑五 iPhone 15 半价:11月15日已过期,但并不是不可以用。", "已失效"),
    (EMPTY, "这个活动没有有效期限制,放心。", "没有收录"),  # "没有有效期" (no expiry) isn't saying nothing is valid
    (INACTIVE_ONLY, "〔O7〕黑五 iPhone 15 半价:11月15日已过期,但又可以办了。", "已失效"),
    (INACTIVE_ONLY, "〔O7〕黑五 iPhone 15 半价:11月15日已过期,不管怎样仍可申请。", "已失效"),
    # (2) the "细节" (details) line is checked too for amounts / unsourced claims / urging
    (RES, f"{GOOD}\n细节:〔O12〕额外返现 $500 {URL12}", "$500"),
    (RES, GOOD.replace(f"细节:〔O12〕{URL12}", f"细节:〔O12〕{URL12} 额外赠送 $999"), "$999"),
    (RES, GOOD.replace(f"细节:〔O12〕{URL12}", f"细节:额外返现 $500 〔O12〕{URL12}"), "细节"),
    (RES, GOOD.replace(f"细节:〔O12〕{URL12}", f"细节:〔O12〕{URL12} 〔O7〕已过期但现在可以申请 {URL7}"), "劝办"),
    (RES, GOOD.replace(f"细节:〔O12〕{URL12}", f"细节:〔O12〕免押金免年费加送耳机 {URL12}"), "原文里没有的说法"),
    (RES, GOOD.replace(f"细节:〔O12〕{URL12}", f"细节:〔O12〕免年费 {URL12}"), "原文里没有的说法"),  # zero tolerance on the detail line
    (INACTIVE_ONLY, "〔O7〕黑五 iPhone 15 半价:11月15日已过期。\n细节:现在还有效", "细节"),  # connectors only before the id: still not allowed
    (RES, GOOD.replace(f"细节:〔O12〕{URL12}", f"细节:12/25 〔O12〕{URL12}"), "细节"),  # date before the id
    ({**RES, "offers": [view("O12", "active", end_day="2026-11-30", reward="返 $5k USD 500 个名额")], "inactive": []},
     f"〔O12〕携号转网送 iPhone 16(返 $500 USD):截止 11月30日。\n细节:〔O12〕{URL12}", "$500"),  # USD after k isn't a prefix either
    ({**RES, "offers": [view("O12", "active", end_day="2026-11-30", reward="返 $100 USD", conditions="500 个名额")], "inactive": []},
     f"〔O12〕携号转网送 iPhone 16(返 $500 USD):截止 11月30日。\n细节:〔O12〕{URL12}", "$500"),  # USD isn't the next field's currency
    ({**RES, "offers": [view("O12", "active", end_day="2026-11-30", reward="返 100 美元或等值 USD", conditions="500 个名额")],
      "inactive": []}, f"〔O12〕携号转网送 iPhone 16(返 500 USD):截止 11月30日。\n细节:〔O12〕{URL12}", "500 USD"),  # break between fields
    # (3) amounts compare units: KB "$20" written as "20%" / "20 points"; KB "100 points" / "100 USD" written as "$100" / "100 CAD"
    (RES, f"〔O12〕携号转网送 iPhone 16(月供减 20%):截止 11月30日。\n细节:〔O12〕{URL12}", "20%"),
    (RES, f"〔O12〕携号转网送 iPhone 16(月供减 20 积分):截止 11月30日。\n细节:〔O12〕{URL12}", "20 积分"),
    ({**RES, "offers": [view("O12", "active", end_day="2026-11-30", reward="奖励 100 积分")], "inactive": []},
     f"〔O12〕携号转网送 iPhone 16(奖励 $100):截止 11月30日。\n细节:〔O12〕{URL12}", "$100"),
    ({**RES, "offers": [view("O12", "active", end_day="2026-11-30", reward="返 100 USD")], "inactive": []},
     f"〔O12〕携号转网送 iPhone 16(返 100 加元):截止 11月30日。\n细节:〔O12〕{URL12}", "100 加元"),
    ({**RES, "offers": [view("O12", "active", end_day="2026-11-30", reward="返 $150 USD")], "inactive": []},
     f"〔O12〕携号转网送 iPhone 16(返 150 加元):截止 11月30日。\n细节:〔O12〕{URL12}", "150 加元"),  # currency following "$150 USD"
    # the unverified line's date must be the day it was seen (today doesn't count); the date right before "看到" (seen) must be it too
    (RES, f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O9〕Bell 送 $100 礼卡:没写截止日期,11月20日看到的。\n"
          f"细节:〔O12〕{URL12} 〔O9〕https://x.example/bell", "11月18日"),
    (RES, f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O9〕Bell 送 $100 礼卡:没写截止日期,最近一次 11月20日。\n"
          f"细节:〔O12〕{URL12} 〔O9〕https://x.example/bell", "11月18日"),
    (RES, f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O9〕Bell 送 $100 礼卡:11月18日发帖,没写截止日期,11月20日看到的。\n"
          f"细节:〔O12〕{URL12} 〔O9〕https://x.example/bell", "11月18日"),
    (RES, f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O9〕Bell 送 $100 礼卡:11月18日发帖,没写截止日期,看到日期是11月20日。\n"
          f"细节:〔O12〕{URL12} 〔O9〕https://x.example/bell", "11月18日"),  # date after "看到" (seen)
    (RES, f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O9〕Bell 送 $100 礼卡:11月18日发帖,没写截止日期。\n"
          f"细节:〔O12〕{URL12} 〔O9〕https://x.example/bell", "11月18日"),  # doesn't say which day it was seen
    (RES, f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O9〕Bell 送 $100 礼卡:没写截止日期,有人看到过。\n"
          f"细节:〔O12〕{URL12} 〔O9〕https://x.example/bell", "11月18日"),  # says seen but no date
    # valid ones listed, but an un-cited line urges an unlisted inactive entry
    (RES, f"〔O12〕携号转网送 iPhone 16:截止 11月30日。\n〔O9〕Bell 送 $100 礼卡:没写截止日期,11月18日看到的。\n黑五半价那个也仍可申请。\n"
          f"细节:〔O12〕{URL12} 〔O9〕https://x.example/bell", "劝办"),
])
def test_gate_leftovers_caught(res, reply, why):
    # Fails if: with only expired entries, un-cited urging / not mentioning expiry passes; restored-valid phrasing on
    # inactive lines is missed; the "细节" (details) line skips amount / content / urging checks;
    # amounts compare values but not units; the unverified line writing today counts as the seen day
    p = G.problem(reply, ctx(res))
    assert p and why in p, p


@pytest.mark.parametrize("slot", ["offer", "details"])
@pytest.mark.parametrize(("conditions", "claim"), [
    ("2 年合约", "不需要合约"),
    ("收年费,提供免息分期", "免年费"),
    ("仅首年免年费,次年收年费", "免年费"),
    ("无需合约", "需要合约"),
    ("2 年合约", "1 年合约"),
    ("收年费", "不收 年 费"),
    ("需签合约，期限两年", "需签合约，期限一年"),
    ("必须签约两年", "无需签约"),
    ("仅首年，免年费", "免年费"),
    ("无需预付押金、缴纳年费", "缴纳年费"),
    ("如果是新户，免年费", "免年费"),
    ("需签合约。期限两年", "需签合约。期限一年"),
    ("必须绑约两年", "不用绑约"),
])
def test_gate_checks_contract_and_annual_fee_clauses(slot, conditions, claim):
    # Fails if: borrowing evidence from connectors, other clauses or identical characters lets a rewrite that changes a
    # clause's direction, term or scope pass.
    offer = {**A12, "conditions": conditions}
    res = {**RES, "offers": [offer], "inactive": []}
    answer = G.render(res)
    if slot == "offer":
        answer = answer.replace(":截止", f",{claim},截止")
    else:
        answer = answer.replace(URL12, f"{claim} {URL12}")
    reason = G.problem(answer, ctx(res))
    assert reason and "原文里没有的说法" in reason


def test_gate_preserves_quoted_terms_and_code_answers():
    # Fails if: source clauses, code-list titles and rewards, or drill-down steps are treated as unsourced rewrites.
    offer = {**A12, "title": "Rogers 两年合约套餐", "reward": "仅首年免年费",
             "conditions": "2 年合约,次年收年费"}
    res = {**RES, "offers": [offer], "inactive": []}
    answer = G.render(res)
    assert G.problem(answer, ctx(res)) is None
    quoted = (f"〔O12〕Rogers 两年合约套餐，2年合约，次年收年费，截止 11月30日。\n"
              f"细节:〔O12〕仅首年免年费 {URL12}")
    assert G.problem(quoted, ctx(res)) is None
    for detail in (offer, {**offer, "status": "expired", "status_note": "已过期"}):
        drill = {**res, "offers": [], "detail": {**detail, "steps": {"requirement": "2 年合约,次年收年费"}}}
        assert G.problem(G.render(drill), ctx(drill)) is None


@pytest.mark.parametrize(("title", "rest"), [
    (A12["title"], "，2 年合约，截止 11月30日"),
    ("Rogers 两年合约套餐", ":截止 11月30日"),
    ("Rogers 两年合约套餐", "(月供减 $20):截止 11月30日"),
    (A12["title"], "，需签合约，期限两年，截止 11月30日"),
])
def test_gate_accepts_terms_with_offer_line_punctuation(title, rest):
    # Fails if: a trailing model number in the title, a deadline suffix or a verbatim term causes real clauses to be rejected.
    offer = {**A12, "title": title, "conditions": "2 年合约。需签合约，期限两年"}
    res = {**RES, "offers": [offer], "inactive": []}
    assert G.problem(f"〔O12〕{title}{rest}。\n细节:〔O12〕{URL12}", ctx(res)) is None


def test_gate_requires_offer_ref_for_terms_in_multi_offer_summary():
    # Fails if: after listing two offers, an un-cited conclusion can invert both offers' clauses.
    res = {**RES, "offers": [A12, U9], "inactive": []}
    answer = G.render(res)
    reply = answer.replace(answer.splitlines()[0], "结论:两项都无需合约。")
    reason = G.problem(reply, ctx(res))
    assert reason and "没带知识库编号" in reason


def test_gate_rejects_unsupported_terms_after_empty_search():
    # Fails if: an empty result says "not recorded" once and then invents clauses that still pass.
    reason = G.problem("结论:知识库里没有收录这类 offer，但无需合约。", ctx(EMPTY))
    assert reason and "没带知识库编号" in reason


@pytest.mark.parametrize("res,reply", [
    (RES, GOOD),
    (RES, GOOD.replace("(月供减 $20)", "(月供减 20 刀)")),  # $ and "刀" (bucks) are the same currency
    (RES, GOOD.replace("细节:", "细节:来源 ")),
    (RES, GOOD.replace(f"细节:〔O12〕{URL12}", f"细节:〔O12〕{URL12} 〔O7〕已过期,原帖 {URL7}")),
    (INACTIVE_ONLY, "结论:Rogers 现在没有有效的 iPhone offer,知识库里那条已过期。\n要你做什么:不用你做,有新的我再告诉你。"),
    (INACTIVE_ONLY, "〔O7〕黑五 iPhone 15 半价:11月15日已过期,已经不能办了。"),
    (INACTIVE_ONLY, "〔O7〕黑五 iPhone 15 半价:11月15日已过期,不再有效。"),
    (EMPTY, "结论:知识库里没有收录 Rogers 的 iPhone offer。\n要你做什么:可以直接说商家或类别再问。"),
    (INACTIVE_ONLY, "〔O7〕黑五 iPhone 15 半价:11月15日已过期,已经恢复原价。"),  # "恢复原价" (back to full price) is a faithful statement
])
def test_gate_leftovers_honest_replies_pass(res, reply):
    # Fails if: the new criteria block honest replies (negated "不能办" / "没有有效的" = can't apply / none valid, the same currency written differently,
    # "来源" (source) / expired-post wording on the "细节" (details) line)
    assert G.problem(reply, ctx(res)) is None


def test_stray_search_on_family_question_not_forced_to_say_not_collected():
    # Fails if: "must say not recorded" ignores whether the question is a deals question -> family questions where the model
    # called deals.search get replaced by a KB reply
    assert G.problem("明天下午 3 点接 Mia。", ctx(EMPTY, question="明天几点接 Mia")) is None
    assert G.problem("明天还可以用地下停车位。", ctx(EMPTY, question="明天几点接 Mia")) is None  # urging checks likewise only apply to deals questions
    for reply in ("明天还可以用地下停车位。", "明天下午 3 点。"):  # same when only inactive entries were found
        assert G.problem(reply, ctx(INACTIVE_ONLY, question="明天几点接 Mia")) is None, reply
    assert "没有收录" in G.problem("明天下午 3 点。", ctx(EMPTY))


def test_code_answers_still_pass_with_units_steps_and_inactive_only():
    # Fails if: the code reply is blocked by the new criteria (points / percentage / USD rewards, "去官网申请" (apply on the official site) in inactive
    # step text, only inactive / empty results);
    # a long reward truncated "$1000" into "$100…" (the code reply would fail its own amount check)
    steps = {k: {"name": K.STEP_NAMES[k], "text": "去官网申请,可以申请两次,有效期 90 天", "from": ""} for k in K.STEP_KEYS}
    offers = [view("O21", "active", end_day="2026-12-01", title="Amex Cobalt 开卡", reward="首年 60,000 积分",
                   sources=[{"url": "https://x.example/21", "day": "2026-11-18"}]),
              view("O22", "active", end_day="2026-12-01", title="Rakuten 返现", reward="5% 返现",
                   sources=[{"url": "https://x.example/22", "day": "2026-11-18"}]),
              view("O23", "unverified", title="Chase 开户", reward="返 $300 USD", sources=[{"url": "https://x.example/23", "day": "2026-11-18"}]),
              view("O24", "active", end_day="2026-12-01", title="Rogers 套餐", reward="月供减 $20,共 24 个月,另送 $1000 礼卡",
                   sources=[{"url": "https://x.example/24", "day": "2026-11-18"}]),
              view("O25", "active", end_day="2026-12-01", title="Aeroplan 积分", reward="一二三四五六七八九十一二三四五六七八九 $20 万积分",
                   sources=[{"url": "https://x.example/25", "day": "2026-11-18"}])]  # cut before "万" (10k)
    c = G._clean(offers[4]["reward"], 24)
    assert all(any(x == fx and u & fu for _, fx, fu in G.money(offers[4]["reward"])) for _, x, u in G.money(c)), c
    for res in ({**RES, "offers": offers}, INACTIVE_ONLY, EMPTY, {**RES, "routed": "none", "offers": [], "inactive": [], "nodes": []},
                {**INACTIVE_ONLY, "detail": {**E7, "steps": steps}}, {**RES, "detail": {**offers[0], "steps": steps}},
                {**RES, "detail": {**offers[3], "steps": steps}},
                {**RES, "offers": [], "inactive": [view("O30", "stale", title="Fido 送 $50", reward="$50"),
                                                   view("O31", "superseded", title="Fido 送 $40", reward="$40")]}):
        a = G.render(res)
        assert G.problem(a, ctx(res)) is None and plainout.problem(a) is None, a


@pytest.mark.parametrize("key,saved,line,old,new", [
    ("apply", "可以申请", 4, None, "要你做什么:怎么申请:可以申请"),
    ("apply", "去官网", 1, "怎么申请:去官网;", "怎么申请:去官网申请;"),
    ("link", "去官网", 1, "推荐码:去官网", "推荐码:去官网申请"),
    ("requirement", "可以申请", 2, None, "发生了什么:要满足的条件:可以申请;时限:未找到"),
    ("time_limit", "去官网", 2, "时限:去官网", "时限:去官网申请"),
    ("payout", "可以申请", 2, None, "奖励到账:可以申请;注意:未找到"),
    ("caveats", "去官网", 3, "注意:去官网", "注意:去官网申请"),
    ("apply", "可以申请", 4, None, "要你做什么:看下方。\n发生了什么:怎么申请:可以申请;链接 / 推荐码:未找到"),
    ("apply", "可以申请", 0, "〔O7〕", ""),
    ("apply", "可以申请", 4, None, "要你做什么:按上面的步骤办。"),
    ("apply", "可以申请", 4, None, "要你做什么:按上述步骤完成申请。"),
])
def test_expired_offer_step_quotes_need_the_rendered_slot(key, saved, line, old, new):
    # Fails if: old steps are stripped as substrings anywhere, swallowing relocated urging or a "去官网申请" (apply on the official site) spliced right
    # after an old value;
    # or the exemption applies when the id is only cited on the source line and the body doesn't say which offer it quotes.
    steps = {key: {"name": K.STEP_NAMES[key], "text": saved, "from": ""}}
    res = {**INACTIVE_ONLY, "detail": {**E7, "steps": steps}}
    c = ctx(res, question="O7 怎么申请")
    answer = G.render(res)
    assert G.problem(answer, c) is None and plainout.problem(answer) is None
    lines = answer.splitlines()
    if old:
        assert old in lines[line]
        lines[line] = lines[line].replace(old, new)
    else:
        lines[line] = new
    bad = G.problem("\n".join(lines), c)
    assert bad and "劝" in bad, bad


def test_expired_offer_step_quotes_allow_plainout_conclusion_heading():
    # Fails if: quoting old steps verbatim while only changing the conclusion label to "【结论】" (conclusion) (which the plain-language
    # gate accepts) is treated as urging.
    steps = {"apply": {"text": "可以申请"}}
    res = {**INACTIVE_ONLY, "detail": {**E7, "steps": steps}}
    answer = G.render(res).replace("结论:", "【结论】", 1)
    assert plainout.problem(answer) is None and G.problem(answer, ctx(res, "O7 怎么申请")) is None
    for warning in ("不要按上面的步骤办。", "请勿按上述步骤操作。"):
        assert G.problem(answer.replace(answer.splitlines()[4], "要你做什么:" + warning), ctx(res, "O7 怎么申请")) is None


def test_expired_offer_warning_cannot_recommend_steps_without_citing():
    # Fails if: with only expired entries found, the reply can advise following the old steps as long as no id is written.
    answer = "结论:活动已过期。\n发生了什么:原活动已结束。\n要你做什么:按上述步骤办理。"
    bad = G.problem(answer, ctx(INACTIVE_ONLY))
    assert bad and "劝" in bad, bad


def test_money_parses_value_and_unit():
    # Fails if: the trailing currency of "$100 CAD" isn't recognised; a currency right after a number becomes the next
    # number's prefix ("$100 USD, 500 spots" yields an extra USD 500);
    # k / 万 (10k) aren't scaled; thousands commas or sentence-final commas are counted in the number
    got = [(x, sorted(u)) for _, x, u in G.money("US$100,CAD 50,C$20,$5k,1.5万积分,20%,30 刀,$20,共 $150 USD")]
    assert got == [(100, ["USD"]), (50, ["CAD"]), (20, ["CAD"]), (5000, ["CAD", "USD"]), (15000, ["pts"]), (20, ["pct"]),
                   (30, ["CAD", "USD"]), (20, ["CAD", "USD"]), (150, ["USD"])]
    assert [(x, sorted(u)) for _, x, u in G.money("返 $100 USD 500 个名额")] == [(100, ["USD"])]
    assert G.money("https://x.example/$100") == [] and G.money("iPhone 16") == []


def test_followup_drilldown_uses_latest_answer_and_yields_to_named_target():
    # Fails if: (1) a question naming a merchant itself ("Amex 新户奖励多少" = how much is the Amex new-member bonus, where "多少" (how much) looks like a follow-up) is overridden
    # by old Rogers ids in the thread and drills into the wrong entry;
    # (2) "第二个" (the second one) counted by first occurrence across the whole thread picks the Amex entry after Amex then Rogers were answered;
    # (3) ctx_of ignores the thread, so with Qwen down the rewrite check for "那个怎么申请" (how to apply for that one) isn't a deals question (empty
    # results don't require "not recorded")
    one = "【话题上下文】\nGideon: ①〔O12〕携号转网送 iPhone 16:截止 11月30日"
    assert G.params_for("Amex 新户奖励多少", one) == {"query": "Amex 新户奖励多少"}
    assert G.params_for("那个奖励多少", one) == {"offer": "O12"}
    two = ("Gideon: ①〔O3〕Amex 开卡送 6 万分\n②〔O5〕Cobalt 首年免年费\nAlex: Rogers 呢\n"
           "Gideon: ①〔O12〕携号转网送 iPhone 16\n②〔O9〕Bell 送 $100 礼卡\n细节:来源 〔O12〕" + URL12 + "\nAlex: 好")
    assert G.last_refs(two) == ["12", "9"] and G.last_refs("①〔O7〕黑五半价") == ["7"] and G.last_refs("Gideon: 明天 3 点") == []
    assert G.params_for("第二个的链接", two) == {"offer": "O9"} and G.params_for("那个怎么申请", two) == {"query": "那个怎么申请"}
    empty = {**RES, "offers": [], "inactive": []}
    assert G.ctx_of(empty, "那个怎么申请", one).asked and not G.ctx_of(empty, "那个怎么申请").asked
    assert G.problem("去门店办就行。", G.ctx_of(empty, "那个怎么申请", one))  # follow-up + empty result: must say not recorded


def test_valid_offers_found_only_required_when_reply_talks_offers():
    # Fails if: "valid offers found but none listed" ignores whether the reply talks about offers - school questions that hit
    # valid offers via a side KB lookup
    # get pure school answers rejected; deals questions / replies talking about offers are still blocked
    school = G.context("今天要上学吗", [{"capability": G.CAP, "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": RES}}}])
    assert not school.asked and G.problem("今天 8:10 到校,据 10-28 Klasso 老师消息。", school) is None
    assert "一条都没列" in G.problem("有优惠,你去官网看看。", school)
    assert "一条都没列" in G.problem("我不确定,建议去官网看看。", ctx())


def test_followup_detection_and_drilldown_round2():
    # Fails if: (1) in a deals thread, asking for a school event sign-up link is a follow-up because of "链接" (link) (drills into
    # an old offer, skips the school-source gate);
    # (2) [O99] in a user message after the reply counts toward that reply, making "第二个" (the second one) O99; (3) "这条手机套餐怎么申请" (how to apply for this phone plan)
    # lists the whole category because of the category word, losing the drill-down target
    one = "【话题上下文】\nGideon: ①〔O12〕携号转网送 iPhone 16:截止 11月30日"
    school = "学校家长会的报名链接在哪"
    assert not G.is_followup(school) and not G.is_deals(school, one) and G.params_for(school, one) == {"query": school}
    for q in ("那个怎么申请", "第二个的链接", "②截止哪天", "链接呢", "截止哪天?", "要满足什么条件"):
        assert G.is_followup(q), q
    th = one + "\nAlex: 那 (O99) 呢\n\n【Alex 的最新一句】\n第二个的链接"
    assert G.last_refs(th) == ["12"] and G.params_for("第二个的链接", th) == {"query": "第二个的链接"}
    assert G.last_refs("Gideon: 结论:有 1 个。\n①〔O12〕携号转网\n奶奶: 〔O7〕呢") == ["12"]
    assert G.params_for("这条手机套餐怎么申请", one) == {"offer": "O12"}
    assert G.params_for("那个 Bell 的怎么申请", one) == {"query": "那个 Bell 的怎么申请"}  # reference + names another merchant: look up by the question


def test_stray_search_gate_only_when_reply_talks_offers():
    # Fails if: for non-deals questions, replies not about offers are blocked
    # (school drop-off, "school activity still open", dates / amounts / links, a failed lookup demanding a query first);
    # conversely an un-cited "that one is still open, apply on the official site" passes
    calls = [{"capability": G.CAP, "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": RES}}}]
    home = G.context("明天几点接 Mia", calls)
    for ok in ("今天 8:10 送到学校,据 Klasso 老师消息。", "Mia 的学校活动还可以参加。", "周五要交 $20,截止 11月25日 https://x.example/a"):
        assert not G.offer_talk(ok) and G.problem(ok, home) is None, ok
    for bad in ("那个今天还能申请,直接去官网办。", "Rogers 现在有优惠,可以去办。", "〔O99〕Rogers 送 iPhone", "Bell 免费送耳机。"):
        assert G.offer_talk(bad) and G.problem(bad, home), bad
    failed = G.context("明天几点接 Mia", [{"capability": G.CAP, "status": "failed", "result": {"status": "failed"}}])
    assert failed.applies and G.problem("明天下午 3 点接 Mia。", failed) is None
    assert G.problem("Bell 免费送耳机。", failed) == G.NOT_SEARCHED
    assert G.problem("明天下午 3 点。", G.context(Q, [{"capability": G.CAP, "status": "failed", "result": {"status": "failed"}}])) == G.NOT_SEARCHED


def test_not_started_offer_line_must_carry_start_day_and_not_say_now():
    # Fails if: for a valid offer starting 12-01, the line passes with only the deadline / with a bare date not called the
    # start / saying "can apply now";
    # the code reply counts it in "现在有 N 个有效" (N valid now) and the drill-down says "follow the steps above"; already-started offers
    # are also required to give the start date
    v = view("O12", "active", start_day="2026-12-01", end_day="2026-12-31")
    res = {**RES, "offers": [v], "inactive": []}
    c = ctx(res)
    tail = f"\n细节:〔O12〕{URL12}"
    assert "12月1日" in G.problem("〔O12〕携号转网送 iPhone 16:截止 12月31日。" + tail, c)
    assert "12月1日" in G.problem("〔O12〕携号转网送 iPhone 16:截止 12月31日,12月1日。" + tail, c)
    for ok in ("〔O12〕携号转网送 iPhone 16:12月1日开始,截止 12月31日。", "〔O12〕携号转网送 iPhone 16:从 12月1日起,截止 12月31日。",
               "〔O12〕携号转网送 iPhone 16:开始日期 12月1日,截止 12月31日。",
               "〔O12〕携号转网送 iPhone 16:12月1日开始,截止 12月31日,现在还办不了。"):
        assert G.problem(ok + tail, c) is None, ok
    assert "现在就可以申请" in G.problem("〔O12〕携号转网送 iPhone 16:12月1日开始,截止 12月31日,现在就可以申请。" + tail, c)
    assert "现在就去办" in G.problem("〔O12〕携号转网送 iPhone 16:12月1日开始,截止 12月31日。\n要你做什么:现在就去办。" + tail, c)
    two = {**res, "offers": [v, view("O9", "active", start_day="2026-12-05", end_day="2026-12-31", title="Bell 送 $100 礼卡",
                                     reward="$100 礼卡", sources=[{"url": "https://x.example/bell", "day": "2026-11-18"}])]}
    assert "已开始" in G.problem("〔O12〕携号转网送 iPhone 16:12月1日开始,截止 12月31日。\n〔O9〕Bell 送 $100 礼卡:12月5日开始,截止 12月31日。\n"
                                "要你做什么:活动已开始,随时可以申请。" + tail + " 〔O9〕https://x.example/bell", ctx(two))
    a = G.render(res)
    assert "12月1日才开始" in a and "1 个" in a and "还没开始" in a and "现在有" not in a
    assert G.problem(a, c) is None and plainout.problem(a) is None
    a2 = G.render(two)
    assert G.problem(a2, ctx(two)) is None and plainout.problem(a2) is None
    det = {**res, "detail": {**v, "steps": {k: {"name": K.STEP_NAMES[k], "text": "门店办理", "from": ""} for k in K.STEP_KEYS}}}
    d = G.render(det)
    assert "12月1日开始后再" in d and "现在还办不了" in d and G.problem(d, ctx(det)) is None and plainout.problem(d) is None
    u = view("O9", "unverified", start_day="2026-12-01", title="Bell 送 $100 礼卡", reward="$100 礼卡",
             sources=[{"url": "https://x.example/bell", "day": "2026-11-18"}])
    cu = ctx({**RES, "offers": [u], "inactive": []})
    assert "12月1日" in G.problem("〔O9〕Bell 送 $100 礼卡:没写截止日期,11月18日看到的。\n细节:〔O9〕https://x.example/bell", cu)
    au = G.render({**RES, "offers": [u], "inactive": []})
    assert "12月1日才开始,没写截止日期,11月18日看到的" in au and G.problem(au, cu) is None
    # already started (start date before today): still only the deadline is required
    w = view("O12", "active", start_day="2026-11-01", end_day="2026-12-31")
    assert G.problem("〔O12〕携号转网送 iPhone 16:截止 12月31日。" + tail, ctx({**RES, "offers": [w], "inactive": []})) is None


def test_not_started_round1_leftovers():
    # Fails if: "现在还可以申请" (can still apply now) is missed, "现在办理不了" (can't apply now) backtracks into "现在办"
    # (apply now) and is blocked; with one started and one not,
    # an un-cited "these two can be done now" passes; "已开始" (already started) on the detail line passes; "不是12月1日开始,是12月31日开始" (not Dec 1, starts Dec 31)
    # passes; the drill-down fallback repeats "can do it now" from the steps verbatim
    v = view("O12", "active", start_day="2026-12-01", end_day="2026-12-31")
    a9 = view("O9", "active", end_day="2026-12-31", title="Bell 送 $100 礼卡", reward="$100 礼卡",
              sources=[{"url": "https://x.example/bell", "day": "2026-11-18"}])
    c = ctx({**RES, "offers": [v], "inactive": []})
    tail = f"\n细节:〔O12〕{URL12}"
    line = "〔O12〕携号转网送 iPhone 16:12月1日开始,截止 12月31日"
    assert "现在还可以申请" in G.problem(line + ",现在还可以申请。" + tail, c)
    assert G.problem(line + ",现在办理不了。" + tail, c) is None
    assert G.problem("〔O12〕携号转网送 iPhone 16:不是12月1日开始,是12月31日开始,截止12月31日。" + tail, c)
    assert G.problem("〔O12〕携号转网送 iPhone 16:12月1日开始,12月31日开始,截止12月31日。" + tail, c)  # another date next to "开始" (start)
    assert G.problem("〔O12〕携号转网送 iPhone 16:不是12月1日开始,截止 12月31日。" + tail, c)  # a negated one doesn't count as stating the start date
    assert G.problem(line + "。\n细节:〔O12〕已开始 " + URL12, c)
    mix = ctx({**RES, "offers": [a9, v], "inactive": []})
    two = (line + "。\n〔O9〕Bell 送 $100 礼卡:截止 12月31日。\n要你做什么:这两条现在就能办。" + tail + " 〔O9〕https://x.example/bell")
    assert "现在就能办" in G.problem(two, mix)
    det = {**RES, "offers": [v], "inactive": [],
           "detail": {**v, "steps": {**{k: {"name": K.STEP_NAMES[k], "text": "门店办理", "from": ""} for k in K.STEP_KEYS},
                                     "apply": {"name": "怎么申请", "text": "现在就能办,去门店说转网", "from": ""}}}}
    d = G.render(det)
    assert "现在就能办" not in d and G.STEP_NOT_YET in d and G.problem(d, ctx(det)) is None and plainout.problem(d) is None


def test_not_started_round2_leftovers():
    # Fails if: "现在已经可以申请" (can already apply now) is missed; "12月1日后随时可以申请" (any time after Dec 1) is misjudged as doable now (and the drill-down replaces
    # that step);
    # a bare "于" (on) counts as a start marker ("ends on Dec 31" rejected, "posted on Dec 1" counted as stating the start); the code
    # fallback repeats "活动已开始" (event has started) from the title verbatim
    v = view("O12", "active", start_day="2026-12-01", end_day="2026-12-31")
    c = ctx({**RES, "offers": [v], "inactive": []})
    tail = f"\n细节:〔O12〕{URL12}"
    line = "〔O12〕携号转网送 iPhone 16:12月1日开始,截止 12月31日"
    assert "现在已经可以申请" in G.problem(line + ",现在已经可以申请。" + tail, c)
    assert G.problem(line + ",12月1日后随时可以申请。" + tail, c) is None
    assert G.problem("〔O12〕携号转网送 iPhone 16:12月1日开始,截止于12月31日。" + tail, c) is None
    assert G.problem("〔O12〕携号转网送 iPhone 16:于12月1日发帖,截止 12月31日。" + tail, c)
    st = {k: {"name": K.STEP_NAMES[k], "text": "门店办理", "from": ""} for k in K.STEP_KEYS}
    det = {**RES, "offers": [v], "inactive": [],
           "detail": {**v, "steps": {**st, "apply": {"name": "怎么申请", "text": "12月1日后随时可以申请", "from": ""}}}}
    assert "12月1日后随时可以申请" in G.render(det)
    t = view("O12", "active", start_day="2026-12-01", end_day="2026-12-31", title="活动已开始:携号转网送 AirPods")
    rt = {**RES, "offers": [t], "inactive": []}
    for res in (rt, {**rt, "detail": {**t, "steps": st}}):
        a = G.render(res)
        assert "已开始" not in a and "AirPods" in a, a
        assert G.problem(a, ctx(res)) is None and plainout.problem(a) is None, a
