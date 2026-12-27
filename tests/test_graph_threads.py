# -*- coding: utf-8 -*-
"""Regression locks for three defects in LangGraph persistent threads:
① decidegraph.drop_thread deleted outside the lock without re-checking → with two concurrent runs of one item, the first's cleanup deletes the second's freshly sent card;
② process killed during the first run: checkpoint but not registered → open_threads misses it (the PG half is the SIGKILL replay in tests/test_flowgraph_pg.py);
③ no graph version check on persistent threads: after a wait node is renamed, resume judges done and taps on the old card silently say "already handled".
All use the in-process checkpointer (memory_checkpointer); thread lock / registry API same names as the PG one.
"""
from __future__ import annotations

import threading
from typing import TypedDict

import pytest

from gideon import decidegraph as DG
from gideon.adapters import flowgraph as FG

FLOW = "demo-decide"


class St(DG.DecideState, total=False):
    body: str


class Hooks:
    """Minimal decision hooks: send rejects or returns a message_id per self.reject; execute records what ran."""
    flow = FLOW
    button_key = "ownerdecide"            # an already wired key (WIRED_BUTTONS), so the card has buttons
    choices = (DG.Choice("do", "做"), DG.Choice("skip", "不做"))

    def __init__(self, reject: bool = False):
        self.reject, self.sent, self.done = reject, [], []

    def card(self, s, buttons, note):
        return {"elements": [{"tag": "action", "actions": buttons}], "note": note}

    def result_card(self, s):
        return {"elements": []}

    def send(self, s, card):
        if self.reject:
            raise DG.SendRejected("rejected by the API")
        self.sent.append(card)
        return f"om_{len(self.sent)}"

    def patch(self, message_id, card):
        return True

    def recheck(self, s):
        return "ok", ""

    def execute(self, s):
        self.done.append(s["choice"])
        return "succeeded", "ok"


def _app(hooks, cp, rename: dict | None = None):
    """Decision graph; rename = {old node name: new node name} (simulates a wait node renamed by a code change)."""
    d, rn = DG.Decide(hooks), rename or {}
    nodes = {rn.get(k, k): v for k, v in d.nodes().items()}
    edges = [(rn.get(a, a), rn.get(z, z)) for a, z in d.edges(FG.END)]
    br = {rn.get(src, src): (fn, {lab: rn.get(dst, dst) for lab, dst in ends.items()})
          for src, (fn, ends) in d.branches(FG.END).items()}
    return FG.build(St, nodes, entry="record", edges=edges, branches=br, checkpointer=cp, name=FLOW)


def _click(hooks, app, ask, choice="do", mid=""):
    snap, _ = DG.peek(app, FLOW, ask)
    w = snap.interrupts[0].value
    value = {"ownerdecide": ask, "wait": w["wait"], "ver": w["version"], "choice": choice}
    c = DG.judge_click(hooks, app, value, message_id=mid)
    return c, value


# ---------------------------------------------------------------- ① drop_thread re-checks inside the lock

def test_concurrent_second_round_card_survives_first_round_cleanup():
    # Red if: drop_thread does not re-check inside the lock that it is still that rejected send (or compare checkpoint_id), so the first cleanup deletes
    # the second run's new card; Alex's tap on it gets judge_click missing and the executor does not run
    cp = FG.memory_checkpointer()
    bad, good = Hooks(reject=True), Hooks()
    r1 = FG.run_thread(_app(bad, cp), FLOW, "a1", {"ask": "a1"})          # run 1: rejected by the API
    assert r1.values["state"] == "rejected" and r1.checkpoint_id
    app2 = _app(good, cp)                                                   # run 2 (concurrent): sees rejected → delete → restart and send a new card
    assert DG.drop_thread(cp, FLOW, "a1") is True
    r2 = FG.run_thread(app2, FLOW, "a1", {"ask": "a1"})
    assert (r2.status, r2.values["message_id"]) == ("interrupted", "om_1")
    assert DG.drop_thread(cp, FLOW, "a1", r1.checkpoint_id) is False      # run 1 cleans up only now: not deleted
    assert DG.drop_thread(cp, FLOW, "a1") is False                          # callers without an id (course_change) do not delete either
    c, value = _click(good, app2, "a1", mid="om_1")
    assert c.verdict == "ok"
    r3 = DG.resume(good, app2, "a1", c, value, message_id="om_1")
    assert (r3.status, good.done) == ("done", ["do"])


