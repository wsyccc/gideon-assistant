# -*- coding: utf-8 -*-
"""Deals buy planning · "I want X" -> cheapest path: recognising the question, asking all conditions, thread follow-ups,
starting the background job, exit gate (docs/design/deals-buy.md).
End-to-end replays use the real registry + real executor + real deals.search + a scripted fake model (no network; the
background job is a fake spawn). Inputs are Chinese by design."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon import plainout
from gideon.connectors import deals as CD
from gideon.core.executor import Executor
from gideon.core.store import Store
from gideon.deals import buy as B
from gideon.deals import gate as G
from gideon.deals import live as L
from gideon.gateway import agent

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
CFGB = B.load()
Q = "我最近要买 iPhone 17 Pro Max"


@pytest.mark.parametrize("q,item,country,spec", [
    ("我最近要买 iPhone 17 Pro Max", "iPhone 17 Pro Max", "", ""),
    ("我想在加拿大买 iPhone 17 Pro Max 256G,预算2000以内", "iPhone 17 Pro Max", "CA", "256GB"),
    ("iPhone 17 Pro Max 怎么买最便宜", "iPhone 17 Pro Max", "", ""),
    ("最近要买个 MacBook Air M5 16GB 512GB 加拿大 预算不限 渠道都行", "MacBook Air", "CA", "M5"),
    ("准备入手 AirPods Pro 3,美国", "AirPods Pro 3", "US", ""),
])
def test_wanted_and_parse(q, item, country, spec):
    # Fails if: "buying soon / cheapest way to buy" isn't recognised / the item name swallows country, spec or budget / spec
    # isn't normalised to 256GB
    a = B.parse(q, CFGB)
    assert B.wanted(q, CFGB) and a is not None and (a.item, a.country, a.spec) == (item, country, spec)


@pytest.mark.parametrize("q", ["我要不要买 iPhone", "我买了 iPhone 17", "Rogers 有什么 iPhone offer", "去 walmart.ca 买东西哪个返利网最高",
                               "Chase CSR stubhub 怎么撸", "值不值得买 AirPods", "明天要买菜吗"])
def test_not_buy_questions(q):
    # Fails if: should-I-buy / already-bought / offer questions / portal comparisons / methods are pulled into buy
    assert not B.wanted(q, CFGB) or B.parse(q, CFGB).item in ("菜",)


def test_missing_asks_everything_once_then_required_only():
    # Fails if: the first ask omits budget / channel / asks budget and channel again after one round / starts searching
    # before country and spec are complete
    a = B.parse(Q, CFGB)
    assert [k for k, _ in B.missing(a, CFGB)] == ["country", "spec", "budget", "channels"]
    asked = replace(a, asked=True, country="CA")
    assert [k for k, _ in B.missing(asked, CFGB)] == ["spec"]
    assert B.missing(replace(asked, spec="256GB"), CFGB) == []
    text, must = B.render("need", a, CFGB, need=B.missing(a, CFGB))
    assert plainout.problem(text) is None and B.NEED_MARK in text and "加拿大 / 美国 / 中国" in text and "256GB / 512GB" in text
    assert must[0] == "iPhone 17 Pro Max" and "预算" in must


def thread_with(*user_lines: str) -> str:
    need, _ = B.render("need", B.parse(Q, CFGB), CFGB, need=B.missing(B.parse(Q, CFGB), CFGB))
    body = "\n".join(f"Alex: {x}" for x in user_lines)
    return f"【话题上下文】\nAlex: {Q}\nGideon: {need}\n{body}"


def test_followup_merges_conditions_from_thread_and_canonical_roundtrips():
    # Fails if: a bare "加拿大 256G" (Canada 256G) in the thread isn't recognised as supplying conditions / the countries listed in
    # Gideon's question are taken as the owner's answer /
    # re-parsing the canonical query gives different conditions (wrong lookup) / unrelated messages count as conditions
    th = thread_with()
    f = B.followup("加拿大 256G", th, CFGB)
    assert f is not None and (f.item, f.country, f.spec, f.asked) == ("iPhone 17 Pro Max", "CA", "256GB", True)
    c = B.canonical(B.settle(f), CFGB)
    back = B.parse(c, CFGB)
    assert B.key_of(back) == B.key_of(f) and back.budget == "不限" and back.channels == ("不限",) and B.missing(back, CFGB) == []
    assert B.followup("明天几点接 Mia", th, CFGB) is None
    assert B.followup("美国", thread_with("加拿大"), CFGB).country == "US"  # the latest statement wins
    assert B.ask_of("加拿大 256G", th).country == "CA" and B.query_for(B.ask_of("加拿大 256G", th), "加拿大 256G") == c
    assert B.query_for(B.parse(Q, CFGB), Q) == Q  # first ask: the original question (ask everything missing at once)


class Spawn:
    def __init__(self, err: Exception | None = None):
        self.jobs, self.err = [], err

    def __call__(self, job):
        if self.err:
            raise self.err
        self.jobs.append(job)


def test_start_dedupes_owner_only_and_replies_last_plan(tmp_path):
    # Fails if: asking twice starts two jobs for the same item + country + spec / a family member or public entry point
    # starts a job DMing the owner / re-searches within 6 hours /
    # "re-check" doesn't restart / a failed start still says "searching"
    st, sp = L.Store(tmp_path / "buy"), Spawn()
    a = B.settle(replace(B.parse(Q, CFGB), country="CA", spec="256GB", asked=True))
    r1 = B.start(a, actor="alex", principal="feishu:ou_x", now=NOW, spawn=sp, store=st)
    r2 = B.start(a, actor="alex", principal="feishu:ou_x", now=NOW + timedelta(seconds=30), spawn=sp, store=st)
    assert r1["state"] == "started" and r2["state"] == "running" and len(sp.jobs) == 1
    assert B.start(a, actor="sam", principal="feishu:ou_t", now=NOW, spawn=sp, store=st)["state"] == "not_owner"
    assert B.start(a, actor="alex", principal="mcp:x", now=NOW, spawn=sp, store=st)["state"] == "not_owner"
    rec = st.load(r1["job"])
    rec.update(status="done", push="succeeded", claimed_at=NOW.isoformat(), finished_at=(NOW + timedelta(minutes=5)).isoformat(),
               plan={"best": {"title": "Shoppers 买礼品卡", "final": 1874.99, "saved": 85.0}})
    st.save(rec)
    later = NOW + timedelta(hours=2)
    r3 = B.start(a, actor="alex", principal="feishu:ou_x", now=later, spawn=sp, store=st)
    assert r3["state"] == "done" and len(sp.jobs) == 1
    text, must = B.render("done", a, CFGB, rec=r3["rec"], now=later)
    assert "$1,874.99" in text and "$1,874.99" in must and plainout.problem(text) is None
    assert B.start(a, actor="alex", principal="feishu:ou_x", now=later, redo=True, spawn=sp, store=st)["state"] == "started"
    bad = B.start(replace(a, spec="512GB"), actor="alex", principal="cli:alex", now=NOW, spawn=Spawn(OSError("x")),
                  store=L.Store(tmp_path / "b2"))
    assert bad["state"] == "error"


@pytest.fixture
def ex(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    sp = Spawn()
    monkeypatch.setattr(B, "default_starter", lambda: sp)
    monkeypatch.setattr(B, "state_root", lambda: tmp_path / "buy")
    e = Executor(CFG.load(ROOT / "config"), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW)
    e.spawned = sp
    return e


def test_connector_buy_branch_need_then_started(ex):
    # Fails if: a buy question falls into the offer KB (carrier iPhone contracts) / searching with missing conditions /
    # complete conditions don't start a job / the reply doesn't say a DM follows
    r = ex.execute("deals.search", {"query": Q}, principal_kind="cli", principal_id="alex")
    res = r.as_dict()["receipt"]["result"]
    assert res["qtype"] == "buy" and res["buy"]["state"] == "need" and "在哪国买" in res["answer"] and ex.spawned.jobs == []
    c = B.canonical(B.settle(replace(B.parse(Q, CFGB), country="CA", spec="256GB", asked=True)), CFGB)
    class Ctx:
        actor, principal = "alex", "feishu:ou_x"

        def now(self):
            return NOW
    res2 = CD.search({"query": c}, Ctx(), buy_spawn=ex.spawned, buy_store=L.Store(B.state_root()))
    assert res2["buy"]["state"] == "started" and "私信" in res2["answer"] and len(ex.spawned.jobs) == 1
    assert G.render(res2) == res2["answer"]


class LLM:
    """Scripted fake model: after its turns run out, it copies `answer` from any tool result that has one."""

    def __init__(self, *turns):
        self.turns, self.seen = list(turns), []

    def chat(self, msgs, tools, **kw):
        self.seen.append(([t["function"]["name"] for t in tools], msgs[-1]))
        last = msgs[-1] if msgs else {}
        if last.get("role") == "tool" and '"read_card_first"' in str(last.get("content")):
            prev = next(m for m in reversed(msgs) if m.get("role") == "assistant" and m.get("tool_calls"))
            return {"content": "", "tool_calls": prev["tool_calls"]}
        if self.turns:
            return self.turns.pop(0)
        if last.get("role") == "tool":
            try:
                body = json.loads(last["content"])
                ans = body.get("result", {}).get("answer") or body.get("answer")
            except (ValueError, AttributeError):
                ans = None
            if ans:
                return {"content": ans}
        return {"content": "iPhone 17 Pro Max 大概一千七八,等黑五吧。"}


def call(args, name=G.TOOL):
    return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def test_elsa_without_tool_gets_code_question(ex):
    # Fails if: Elsa quoting prices from memory without looking up passes / after rejection with still no lookup, there is no
    # code-side lookup and the missing conditions aren't asked
    llm = LLM({"content": "iPhone 17 Pro Max 大概一千七八,等黑五吧。"}, {"content": "等黑五吧。"})
    r = agent.handle(Q, principal_kind="cli", principal_id="alex", message_id="m1", llm=llm, executor=ex,
                     now=NOW.astimezone(), deals_question=Q)
    assert r.degraded == "deals_gate" and "在哪国买" in r.text and "一千七八" not in r.text
    assert any(c.get("by") == "deals_gate" for c in r.calls)


def test_elsa_followup_in_thread_searches_full_question(ex):
    # Fails if: a bare "加拿大 256G" (Canada 256G) in the thread, looked up half-sentence against the offer KB, passes / the rejection
    # reason lacks the canonical query / the code-side lookup doesn't start a job
    th = thread_with() + "\n\n【Alex 的最新一句】\n加拿大 256G"
    llm = LLM(call({"query": "加拿大 256G"}))
    r = agent.handle(th, principal_kind="cli", principal_id="alex", message_id="m2", llm=llm, executor=ex,
                     now=NOW.astimezone(), deals_question="加拿大 256G")
    assert "开始查「iPhone 17 Pro Max · 加拿大 · 256GB」" in r.text and len(ex.spawned.jobs) == 1
    retry = [m for _tools, m in llm.seen if m.get("role") == "user" and "query=「我要买 iPhone 17 Pro Max,在加拿大买" in str(m.get("content"))]
    assert retry  # the rejection reason carries the canonical query
    assert "预算、渠道按不限算" in r.text


def test_gate_buy_problem_and_params_for():
    # Fails if: a buy question passes without a lookup / a wrong item (512GB) counts as looked up / the reply omits missing
    # conditions / prices are quoted while still searching
    a = B.parse(Q, CFGB)
    ctx0 = G.context(Q, [])
    assert ctx0.applies and ctx0.buy_ask is not None and "deals__search" in G.problem("等黑五吧", ctx0)
    assert G.params_for(Q) == {"query": Q}
    text, must = B.render("need", a, CFGB, need=B.missing(a, CFGB))
    res = {"qtype": "buy", "buy": {"state": "need", "key": B.key_of(a), "must": must}, "answer": text}
    c = G.ctx_of(res, Q)
    assert G.problem(text, c) is None and G.fallback(c) == text
    assert "没说到" in G.problem("结论:要帮你找 iPhone 17 Pro Max 的买法。\n发生了什么:没查。\n要你做什么:等等。", c)
    other = {**res, "buy": {**res["buy"], "key": B.key_of(replace(a, spec="512GB"))}}
    assert G.context(Q, [{"capability": G.CAP, "status": "succeeded",
                          "result": {"status": "succeeded", "receipt": {"result": other}}}]).searched is False
    started = {"qtype": "buy", "buy": {"state": "started", "key": B.key_of(a), "must": ["iPhone 17 Pro Max", "私信"]}, "answer": "x"}
    assert "先说价格" in B.problem("iPhone 17 Pro Max 现在最便宜到手 $1,800,查完私信你", started)
    assert "先说价格" in B.problem("iPhone 17 Pro Max 在 Best Buy 大概 $1,749,查完私信你", started)
    # Regression: Elsa's verbatim copy of the code reply ("start checking ... NEED_MARK, DM when done") was rejected as a
    # price quote
    a2 = B.settle(replace(a, country="CA", spec="256GB", asked=True))
    text2, must2 = B.render("started", a2, CFGB)
    assert B.problem(text2, {"qtype": "buy", "buy": {"state": "started", "key": B.key_of(a2), "must": must2}}) is None


@pytest.mark.parametrize("q,thread,want", [
    ("每天帮我盯 iPhone 17 Pro Max 的最便宜路径", "", ("create", {"every": "daily"})),
    ("每周帮我盯一下", "Gideon: …细节:追踪用:商品 iPhone 17 Pro Max;国家 加拿大", ("create", {"every": "weekly"})),
    ("取消", "Gideon: …这是追踪〔T3〕的推送,不想再收,在这条下面回「取消」", ("cancel", {"id": "T3"})),
    ("买到了", "Gideon: …这是追踪〔T12〕的推送", ("cancel", {"id": "T12"})),
    ("取消 iPhone 那个追踪", "", ("cancel", {"item": "iPhone"})),
    ("取消 T5", "", ("cancel", {"id": "T5"})),
    ("我在盯哪些", "", ("list", {})),
    ("每天提醒我吃药", "", None),
    ("取消明天的提醒", "", None),
    ("取消", "Gideon: 好的,已经帮你建了日历", None),
])
def test_track_intent(q, thread, want):
    # Fails if: everyday "remind me daily / cancel reminder" is pulled into the deals gate / "取消" (cancel) in a push thread doesn't
    # resolve the id / naming T5 cancels the thread's one instead
    assert B.track_intent(q, thread) == want


def receipt(cap, status, result=None, args=None):
    return {"capability": cap, "args": json.dumps(args or {}), "status": status,
            "result": {"status": status, "message": "没找到要取消的追踪", "receipt": {"result": result or {}}}}


def test_track_problem_needs_call_and_readback():
    # Fails if: "cancelled" without calling deals.untrack passes / the reply omits the id / unknown claimed as cancelled /
    # failure claimed as cancelled
    it = ("cancel", {"id": "T3"})
    why = B.track_problem("已取消追踪 T3", it, [])
    assert "deals__untrack" in why and "id=T3" in why
    ok = receipt("deals.untrack", "succeeded", {"ids": ["T3"], "answer": "结论:已取消追踪〔T3〕"}, {"id": "T3"})
    assert B.track_problem("已取消追踪〔T3〕,以后不再推", it, [ok]) is None
    assert "T3" in B.track_problem("已取消,以后不再推", it, [ok])
    unk = receipt("deals.untrack", "unknown", {}, {"id": "T3"})
    assert B.track_problem("已取消", it, [unk]) and B.track_problem("已提交但没确认生效", it, [unk]) is None
    bad = receipt("deals.untrack", "failed", {}, {"id": "T3"})
    assert B.track_problem("已取消 T3", it, [bad]) and "没" in B.track_fallback(it, [bad])
    assert "再回一次「取消 T3」" in B.track_fallback(it, [])
    g = G.context("取消", [ok], thread="Gideon: 这是追踪〔T3〕的推送")
    assert g.applies and g.track == it and G.problem("已取消追踪〔T3〕", g) is None and "结论:已取消追踪〔T3〕" in G.fallback(g)
    # Regression: when a tracking intent's tool call failed, the agent treated it as "not looked up" and re-queried the offer
    # KB with the original sentence (wasted, and the fallback couldn't use it)
    assert G.context("取消", [], thread="Gideon: 这是追踪〔T3〕的推送").searched is True


# ---------------------------------------------------------------- regression locks from code review

def test_round1_parse_followup_and_need_mark():
    # Fails if: a full-width comma isn't a separator and the budget is swallowed into the item / "X 最便宜怎么买" (cheapest way to buy X) isn't
    # recognised / emails or order numbers enter the item name (would be sent to Best Buy) /
    # giving the country first and storage later doesn't connect (brackets not matched literally) / switching from 256 to
    # 512 keeps 256 / first-round budget and channel turn into "any" after follow-ups /
    # Elsa rewriting the question drops the fixed phrase (next message can't connect) and still passes / wrong registry field
    # types raise AttributeError and break the lookup
    a = B.parse("想买 AirPods Pro 3，在加拿大，预算不限，渠道官网", CFGB)
    assert (a.item, a.country, a.budget, a.channels) == ("AirPods Pro 3", "CA", "不限", ("官网",))
    assert B.wanted("iPhone 17 最便宜怎么买", CFGB) and B.parse("iPhone 17 最便宜怎么买", CFGB).item == "iPhone 17"
    priv = B.parse("我想买 iPhone 17 Pro Max 订单 1234567890 alex@example.com", CFGB)
    assert "1234567890" not in priv.item and "@" not in priv.item
    first = B.parse("我想在加拿大买 iPhone 17 Pro Max,预算2000以内,渠道官网", CFGB)
    text, must = B.render("need", first, CFGB, need=B.missing(first, CFGB))
    th = f"Alex: x\nGideon: {text}\nAlex: 256G"
    f = B.followup("还是 512G 吧", th, CFGB)
    assert (f.country, f.spec, f.budget, f.channels) == ("CA", "512GB", "2,000 以内", ("官网",))
    res = {"qtype": "buy", "buy": {"state": "need", "key": B.key_of(first), "must": must}, "answer": text}
    assert B.problem(text, res) is None
    assert B.problem(text.replace(B.NEED_MARK, "最便宜买法"), res)
    bad = Path(__import__("tempfile").mkdtemp()) / "deals_buy.toml"
    bad.write_text('[ask]\ncountries = "坏"\n', encoding="utf-8")  # valid TOML with wrong field types
    with pytest.raises(B.BuyError):
        B.load(bad)
    assert B.wanted(Q, B.load()) and not B.ask_of(Q, "", cfg=None) is None


def test_round1_redo_keeps_unsure_and_job_key_has_channels(tmp_path):
    # Fails if: "re-check" skips the "DM outcome unknown" grace period and pushes again / switching from "refurbished OK"
    # to "official store only" is told the old plan was delivered
    st, sp = L.Store(tmp_path / "buy"), Spawn()
    a = B.settle(replace(B.parse(Q, CFGB), country="CA", spec="256GB", asked=True))
    r = B.start(a, actor="alex", principal="cli:alex", now=NOW, spawn=sp, store=st)
    rec = st.load(r["job"])
    rec.update(status="done", push="unknown", claimed_at=NOW.isoformat(), finished_at=NOW.isoformat())
    st.save(rec)
    assert B.start(a, actor="alex", principal="cli:alex", now=NOW + timedelta(minutes=5), redo=True, spawn=sp, store=st)["state"] == "unsure"
    rec.update(push="succeeded")
    st.save(rec)
    assert B.start(a, actor="alex", principal="cli:alex", now=NOW + timedelta(minutes=5), spawn=sp, store=st)["state"] == "done"
    other = replace(a, channels=("官网",))
    assert B.start(other, actor="alex", principal="cli:alex", now=NOW + timedelta(minutes=5), spawn=sp, store=st)["state"] == "started"


def test_round1_track_checks_exact_id_every_and_confirm():
    # Fails if: asked to cancel T3, cancelling only T4 passes / weekly requested but daily created passes / id null raises
    # AttributeError / with an unknown outcome the fallback copies "cancelled" /
    # claiming "cancelled" while a Feishu write is held for confirmation passes
    it = ("cancel", {"id": "T3"})
    t4 = receipt("deals.untrack", "succeeded", {"ids": ["T4"], "answer": "结论:已取消追踪〔T4〕"}, {"id": "T4"})
    assert "id=T3" in B.track_problem("已取消追踪〔T4〕", it, [t4]) and "T4" not in B.track_fallback(it, [t4])
    assert B.track_problem("x", it, [receipt("deals.untrack", "succeeded", {}, {"id": None})])
    wk = ("create", {"every": "weekly"})
    daily = receipt("deals.track", "succeeded", {"ids": ["T1"], "answer": "结论:已开始每天帮你盯…〔T1〕"}, {"every": "daily"})
    assert "deals__track" in B.track_problem("已开始每天帮你盯〔T1〕", wk, [daily])
    unk = receipt("deals.untrack", "unknown", {"ids": ["T3"], "answer": "结论:已取消追踪〔T3〕"}, {"id": "T3"})
    assert "已取消追踪〔T3〕" not in B.track_fallback(it, [unk]) and "没确认" in B.track_fallback(it, [unk])
    held = receipt("deals.untrack", "needs_clarification", {}, {"id": "T3"})
    held["result"]["message"] = "这是写操作,还没执行:已记为待确认,系统会请 Alex 回「做」后才执行。"
    assert B.track_problem("已取消 T3", it, [held]) and B.track_problem("打算取消 T3,回「做」就执行", it, [held]) is None
    assert "回「做」" in B.track_fallback(it, [held])


def test_round1_gate_and_connector_track_hint(ex):
    # Fails if: with the model unavailable, "取消" (cancel) is looked up as an offer-KB question / a normal offer question misrouted
    # to buy counts as an offer-KB lookup
    assert G.params_for("取消", "Gideon: 这是追踪〔T3〕的推送") == {"query": "取消追踪 T3"}
    r = ex.execute("deals.search", {"query": "取消追踪 T3"}, principal_kind="cli", principal_id="alex")
    res = r.as_dict()["receipt"]["result"]
    assert res["qtype"] == "track_hint" and "没取消追踪成" in res["answer"] and "取消 T3" in res["answer"]
    buyres = {"qtype": "buy", "buy": {"state": "need", "key": "x", "must": []}, "answer": "x"}
    c = G.context("Rogers 有什么 iPhone offer", [{"capability": G.CAP, "status": "succeeded",
                                                  "result": {"status": "succeeded", "receipt": {"result": buyres}}}])
    assert c.searched is False


def test_round2_country_brand_channels_negation_and_cancel_target():
    # Fails if: "Canada Goose" is taken as buying in Canada and the brand becomes "Goose" / "不要翻新" (no refurbished) counts as accepting
    # refurbished / cancelling AirPods when the iPhone was asked passes /
    # T10 in the reply counts as mentioning T1 / "取消成功" ("cancelled", when it wasn't) passes
    a = B.parse("想买 Canada Goose 羽绒服", CFGB)
    assert a.item.startswith("Canada Goose") and a.country == ""
    assert B.parse("我想买 iPhone 17 Pro Max,只要官网,不要翻新", CFGB).channels == ("官网",)
    it = ("cancel", {"item": "iPhone"})
    air = receipt("deals.untrack", "succeeded", {"ids": ["T2"], "sub": {"label": "AirPods Pro 3 · 美国"}, "answer": "x"}, {"item": "iPhone"})
    assert "不是你要的" in B.track_problem("已取消追踪〔T2〕", it, [air])
    one = receipt("deals.tracks", "succeeded", {"ids": ["T1"], "answer": "x"}, {})
    assert "T1" in B.track_problem("在盯〔T10〕", ("list", {}), [one])
    bad = receipt("deals.untrack", "failed", {}, {"id": "T3"})
    assert B.track_problem("T3 取消成功", ("cancel", {"id": "T3"}), [bad])
