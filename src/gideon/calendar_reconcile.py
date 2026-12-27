# -*- coding: utf-8 -*-
"""Calendar reconcile subgraph: read source → read existing → observe revocations → plan → [dry / write step by step] → read-back wrap-up → persist.
Feature card `docs/features/calendar-reconcile.md`, guide (flowchart) `docs/design/calendar-reconcile.md`.

Shared by `connectors/school_day.py::sync` (school-day time blocks), `school_activity.py::sync` (school activity days) and
`calendar_same.py::ensure` (identify the same event before writing). Each writes a `Job` (what to read, compute, write); the graph only decides which step runs.

**No checkpointer** (`FG.invoke_detached`, not inherited even when nested in the executor write graph): cross-run truth is each job's state file and executor receipts,
every run re-reads and recomputes everything; never resume a half-done old plan mid-graph (ETag / situation have changed). Node exceptions propagate unchanged to the caller
(the `BeforeEffectError` / retryable / unknown distinction is preserved).
The adapter (langgraph) takes seconds to import, so load it only when building / running the graph: importing this module from the three Job modules (also imported for pure functions) stays cheap.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from .core.executor import BeforeEffectError

FULL, PARTIAL, ABSENT = "full", "partial", "absent"      # source: complete / missing or damaged (freeze revocations) / none (skip the whole run)
MAX_STEPS = 1000                                         # max plan steps per run (normally a few to a few dozen); over it, refuse before writing
STEP_LIMIT = MAX_STEPS + 20                              # hard graph limit: one per written step + fixed nodes


@dataclass
class Step:
    """One plan step. apply = write it (**at most one** external write + record state); None = just a sentence (hold)."""
    action: str                                          # create | update | delete | hold
    apply: Callable[[Step], None] | None = None
    lines: list[str] = field(default_factory=list)       # what this step says (appended after writing, in plan order)
    preview: str = ""                                    # what dry-run says
    data: Any = None


class Job:
    """One reconcile run. Subclasses override the steps they need; not overridden = nothing to do."""
    dry = False
    frozen = False                                       # source missing / damaged: no revocations, no edits to existing
    level = FULL
    steps: list[Step] = []

    def source(self) -> str:
        return FULL

    def freeze(self) -> None:
        self.frozen = True

    def current(self) -> None:
        """Read existing entries."""

    def observe(self) -> None:
        """Observe revocations (revoke only after two in a row)."""

    def plan(self) -> list[Step]:
        return []

    def preview(self, step: Step) -> None:
        if step.preview:
            step.lines.append(step.preview)

    def write(self, step: Step) -> None:
        if step.apply is not None:
            step.apply(step)

    def readback(self) -> None:
        """Post-write wrap-up: classify read-back results / report conflicts."""

    def persist(self) -> None:
        """Persist / produce the result."""


class _S(TypedDict, total=False):
    job: Job
    i: int


def read_source(s: _S) -> dict:
    job = s["job"]
    job.level = job.source()
    return {"i": 0}


def freeze(s: _S) -> dict:
    s["job"].freeze()
    return {}


def read_current(s: _S) -> dict:
    s["job"].current()
    return {}


def observe_revoke(s: _S) -> dict:
    s["job"].observe()
    return {}


def make_plan(s: _S) -> dict:
    steps = s["job"].plan()
    if len(steps) > MAX_STEPS:                           # never hit the hard limit mid-write (skips read-back / persist); dry-run refuses too
        raise BeforeEffectError(f"this run's plan has {len(steps)} steps, over {MAX_STEPS}; nothing written; check the source first")
    s["job"].steps = steps
    return {}


def preview(s: _S) -> dict:
    for step in s["job"].steps:
        s["job"].preview(step)
    return {}


def write_step(s: _S) -> dict:
    s["job"].write(s["job"].steps[s["i"]])
    return {"i": s["i"] + 1}


def readback(s: _S) -> dict:
    s["job"].readback()
    return {}


def persist(s: _S) -> dict:
    s["job"].persist()
    return {}


def route_source(s: _S) -> str:
    return s["job"].level


def route_plan(s: _S) -> str:
    job = s["job"]
    if not job.steps:
        return "idle"
    return "dry" if job.dry else "write"


def route_next(s: _S) -> str:
    return "more" if s["i"] < len(s["job"].steps) else "done"


def build() -> Any:
    from .adapters import flowgraph as FG
    return FG.build(
        _S,
        {"read_source": read_source, "freeze": freeze, "read_current": read_current, "observe_revoke": observe_revoke,
         "make_plan": make_plan, "preview": preview, "write_step": write_step, "readback": readback,
         "persist": persist},
        entry="read_source",
        edges=[("freeze", "read_current"), ("read_current", "observe_revoke"), ("observe_revoke", "make_plan"),
               ("preview", "persist"), ("readback", "persist"), ("persist", FG.END)],
        branches={"read_source": (route_source, {FULL: "read_current", PARTIAL: "freeze", ABSENT: FG.END}),
                  "make_plan": (route_plan, {"write": "write_step", "dry": "preview", "idle": "persist"}),
                  "write_step": (route_next, {"more": "write_step", "done": "readback"})},
        name="calendar-reconcile")


_APP: Any = None


def app() -> Any:
    global _APP
    if _APP is None:
        _APP = build()
    return _APP


def run(job: Job) -> Job:
    from .adapters import flowgraph as FG
    FG.invoke_detached(app().with_config(recursion_limit=STEP_LIMIT), {"job": job})
    return job