def test_drop_thread_deletes_only_the_rejected_one_it_saw():
    # Red if: a thread really never sent cannot be deleted (the same item forever gets the old "rejected"); or deleted despite a checkpoint_id mismatch
    cp = FG.memory_checkpointer()
    r = FG.run_thread(_app(Hooks(reject=True), cp), FLOW, "a2", {"ask": "a2"})
    assert DG.drop_thread(cp, FLOW, "a2", "not-" + r.checkpoint_id) is False
    assert DG.drop_thread(cp, FLOW, "a2", r.checkpoint_id) is True
    assert cp.get_tuple(FG.thread_config(FLOW, "a2")) is None and cp.status(f"{FLOW}:a2") is None
    r2 = FG.run_thread(_app(Hooks(), cp), FLOW, "a2", {"ask": "a2"})       # same item again after the fix: starts over and sends
    assert (r2.ran, r2.status) == (True, "interrupted")


def test_drop_thread_leaves_running_thread_and_tombstone():
    # Red if: deleted while another process holds the lock running the thread (delete outside lock); or a finished, cleaned tombstone deleted (retrigger reruns side effects)
    cp = FG.memory_checkpointer()
    FG.run_thread(_app(Hooks(reject=True), cp), FLOW, "a3", {"ask": "a3"})
    tid = f"{FLOW}:a3"
    held, release = threading.Event(), threading.Event()

    def hold():
        with cp.thread_lock(tid):
            held.set()
            release.wait(5)
    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    try:
        assert DG.drop_thread(cp, FLOW, "a3") is False
        assert cp.get_tuple(FG.thread_config(FLOW, "a3")) is not None
    finally:
        release.set()
        t.join(5)
    cp.mark(f"{FLOW}:gone", "done", None)
    cp.forget(f"{FLOW}:gone")
    assert cp.status(f"{FLOW}:gone") == "pruned"
    assert DG.drop_thread(cp, FLOW, "gone") is False and cp.status(f"{FLOW}:gone") == "pruned"


# ---------------------------------------------------------------- ② checkpoint but not registered

class S2(TypedDict, total=False):
    item: str
    n: int


def _step(s):
    return {"n": int(s.get("n") or 0) + 1}


def test_open_threads_finds_checkpoint_without_registry():
    # Red if: open_threads only reads the registry, so a thread whose first run was killed (never reached _settle) is never found or resumed;
    # or a first run still holding the lock is listed too (each recovery scan hits "is running elsewhere")
    cp = FG.memory_checkpointer()
    app = FG.build(S2, {"a": _step, "b": _step}, entry="a", edges=[("a", "b"), ("b", FG.END)], checkpointer=cp)
    app.invoke({"item": "x"}, FG.thread_config("demo", "orphan"), durability="sync")   # bypass run_thread = not registered
    FG.run_thread(app, "other", "orphan", {"item": "y"})
    cp.get_tuple(FG.thread_config("demo", "never"))                                   # reading a missing thread does not count
    assert cp.status("demo:orphan") is None
    with cp.thread_lock("demo:orphan"):                                               # lock held = first run in progress, not an orphan
        assert cp.open_threads("demo") == []
    assert cp.open_threads("demo") == ["demo:orphan"]
    r = FG.run_thread(app, "demo", "orphan", {"item": "ignored"})                     # registered when the caller resumes / gets it back as is
    assert (r.status, cp.status("demo:orphan")) == ("done", "done")
    assert cp.open_threads("demo") == []


# ---------------------------------------------------------------- ③ graph version

