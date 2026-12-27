# -*- coding: utf-8 -*-
"""Deals Q&A / background live-search job = two LangGraph graphs (doc docs/design/deals-flow-graph.md):
Q&A graph `live.AskFlow` (kb → judge → kb_synth / gather → read → synth), job graph `live.JobFlow` (claim → answer → tally → compose →
begin → push → [sediment] → report). One test per conditional edge, every path of both graphs run + `missing_edges == []`, diagrams checked against the doc;
also covers a follow-on bug (a "how to get this deal" question where the model wrote no summary and only the fallback leads were sent → recorded failed,
retryable). Behaviour replay rests on the existing test_deals_live / flow / answer / reply_to / owncard all passing unchanged. Fixtures reuse
tests/test_deals_flow.py."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.deals import live as L
from gideon.deals import sources as S
from tests import test_deals_answer as TA
from tests import test_deals_flow as TF

J, F = TA.J, TF.F
NOW = TA.NOW
ROOT = Path(__file__).resolve().parents[1]
ASK, JOB = J.graphs()


def quiet(_m):
    return None


def agents(rn, judge=True):
    """(summary agent, validity-judge agent | None), both via flow.chain_agent → fake runner."""
    a = J.make_agent(NOW + timedelta(seconds=1500), run_agent_fn=rn, clock=lambda: NOW, log=quiet)
    j = J.make_judge(NOW + timedelta(seconds=F.JUDGE_MAX_S), run_agent_fn=rn, clock=lambda: NOW, log=quiet) if judge else None
    return a, j


def ask_trace(tmp_path, q, net, rn, mkb, judge=True):
    st, job = TF._job(tmp_path, q)
    agent, judge_agent = agents(rn, judge)
    app = J.AskFlow(st.load(job), J.table(), fetch=net.fetch, search=net.search, load_star=lambda _sid: TA.STAR, now=NOW,
                    sleep=lambda s: None, log=quiet, extra={"mkb": mkb}, agent=agent, judge_agent=judge_agent).build()
    return FG.trace(app, {})


def job_trace(st, job, net, push, rn, mkb, clock=lambda: NOW):
    agent, judge_agent = agents(rn)
    app = J.JobFlow(st, job, fetch=net.fetch, search=net.search, push=push, agent=agent, load_star=lambda _sid: TA.STAR,
                    extra={"mkb": mkb}, clock=clock, sleep=lambda s: None, log=quiet, judge_agent=judge_agent).build()
    return FG.trace(app, {})


def old_and_dead_methods():
    old = TF.method_view(ref="M9", node="card-credit/other", title="CSR StubHub 报销老玩法", status="active",
                         content="CSR stubhub credit 买票", sources=[{"url": "https://www.uscardforum.com/t/topic/1", "kind": "forum",
                                                                      "where": "论坛", "day": "2026-11-01", "verdict": "works"}])
    gone = TF.method_view(ref="M10", node="card-credit/other", title="CSR StubHub 已失效玩法", status="active", content="CSR stubhub 旧路子",
                          sources=[{"url": "https://www.uscardforum.com/t/topic/2", "kind": "forum", "where": "论坛",
                                    "day": "2026-06-01", "verdict": "works"}])
    return [old, gone]


# ------------------------------------------------------------------ each conditional edge (changing one edge's target / condition turns its case red)

@pytest.mark.parametrize("src,state,dst", [
    ("kb", {"verdict": "no_model"}, "gather"),
    ("kb", {"verdict": "empty"}, "gather"),
    ("kb", {"verdict": "found"}, "judge"),
    ("judge", {"verdict": "enough"}, "kb_synth"),
    ("judge", {"verdict": "short"}, "gather"),
    ("kb_synth", {"verdict": "made"}, FG.END),
    ("kb_synth", {"verdict": "unmade"}, "gather"),
])
def test_ask_routes(src, state, dst):
    # Red if: validity judged with no model / nothing in the DB; live search although judged enough / DB answer only although not enough; live search although the DB summary worked / stops although it failed
    assert FG.route(ASK, src, state) == dst


@pytest.mark.parametrize("src,state,dst", [
    ("claim", {"verdict": "gone"}, FG.END),
    ("claim", {"verdict": "claimed"}, "answer"),
    ("begin", {"verdict": "lost"}, FG.END),
    ("begin", {"verdict": "pushing"}, "push"),
    ("push", {"data": {"x": 1}, "unmade": "", "info": {"path": "live"}, "st": "succeeded"}, "sediment"),
    ("push", {"data": {"x": 1}, "unmade": "", "info": {"path": "live"}, "st": "unknown"}, "report"),
    ("push", {"data": {"x": 1}, "unmade": "", "info": {"path": "live"}, "st": "failed"}, "report"),
    ("push", {"data": {"x": 1}, "unmade": "", "info": {"path": "kb"}, "st": "succeeded"}, "report"),
    ("push", {"data": {"x": 1}, "unmade": "整理没过出口核对", "info": {"path": "live"}, "st": "succeeded"}, "report"),
    ("push", {"data": None, "unmade": "", "info": {"path": "live"}, "st": "succeeded"}, "report"),
])
def test_job_routes(src, state, dst):
    # Red if: runs although not claimable / pushes although the pre-push check failed; an unconfirmed DM (unknown / dry-run failed), a DB answer or a fallback version also goes into the method library
    assert FG.route(JOB, src, state) == dst


# ------------------------------------------------------------------ whole graph: every path once, all conditional edges covered

def test_every_path_and_no_missing_edges(tmp_path):
    # Red if: the nodes of a path changed (searched more / judged less / push missed / sediment missed / no check before push); a new conditional edge is untested (missing_edges non-empty).
    # all scenarios run in one case (xdist uses separate processes, ⛔ do not split into cases that each check)
    asks, jobs = [], []
    # Q&A graph ① no validity model (peek default) = old path: live search directly
    net = TA.Net(dict(TA.NET_PAGES))
    s, p = ask_trace(tmp_path / "a1", TA.Q1123, net, TF.Runner(answer=TF.live_answer), TF.FakeMKB(), judge=False)
    assert p == ["kb", "gather", "read", "synth"] and s["info"]["path"] == "live" and s["data"] is not None
    asks.append(p)
    # ② model wired, nothing in the DB → no judging, live search directly
    rn = TF.Runner(judge=lambda _p: TF.judged([(1, "yes")], True), answer=TF.live_answer)
    s, p = ask_trace(tmp_path / "a2", TA.Q1123, TA.Net(dict(TA.NET_PAGES)), rn, TF.FakeMKB())
    assert p == ["kb", "gather", "read", "synth"] and s["info"]["kb_n"] == 0 and [n for n, _c, _t in rn.calls] == ["deals-answer"]
    asks.append(p)
    # ③ DB is enough → only the DB summary, ⛔ no live search
    net = TA.Net({})
    rn = TF.Runner(judge=lambda _p: TF.judged([(1, "yes")], True, "11月20日还有人成功"), answer=TF.kb_answer)
    s, p = ask_trace(tmp_path / "a3", TF.Q_SW, net, rn, TF.FakeMKB([TF.method_view()]))
    assert p == ["kb", "judge", "kb_synth"] and s["info"]["path"] == "kb" and net.urls == [] and s["threads"] == {}
    asks.append(p)
    # ④ DB not enough → live search, DB items judged doable go first, those judged not doable are dropped
    rn = TF.Runner(judge=lambda _p: TF.judged([(1, "yes"), (2, "no")], False, "只有老数据点"), answer=TF.live_answer)
    s, p = ask_trace(tmp_path / "a4", TA.Q1123, TA.Net(dict(TA.NET_PAGES)), rn, TF.FakeMKB(old_and_dead_methods()))
    assert p == ["kb", "judge", "gather", "read", "synth"] and s["leads"][0]["title"].startswith("〔M9〕")
    assert not any("已失效玩法" in x["title"] for x in s["leads"]) and s["dropped"] == {"M10"}
    asks.append(p)
    # ⑤ DB judged enough but the summary failed → live search as usual
    net = TA.Net(dict(TA.NET_PAGES))
    rn = TF.Runner(judge=lambda _p: TF.judged([(1, "yes")], True), answer=None)
    s, p = ask_trace(tmp_path / "a5", TF.Q_SW, net, rn, TF.FakeMKB([TF.method_view()]))
    assert p == ["kb", "judge", "kb_synth", "gather", "read", "synth"] and s["info"]["path"] == "live" and s["data"] is None
    asks.append(p)
    assert FG.missing_edges(ASK, asks) == [], FG.missing_edges(ASK, asks)

    full = ["claim", "answer", "tally", "compose", "begin", "push"]
    # job graph ① live search summarized, DM delivered → goes into the method library
    st, job = TF._job(tmp_path / "j1", TA.Q1123)
    mkb = TF.FakeMKB()
    s, p = job_trace(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push(), TF.Runner(answer=TF.live_answer), mkb)
    assert p == [*full, "sediment", "report"] and s["rc"] == 0 and len(mkb.puts) == 1
    assert st.load(job)["status"] == "done" and st.load(job)["sediment"].startswith("沉淀进方法库")
    jobs.append(p)
    # ② run again after claimed → does not run
    s, p = job_trace(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push(), TF.Runner(answer=TF.live_answer), mkb)
    assert p == ["claim"] and s["rc"] == 1 and len(mkb.puts) == 1
    jobs.append(p)
    # ③ DM result unknown → not added to the library
    st, job = TF._job(tmp_path / "j3", TA.Q1123)
    mkb = TF.FakeMKB()
    s, p = job_trace(st, job, TA.Net(dict(TA.NET_PAGES)), lambda *a: "unknown", TF.Runner(answer=TF.live_answer), mkb)
    assert p == [*full, "report"] and s["rc"] == 0 and mkb.puts == [] and st.load(job)["push"] == "unknown"
    jobs.append(p)
    # ④ ran past RUNNING_MAX_S (a replacement job may have started) → pre-push check fails, no push
    st, job = TF._job(tmp_path / "j4", TA.Q1123)
    times = iter([NOW] + [NOW + timedelta(seconds=L.RUNNING_MAX_S + 60)] * 5)
    push = TA.Push()
    s, p = job_trace(st, job, TA.Net(dict(TA.NET_PAGES)), push, TF.Runner(answer=TF.live_answer), TF.FakeMKB(), clock=lambda: next(times))
    assert p == ["claim", "answer", "tally", "compose", "begin"] and s["rc"] == 1 and push.sent == []
    assert st.load(job)["status"] == "running"
    jobs.append(p)
    assert FG.missing_edges(JOB, jobs) == [], FG.missing_edges(JOB, jobs)


def test_answer_crash_pushes_not_searched_and_records_failed(tmp_path, monkeypatch):
    # Red if: an unexpected error in the Q&A graph → job stuck running and no DM arrives; or the DM / record says it was searched (⛔ cached 6 hours)
    monkeypatch.setattr(J, "pick", lambda *a, **k: 1 / 0)
    st, job = TF._job(tmp_path, TA.Q1123)
    push = TA.Push()
    s, p = job_trace(st, job, TA.Net(dict(TA.NET_PAGES)), push, TF.Runner(answer=TF.live_answer), TF.FakeMKB())
    assert p == ["claim", "answer", "tally", "compose", "begin", "push", "report"] and s["verdict"] == "reported"
    r = st.load(job)
    assert r["status"] == "failed" and r["sources"]["uscardforum"]["status"] == "failed" and len(push.sent) == 1


def test_graph_definition_error_is_not_swallowed_as_search_failure(tmp_path, monkeypatch):
    # Red if (dev-review round 1): a definition / routing error in the Q&A graph (FlowError, hits every job) is also swallowed by the answer node as "this search failed",
    # each question gets a "search failed" DM and nobody sees the bug
    def after_kb(s):
        return "bad label"
    monkeypatch.setattr(J.AskFlow, "after_kb", staticmethod(after_kb))
    st, job = TF._job(tmp_path, TA.Q1123)
    push = TA.Push()
    with pytest.raises(FG.FlowError):
        TF._run(st, job, TA.Net(dict(TA.NET_PAGES)), push, TF.Runner(answer=TF.live_answer), TF.FakeMKB())
    assert push.sent == []
    # graph definition error (a lambda router, compile refuses): raise before claiming, ⛔ the record must not stay running for half an hour (dev-review round 2)
    monkeypatch.setattr(J.AskFlow, "after_kb", staticmethod(lambda s: "found"))
    st, job = TF._job(tmp_path / "def", TA.Q1123)
    with pytest.raises(FG.FlowError):
        TF._run(st, job, TA.Net(dict(TA.NET_PAGES)), push, TF.Runner(answer=TF.live_answer), TF.FakeMKB())
    assert push.sent == [] and not st.load(job).get("claimed_at")


def test_peek_answer_flow_raises_node_errors(tmp_path, monkeypatch):
    # Red if: peek (answer_flow used directly) swallows node errors and prints a fake "search failed" (ops cannot see the real error)
    monkeypatch.setattr(J, "pick", lambda *a, **k: 1 / 0)
    st, job = TF._job(tmp_path, TA.Q1123)
    with pytest.raises(ZeroDivisionError):
        J.answer_flow(st.load(job), J.table(), fetch=TA.Net(dict(TA.NET_PAGES)).fetch, search=TA.Net().search,
                      load_star=lambda _sid: TA.STAR, now=NOW, sleep=lambda s: None, log=quiet)


def test_flowcharts_match_design_doc():
    # Red if: the graph changed (node or edge added / removed, target changed) but the doc's diagram did not
    doc = ROOT / "docs/design/deals-flow-graph.md"
    assert FG.doc_problem(ASK, doc, J.ASK_FLOW) is None
    assert FG.doc_problem(JOB, doc, J.JOB_FLOW) is None


# ------------------------------------------------------------------ a "how" question not summarized → retryable

def test_method_question_model_failed_is_retryable(tmp_path):
    # Red if: the model fails temporarily on a "how" question and only fallback leads are sent, yet the job is recorded done because it has leads and is reused for 6 hours without re-summarizing
    assert S.qtype(TA.Q1123) == "method"
    st, job = TF._job(tmp_path, TA.Q1123)
    push = TA.Push()
    assert TF._run(st, job, TA.Net(dict(TA.NET_PAGES)), push, TF.Runner(answer=None), TF.FakeMKB()) == 0
    r = st.load(job)
    assert len(push.sent) == 1 and r["leads_n"] > 0 and r["analysis"] is False and r["push"] == "succeeded"
    assert r["status"] == "failed"
    assert L.decide(st.all(), r["ask"], NOW + timedelta(minutes=5), method=True)[0] == "failed"
    assert L.decide(st.all(), r["ask"], NOW + timedelta(minutes=11), method=True)[0] == "new"


def test_retryable_only_for_method_with_model(tmp_path):
    # Red if: the fix also marks "summarized", "not a how question" or "no model at all" as retryable (pointless re-search every 10 minutes)
    st, job = TF._job(tmp_path / "ok", TA.Q1123)                        # summarized → done
    TF._run(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push(), TF.Runner(answer=TF.live_answer), TF.FakeMKB())
    assert st.load(job)["status"] == "done" and st.load(job)["analysis"] is True
    q = "chase csr 的 stubhub 报销"                                      # asks what there is (list), model did not summarize → still done
    assert S.qtype(q) == "list"
    st, job = TF._job(tmp_path / "list", q)
    TF._run(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push(), TF.Runner(answer=None), TF.FakeMKB())
    assert st.load(job)["leads_n"] > 0 and st.load(job)["status"] == "done"
    st, job = TF._job(tmp_path / "nomodel", TA.Q1123)                  # no model (agent=None) → still done
    TA._run(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push())
    assert st.load(job)["leads_n"] > 0 and st.load(job)["status"] == "done"
    # the model answered but failed the check (next time would be much the same) → still done, ⛔ no re-search every 10 minutes to send the same fallback
    st, job = TF._job(tmp_path / "bad", TA.Q1123)
    TF._run(st, job, TA.Net(dict(TA.NET_PAGES)), TA.Push(), TF.Runner(answer=lambda _p: {"conclusion": ""}), TF.FakeMKB())
    r = st.load(job)
    assert r["leads_n"] > 0 and r["analysis_why"].startswith(TF.A.WHY_BAD) and r["status"] == "done"
