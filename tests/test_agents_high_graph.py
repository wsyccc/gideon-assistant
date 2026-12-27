# -*- coding: utf-8 -*-
"""The level=high graph `high.HighFlow` (bl-15981f1b, spec docs/design/agents-high-graph.md): one test per conditional edge,
every path of the whole graph runs once + missing_edges == [], flowchart matches the spec, boundaries settled during the migration (cap 0 / large cap / blank draft).
Behaviour identical to the old version is locked by tests/test_agents_high.py (unchanged); all models are fake backends."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.agents import high as H
from gideon.agents import runner as AR

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs/design/agents-high-graph.md"


class Seq:
    """Fake backend returning results in call order (the last one repeats); records the prompts received."""
    def __init__(self, name, outs):
        self.name, self.outs, self.prompts = name, list(outs), []

    def run(self, task, **kw):
        self.prompts.append(task.prompt)
        o = self.outs.pop(0) if len(self.outs) > 1 else self.outs[0]
        return o if not isinstance(o, str) else (AR.Attempt(self.name, "ok"), o)


def down(name):
    return Seq(name, [AR.Attempt(name, "unavailable", "down")])


def verdict(v, c=""):
    return json.dumps({"verdict": v, "comments": c}, ensure_ascii=False)


def task():
    return AR.AgentTask(name="t", prompt="how to handle this alert", level="high", expect="text")


def flow(qwen, codex, claude=None, *, draft=None, log=None):
    t = task()
    rt = dataclasses.replace(t, level="normal", expect="json", required_keys=("verdict",), name="t-review")
    return H.HighFlow(t, {"qwen": qwen, "codex": codex, "claude": claude or down("claude"), "agy": down("agy")},
                      rt, draft=draft, log=log)


def rows(p):
    return [json.loads(x) for x in p.read_text().splitlines()]


@pytest.fixture
def app(tmp_path):
    return flow(Seq("qwen", ["x"]), Seq("codex", ["x"]), log=tmp_path / "h.jsonl").build()


# ---------------------------------------------------------------- each conditional edge

@pytest.mark.parametrize("state,want", [
    ({"verdict": "drafted", "max_rounds": 2}, "review"),        # plan → review (going straight to finish → red)
    ({"verdict": "no_plan", "max_rounds": 2}, "finish"),        # no plan → verdict (drafter_unavailable)
    ({"verdict": "drafted", "max_rounds": 0}, "finish"),        # cap 0: no review at all (dropping the no_rounds branch → red)
])
def test_after_draft_routes(app, state, want):
    assert FG.route(app, "draft", state) == want


@pytest.mark.parametrize("state,want", [
    ({"verdict": "pass", "rnd": 1, "max_rounds": 2}, "finish"),        # pass stops
    ({"verdict": "down", "rnd": 1, "max_rounds": 2}, "finish"),        # all reviewers down ⛔ revise again
    ({"verdict": "concerns", "rnd": 1, "max_rounds": 2}, "revise"),    # concerns and under the cap → revise
    ({"verdict": "concerns", "rnd": 2, "max_rounds": 2}, "finish"),    # cap reached (>= changed to > → one extra revision, red)
    ({"verdict": "concerns", "rnd": 3, "max_rounds": 2}, "finish"),
])
def test_after_review_routes(app, state, want):
    assert FG.route(app, "review", state) == want


@pytest.mark.parametrize("state,want", [
    ({"verdict": "revised"}, "review"),       # back to review after revising (returning finish → red)
    ({"verdict": "failed"}, "finish"),        # revision failed → verdict revise_failed
])
def test_after_revise_routes(app, state, want):
    assert FG.route(app, "revise", state) == want


def test_router_labels_distinguish_same_target(app):
    # labels going to the same destination stay distinguishable (missing_edges reconciles by label): renaming / merging labels → red
    assert H.HighFlow.after_draft({"verdict": "drafted", "max_rounds": 0}) == "no_rounds"
    assert H.HighFlow.after_draft({"verdict": "no_plan"}) == "no_plan"
    assert H.HighFlow.after_review({"verdict": "concerns", "rnd": 2, "max_rounds": 2}) == "capped"
    assert H.HighFlow.after_review({"verdict": "down", "rnd": 1, "max_rounds": 2}) == "down"


# ---------------------------------------------------------------- every path of the whole graph (run in one case, missing_edges reconciliation)

def test_every_path_end_to_end_and_no_edge_missed(tmp_path):
    # Red if: any path takes a wrong node / wrong verdict, or a newly added edge has no scenario (missing_edges non-empty)
    cases = [   # (name, qwen outputs, codex outputs, cap, expected path, expected verdict)
        ("no_plan", [AR.Attempt("qwen", "unavailable")], [AR.Attempt("codex", "unavailable")], 2,
         ["draft", "finish"], "drafter_unavailable"),
        ("no_rounds", ["plan"], [verdict("pass")], 0, ["draft", "finish"], "unconverged"),
        ("pass", ["plan"], [verdict("pass", "ok")], 2, ["draft", "review", "finish"], "approved"),
        ("down", ["plan"], [AR.Attempt("codex", "unavailable")], 2, ["draft", "review", "finish"], "reviewer_unavailable"),
        ("revised", ["v1", "v2"], [verdict("concerns", "no rollback"), verdict("pass")], 2,
         ["draft", "review", "revise", "review", "finish"], "approved"),
        ("capped", ["v1", "v2"], [verdict("concerns", "not ok")], 2,
         ["draft", "review", "revise", "review", "finish"], "unconverged"),
        ("failed", ["v1", AR.Attempt("qwen", "invalid_output", "truncated")],     # codex as drafter also fails while revising
         [verdict("concerns", "not ok"), AR.Attempt("codex", "unavailable")], 2,
         ["draft", "review", "revise", "finish"], "revise_failed"),
    ]
    paths = []
    for name, qo, co, mr, want_path, want in cases:
        f = flow(Seq("qwen", qo), Seq("codex", co), log=tmp_path / f"{name}.jsonl")
        final, path = FG.trace(f.build(), {"max_rounds": mr})
        assert list(path) == want_path, name
        assert f.result(final).verdict == want, name
        paths.append(path)
    assert FG.missing_edges(f.build(), paths) == []


def test_mermaid_matches_design_doc(app):
    # Red if: the graph changed (node / edge / label) but the flowchart in the spec didn't
    assert FG.doc_problem(app, DOC, H.FLOW) is None


def test_nodes_are_named_small_functions(app):
    # Red if: a node / router is a lambda or over 150 lines (build rejects on the spot, FlowError)
    assert set(app.get_graph().nodes) >= {"draft", "review", "revise", "finish"}


# ---------------------------------------------------------------- boundaries settled during the migration

def test_large_max_rounds_runs_all_rounds(tmp_path):
    # cap 20 never converging takes 41 steps: too low a hard limit (e.g. a fixed 25) → GraphRecursionError, red
    q, cx = Seq("qwen", ["v"]), Seq("codex", [verdict("concerns", "still not ok")])
    r = H.run_high(task(), {"qwen": q, "codex": cx, "claude": down("claude")}, max_rounds=20, log=tmp_path / "h.jsonl")
    assert r.verdict == "unconverged" and len(cx.prompts) == 20 and len(r.rounds) == 20


def test_runaway_loop_is_stopped_by_hard_cap(tmp_path, monkeypatch):
    # a broken router that never caps (replaced here with always concerns): run_high's recursion_limit raises within a few steps.
    # without recursion_limit → langgraph's default ten thousand steps, the reviewer is called thousands of times before stopping, red
    def never_capped(s):
        return "concerns"
    monkeypatch.setattr(H.HighFlow, "after_review", staticmethod(never_capped))
    q, cx = Seq("qwen", ["v"]), Seq("codex", [verdict("concerns", "still not ok")])
    with pytest.raises(Exception) as e:
        H.run_high(task(), {"qwen": q, "codex": cx, "claude": down("claude")}, max_rounds=3, log=tmp_path / "h.jsonl")
    assert type(e.value).__name__ == "GraphRecursionError" and len(cx.prompts) <= 10


def test_zero_rounds_is_unconverged_without_review(tmp_path):
    # cap 0 matches the old version: no review, unconverged, plan included, final row rounds=0 (going to review → red)
    cx = Seq("codex", [verdict("pass")])
    r = H.run_high(task(), {"qwen": Seq("qwen", ["plan"]), "codex": cx, "claude": down("claude")}, max_rounds=0,
                   log=tmp_path / "h.jsonl")
    assert r.verdict == "unconverged" and r.plan == "plan" and cx.prompts == [] and r.rounds == []
    assert [x["stage"] for x in rows(tmp_path / "h.jsonl")] == ["draft", "final"]
    assert rows(tmp_path / "h.jsonl")[-1]["rounds"] == 0


def test_blank_draft_asks_qwen_without_bogus_provided_row(tmp_path):
    # old version: an all-blank draft both called Qwen and logged a provided row; when Qwen failed too, slicing plan=None raised TypeError.
    # now: a blank draft = none given, only Qwen is called; Qwen fails → drafter_unavailable (reverting the strip check to `if draft` → red)
    q = Seq("qwen", ["Qwen plan"])
    r = H.run_high(task(), {"qwen": q, "codex": Seq("codex", [verdict("pass")]), "claude": down("claude")},
                   draft="  \n", log=tmp_path / "h.jsonl")
    assert r.approved and r.plan == "Qwen plan" and len(q.prompts) == 1
    assert [x.get("attempts") for x in rows(tmp_path / "h.jsonl") if x["stage"] == "draft"] != ["provided"]
    assert "provided" not in [x.get("attempts") for x in rows(tmp_path / "h.jsonl")]
    r2 = H.run_high(task(), {"qwen": down("qwen"), "codex": down("codex"), "claude": down("claude")},
                    draft="   ", log=tmp_path / "h2.jsonl")
    assert r2.verdict == "drafter_unavailable"


def test_provided_draft_is_stripped_and_skips_qwen(tmp_path):
    # caller gave a draft: Qwen not called, logged as provided, the stripped draft goes to review (dropping the provided branch → Qwen is called, red)
    q, cx = Seq("qwen", ["unused"]), Seq("codex", [verdict("pass")])
    r = H.run_high(task(), {"qwen": q, "codex": cx, "claude": down("claude")}, draft="  draft body \n", log=tmp_path / "h.jsonl")
    assert r.approved and r.plan == "draft body" and q.prompts == [] and "draft body" in cx.prompts[0]
    assert rows(tmp_path / "h.jsonl")[0]["attempts"] == "provided"


def test_reviewer_down_after_concerns_keeps_last_reviewer_and_revised_plan(tmp_path):
    # round 1 codex has concerns, after revising all reviewers are down in round 2: verdict reviewer_unavailable, plan is the revised one, reviewer is still the last successful one
    # (the failed review step overwriting reviewer / losing the revised plan → red)
    cx = Seq("codex", [verdict("concerns", "add rollback"), AR.Attempt("codex", "unavailable")])
    r = H.run_high(task(), {"qwen": Seq("qwen", ["v1", "v2"]), "codex": cx, "claude": down("claude")},
                   max_rounds=3, log=tmp_path / "h.jsonl")
    assert r.verdict == "reviewer_unavailable" and r.plan == "v2" and r.reviewer == "codex"
    assert [x["verdict"] for x in r.rounds] == ["concerns", "none"]


def test_result_without_status_raises():
    # graph finished without a verdict (a new edge bypassing draft) ⛔ silently treated as some verdict
    with pytest.raises(RuntimeError):
        H.HighFlow.result({"verdict": "x"})


def test_revised_then_approved_records_mistakebook(tmp_path, monkeypatch):
    # passed only after revision → one mistake book entry, qwen_output = draft, final = revised; finish not recording / recording the wrong version → red
    from gideon.agents import mistakebook as MB
    got = []
    monkeypatch.setattr(MB, "safe_record", lambda **kw: got.append(kw))
    cx = Seq("codex", [verdict("concerns", "no rollback"), verdict("pass")])
    H.run_high(task(), {"qwen": Seq("qwen", ["v1", "v2"]), "codex": cx, "claude": down("claude")}, log=tmp_path / "h.jsonl")
    assert len(got) == 1 and got[0]["qwen_output"] == "v1" and got[0]["final_answer"] == "v2"
    assert "no rollback" in got[0]["reason"]
    got.clear()
    H.run_high(task(), {"qwen": Seq("qwen", ["v1"]), "codex": Seq("codex", [verdict("pass")]), "claude": down("claude")},
               log=tmp_path / "h2.jsonl")
    assert got == []                      # passed first time: not recorded