def test_renamed_wait_node_refused_not_done():
    # Red if: after renaming a wait node run_thread / resume judge the thread done (get_state().next computed from the new graph = empty) and register done,
    # judge_click on the old card says "already handled" → the approved action silently never runs
    cp = FG.memory_checkpointer()
    h = Hooks()
    old = _app(h, cp)
    FG.run_thread(old, FLOW, "v1", {"ask": "v1"})
    assert cp.get_tuple(FG.thread_config(FLOW, "v1")).metadata[FG.SIG_KEY] == FG.graph_sig(old)
    c_old, value = _click(h, old, "v1", mid="om_1")
    new = _app(h, cp, rename={"wait": "wait_v2"})
    assert FG.graph_sig(new) != FG.graph_sig(old)
    assert FG.compat_problem(new, FG.thread_config(FLOW, "v1"))
    with pytest.raises(FG.FlowError, match="not in the current graph"):
        FG.run_thread(new, FLOW, "v1", {"ask": "v1"})
    with pytest.raises(FG.FlowError, match="not in the current graph"):
        FG.run_thread(new, FLOW, "v1", resume={"choice": "do"}, interrupt_id=c_old.interrupt_id)
    c = DG.judge_click(h, new, value, message_id="om_1")
    assert c.verdict == "error" and "对不上" in c.values["error"]
    assert cp.status(f"{FLOW}:v1") == "interrupted" and h.done == []
    r = DG.resume(h, old, "v1", c_old, value, message_id="om_1")          # node name restored (rollback) = the old card works as before
    assert (r.status, h.done) == ("done", ["do"])


def test_renamed_half_run_node_refused_not_done():
    # Red if: a thread stopped mid-run (no interrupt) is judged done after its unfinished node is renamed
    cp = FG.memory_checkpointer()

    def boom(s):
        raise RuntimeError("failed midway")
    app = FG.build(S2, {"a": _step, "b": boom}, entry="a", edges=[("a", "b"), ("b", FG.END)], checkpointer=cp)
    with pytest.raises(RuntimeError):
        FG.run_thread(app, "demo", "h1", {"item": "x"})
    assert cp.status("demo:h1") == "running"
    app2 = FG.build(S2, {"a": _step, "b2": _step}, entry="a", edges=[("a", "b2"), ("b2", FG.END)], checkpointer=cp)
    with pytest.raises(FG.FlowError, match=r"\['b'\]"):
        FG.run_thread(app2, "demo", "h1", {"item": "x"})
    assert cp.status("demo:h1") == "running"


def test_changed_graph_with_wait_node_kept_still_resumes():
    # Red if: any signature change is refused (code changes are normal; every waiting card would die); or a thread whose resume point still exists does not continue on the new graph
    cp = FG.memory_checkpointer()
    h = Hooks()
    old = _app(h, cp)
    FG.run_thread(old, FLOW, "k1", {"ask": "k1"})
    c, value = _click(h, old, "k1", mid="om_1")
    d = DG.Decide(h)

    def audit(s):
        return {"note": "audited"}
    nodes = {**d.nodes(), "audit": audit}
    edges = [e for e in d.edges(FG.END) if e[0] != "finish"] + [("finish", "audit"), ("audit", FG.END)]
    new = FG.build(St, nodes, entry="record", edges=edges, branches=d.branches(FG.END), checkpointer=cp, name=FLOW)
    assert FG.graph_sig(new) != FG.graph_sig(old) and FG.compat_problem(new, FG.thread_config(FLOW, "k1")) is None
    assert DG.judge_click(h, new, value, message_id="om_1").verdict == "ok"
    r = DG.resume(h, new, "k1", c, value, message_id="om_1")
    assert (r.status, r.values["note"], h.done) == ("done", "audited", ["do"])
    assert cp.get_tuple(FG.thread_config(FLOW, "k1")).metadata[FG.SIG_KEY] == FG.graph_sig(new)


def test_graph_sig_stable_and_sensitive():
    # Red if: compiling the same graph twice gives different signatures (warns every restart); or changing only branch targets / edges leaves it unchanged
    cp = FG.memory_checkpointer()
    a, b = _app(Hooks(), cp), _app(Hooks(), cp)
    assert FG.graph_sig(a) == FG.graph_sig(b) and len(FG.graph_sig(a)) == 16
    d = DG.Decide(Hooks())
    br = dict(d.branches(FG.END))
    fn, ends = br["recheck"]
    br["recheck"] = (fn, {**ends, "changed": "again"})
    c = FG.build(St, d.nodes(), entry="record", edges=d.edges(FG.END), branches=br, checkpointer=cp, name=FLOW)
    assert FG.graph_sig(c) != FG.graph_sig(a)

