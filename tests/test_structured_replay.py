# -*- coding: utf-8 -*-
"""Old/new replay tool for structured output (gideon.dev.structured_replay): fake run_fn, no network, no pool quota."""
from __future__ import annotations

from gideon.agents.base import AgentResult, Attempt
from gideon.dev import structured_replay as SR

CASE = [("旧的从 2026-12-26 起停", "stop", "2026-12-26", "")]


class Flaky:
    """First reply has a choice of the wrong kind, the re-ask with the reason gets it right; records every prompt."""

    def __init__(self):
        self.prompts = []

    def __call__(self, task, **kw):
        self.prompts.append(task.prompt)
        data = ({"choice": "stop", "from": "2026-12-26", "resume": ""} if "没通过校验" in task.prompt else
                {"choice": "停掉", "from": "2026-12-26", "resume": ""})
        return AgentResult(ok=True, backend="codex", data=data, text=str(data), attempts=[Attempt("codex", "ok")])


def test_replay_clash_counts_reasks_and_success_for_old_and_new():
    # Red if: the new way does not re-ask (good drops to 0) / the old way gets re-asked (reasks non-zero) / call counts or success rate are wrong
    res = SR.replay_clash(CASE, run_fn=Flaky())
    old, new = res["old"], res["new"]
    assert (old["n"], old["good"], old["reasks"], old["calls"]) == (1, 0, 0, 1)      # old: choice unchecked, only downstream check_reply rejects -> this run fails
    assert (new["n"], new["good"], new["reasks"], new["calls"]) == (1, 1, 1, 2) and new["good_rate"] == 1.0
    assert new["rows"][0]["backends"] == ["codex", "codex"]


def test_legacy_deals_agent_matches_old_contract(monkeypatch):
    # Red if: the old-way comparison differs from the pre-change behaviour (note lacks attempt number / rejection reason) -- the comparison is then not credible
    from gideon.agents import runner as AR
    from gideon.deals import extract as X
    monkeypatch.setattr(AR, "active_chain", lambda chain=AR.CHAIN, now=None: tuple(chain))
    seq = [{"offers": [], "lookups": [], "queries": []}] * 2
    calls = []

    def run(task, chain):
        calls.append(task.prompt)
        return AgentResult(ok=True, backend=chain[0], data=seq[len(calls) - 1] if len(calls) <= 2 else seq[0],
                           attempts=[Attempt(chain[0], "ok")])
    verdicts = iter(["bad", None])
    ag = SR.legacy_deals_agent(run_agent_fn=run, log=lambda m: None)
    data, note = ag("prompt " + X.RETRY_AT, lambda d: next(verdicts), X.KEYS)
    assert data == seq[0] and "attempt 2" in note and "被代码核对打回" in calls[1]


def test_meter_counts_calls_and_summarize_rates():
    # Red if: Meter counts too few / too many calls; summarize counts a run without re-ask as a re-ask
    m = SR.Meter(lambda task, **kw: AgentResult(ok=True, backend="qwen"))
    m(None), m(None)
    assert m.calls == 2 and m.backends == ["qwen", "qwen"]
    s = SR.summarize([{"parsed": True, "good": True, "calls": 1, "seconds": 1.0}, {"parsed": True, "good": False, "calls": 3, "seconds": 2.0}])
    assert s["reasks"] == 2 and s["good_rate"] == 0.5 and s["seconds"] == 3.0


def test_empty_choice_case_is_not_correct_when_nothing_parsed():
    # Red if: for a case expecting "cannot tell", a whole-chain failure / unparseable reply also counts as correct (inflated accuracy)
    bad = lambda task, **kw: AgentResult(ok=False, attempts=[Attempt("codex", "timeout", "x")])
    res = SR.replay_clash([("嗯", "", "", "")], run_fn=bad)
    assert res["old"]["good"] == 0 and res["new"]["good"] == 0 and res["new"]["parsed"] == 0


def test_meter_counts_model_calls_across_chain_attempts():
    # Red if: repeated model calls from downgrading within one run are not counted
    m = SR.Meter(lambda task, **kw: AgentResult(ok=True, backend="claude", attempts=[Attempt("qwen", "invalid_output"), Attempt("claude", "ok")]))
    m(None)
    assert m.calls == 1 and m.model_calls == 2
