# -*- coding: utf-8 -*-
"""Shared "read + escalate" subgraph on the cloud side (manual docs/design/read-loop-flow.md).

Elsa's deep answer (`deepanswer.escalate`) and system-thread investigation (`sysagent.investigate`) use the same graph:
start a tier → if it asks to read, run the reads and ask the same tier again (at most `rounds` rounds) → code verdict (accept / search once for it / reject) → next tier / one more rejection on the last / give up.

The graph only decides which step comes next; prompts, running reads and the exit gate live on the caller's `job`:
- `chain` / `run(task, chain=…)`: tier order for this run and one model call; `rounds`: max reads per tier at the model's request; `retry_last`: reject the last tier once more;
- `prepare(why) -> task`, `fresh()` (clear the tier's evidence log on switching), `wants(data, rnd, done) -> reads`,
  `attach(task, reads, rnd) -> (task with results, items read)`;
- `judge(state) -> {"verdict": accepted | seed | rejected, "out" / "reads" / "why": …}`。

No checkpointer (`FG.invoke_detached`): done when the message is done; everything run is read-only, so a process death reruns the whole message, ⛔ never resumes mid-graph.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any, TypedDict

from gideon.adapters import flowgraph as FG

NAME = "read-loop"


class Reading(TypedDict, total=False):
    job: Any
    start: int          # tier index this run starts from
    here: int           # tier that actually answered
    failed: bool        # none of the runner's remaining chain answered
    task: Any           # this tier's prompt (read results appended)
    data: dict          # this tier's latest answer
    rnd: int            # rounds already read for this tier at the model's request
    reads: list         # to be read next
    done: list          # read for this tier at the model's request
    got: list           # items read by this tier
    seeded: bool        # code already searched for this tier
    retried: bool       # last tier already rejected once
    why: list           # reasons for the last rejection (into the next prompt)
    verdict: str
    out: Any


def ask(s: Reading) -> dict:
    """Start a tier: runner degrades down the chain from start, noting which tier answered; this tier's read state is reset."""
    job, start = s["job"], s.get("start", 0)
    task = job.prepare(s.get("why") or [])
    res = job.run(task, chain=job.chain[start:])
    if not res.ok:
        return {"failed": True}
    here = job.chain.index(res.backend) if res.backend in job.chain[start:] else len(job.chain) - 1
    job.fresh()
    return {"failed": False, "here": here, "task": task, "data": res.data or {}, "rnd": 0, "reads": [], "done": [], "got": [],
            "seeded": False}


def route_asked(s: Reading) -> str:
    return "down" if s["failed"] else "answered"


def plan(s: Reading) -> dict:
    return {"reads": s["job"].wants(s["data"], s["rnd"], s["done"])}


def route_planned(s: Reading) -> str:
    """The read loop's cap is on this edge: another round only if the model asks and this tier has rounds left."""
    return "read" if s["reads"] and s["rnd"] < s["job"].rounds else "judge"


def _again(s: Reading) -> tuple[Any, list, dict]:
    """Run s["reads"], append the results to the prompt, ask the **same tier** again; no answer this time = empty answer (judge rejects it)."""
    job = s["job"]
    task, items = job.attach(s["task"], s["reads"], s["rnd"])
    res = job.run(task, chain=(job.chain[s["here"]],))
    return task, items, (res.data or {}) if res.ok else {}


def read(s: Reading) -> dict:
    task, items, data = _again(s)
    return {"task": task, "data": data, "rnd": s["rnd"] + 1, "done": s["done"] + s["reads"], "got": s["got"] + items}


def judge(s: Reading) -> dict:
    return s["job"].judge(s)


def route_judged(s: Reading) -> str:
    """Exit and escalation caps are both on this edge: one code search per tier; next tier until the chain ends; the last tier is rejected once more only with retry_last."""
    if s["verdict"] == "accepted":
        return "accepted"
    if s["verdict"] == "seed" and not s["seeded"]:
        return "seed"
    job = s["job"]
    if s["here"] < len(job.chain) - 1:
        return "next"
    return "retry" if job.retry_last and not s.get("retried") else "exhausted"


def seed(s: Reading) -> dict:
    """Code reads for the model (the reads judge picked), results go back to the same tier, judged right after the answer (⛔ no more reads at the model's request)."""
    _, _, data = _again(s)
    return {"data": data, "seeded": True}


def advance(s: Reading) -> dict:
    return {"start": s["here"] + 1}


def retry(s: Reading) -> dict:
    return {"start": s["here"], "retried": True}


@lru_cache(maxsize=1)
def app():
    nodes = {f.__name__: f for f in (ask, plan, read, judge, seed, advance, retry)}
    return FG.build(
        Reading, nodes, entry="ask",
        edges=[("read", "plan"), ("seed", "judge"), ("advance", "ask"), ("retry", "ask")],
        branches={"ask": (route_asked, {"answered": "plan", "down": FG.END}),
                  "plan": (route_planned, {"read": "read", "judge": "judge"}),
                  "judge": (route_judged, {"accepted": FG.END, "seed": "seed", "next": "advance", "retry": "retry",
                                           "exhausted": FG.END})},
        name=NAME)


def step_limit(job) -> int:
    """Hard step cap (bounds a broken route; langgraph defaults to ten thousand): at most 2×rounds+6 steps per tier start, at most "chain length + 1" starts."""
    return (2 * job.rounds + 6) * (len(job.chain) + 1)


def run(job) -> Any:
    """Run once → accepted answer (judge's out); empty chain / all runners failed / no tier accepted = None."""
    if not job.chain:
        return None
    return FG.invoke_detached(app().with_config(recursion_limit=step_limit(job)), {"job": job}).get("out")
