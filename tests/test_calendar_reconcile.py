# -*- coding: utf-8 -*-
"""Calendar reconcile subgraph: src/gideon/calendar_reconcile.py. Fake Job, only checks which steps run; the three real Jobs' behaviour is in their own tests.
Each comment says which change turns it red."""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon import calendar_reconcile as RC
from gideon.adapters import flowgraph as FG
from gideon.core.executor import BeforeEffectError

DOC = Path(__file__).resolve().parents[1] / "docs" / "design" / "calendar-reconcile.md"


class Fake(RC.Job):
    def __init__(self, level=RC.FULL, steps=0, dry=False, boom=0):
        self.level_is, self.n, self.dry, self.boom, self.log = level, steps, dry, boom, []

    def source(self):
        return self.level_is

    def current(self):
        self.log.append(("current", self.frozen))

    def observe(self):
        self.log.append(("observe",))

    def plan(self):
        def apply(step):
            i = step.data
            if i + 1 == self.boom:
                raise BeforeEffectError("cannot write")
            self.log.append(("write", i))
        return [RC.Step("update", apply=apply, data=i, preview=f"will write {i}") for i in range(self.n)]

    def readback(self):
        self.log.append(("readback",))

    def persist(self):
        self.log.append(("persist",))


def walk(job):
    return FG.trace(RC.app(), {"job": job})[1]


HEAD = ["read_source", "read_current", "observe_revoke", "make_plan"]
CASES = {
    "full-write": (dict(steps=2), HEAD + ["write_step", "write_step", "readback", "persist"]),
    "partial-freezes": (dict(level=RC.PARTIAL), ["read_source", "freeze"] + HEAD[1:] + ["persist"]),
    "absent-stops": (dict(level=RC.ABSENT, steps=2), ["read_source"]),
    "dry": (dict(steps=2, dry=True), HEAD + ["preview", "persist"]),
    "nothing": (dict(), HEAD + ["persist"]),
}


@pytest.mark.parametrize("name", CASES)
def test_each_path(name):
    # Red if: any branch is wired wrong (writes with a source missing / doesn't freeze when missing or partial / dry reaches a write / enters the write node with no segments)
    kw, want = CASES[name]
    assert list(walk(Fake(**kw))) == want


def test_every_conditional_edge_is_covered():
    # Red if: a conditional edge is added with no case walking it
    assert FG.missing_edges(RC.app(), [walk(Fake(**kw)) for kw, _ in CASES.values()]) == []


@pytest.mark.parametrize("src,state,dst", [
    ("read_source", {"job": Fake()}, "read_current"),
    ("make_plan", {"job": Fake()}, "persist"),
    ("write_step", {"job": Fake(), "i": 0}, "readback"),
])
def test_route_edges(src, state, dst):
    # Red if: labels returned by router functions don't match the exit tables
    state["job"].steps = []
    assert FG.route(RC.app(), src, state) == dst


def test_routes_by_job_state():
    # Red if: the criteria branching on source / dry / remaining segments are inverted
    partial, absent = Fake(), Fake()
    partial.level, absent.level = RC.PARTIAL, RC.ABSENT
    assert FG.route(RC.app(), "read_source", {"job": partial}) == "freeze"
    assert FG.route(RC.app(), "read_source", {"job": absent}) == FG.END
    job = Fake()
    job.steps = [RC.Step("hold")]
    assert FG.route(RC.app(), "make_plan", {"job": job}) == "write_step"
    assert FG.route(RC.app(), "write_step", {"job": job, "i": 0}) == "write_step"
    job.dry = True
    assert FG.route(RC.app(), "make_plan", {"job": job}) == "preview"


def test_one_step_per_node_in_plan_order_and_frozen_flag():
    # Red if: one node writes several segments / order scrambled / a partial source doesn't set frozen
    job = RC.run(Fake(level=RC.PARTIAL, steps=3))
    assert job.log == [("current", True), ("observe",), ("write", 0), ("write", 1), ("write", 2), ("readback",), ("persist",)]


def test_dry_run_previews_without_applying():
    # Red if: dry-run calls apply (real write)
    job = RC.run(Fake(steps=2, dry=True))
    assert [x for x in job.log if x[0] == "write"] == [] and [s.lines for s in job.steps] == [["will write 0"], ["will write 1"]]


def test_error_from_a_write_keeps_its_type_and_stops():
    # Red if: a node exception is wrapped into another type (executor can't tell "not written" from "outcome unknown") / writes the next segment after an error
    job = Fake(steps=3, boom=2)
    with pytest.raises(BeforeEffectError):
        RC.run(job)
    assert [x for x in job.log if x[0] in ("write", "readback", "persist")] == [("write", 0)]


def test_runs_inside_another_checkpointed_graph():
    # Red if: plain app.invoke inherits the outer (executor write graph) checkpointer → the Job object can't be stored
    from typing import TypedDict

    class S(TypedDict, total=False):
        n: int

    def inner(_s):
        return {"n": len(RC.run(Fake(steps=2)).log)}
    outer = FG.build(S, {"inner": inner}, entry="inner", edges=[("inner", FG.END)], checkpointer=FG.memory_checkpointer())
    assert FG.run_thread(outer, "recon-test", "1", {}).values["n"] == 6


def test_design_doc_mermaid_matches_graph():
    # Red if: the graph changes and the doc doesn't
    assert FG.doc_problem(RC.app(), DOC, "calendar-reconcile") is None


def test_oversized_plan_is_refused_before_any_write():
    # Red if: a very long plan hits the step cap halfway, skipping readback and persisting, while dry-run doesn't show it
    for dry in (False, True):
        job = Fake(steps=RC.MAX_STEPS + 1, dry=dry)
        with pytest.raises(BeforeEffectError):
            RC.run(job)
        assert [x for x in job.log if x[0] == "write"] == []
    ok = RC.run(Fake(steps=RC.MAX_STEPS))                       # a plan at the cap completes (cap is generous enough)
    assert ok.log[-1] == ("persist",) and ok.log[-2] == ("readback",)
