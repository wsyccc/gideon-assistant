# -*- coding: utf-8 -*-
"""Deals Q&A flow: DB first -> thinking tier judges validity -> live search only if not enough -> thinking tier summarizes; four-tier fallback; sediment into the method library; associative completion.

Replays "商白的西南航空怎么撸出来" (how to use the Amex business airline credit on Southwest): the DB was judged to have nothing (an earlier live summary on the same question was never stored), the question did not imply airline fee credit,
and the synthesis chain was rate limited, so only a raw post list went out. Manual docs/design/deals-flow.md."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from gideon.agents.base import AgentResult, Attempt
from gideon.connectors import deals as D
from gideon.deals import catalog as C
from gideon.deals import gate as G
from gideon.deals import live as L
from gideon.deals import methods as M
from tests import test_deals_answer as TA

J, A = TA.J, TA.A
F = J.F
NOW = TA.NOW
Q_SW = "商白的西南航空怎么撸出来"
SW_TOPIC = f"{TA.FORUM}/t/topic/496553"


# ---------------------------------------------------------------- fake method library / model

def method_view(**kw) -> dict:
    """Method library view (shape of a MethodKB.search entry / drill-down detail)."""
    v = {"ref": "M7", "lib": "method", "node": "card-credit/airline", "title": "西南、商白、航空报销:现在最可行的做法",
         "reward": "", "content": "商白 $200 航空杂费报销选西南,买西南机票后取消换成 travel funds 触发报销", "conditions": "",
         "risks": "西南拉黑商白的报告", "status": "active", "status_reason": "", "status_note": "11月20日有人说有效",
         "trust": "中", "regions": [], "status_day": "2026-11-20", "seen_day": "2026-11-20", "first_day": "2026-11-01",
         "ok_day": "2026-11-20", "bad_day": None, "match": True, "steps_n": 2,
         "steps": {"1": {"name": "第1步", "text": "航空公司选西南"}, "2": {"name": "第2步", "text": "买低价机票后取消换 travel funds"}},
         "sources": [{"url": f"{SW_TOPIC}/37", "kind": "forum", "where": "论坛", "day": "2026-11-20", "verdict": "works",
                      "say": "有人说有效", "evidence": "11 月还成功"}]}
    v.update(kw)
    return v


class FakeMKB:
    """Fake method library: locates nodes by the real catalog; put is recorded and read back as one M7."""

    def __init__(self, rows=()):
        self.cat, self.rows, self.puts, self.queries = M.load(), list(rows), [], []

    def search(self, *, node="", query="", method="", now=None):
        if method:
            return {"detail": next(m for m in self.rows if m["ref"] == method), "methods": [], "methods_inactive": []}
        self.queries.append(query)
        nodes = {n.id for n in self.cat.route(query)}
        mine = [m for m in self.rows if m["node"] in nodes]
        return {"lib": "methods", "routed": "index" if nodes else "none", "where": "卡片报销",
                "methods": [m for m in mine if m["status"] in M.VALID],
                "methods_inactive": [m for m in mine if m["status"] not in M.VALID], "mnodes": [], "mindex": []}

    def put(self, method, sources, *, now=None):
        self.puts.append((method, sources))
        return {"outcome": "created", "method": {"id": 7, "node": method["node"], "title": method["title"]}}


def judged(items, enough, why="basis"):
    return {"items": [{"n": n, "valid": v, "why": f"{why}{n}"} for n, v in items], "enough": enough, "why": why}


class Runner:
    """Fake runner: hands out validity / summary by task.name; tiers = what each tier returns (not given = that tier rate limited). Records (task name, tier)."""

    def __init__(self, judge=None, answer=None, judge_tiers=("qwen",), answer_tiers=("qwen",)):
        self.judge, self.answer, self.calls = judge, answer, []
        self.jt, self.at = judge_tiers, answer_tiers

    def __call__(self, task, chain):
        self.calls.append((task.name, chain[0], task))
        tiers, make = (self.jt, self.judge) if task.name == "deals-judge" else (self.at, self.answer)
        if chain[0] not in tiers or make is None:
            return AgentResult(ok=False, attempts=[Attempt(chain[0], "rate_limited", "fake rate limit")])
        return AgentResult(ok=True, backend=chain[0], data=make(task.prompt), attempts=[Attempt(chain[0], "ok")])


def kb_answer(_prompt):
    return {"conclusion": "商白航空杂费报销选西南,买西南机票后取消换 travel funds", "refs": [1],
            "steps": [{"text": "航空公司选西南", "refs": [1]}, {"text": "买低价机票后取消换 travel funds", "refs": [1]}],
            "success": [], "failure": [], "unsure": []}


def live_answer(prompt):
    import re
    n = int(re.search(r"〔(\d+)〕美卡论坛 · " + re.escape(TA.T1_TITLE), prompt).group(1))
    ns = int(re.search(r"〔(\d+)〕知识星球美卡101 · CSR stubhub", prompt).group(1))
    return TA.good(n, ns)


def _job(tmp_path, q):
    st = L.Store(tmp_path / "live")
    v = L.start(q, {"routed": "index", "offers": [], "inactive": [], "nodes": []}, actor="alex", principal="feishu:ou_alex",
                now=NOW, store=st, spawn=lambda job: None)
    return st, v["job"]


def _run(st, job, net, push, rn, mkb, left=1500):
    dl = NOW + timedelta(seconds=left)
    return J.run_job(st, job, fetch=net.fetch, search=net.search, push=push, load_star=lambda _sid: TA.STAR,
                     agent=J.make_agent(dl, run_agent_fn=rn, clock=lambda: NOW, log=lambda m: None),
                     judge_agent=J.make_judge(NOW + timedelta(seconds=F.JUDGE_MAX_S), run_agent_fn=rn, clock=lambda: NOW,
                                              log=lambda m: None),
                     extra={"mkb": mkb}, clock=lambda: NOW, sleep=lambda s: None, log=lambda m: None)


# ---------------------------------------------------------------- associative completion (recall)

def test_card_plus_airline_implies_airline_fee_credit():
    # Red if ("商白的西南航空" matched only Southwest + Amex business: method library not located, no airline fee credit search on Zsxq / web):
    # "航空报销" not added / added wording not taken from the word list (English lacks airline fee credit) / added without a card named / added again when the question already has it
    cat = C.load()
    gs = L.groups(Q_SW, cat)
    imp = [g for g in gs if g.get("implied")]
    assert len(imp) == 1 and imp[0]["zh"][0] == "航空报销" and "airline fee credit" in imp[0]["en"]
    assert "airline fee credit" in L.web_with_groups(L.web_query(Q_SW, cat), gs) and "航空报销" in L.star_words(gs)
    assert L.expand(Q_SW, cat) == Q_SW + " 航空报销"
    assert not any(g.get("implied") for g in L.groups("西南航空 春节特价", cat))
    assert sum("航空报销" in g["zh"] for g in L.groups("Amex 商白 航空报销 西南", cat)) == 1
    mcat = M.load()
    assert mcat.match(L.expand(Q_SW, cat)) == "strong" and [n.id for n in mcat.route(L.expand(Q_SW, cat))] == ["card-credit/airline"]
    assert not mcat.match(Q_SW)                                       # without association the method library does not recognise it (why it judged "no matching method")


def test_connector_routes_card_airline_question_to_methods_with_expansion(tmp_path):
    # Red if: the method-library branch of Elsa's deals.search locates by the raw question only -- a sedimented method is "not listed" again when asked
    mkb = FakeMKB([method_view()])
    ctx = SimpleNamespace(actor="alex", principal="feishu:ou_alex", now=lambda: NOW)
    res = D.search({"query": Q_SW}, ctx, mkb=mkb, spawn=lambda job: None, store=L.Store(tmp_path / "live"))
    assert res["lib"] == "methods" and [v["ref"] for v in res["methods"]] == ["M7"] and "航空报销" in mkb.queries[0]
    assert "M7" in res["answer"] and res["live"]["state"] == "started"     # asks how: answer from the DB + still check / search in the background


# ---------------------------------------------------------------- validity judging

def test_judge_check_rules():
    # Red if: a missing / duplicate number, an expired entry judged yes, "enough" without any yes, or valid outside the three values is accepted
    leads = [{"source": "methods", "title": "〔M7〕a", "link": "https://x.example/1", "published": NOW, "text": "a", "excerpt": "a",
              "kb_status": "active"},
             {"source": "methods", "title": "〔M8〕b", "link": "https://x.example/2", "published": NOW, "text": "b", "excerpt": "b",
              "kb_status": "dead"}]
    mat = A.material(leads, {})
    assert F.judge_check(judged([(1, "yes"), (2, "no")], True), mat) is None
    assert "每个编号" in F.judge_check(judged([(1, "yes")], True), mat)
    assert "不能判 yes" in F.judge_check(judged([(1, "no"), (2, "yes")], True), mat)
    assert "至少要有一条 yes" in F.judge_check(judged([(1, "no"), (2, "no")], True), mat)
    assert "三选一" in F.judge_check(judged([(1, "maybe"), (2, "no")], False), mat) or "valid" in F.judge_check(
        judged([(1, "maybe"), (2, "no")], False), mat)
    assert "n 要是" in F.judge_check(judged([(1, "yes"), (3, "no")], False), mat)


# ---------------------------------------------------------------- flow

def test_kb_valid_enough_answers_from_kb_without_live_search(tmp_path):
    # Red if (order required): live sources are searched although valid DB entries suffice / validity not judged first / judged without the thinking tier (Qwen without thinking) /
    # live sources unnamed in the DM (⛔ silently counted as searched) / source rows lack the entry's original link and latest data point date / the record lacks which path was taken
    st, job = _job(tmp_path, Q_SW)
    net, push = TA.Net({}), TA.Push()
    rn = Runner(judge=lambda p: judged([(1, "yes")], True, "11月20日还有人成功"), answer=kb_answer)
    assert _run(st, job, net, push, rn, FakeMKB([method_view()])) == 0
    assert net.urls == [] and [(n, c) for n, c, _t in rn.calls] == [("deals-judge", "qwen"), ("deals-answer", "qwen")]
    assert all(t.think == "high" for _n, _c, t in rn.calls)
    (title, body, _rid), = push.sent
    assert title.endswith("现在最可行的做法") and body.startswith("结论:现在最可行:")
    assert F.KB_SKIP_WHY in body and "没查:" in body and f"{SW_TOPIC}/37" in body and "最近数据点 11月20日" in body
    r = st.load(job)
    assert r["path"] == "kb" and r["kb_judge"]["enough"] is True and r["analysis"] is True and "sediment" not in r


def test_kb_not_enough_live_searches_and_keeps_valid_kb_item_first(tmp_path):
    # Red if: no live search when the DB is not enough / usable DB entries not handed to the summary / unusable methods still in the material
    st, job = _job(tmp_path, TA.Q1123)
    old = method_view(ref="M9", node="card-credit/other", title="CSR StubHub 报销老玩法", status="active",
                      content="CSR stubhub credit 买票", sources=[{"url": "https://www.uscardforum.com/t/topic/1", "kind": "forum",
                                                                   "where": "论坛", "day": "2026-11-01", "verdict": "works"}])
    gone = method_view(ref="M10", node="card-credit/other", title="CSR StubHub 已失效玩法", status="active", content="CSR stubhub 旧路子",
                       sources=[{"url": "https://www.uscardforum.com/t/topic/2", "kind": "forum", "where": "论坛",
                                 "day": "2026-06-01", "verdict": "works"}])
    net, push, mkb = TA.Net(dict(TA.NET_PAGES)), TA.Push(), FakeMKB([old, gone])
    rn = Runner(judge=lambda p: judged([(1, "yes"), (2, "no")], False, "只有老数据点"), answer=live_answer)
    assert _run(st, job, net, push, rn, mkb) == 0
    assert TA.tag("stubhub") in net.urls                              # searched live
    body = push.sent[0][1]
    src = "\n".join(ln for ln in body.splitlines() if ln.startswith("细节:来源"))
    assert src.startswith("细节:来源:〔1〕") and "CSR StubHub 报销老玩法" in src.split("〔2〕")[0]
    assert "已失效玩法" not in body and st.load(job)["path"] == "live"


def test_judge_all_tiers_down_falls_back_to_live_search(tmp_path):
    # Red if: with all four judging tiers down it answers from the DB only (⛔ cannot judge = not enough) or does not search; claude not ahead of agy until month end / not restored after the Claude priority window
    from gideon.agents import enginepref as EP
    st, job = _job(tmp_path, TA.Q1123)
    net, push = TA.Net(dict(TA.NET_PAGES)), TA.Push()
    rn = Runner(judge=None, answer=live_answer)
    _run(st, job, net, push, rn, FakeMKB([method_view(ref="M9", node="card-credit/other", title="CSR StubHub 报销")]))
    assert [c for n, c, _t in rn.calls if n == "deals-judge"] == ["qwen", "codex", "claude", "agy"]
    assert TA.tag("stubhub") in net.urls and st.load(job)["kb_judge"]["done"] is False
    assert push.sent[0][1].startswith("结论:现在最可行:")
    # after the Claude priority window qwen -> codex -> agy -> claude is restored
    from datetime import datetime, timedelta, timezone
    after = datetime.fromtimestamp(EP.claude_first_until() + 60, timezone.utc)
    seen = []
    ag = F.chain_agent("deals-judge", F.JUDGE_KEYS, after + timedelta(minutes=30),
                        run_agent_fn=lambda t, chain: seen.append(chain[0]) or AgentResult(ok=False),
                        clock=lambda: after, log=lambda m: None)
    ag("prompt", lambda d: None)
    assert seen == ["qwen", "codex", "agy", "claude"]


def test_live_answer_is_sedimented_into_methods_kb(tmp_path):
    # Red if (a live summary one day, "not listed" two days later): the summary is not stored / stored under the wrong node (first node of the topic when no channel named) /
    # key not by question concept group (re-asking creates a new entry) / success DP not recorded works with that post's link and date / failure DP recorded dead (condemning the current method) /
    # the DB's own entries written back as sources
    st, job = _job(tmp_path, TA.Q1123)
    net, push, mkb = TA.Net(dict(TA.NET_PAGES)), TA.Push(), FakeMKB()
    _run(st, job, net, push, Runner(answer=live_answer), mkb)
    (method, srcs), = mkb.puts
    assert method["node"] == "card-credit/other" and method["key"].startswith("live:card-credit/other|")
    assert method["steps"] and "实时搜整理" in method["what"] and ("白买" in method["risks"] or "下架" in method["risks"])
    by = {s["url"]: s for s in srcs}
    assert by[f"{TA.T1}/23"]["verdict"] == "works" and by[f"{TA.T1}/23"]["said_at"].startswith("2026-11-21")
    assert by[f"{TA.T1}/24"]["verdict"] == "mention"
    assert all(s["kind"] not in ("kb", "methods") for s in srcs)
    assert st.load(job)["sediment"].startswith("沉淀进方法库 M7")
    st2, job2 = _job(tmp_path / "again", TA.Q1123 + " ")               # same question summarized again: same key (updates the same entry)
    _run(st2, job2, TA.Net(dict(TA.NET_PAGES)), TA.Push(), Runner(answer=live_answer), mkb)
    assert mkb.puts[1][0]["key"] == method["key"]


def test_no_sediment_when_push_unknown_or_degraded(tmp_path):
    # Red if: stored although the DM outcome is unknown (may re-search and push again after 30 min) / the unsynthesized degraded version is stored too
    st, job = _job(tmp_path, TA.Q1123)
    mkb = FakeMKB()
    J.run_job(st, job, fetch=TA.Net(dict(TA.NET_PAGES)).fetch, search=TA.Net().search, push=lambda *a: "unknown",
              load_star=lambda _sid: TA.STAR, agent=J.make_agent(NOW + timedelta(seconds=1500), run_agent_fn=Runner(answer=live_answer),
                                                                 clock=lambda: NOW, log=lambda m: None),
              extra={"mkb": mkb}, clock=lambda: NOW, sleep=lambda s: None, log=lambda m: None)
    assert mkb.puts == [] and "sediment" not in st.load(job)
    st, job = _job(tmp_path / "b", TA.Q1123)
    _run(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push(), Runner(answer=None), mkb)
    assert mkb.puts == [] and st.load(job)["analysis"] is False


def test_started_reply_promises_no_minutes_and_bans_finished_claims():
    # Red if (seen in an Elsa thread): right at the start saying "checked them all, no such offer" passes the exit gate / the placeholder promises "a few minutes"
    need, ban = G.LIVE_SAY["started"]
    assert ban.search("我把常用的优惠论坛、群和网站挨个查了一遍,都没有这类优惠")
    assert "几分钟" not in G.LIVE_TEXT["started"][1] and need.search(G.LIVE_TEXT["started"][0])


# ---------------------------------------------------------------- dev-review round 1

def test_no_sediment_on_dry_run_push_and_state_saved_before_writing(tmp_path):
    # Red if: a dev session in default dry-run (push returns failed) still writes into the real method library / the job is still pushing while writing (process exits then,
    # after the cooldown the same question pushes again)
    st, job = _job(tmp_path, TA.Q1123)
    mkb = FakeMKB()
    _run(st, job, TA.Net(dict(TA.NET_PAGES)), lambda *a: "failed", Runner(answer=live_answer), mkb)
    assert mkb.puts == [] and st.load(job)["push"] == "failed"
    st, job = _job(tmp_path / "b", TA.Q1123)
    seen = []

    class Watch(FakeMKB):
        def put(self, method, sources, *, now=None):
            r = st.load(job)
            seen.append((r["status"], r["push"]))
            return super().put(method, sources, now=now)
    _run(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push(), Runner(answer=live_answer), Watch())
    assert seen == [("done", "succeeded")] and st.load(job)["sediment"].startswith("沉淀进方法库")


def test_no_sediment_without_success_dp(tmp_path):
    # Red if: a method entry is created although the summary says nothing workable (no success DP) -- a mention-only entry is judged valid by MethodKB and listed as usable next time
    def no_win(prompt):
        d = live_answer(prompt)
        return {**d, "success": []}
    st, job = _job(tmp_path, TA.Q1123)
    mkb = FakeMKB()
    _run(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push(), Runner(answer=no_win), mkb)
    assert st.load(job)["analysis"] is True and mkb.puts == [] and "没有成功数据点" in st.load(job)["sediment"]


def test_offer_leads_recheck_dates_and_skip_method_views():
    # Red if: an offer past its end date while queued / running, not yet started, is still judged as active from the DB lookup (model says yes and live search is skipped) /
    # a method view brought in by the foreground via the offers key (M number) is judged again as an offer
    kb = {"valid": [{"ref": "O1", "title": "Amex 商白 开卡", "end_day": "2026-11-22", "status": "active", "link": "https://a.example/1"},
                    {"ref": "O2", "title": "Amex 商白 新开卡", "start_day": "2026-12-01", "status": "active", "link": "https://a.example/2"},
                    {"ref": "O3", "title": "Amex 商白 留存", "end_day": "2026-11-23", "status": "active", "link": "https://a.example/3"},
                    {"ref": "M7", "title": "西南、商白、航空报销", "status": "active", "link": "https://a.example/4"}]}
    leads = F.offer_leads(kb, [], NOW)
    assert [(x["kb_ref"], x["kb_status"]) for x in leads] == [("O1", "expired"), ("O2", "upcoming"), ("O3", "active")]
    mat = A.material(leads, {})
    assert "不能判 yes" in F.judge_check(judged([(1, "yes"), (2, "no"), (3, "no")], True), mat)
    assert "不能判 yes" in F.judge_check(judged([(1, "no"), (2, "yes"), (3, "no")], True), mat)


def test_kb_keep_does_not_hide_same_topic_live_hit_and_needs_link(tmp_path):
    # Red if: a usable method's source is the same forum topic -> the live hit is dropped as duplicate and not read (a fresh expiry reply never reaches the summary) /
    # a usable DB entry without a clickable link put back into leads (whole DM rejected by the exit gate) / the same M number appears again in live method sources
    st, job = _job(tmp_path, TA.Q1123)
    same = method_view(ref="M9", node="card-credit/other", title="CSR StubHub 报销老玩法", content="CSR stubhub credit 买票",
                       sources=[{"url": f"{TA.T1}/5", "kind": "forum", "where": "论坛", "day": "2026-11-01", "verdict": "works"}])
    net, push = TA.Net(dict(TA.NET_PAGES)), TA.Push()
    _run(st, job, net, push, Runner(judge=lambda p: judged([(1, "yes")], False), answer=live_answer), FakeMKB([same]))
    body = push.sent[0][1]
    assert body.startswith("结论:现在最可行:") and TA.T1_TITLE in body and body.count("（M9）") == 1
    st, job = _job(tmp_path / "b", TA.Q1123)
    bare = {**same, "sources": [{"url": "", "kind": "wechat", "where": "群", "day": "2026-11-20", "verdict": "works"}]}
    push = TA.Push()
    _run(st, job, TA.Net(dict(TA.NET_PAGES)), push, Runner(judge=lambda p: judged([(1, "yes")], True), answer=live_answer),
         FakeMKB([bare]))
    assert st.load(job)["path"] == "live" and "（M9）" not in push.sent[0][1]


def test_post_time_year_follows_topic_date():
    # Red if: a reply with month and day only is taken as this year -- summarizing on 12-12, last year's 12-01 reply counts as 11 days ago; floor order across years not carried
    from datetime import datetime, timezone
    now = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)
    th = {"posts": [{"n": 2, "at": "11-25 10:00"}, {"n": 3, "at": "12-01 09:00"}, {"n": 4, "at": "01-03 08:00"}]}
    m = {"lead": {"published": datetime(2025, 11, 20, 18, 0, tzinfo=timezone.utc)}, "thread": th}
    assert F._post_time(m, 3, now).date().isoformat() == "2025-12-01"
    assert F._post_time(m, 4, now).date().isoformat() == "2026-01-03"
    assert F._post_time({"lead": {"published": None}, "thread": th}, 3, now).date().isoformat() == "2026-12-01"


def test_claude_tier_timeout_split_across_accounts():
    # Red if: the Claude tier gives every account the full remaining time (the runner switches on rate limits) -- the judging step exceeds JUDGE_MAX_S
    seen = []

    def rn(task, chain):
        seen.append(task)
        return AgentResult(ok=False, attempts=[Attempt(chain[0], "rate_limited", "x")])
    ag = F.chain_agent("deals-judge", F.JUDGE_KEYS, NOW + timedelta(seconds=400), run_agent_fn=rn, clock=lambda: NOW,
                       log=lambda m: None, chain=("claude",), later_s=0, try_min_s=60, attempt_max_s=300)
    ag("p", lambda d: None)
    assert [(t.timeout_sec, t.max_claude_attempts) for t in seen] == [(200, F.CLAUDE_ACCOUNTS)]


def test_done_reply_for_kb_only_path_does_not_claim_live_search():
    # Red if: the DB sufficed with no live search and the reply still says "just searched live", contradicting the source record in the same reply
    v = L._view("done", {"path": "kb", "leads_n": 2, "analysis": True, "finished_at": NOW.isoformat(), "job": "j"}, NOW)
    assert v["kb_only"] is True
    head, say, _do = G.live_text(v)
    need, ban = G.LIVE_SAY["done_kb"]
    assert "实时搜过" not in head + say and need.search(say) and not ban.search(head + say)
    assert G.live_text({**v, "kb_only": False})[0] == "刚实时搜过"


# ---------------------------------------------------------------- dev-review round 2

def _plan(q, data, mat):
    rec = {"query": q, "groups": L.groups(q, C.load())}
    return F.sediment_plan(rec, data, mat, M.load(), NOW)


def _lead(n, published=NOW):
    return {"lead": {"source": "forum", "link": f"https://www.uscardforum.com/t/x/{n}", "published": published, "title": f"t{n}"}}


def _data(success_ref=1, refs=(1,)):
    return {"conclusion": "c", "refs": list(refs), "steps": [{"text": "s", "refs": list(refs)}],
            "success": [{"ref": success_ref, "post": 1, "quote": "q", "path": "p"}], "failure": [], "unsure": []}


def test_sediment_works_only_from_cited_dated_sources_and_key_keeps_fragments():
    # Red if: a success DP cited by no conclusion / step (maybe another method) is recorded works / a source without post time is stored with the fetch time
    # (the same old excerpt keeps refreshing validity) / "baggage fee" and "seat fee" questions share a key (later overwrites earlier)
    mat = {1: _lead(1), 2: _lead(2)}
    assert _plan(Q_SW, _data(success_ref=2, refs=(1,)), mat) is None
    method, srcs = _plan(Q_SW, _data(), mat)
    assert [s["verdict"] for s in srcs] == ["works"]
    assert _plan(Q_SW, _data(), {1: _lead(1, published=None)}) is None
    k1 = _plan("商白西南航空报销行李费", _data(), mat)[0]["key"]
    k2 = _plan("商白西南航空报销选座费", _data(), mat)[0]["key"]
    assert k1 != k2 and k1 == _plan("商白西南航空报销行李费 ", _data(), mat)[0]["key"]


def test_judge_strips_lone_surrogates():
    # Red if: a lone surrogate in the model's why throws when writing the UTF-8 job record, leaving the job running and the DM unsent
    leads = [{"source": "methods", "title": "〔M7〕a", "link": "https://x.example/1", "published": NOW, "text": "a", "excerpt": "a",
              "kb_status": "active"}]
    mat = A.material(leads, {})
    bad = {"items": [{"n": 1, "valid": "yes", "why": "ok\ud800"}], "enough": True, "why": "够\udfff"}
    v = F.judge("q", mat, lambda p, check: (bad, "qwen 判"), NOW)
    import json
    json.dumps(v, ensure_ascii=False).encode("utf-8")
    assert v["enough"] is True and v["yes"] == [1]


def test_post_time_starts_from_topic_month_day():
    # Red if: a post from December whose first visible reply is in January is recorded as January of the posting year (before the OP)
    from datetime import datetime, timezone
    th = {"posts": [{"n": 2, "at": "01-05 10:00"}]}
    m = {"lead": {"published": datetime(2025, 12, 20, 18, 0, tzinfo=timezone.utc)}, "thread": th}
    assert F._post_time(m, 2, datetime(2026, 12, 12, tzinfo=timezone.utc)).date().isoformat() == "2026-01-05"


def test_kb_enough_needs_every_yes_renderable_and_kb_capped_in_live(tmp_path):
    # Red if: one of the yes entries has no clickable link, is dropped, and the rest still counts as enough to skip live search / DB entries fill the lead slots in live search
    good = method_view(ref="M9", node="card-credit/other", title="CSR StubHub 报销老玩法", content="CSR stubhub credit 买票",
                       sources=[{"url": "https://www.uscardforum.com/t/topic/1", "kind": "forum", "where": "论坛", "day": "2026-11-01",
                                 "verdict": "works"}])
    bare = {**good, "ref": "M10", "title": "CSR StubHub 关键门槛", "sources": [{"url": "", "kind": "wechat", "day": "2026-11-20"}]}
    st, job = _job(tmp_path, TA.Q1123)
    either = lambda p: live_answer(p) if TA.T1_TITLE in p else kb_answer(p)     # the DB path can synthesize too (⛔ not reaching live only through a failed summary)
    _run(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push(), Runner(judge=lambda p: judged([(1, "yes"), (2, "yes")], True), answer=either),
         FakeMKB([good, bare]))
    assert st.load(job)["path"] == "live"
    many = [{**good, "ref": f"M{20 + i}", "title": f"CSR StubHub 报销玩法{i}",
             "sources": [{"url": f"https://www.uscardforum.com/t/topic/{30 + i}", "kind": "forum", "day": "2026-11-01", "verdict": "works"}]}
            for i in range(5)]
    st, job = _job(tmp_path / "b", TA.Q1123)
    push = TA.Push()
    _run(st, job, TA.Net(dict(TA.NET_PAGES)), push, Runner(judge=lambda p: judged([(i, "yes") for i in range(1, 6)], False),
                                                           answer=live_answer), FakeMKB(many))
    assert push.sent[0][1].count("【方法库】") == J.KB_KEEP_MAX and TA.T1_TITLE in push.sent[0][1]


def test_connector_offer_question_not_hijacked_by_implied_credit():
    # Red if: the implied "航空报销" counts as a method topic word and an offer question about a welcome bonus on Southwest goes to the method library
    mcat = M.load()
    q = "Amex 商白用在西南航空的开卡奖励还有吗"
    assert D._wants_methods(L.expand(q), "", "", mcat, orig=q) is False
    assert D._wants_methods(L.expand(Q_SW), "", "", mcat, orig=Q_SW) is True


def test_unsure_reply_for_kb_only_path():
    # Red if: the DB sufficed and the DM outcome is unknown, yet the reply says "searched live by the source table"
    v = L._view("unsure", {"path": "kb", "leads_n": 2, "analysis": True, "finished_at": NOW.isoformat(), "job": "j"}, NOW)
    head, say, _do = G.live_text(v)
    need, ban = G.LIVE_SAY["unsure_kb"]
    assert "实时搜" not in head + say and need.search(say) and not ban.search(head + say)


# ---------------------------------------------------------------- dev-review round 3

def test_pushing_unsure_window_from_claim_for_live_and_buy():
    # Red if: with RUNNING_MAX_S raised to 30 min, a buy job pushed but not recorded (pushing) restarts and pushes again after 30 min /
    # the live search "unconfirmed" window counts from job start (opens early by however late it was claimed)
    from gideon.deals import buy as B
    started = NOW - timedelta(seconds=L.RUNNING_MAX_S + 120)
    claimed = NOW - timedelta(seconds=L.RUNNING_MAX_S + 5)
    rb = {"kind": "buy", "job_key": "k", "status": "pushing", "started_at": started.isoformat(), "claimed_at": claimed.isoformat()}
    assert B.decide([rb], "k", NOW)[0] == "unsure"
    late = NOW - timedelta(seconds=L.RUNNING_MAX_S + L.UNSURE_TTL_S - 60)
    rl = {"status": "pushing", "ask": ["csr"], "started_at": (late - timedelta(seconds=120)).isoformat(), "claimed_at": late.isoformat(),
          "qtype": "method"}
    assert L.decide([rl], ["csr"], NOW)[0] == "unsure"
    gone = (NOW - timedelta(seconds=L.RUNNING_MAX_S + L.UNSURE_TTL_S + 5)).isoformat()
    assert B.decide([{**rb, "started_at": gone, "claimed_at": gone}], "k", NOW)[0] == "new"


def test_kb_brief_drops_overlong_link_and_imply_rules_tolerate_bad_types(tmp_path):
    # Red if: an over-long source link cut to 500 chars is still sent as the original link / a wrong [[imply]] type (with = 42) raises TypeError and no job can be created
    long = "https://x.example/" + "a" * 1200
    b = L.kb_brief({"offers": [{"ref": "O1", "title": "t", "sources": [{"url": long}]},
                               {"ref": "O2", "title": "u", "sources": [{"url": "https://x.example/ok"}]}]})
    assert [v["link"] for v in b["valid"]] == ["", "https://x.example/ok"]
    bad = tmp_path / "s.toml"
    bad.write_text('[[imply]]\ncat = "airline"\nwith = 42\nadd = "航空报销"\n', encoding="utf-8")
    assert L.imply_rules(bad) == []
    bad.write_text('imply = 3\n', encoding="utf-8")
    assert L.imply_rules(bad) == []


def test_live_replies_pass_own_exit_gate_with_inactive_offers():
    # Red if: a DB-sufficient reply containing "有效" is rejected by this gate as an unnumbered suggestion / the just-started reply lost "搜完", an expired DB entry reads as some other progress
    from tests import test_deals_gate as TG
    for live in ({"state": "done", "leads": 2, "analysis": True, "minutes_ago": 3, "job": "j", "kb_only": True},
                 {"state": "unsure", "leads": 2, "analysis": True, "minutes_ago": 3, "job": "j", "kb_only": True},
                 {"state": "started", "minutes_ago": 0, "job": "j"}):
        for offers, inactive in (([], []), ([], [TG.E7]), ([TG.A12], [TG.E7])):
            res = {**TG.RES, "offers": offers, "inactive": inactive, "live": live}
            assert G.problem(G.render(res), TG.ctx(res)) is None, (live["state"], len(offers), len(inactive))


def test_zero_lead_title_says_incomplete_when_sources_failed():
    # Red if: nothing found and sources not fully searched, yet the DM title says the live search found nothing relevant
    rec = {"query": TA.Q1123, "terms": ["csr"], "merchants": []}
    tbl = J.table()
    title = J.compose(TA.Q1123, rec, [], {}, {}, tbl, None, "x", NOW, complete=False)[0]
    assert "没搜全" in title and "没搜到相关的" not in title


# ---------------------------------------------------------------- dev-review 4th re-review (after commit)

def test_kb_only_coverage_reply_passes_own_exit_gate():
    # Red if: with the DB sufficient, the live sources' "not searched: ... (DB has enough)" enters Elsa's answer and, with expired / no valid entries,
    # the exit gate takes that unnumbered "有效" as a suggestion and rejects the progress answer the code itself assembled
    from tests import test_deals_gate as TG
    srcs = F.kb_results(J.table(), {"kb": None}, F.method_leads(FakeMKB([method_view()]), Q_SW, NOW)[1], J.kb_result)
    rec = {"path": "kb", "leads_n": 2, "analysis": True, "finished_at": NOW.isoformat(), "job": "j", "sources": srcs}
    for st in ("done", "unsure"):
        v = L._view(st, rec, NOW)
        assert F.KB_SKIP_WHY in "".join(v["coverage"]["missed"])
        for offers, inactive in (([], []), ([], [TG.E7]), ([TG.A12], [TG.E7])):
            res = {**TG.RES, "offers": offers, "inactive": inactive, "live": v}
            assert G.problem(G.render(res), TG.ctx(res)) is None, (st, len(offers), len(inactive))


def test_sediment_title_never_falls_back_to_raw_query():
    # Red if: the question only matches a merchant / fragment and the sediment title falls back to the raw question (unredacted, card number / mail written into the method library)
    rec = {"query": "csr 报销 a.b@example.com 4111 1111 1111 1111",
           "groups": [{"kind": "merchant", "zh": ["CSR"], "en": []}, {"kind": "chunk", "zh": ["a.b@example.com"], "en": []}]}
    method, _srcs = F.sediment_plan(rec, _data(), {1: _lead(1)}, FakeMKB().cat, NOW) or (None, None)
    if method is None:                    # not located in the catalog = not sedimented, nothing leaks
        return
    assert "@" not in method["title"] and "4111" not in method["title"] and method["title"].startswith("CSR")


def test_method_source_notes_avoid_gate_words():
    # Red if: the method-library source note "N usable methods" enters Elsa's source coverage and the gate rejects the unnumbered "能用"
    for note in (J.method_items(FakeMKB([method_view()]), Q_SW, NOW)[1]["note"], F.method_leads(FakeMKB([method_view()]), Q_SW, NOW)[1]["note"]):
        assert note and not G.LIVE_SAY["done"][1].search(note) and "能用" not in note and "有效" not in note
