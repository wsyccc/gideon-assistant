# -*- coding: utf-8 -*-
"""Shared subgraph for "tap the Muse approval sheet automatically" (doc docs/design/idle-approval-graph.md): publish,
status check / renewal (keepaliveflow) and price-change relay (buyersflow) share "may we tap → record first → tap (muse.approve reads the screen to verify) → wrap up by result".
Each caller only supplies a sheet object: how to judge, what to record first, how to store each outcome and tell Alex; the graph handles order and branches.
No checkpoint: cross-round state is in the DB (process dies after claim → next round treats the DB record as outcome unknown, ⛔ no re-tap).

A sheet needs: guard() → None = may tap / anything else = do not tap (that is the result; what must be stored and sent is done inside); claim() → (muse.approve expectation,
request_id), "about to tap" is recorded here; click(expect, rid) → executor's (status, result, message); and the wrap-ups per result
not_run(status, msg) / unknown(status, msg) / allow(res) / vanished(res) / deny(res) / skip(res), whose return value is that of `run`."""
from __future__ import annotations

import contextvars
import functools
from typing import Any, TypedDict

from ..adapters import flowgraph as FG
from . import publish as P

FLOW = "idle-muse-approval"
DECIDED = ("allow", "deny", "none")


class ApprovalState(TypedDict, total=False):
    sheet: Any
    blocked: bool
    expect: dict
    rid: str
    status: str
    res: dict
    msg: str
    out: Any


def guard(s: ApprovalState) -> dict:
    out = s["sheet"].guard()
    return {"blocked": out is not None, "out": out}


def claim(s: ApprovalState) -> dict:
    expect, rid = s["sheet"].claim()
    return {"expect": expect, "rid": rid}


def click(s: ApprovalState) -> dict:
    status, res, msg = s["sheet"].click(s["expect"], s["rid"])
    return {"status": status, "res": res, "msg": msg}


def not_run(s: ApprovalState) -> dict:
    return {"out": s["sheet"].not_run(s["status"], s["msg"])}


def unknown(s: ApprovalState) -> dict:
    return {"out": s["sheet"].unknown(s["status"], s["msg"])}


def allow(s: ApprovalState) -> dict:
    return {"out": s["sheet"].allow(s["res"])}


def vanished(s: ApprovalState) -> dict:
    return {"out": s["sheet"].vanished(s["res"])}


def deny(s: ApprovalState) -> dict:
    return {"out": s["sheet"].deny(s["res"])}


def skip(s: ApprovalState) -> dict:
    return {"out": s["sheet"].skip(s["res"])}


def after_guard(s: ApprovalState) -> str:
    return "blocked" if s.get("blocked") else "go"


def verdict(s: ApprovalState) -> str:
    """Executor status + sheet verdict → which way: not acted / unknown / tapped allow / no sheet on screen / tapped deny / unrecognised, not tapped."""
    if s["status"] in P.NOT_RUN:
        return "not_run"
    if s["status"] != "succeeded":
        return "unknown"
    d = s["res"].get("decision")
    return d if d in DECIDED else "skip"


@functools.cache
def graph() -> Any:
    nodes = {f.__name__: f for f in (guard, claim, click, not_run, unknown, allow, vanished, deny, skip)}
    ends = ("not_run", "unknown", "allow", "vanished", "deny", "skip")
    return FG.build(ApprovalState, nodes, entry="guard", name=FLOW,
                    edges=[("claim", "click"), *((n, FG.END) for n in ends)],
                    branches={"guard": (after_guard, {"blocked": FG.END, "go": "claim"}),
                              "click": (verdict, {"not_run": "not_run", "unknown": "unknown", "allow": "allow",
                                                  "none": "vanished", "deny": "deny", "skip": "skip"})})


def isolated(app: Any, state: dict) -> Any:
    """For resale graphs nested in each other: run in an empty context → the final `out`. ⛔ No inherited outer run config: the publish graph has a PG checkpoint,
    an inner graph invoked directly would be checkpointed as a subgraph (sheet / store objects into the DB, rejected by the secret check), and recursion_limit leaks in too."""
    return contextvars.Context().run(app.invoke, state).get("out")


def run(sheet: Any) -> Any:
    return isolated(graph(), {"sheet": sheet})
