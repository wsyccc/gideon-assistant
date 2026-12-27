# -*- coding: utf-8 -*-
"""Replay of one dispatched item's flow: before the move to LangGraph, every branch's "what was called, in what order,
what it ended as" was recorded in the shape of live dispatch records (`fixtures/dispatch_replay.json`, harness `dispatchreplay.py`); after the move compared one by one, not a step off.

Old local `dispatch_history` records only hold the result and the blocker text, not step-by-step input, so the scripts are seam replies hand-written to their shape.
"""
from __future__ import annotations

import json

import pytest

from tests import dispatchreplay as DR

GOLDEN = json.loads(DR.FIXTURE.read_text(encoding="utf-8"))


def test_every_case_has_a_recording():
    # Red if: a script added but not recorded / a script removed with its old recording kept (a branch goes uncompared)
    assert sorted(GOLDEN) == sorted(DR.CASES)


@pytest.mark.parametrize("name", sorted(DR.CASES))
def test_replay(name, tmp_path, monkeypatch):
    # Red if: seam call order / arguments, prompts written into the session, the outcome, or instance fields the queue loop reads on this path differ from the recording
    got = DR.run_case(DR.CASES[name], tmp_path, monkeypatch)
    assert json.loads(json.dumps(got, ensure_ascii=False)) == GOLDEN[name]


def test_replay_walks_every_edge(monkeypatch, tmp_path):
    # Red if: an edge added to the graph / the exit table changed and no replay script walks it (that branch was never compared)
    from gideon.adapters import flowgraph as FG
    from gideon.dev import dispatchflow as DF
    paths: dict[str, list] = {}

    def traced(app, state):
        final, path = FG.trace(app, state, {"recursion_limit": DF.STEP_LIMIT})
        paths.setdefault(app.name, []).append(path)
        return final
    monkeypatch.setattr(DF, "_invoke", traced)
    for n, (name, case) in enumerate(DR.CASES.items()):
        with monkeypatch.context() as mp:
            mp.setenv("GIDEON_STATE_DIR", str(tmp_path / str(n)))
            got = DR.run_case(case, tmp_path, mp)
            assert json.loads(json.dumps(got, ensure_ascii=False)) == GOLDEN[name], name      # tracked run gives the same result
    for name, app in DF.graphs().items():
        assert FG.missing_edges(app, paths[name]) == [], name


@pytest.mark.parametrize("name", ["dispatch-item", "dispatch-session", "dispatch-heal"])
def test_flowchart_in_doc_matches_graph(name):
    # Red if: the graph changed (nodes / edges) without the manual following
    from pathlib import Path

    from gideon.adapters import flowgraph as FG
    from gideon.dev import dispatchflow as DF
    doc = Path(__file__).resolve().parents[1] / "docs" / "design" / "dispatch-flow.md"
    assert FG.doc_problem(DF.graphs()[name], doc, name) is None


def test_many_repair_rounds_still_close_out(monkeypatch, tmp_path):
    # Red if: the graph's own step limit (the old while had none) throws midway through a fix loop with many rounds, never reaching outcome and park
    case = {"max_repairs": 4000, "plan": {"verify": [DR.NOT_DONE]}}
    got = DR.run_case(case, tmp_path, monkeypatch)
    assert got["runs"][0]["outcome"]["detail"].startswith("核验没过,修复 4000 轮仍不过")
    assert any(line.startswith("park ") for line in got["trace"])
