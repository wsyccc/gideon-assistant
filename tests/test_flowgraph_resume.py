# -*- coding: utf-8 -*-
"""run_thread(resume=…) is idempotent and resumes by interrupt id (docs/design/graph-checkpoint.md, cases of run_thread).

Same decision card tapped twice / Feishu redelivery: the second resume returns ran=False as is (⛔ raising "cannot resume" / "is running elsewhere");
the button payload carries the interrupt id and only that one is answered; several pending interrupts without an id are refused with an explanation.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace as N
from typing import TypedDict

import pytest

from gideon.adapters import flowgraph as FG


class S(TypedDict, total=False):
    item: str
    answer: str
    applied: str


def _app(cp, log, gate: threading.Event | None = None, started: threading.Event | None = None):
    def ask(s):
        return {"answer": FG.interrupt({"question": s["item"]})}

    def apply(s):
        if started:
            started.set()
        if gate:
            gate.wait(5)
        log.append(s["answer"])
        return {"applied": s["answer"]}
    return FG.build(S, {"ask": ask, "apply": apply}, entry="ask", edges=[("ask", "apply"), ("apply", FG.END)], checkpointer=cp)


def test_repeat_resume_after_done_returns_current_not_error():
    # Red if: tapping the same card again (thread done) raises FlowError "cannot resume", or runs apply again (side effects replayed)
    cp, log = FG.memory_checkpointer(), []
    app = _app(cp, log)
    r = FG.run_thread(app, "demo", "d1", {"item": "d1"})
    assert r.interrupt_ids and len(r.interrupt_ids) == len(r.interrupts) == 1
    first = FG.run_thread(app, "demo", "d1", resume="do", interrupt_id=r.interrupt_ids[0])
    again = FG.run_thread(app, "demo", "d1", resume="do", interrupt_id=r.interrupt_ids[0])
    plain = FG.run_thread(app, "demo", "d1", resume="skip")
    assert (first.status, first.ran) == ("done", True)
    assert (again.status, again.ran, again.values["applied"]) == ("done", False, "do")
    assert (plain.status, plain.ran) == ("done", False) and log == ["do"]


def test_stale_interrupt_id_does_not_consume_current_wait():
    # Red if: tapping an old card (previous round's interrupt id) consumes this round's wait / raises
    cp, log = FG.memory_checkpointer(), []
    app = _app(cp, log)
    FG.run_thread(app, "demo", "d2", {"item": "d2"})
    r = FG.run_thread(app, "demo", "d2", resume="do", interrupt_id="not-this-one")
    assert (r.status, r.ran, log) == ("interrupted", False, [])


def test_resume_while_other_process_runs_returns_running():
    # Red if: while the first tap is still running (holds the lock), the second raises "is running elsewhere" instead of returning running / ran=False as is
    cp, log = FG.memory_checkpointer(), []
    gate, started = threading.Event(), threading.Event()
    app = _app(cp, log, gate, started)
    r = FG.run_thread(app, "demo", "d3", {"item": "d3"})
    t = threading.Thread(target=FG.run_thread, args=(app, "demo", "d3"), kwargs={"resume": "do", "interrupt_id": r.interrupt_ids[0]})
    t.start()
    assert started.wait(5)
    dup = FG.run_thread(app, "demo", "d3", resume="do", interrupt_id=r.interrupt_ids[0])
    gate.set()
    t.join(5)
    assert (dup.status, dup.ran) == ("running", False) and log == ["do"]
    with pytest.raises(FG.FlowError, match="no such thread"):           # a thread that never existed is still the caller's error
        FG.run_thread(app, "demo", "nope", resume="do")


class _TwoWaits:
    """Snapshot with two pending interrupts (the adapter's build ⛔ parallel fan-out, a real graph can't produce it; tests only run_thread's branch)."""

    def __init__(self):
        self.checkpointer = FG.memory_checkpointer()
        self.inputs = []
        self.snap = N(created_at="t", next=("a", "b"), values={"x": 1}, config={"configurable": {"checkpoint_id": "1"}},
                      interrupts=(N(id="i-a", value={"q": "a"}), N(id="i-b", value={"q": "b"})))

    def get_state(self, cfg):
        return self.snap

    def invoke(self, inp, cfg, durability=None):
        self.inputs.append(inp)


def test_parallel_interrupts_need_id_and_resume_by_id():
    # Red if: with two pending interrupts Command(resume=single value) goes straight to langgraph (error / wrong one); with an id given it isn't passed by id
    app = _TwoWaits()
    with pytest.raises(FG.FlowError, match="interrupt_id"):
        FG.run_thread(app, "demo", "p1", resume="do")
    assert app.inputs == []
    FG.run_thread(app, "demo", "p1", resume="do", interrupt_id="i-b")
    (cmd,) = app.inputs
    assert cmd.resume == {"i-b": "do"}


def test_update_applies_before_continuing_half_run_thread():
    # Red if: when continuing a half-run thread, facts supplied from outside (message_id from the tap) aren't written to state, the re-entered node can't see them
    cp, log = FG.memory_checkpointer(), []

    class Boom(Exception):
        pass

    def first(s):
        return {"item": s["item"]}

    def second(s):
        if not s.get("answer"):
            raise Boom()
        log.append(s["answer"])
        return {"applied": s["answer"]}
    app = FG.build(S, {"first": first, "second": second}, entry="first", edges=[("first", "second"), ("second", FG.END)],
                   checkpointer=cp)
    with pytest.raises(Boom):
        FG.run_thread(app, "demo", "u1", {"item": "u1"})
    r = FG.run_thread(app, "demo", "u1", update={"answer": "from-click"})
    assert (r.status, r.values["applied"], log) == ("done", "from-click", ["from-click"])
