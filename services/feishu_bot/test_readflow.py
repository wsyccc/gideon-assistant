# -*- coding: utf-8 -*-
"""The "read material + escalate" subgraph (docs/design/read-loop-flow.md): each edge + the three caps + the hard step limit.
Business criteria (quote check / exit gate / delegated search terms) are in test_answer_effort.py / test_sysagent.py."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from feishu_bot import readflow as RF
from gideon.adapters import flowgraph as FG

DOC = Path(__file__).resolve().parents[2] / "docs" / "design" / "read-loop-flow.md"


class Job:
    """Fake hooks: verdicts handed out in judging order (exhausted = rejected); reads ask for the same batch every time."""

    def __init__(self, *verdicts, chain=("codex", "claude"), rounds=1, retry_last=False, reads=(), backend=None, down_at=()):
        self.verdicts, self.chain, self.rounds, self.retry_last = list(verdicts), chain, rounds, retry_last
        self.reads, self.backend, self.down_at = list(reads), backend, down_at
        self.runs, self.attached, self.whys, self.freshed, self.judged = [], [], [], 0, []

    def run(self, task, chain):
        self.runs.append((task, chain))
        return SimpleNamespace(ok=len(self.runs) not in self.down_at, backend=self.backend or chain[0], data={"n": len(self.runs)})

    def prepare(self, why):
        self.whys.append(list(why))
        return "base"

    def fresh(self):
        self.freshed += 1

    def wants(self, data, rnd, done):
        return list(self.reads)

    def attach(self, task, reads, rnd):
        self.attached.append(rnd)
        return f"{task}+r", [f"item{len(self.attached)}"]

    def judge(self, s):
        self.judged.append({"here": s["here"], "data": s["data"], "got": list(s["got"])})
        v = self.verdicts.pop(0) if self.verdicts else "rejected"
        out = {"verdict": v}
        if v == "accepted":
            out["out"] = f"ans@{self.chain[s['here']]}"
        elif v == "seed":
            out["reads"] = ["searched"]
        else:
            out["why"] = [f"why{len(self.judged)}"]
        return out


def trace(job):
    return FG.trace(RF.app(), {"job": job}, {"recursion_limit": RF.step_limit(job)})


# ---------------------------------------------------------------- edge by edge

# red if either exit of route_asked changes
def test_route_asked():
    assert FG.route(RF.app(), "ask", {"failed": True}) == FG.END
    assert FG.route(RF.app(), "ask", {"failed": False}) == "plan"


# red if the read-loop cap is removed from this edge (only looking at reads)
@pytest.mark.parametrize("reads,rnd,rounds,want", [(["r"], 0, 1, "read"), (["r"], 1, 2, "read"), (["r"], 1, 1, "judge"),
                                                   (["r"], 2, 2, "judge"), (["r"], 0, 0, "judge"), ([], 0, 2, "judge")])
def test_route_planned_limits_rounds(reads, rnd, rounds, want):
    assert FG.route(RF.app(), "plan", {"job": Job(rounds=rounds), "reads": reads, "rnd": rnd}) == want


# one line goes red each for: no one-time cap on delegated search / wrong last-tier criterion / no one-time cap on retry
@pytest.mark.parametrize("state,retry_last,want", [
    ({"verdict": "accepted", "here": 0}, False, FG.END),
    ({"verdict": "seed", "seeded": False, "here": 0}, False, "seed"),
    ({"verdict": "seed", "seeded": True, "here": 0}, False, "advance"),
    ({"verdict": "rejected", "here": 0}, True, "advance"),
    ({"verdict": "rejected", "here": 1}, True, "retry"),
    ({"verdict": "rejected", "here": 1, "retried": True}, True, FG.END),
    ({"verdict": "rejected", "here": 1}, False, FG.END)])
def test_route_judged(state, retry_last, want):
    assert FG.route(RF.app(), "judge", {"job": Job(retry_last=retry_last), **state}) == want


# red if any conditional edge is never walked
def test_every_conditional_edge_walked():
    jobs = [Job("accepted", reads=["a"]), Job("seed", "accepted"), Job("rejected", "rejected", "accepted", retry_last=True),
            Job(), Job(down_at=(1,))]
    paths = [trace(j)[1] for j in jobs]
    assert FG.missing_edges(RF.app(), paths) == []
    assert paths[0] == ["ask", "plan", "read", "plan", "judge"]
    assert paths[1] == ["ask", "plan", "judge", "seed", "judge"]
    assert paths[2] == ["ask", "plan", "judge", "advance", "ask", "plan", "judge", "retry", "ask", "plan", "judge"]
    assert paths[4] == ["ask"]


# ---------------------------------------------------------------- whole-graph behaviour

# reading: follow-ups only ask the answering tier (red if changed to the rest of the chain); judge once rounds run out (red if one more read)
def test_reads_follow_up_same_tier_up_to_rounds():
    job = Job("accepted", rounds=2, reads=["a"], backend="claude")
    assert RF.run(job) == "ans@claude"
    assert [c for _, c in job.runs] == [("codex", "claude"), ("claude",), ("claude",)]
    assert [t for t, _ in job.runs] == ["base", "base+r", "base+r+r"] and job.attached == [0, 1]
    assert job.judged[0]["got"] == ["item1", "item2"] and job.judged[0]["data"] == {"n": 3}


# follow-up got no answer = the empty answer goes to judge (red if the previous answer is reused)
def test_failed_follow_up_is_judged_as_empty():
    job = Job("accepted", reads=["a"], down_at=(2,))
    RF.run(job)
    assert job.judged[0]["data"] == {}


# tier switch: start at the next tier, reading material and round count reset, rejection reason carried into the next prompt (red if any is not cleared)
def test_next_tier_starts_clean_with_reasons():
    job = Job("rejected", "accepted", reads=["a"])
    assert RF.run(job) == "ans@claude"
    assert [c for _, c in job.runs] == [("codex", "claude"), ("codex",), ("claude",), ("claude",)]
    assert job.runs[2][0] == "base" and job.judged[1]["got"] == ["item2"] and job.attached == [0, 0]
    assert job.whys == [[], ["why1"]] and job.freshed == 2


# the last tier is retried only once; retry_last=False never retries (red if the cap is lifted)
@pytest.mark.parametrize("retry_last,asks", [(True, 3), (False, 2)])
def test_last_tier_retry_once(retry_last, asks):
    job = Job(retry_last=retry_last)
    assert RF.run(job) is None and len(job.runs) == asks


# judge keeps asking for delegated search, only one search per tier start (red if seeded is not recorded)
def test_seed_once_per_attempt_without_further_reads():
    job = Job("seed", "seed", "accepted", rounds=0)
    assert RF.run(job) == "ans@claude"
    assert [c for _, c in job.runs] == [("codex", "claude"), ("codex",), ("claude",)]


# the whole runner chain failing = None, stop there (red if it keeps escalating); empty chain calls no model
def test_down_and_empty_chain():
    job = Job("accepted", down_at=(1,))
    assert RF.run(job) is None and len(job.runs) == 1 and not job.judged
    empty = Job("accepted", chain=())
    assert RF.run(empty) is None and empty.runs == []


# the answering backend not in the chain (e.g. API credit) counts as the last tier (red if counted as tier 0)
def test_unknown_backend_counts_as_last_tier():
    job = Job(backend="openai_api")
    assert RF.run(job) is None and len(job.runs) == 1 and job.judged[0]["here"] == 1


# broken routing (the read edge always reads again) is stopped by the hard step limit; without recursion_limit it would run thousands of model calls
def test_broken_route_stops_at_step_limit(monkeypatch):
    def route_planned(s):
        return "read"
    monkeypatch.setattr(RF, "route_planned", route_planned)
    RF.app.cache_clear()
    job = Job(reads=["a"])
    try:
        with pytest.raises(RecursionError):
            RF.run(job)
        assert len(job.runs) <= RF.step_limit(job)
    finally:
        monkeypatch.undo()
        RF.app.cache_clear()


# the longest legal path completes (red if the step limit is too small): every tier fully read + delegated search + last-tier retry
def test_step_limit_covers_longest_path():
    job = Job(*["seed", "rejected"] * 4, chain=("codex", "agy", "claude"), rounds=2, retry_last=True, reads=["a"])
    assert RF.run(job) is None and len(job.judged) == 8


# red if the graph changed but the doc did not
def test_doc_matches_graph():
    assert FG.doc_problem(RF.app(), DOC, RF.NAME) is None
