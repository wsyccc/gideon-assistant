# -*- coding: utf-8 -*-
"""Shared agent fallback for calendar capabilities: a successful agent verdict is labelled "agent verdict + basis"; if all
three tiers fail it honestly says "cannot judge" and pushes one Bark (request_id deduped per situation + day). Uses only
injected fake run_agent_fn / push; no real network (tests/conftest.py seals outbound access).
Situations / verdicts / labels are Chinese by design (they are shown to the owner)."""
from __future__ import annotations

from datetime import date

from gideon.agents.runner import AgentResult, Attempt
from gideon.connectors import calendar_fallback as CF

TODAY = date(2026, 10, 20)


def fake_ok(text: str):
    def run(task):
        return AgentResult(ok=True, backend="codex", text=text,
                            attempts=[Attempt("qwen", "unavailable", "not deployed"), Attempt("codex", "ok")])
    return run


def fake_all_fail():
    def run(task):
        return AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable", "not deployed"),
                                               Attempt("codex", "rate_limited", "rate limited"),
                                               Attempt("claude", "failed", "auth failed")])
    return run


def test_judge_success_labels_agent_verdict_with_basis():
    # Red if: a successful verdict is not labelled "agent verdict + basis", or the model text is rewritten/truncated
    out = CF.judge(name="calendar.events", situation="来源拉不到", evidence="HA unreachable",
                   today=TODAY, run_agent_fn=fake_ok("可能是 HA 重启,等一会再试。依据:连接被拒绝。"))
    assert out["judged"] is True
    assert out["label"] == CF.LABEL_JUDGED == "agent 判读+依据"
    assert out["verdict"] == "可能是 HA 重启,等一会再试。依据:连接被拒绝。"
    assert "codex:ok" in out["attempts"]


def test_judge_all_backends_fail_reports_honestly_and_pushes_once():
    # Red if: all tiers fail but a verdict is faked, or the owner is not alerted
    pushed = []
    push = lambda title, body, rid: pushed.append((title, body, rid)) or "succeeded"
    out = CF.judge(name="calendar.events", situation="来源拉不到", evidence="HA unreachable",
                   today=TODAY, run_agent_fn=fake_all_fail(), push=push)
    assert out["judged"] is False
    assert out["label"] == CF.LABEL_UNJUDGED
    assert "判不了" in out["verdict"] and "已提醒 Alex" in out["verdict"]
    assert len(pushed) == 1
    title, body, rid = pushed[0]
    assert "判不了" in title and "来源拉不到" in body


def test_judge_empty_text_counts_as_not_judged():
    # Red if: ok=True with an empty answer counts as a successful verdict
    pushed = []
    push = lambda title, body, rid: pushed.append((title, body, rid)) or "succeeded"
    out = CF.judge(name="school.day_status", situation="条目不认识", evidence="e",
                   today=TODAY, run_agent_fn=fake_ok("   "), push=push)
    assert out["judged"] is False and len(pushed) == 1


def test_request_id_stable_for_same_situation_same_day():
    # Red if: the same situation on the same day changes request_id and pushes again (no dedupe)
    pushed = []
    push = lambda title, body, rid: pushed.append(rid) or "succeeded"
    CF.judge(name="calendar.events", situation="来源拉不到", evidence="e1",
             today=TODAY, run_agent_fn=fake_all_fail(), push=push)
    CF.judge(name="calendar.events", situation="来源拉不到", evidence="e2 different evidence text",
             today=TODAY, run_agent_fn=fake_all_fail(), push=push)
    assert pushed[0] == pushed[1]   # evidence does not affect request_id; only name + situation + day do


def test_judge_never_raises_when_run_agent_fn_itself_is_buggy():
    # Red if: run_agent_fn itself raises an unexpected exception (an environment bug, not the normal unavailable/failed
    # path) and judge() lets it escape: the fallback becomes more dangerous than the problem it covers, and could even
    # turn the drift branch (whose read already succeeded) into a failure.
    pushed = []
    push = lambda title, body, rid: pushed.append((title, body, rid)) or "succeeded"

    def broken_run_agent(task):
        raise RuntimeError("unexpected environment error (e.g. corrupt codex config)")

    out = CF.judge(name="calendar.events", situation="读出时间不合理", evidence="e",
                   today=TODAY, run_agent_fn=broken_run_agent, push=push)
    assert out["judged"] is False and "判不了" in out["verdict"]
    assert len(pushed) == 1   # the owner was still alerted honestly instead of crashing


def test_judge_never_raises_when_final_push_itself_is_buggy():
    # Red if: after all tiers fail, the final owner push itself has a bug (e.g. an Executor/Store internal error)
    # and that new exception masks the "cannot judge" result that should be returned.
    out = CF.judge(name="calendar.events", situation="来源拉不到", evidence="e",
                   today=TODAY, run_agent_fn=fake_all_fail(),
                   push=lambda *a: (_ for _ in ()).throw(RuntimeError("the Bark push path itself blew up")))
    assert out["judged"] is False and "判不了" in out["verdict"]


def test_request_id_differs_for_different_situation_or_day():
    pushed = []
    push = lambda title, body, rid: pushed.append(rid) or "succeeded"
    CF.judge(name="calendar.events", situation="来源拉不到", evidence="e",
             today=TODAY, run_agent_fn=fake_all_fail(), push=push)
    CF.judge(name="calendar.events", situation="读出时间不合理", evidence="e",
             today=TODAY, run_agent_fn=fake_all_fail(), push=push)
    CF.judge(name="calendar.events", situation="来源拉不到", evidence="e",
             today=date(2026, 10, 21), run_agent_fn=fake_all_fail(), push=push)
    assert len(set(pushed)) == 3
