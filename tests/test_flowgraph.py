# -*- coding: utf-8 -*-
"""LangGraph adapter gideon.adapters.flowgraph (bl-1e831711, rule code.langgraph-for-flows)."""
from __future__ import annotations

import importlib.metadata
import os
import re
import subprocess
from pathlib import Path
from typing import TypedDict

import pytest

from gideon.adapters import flowgraph as FG

ROOT = Path(__file__).resolve().parents[1]


class S(TypedDict, total=False):
    kleads: list
    enough: bool
    data: str
    path: str
    asked: str


def check_kb(s):
    return {"kleads": s.get("kleads", [])}


def judge(s):
    return {"enough": len(s["kleads"]) >= 2}


def kb_answer(s):
    return {"data": "kb data", "path": "kb"}


def live_answer(s):
    return {"data": "live data", "path": "live"}


def after_check(s):
    return "judge" if s["kleads"] else "live"


def after_judge(s):
    return "kb" if s["enough"] else "live"


def _app(**kw):
    return FG.build(S, {"check_kb": check_kb, "judge": judge, "kb_answer": kb_answer, "live_answer": live_answer},
                    entry="check_kb", edges=[("kb_answer", FG.END), ("live_answer", FG.END)],
                    branches={"check_kb": (after_check, {"judge": "judge", "live": "live_answer"}),
                              "judge": (after_judge, {"kb": "kb_answer", "live": "live_answer"})}, **kw)


def test_route_locks_each_conditional_edge():
    # Red if: a router's destination changed / the exit table is wrong (one assertion per conditional edge)
    app = _app()
    assert FG.route(app, "check_kb", {"kleads": [1]}) == "judge"
    assert FG.route(app, "check_kb", {"kleads": []}) == "live_answer"
    assert FG.route(app, "judge", {"enough": True}) == "kb_answer"
    assert FG.route(app, "judge", {"enough": False}) == "live_answer"
    with pytest.raises(FG.FlowError):
        FG.route(app, "kb_answer", {})


def test_trace_walks_graph_once_and_missing_edges():
    # Red if: trace's visited nodes / final state are wrong, or coverage reconciliation misses untested conditional edges
    app = _app()
    final, p1 = FG.trace(app, {"kleads": [1, 2]})
    assert p1 == ["check_kb", "judge", "kb_answer"] and final["path"] == "kb"
    _, p2 = FG.trace(app, {"kleads": []})
    assert p2 == ["check_kb", "live_answer"]
    assert FG.missing_edges(app, [p1, p2]) == [("judge", "live_answer")]
    _, p3 = FG.trace(app, {"kleads": [1]})
    assert FG.missing_edges(app, [p1, p2, p3]) == []


def test_trace_runs_side_effect_nodes_exactly_once():
    # Red if: trace runs the graph again to get the final state (side-effect nodes execute twice)
    calls = []

    def push(s):
        calls.append(1)
        return {"data": "x"}
    app = FG.build(S, {"push": push}, entry="push", edges=[("push", FG.END)])
    final, path = FG.trace(app, {})
    assert calls == [1] and path == ["push"] and final["data"] == "x"


def test_build_rejects_lambda_router_missing_ends_and_unknown_nodes():
    # Red if: lambda routers / empty exit tables / edges to missing nodes are let through (tests can't lock the edges)
    nodes = {"a": check_kb, "b": judge}
    with pytest.raises(FG.FlowError, match="named"):
        FG.build(S, nodes, entry="a", branches={"a": (lambda s: "b", {"b": "b"})})
    with pytest.raises(FG.FlowError, match="exit table"):
        FG.build(S, nodes, entry="a", branches={"a": (after_check, {})})
    with pytest.raises(FG.FlowError, match="exit table"):
        FG.build(S, nodes, entry="a", branches={"a": (after_check, {"judge": "nope"})})
    with pytest.raises(FG.FlowError, match="missing node"):
        FG.build(S, nodes, entry="a", edges=[("a", "nope")])
    with pytest.raises(FG.FlowError, match="entry"):
        FG.build(S, nodes, entry="zzz")
    with pytest.raises(FG.FlowError, match="more than one exit"):          # parallel fan-out: the visited sequence is no longer a chain of jumps
        FG.build(S, nodes, entry="a", edges=[("a", "b"), ("a", FG.END)])
    with pytest.raises(FG.FlowError, match="more than one exit"):
        FG.build(S, nodes, entry="a", edges=[("a", "b")], branches={"a": (after_check, {"judge": "b"})})


def wait_ok(s):
    return {"asked": FG.interrupt({"q": "go ahead?"})}


def after_wait(s):
    return "end" if s.get("asked") else "again"


def test_missing_edges_interrupted_path_does_not_reach_end():
    # Red if: a path stopped at interrupt is also completed with → END, counting unvisited conditional edges as covered
    app = FG.build(S, {"wait": wait_ok}, entry="wait",
                   branches={"wait": (after_wait, {"end": FG.END, "again": "wait"})},
                   checkpointer=FG.memory_checkpointer())
    assert FG.missing_edges(app, [["wait", "__interrupt__"]]) == [("wait", FG.END), ("wait", "wait")]
    assert FG.missing_edges(app, [["wait"]]) == [("wait", "wait")]


def to_wait(s):
    return "wait"


def test_trace_records_interrupted_node_entered_by_branch():
    # Red if: entering an interrupt node via a conditional edge records only __interrupt__ in trace, and missing_edges reports the walked edge as untested
    app = FG.build(S, {"check_kb": check_kb, "wait": wait_ok}, entry="check_kb",
                   edges=[("wait", FG.END)], branches={"check_kb": (to_wait, {"wait": "wait"})},
                   checkpointer=FG.memory_checkpointer())
    _, path = FG.trace(app, {}, {"configurable": {"thread_id": "t2"}})
    assert path == ["check_kb", "wait", "__interrupt__"]
    assert FG.missing_edges(app, [path]) == []


def fan_out(s):
    return ["kb_answer", "live_answer"]


def test_router_returning_many_exits_is_rejected_at_runtime():
    # Red if: a router returning a list (scheduling several exits in parallel) is let through, the single-exit constraint only checked at build
    app = FG.build(S, {"a": check_kb, "kb_answer": kb_answer, "live_answer": live_answer}, entry="a",
                   edges=[("kb_answer", FG.END), ("live_answer", FG.END)],
                   branches={"a": (fan_out, {"kb_answer": "kb_answer", "live_answer": "live_answer"})})
    with pytest.raises(FG.FlowError, match="a label"):
        FG.route(app, "a", {})
    with pytest.raises(FG.FlowError):
        app.invoke({})


def test_build_rejects_oversized_node(monkeypatch):
    # Red if: an over-long node function is let through (rule: node = small function ≤150 lines)
    monkeypatch.setattr(FG, "NODE_MAX_LINES", 1)
    with pytest.raises(FG.FlowError, match="over"):
        FG.build(S, {"a": check_kb}, entry="a", edges=[("a", FG.END)])


def test_mermaid_is_stable_and_doc_problem(tmp_path):
    # Red if: mermaid text is unstable / doc_problem doesn't report a spec block that differs from the graph
    app = _app()
    text = FG.mermaid(app)
    assert text == FG.mermaid(_app())
    assert text.startswith("graph TD\n")
    assert "    START --> check_kb" in text
    assert "    judge -.->|kb| kb_answer" in text and "    kb_answer --> END" in text
    doc = tmp_path / "x.md"
    doc.write_text(f"# x\n\n<!-- flowgraph:demo -->\n```mermaid\n{text}```\n", encoding="utf-8")
    assert FG.doc_problem(app, doc, "demo") is None
    doc.write_text(f"<!-- flowgraph:demo -->\n```mermaid\n{text.replace('kb_answer --> END', 'kb_answer --> judge')}```\n")
    assert "differs" in FG.doc_problem(app, doc, "demo")
    assert "missing" in FG.doc_problem(app, doc, "other")


def test_interrupt_and_resume_with_checkpointer():
    # Red if: interrupt / Command / checkpoints exported by the adapter can't pause for a human decision and continue
    def ask(s):
        return {"asked": FG.interrupt({"q": "go ahead?"})}

    def done(s):
        return {"data": s["asked"]}
    app = FG.build(S, {"ask": ask, "done": done}, entry="ask", edges=[("ask", "done"), ("done", FG.END)],
                   checkpointer=FG.memory_checkpointer())
    cfg = {"configurable": {"thread_id": "t1"}}
    _, path = FG.trace(app, {}, cfg)
    assert path == ["ask", "__interrupt__"]
    out = app.invoke(FG.Command(resume="go"), cfg)
    assert out["data"] == "go"


def test_tracing_forced_off(monkeypatch):
    # Red if: LangSmith tracing can still be on after importing the adapter (chat text would leave the machine)
    import importlib
    import gideon.adapters as AD
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")
    importlib.reload(AD)
    assert all(os.environ[k] == "false" for k in AD.TRACING_ENV)
    assert all(os.environ[k] == AD.BLACKHOLE for k in AD.ENDPOINT_ENV)
    assert AD.BLACKHOLE.startswith("http://127.0.0.1:")


@pytest.fixture
def fake_proxy():
    """Fake proxy on loopback: only records who connects and what arrives (⛔ no reply); a connection means the request went through the proxy."""
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    got, stop = [], threading.Event()

    def serve():
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(1)
                try:
                    got.append(conn.recv(65536))
                except OSError:
                    got.append(b"")
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}", got
    stop.set()
    t.join(2)
    srv.close()


def test_tracing_endpoint_bypasses_proxy(monkeypatch, fake_proxy):
    # Red if: with HTTP(S)_PROXY set and NO_PROXY empty, the LangSmith client's requests to the loopback black hole (POST /runs with chats)
    # reach the proxy first after importing the adapter (bl-b092dc77; before the fix the fake proxy got 4 POST http://127.0.0.1:9/runs)
    import importlib
    import httpx
    import gideon.adapters as AD
    proxy, got = fake_proxy
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(k, proxy)
    for k in AD.NO_PROXY_ENV:          # setenv before delenv: delenv doesn't record keys that didn't exist, NO_PROXY written by reload would leak into later tests
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    importlib.reload(AD)
    client = importlib.import_module(LS).Client(api_key="test-key", auto_batch_tracing=False)
    assert client.api_url == AD.BLACKHOLE
    with pytest.raises(Exception):    # black-hole port refuses; via the proxy the fake one disconnects and it raises too → only look at what the proxy got
        client.request_with_retries("POST", "/runs", request_kwargs={"data": "raw chat text", "timeout": 2})
    with httpx.Client(trust_env=True, timeout=2) as hc, pytest.raises(httpx.HTTPError):   # langsmith v2 endpoints use httpx
        hc.post(f"{AD.BLACKHOLE}/runs", content="raw chat text".encode())
    assert got == []


P = {"HTTPS_PROXY": "http://proxy.example:3128"}


@pytest.mark.parametrize("env, want", [
    ({}, {}),
    ({"http_proxy": " "}, {"http_proxy": " "}),
    ({"ALL_PROXY": "socks5://p:1"}, {"ALL_PROXY": "socks5://p:1", "no_proxy": "127.0.0.1,localhost",
                                     "NO_PROXY": "127.0.0.1,localhost"}),
    (P, P | {"no_proxy": "127.0.0.1,localhost", "NO_PROXY": "127.0.0.1,localhost"}),
    (P | {"NO_PROXY": "nas.lan"}, P | {"NO_PROXY": "nas.lan,127.0.0.1,localhost"}),
    (P | {"no_proxy": "a, localhost", "NO_PROXY": "b"},
     P | {"no_proxy": "a,localhost,127.0.0.1", "NO_PROXY": "b,127.0.0.1,localhost"}),
    (P | {"no_proxy": "", "NO_PROXY": "b"}, P | {"no_proxy": "b,127.0.0.1,localhost", "NO_PROXY": "b,127.0.0.1,localhost"}),
    (P | {"NO_PROXY": "*"}, P | {"NO_PROXY": "*"}),
    (P | {"no_proxy": "", "NO_PROXY": "*"}, P | {"no_proxy": "*", "NO_PROXY": "*"}),
    (P | {"NO_PROXY": "*,foo"}, P | {"NO_PROXY": "*,foo,127.0.0.1,localhost"}),
])
def test_bypass_proxy_for_loopback_merges(env, want):
    # Red if: no_proxy is written with no env proxy (urllib on macOS then stops reading system proxy), existing NO_PROXY hosts are overwritten
    # (other services go via proxy), a second copy is made when only one case is set (changes precedence), hosts appended to a bare `*` (urllib only honors the bare
    # `*`; appending sends everything via proxy again), `*,foo` not extended (urllib / requests don't glob it, loopback still proxied), empty lowercase left unfilled (httpx treats as none)
    from gideon.adapters import bypass_proxy_for_loopback
    bypass_proxy_for_loopback(env)
    assert env == want


LG = "lang" + "graph"
LC = "lang" + "chain"
LS = "lang" + "smith"
IMPORT_RE = re.compile(rf"^\s*(?:from|import)\s+({LG}|{LC}\w*|{LS})\b", re.M)


def test_langgraph_only_via_adapter_and_no_langchain():
    # Red if: business / test code imports langgraph directly, or anything imports langchain* (model clients / API keys)
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "*.py"], capture_output=True, text=True,
                           check=True).stdout.split()
    files += [str(p.relative_to(ROOT)) for p in (ROOT / "src" / "gideon" / "adapters").glob("*.py")]
    bad = []
    for f in sorted(set(files)):
        p = ROOT / f
        if not p.exists():
            continue
        for m in IMPORT_RE.finditer(p.read_text(encoding="utf-8", errors="replace")):
            if m.group(1).startswith((LC, LS)) or f != "src/gideon/adapters/flowgraph.py":
                bad.append(f"{f}: {m.group(0).strip()}")
    assert not bad, "LangGraph only via gideon.adapters.flowgraph, ⛔ langchain:\n" + "\n".join(bad)


def test_import_lock_catches_violation():
    # Red if: the repo-wide scan regex misses a direct import (the lock is hollow)
    assert IMPORT_RE.search(f"from {LG}.graph import StateGraph\n")
    assert IMPORT_RE.search(f"import {LC}_openai\n")
    assert IMPORT_RE.search(f"from {LS}.run_helpers import tracing_context\n")
    assert not IMPORT_RE.search("from gideon.adapters import flowgraph\n")


def test_requirements_pin_matches_installed():
    # Red if: versions pinned in requirements differ from those installed in .venv (machines end up different)
    pin = re.search(rf"^{LG}==(\S+)", (ROOT / "requirements-runtime.txt").read_text("utf-8"), re.M)
    assert pin and pin.group(1) == "1.3.3"
    assert importlib.metadata.version(LG) == pin.group(1)


def test_trace_writes_checkpoint_sync_when_checkpointer():
    # Red if: with checkpoints, langgraph's default async checkpointing is still used → under load, reading after interrupt sees a stale next (full suite measured 26 wrong of 300)
    app = FG.build(S, {"check_kb": check_kb, "wait": wait_ok}, entry="check_kb",
                   edges=[("wait", FG.END)], branches={"check_kb": (to_wait, {"wait": "wait"})},
                   checkpointer=FG.memory_checkpointer())
    seen = {}
    real = app.stream

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)
    app.stream = spy
    _, path = FG.trace(app, {}, {"configurable": {"thread_id": "t-sync"}})
    assert seen.get("durability") == "sync" and path == ["check_kb", "wait", "__interrupt__"]


# ---- bl-f5d033c0: async routers / several labels to one destination / business nodes named like START·END ----

async def async_judge(s):
    return "kb" if s.get("enough") else "live"


async def async_kb(s):
    return {"data": "kb data", "path": "kb"}


def test_async_router_works_with_ainvoke_and_route():
    # Red if: _single_exit wraps an async router in a sync wrapper, so ainvoke validates an un-awaited coroutine as the label → FlowError;
    # route only takes path.func (None for async routers)
    import asyncio
    app = FG.build(S, {"judge": judge, "kb_answer": async_kb, "live_answer": live_answer}, entry="judge",
                   edges=[("kb_answer", FG.END), ("live_answer", FG.END)],
                   branches={"judge": (async_judge, {"kb": "kb_answer", "live": "live_answer"})})
    assert asyncio.run(app.ainvoke({"kleads": [1, 2]}))["path"] == "kb"
    assert asyncio.run(app.ainvoke({"kleads": []}))["path"] == "live"
    assert FG.route(app, "judge", {"enough": True}) == "kb_answer"
    assert FG.route(app, "judge", {"enough": False}) == "live_answer"

    async def inside_loop():                              # use aroute in async tests (awaits on this loop); sync route refuses explicitly
        with pytest.raises(FG.FlowError, match="aroute"):
            FG.route(app, "judge", {"enough": True})
        return await FG.aroute(app, "judge", {"enough": True}), await FG.aroute(app, "judge", {"enough": False})
    assert asyncio.run(inside_loop()) == ("kb_answer", "live_answer")
    final, walk = asyncio.run(FG.atrace(app, {"kleads": [1, 2]}))   # coverage reconciliation of async graphs uses atrace
    assert walk == ["judge", "kb_answer"] and walk.labels == [("judge", "kb")] and final["path"] == "kb"


async def async_fan_out(s):
    return ["kb_answer", "live_answer"]


def test_async_router_still_single_exit():
    # Red if: an async router returning a list / a label outside the exit table is let through (single-exit constraint only guarded sync routers)
    import asyncio
    app = FG.build(S, {"a": check_kb, "kb_answer": kb_answer, "live_answer": live_answer}, entry="a",
                   edges=[("kb_answer", FG.END), ("live_answer", FG.END)],
                   branches={"a": (async_fan_out, {"kb_answer": "kb_answer", "live_answer": "live_answer"})})
    with pytest.raises(FG.FlowError, match="a label"):
        asyncio.run(app.ainvoke({}))
    with pytest.raises(FG.FlowError, match="a label"):
        FG.route(app, "a", {})


def after_check_reason(s):
    n = len(s.get("kleads", []))
    return "many" if n >= 2 else ("one" if n == 1 else "none")


def _shared_app():
    return FG.build(S, {"check_kb": check_kb, "kb_answer": kb_answer, "live_answer": live_answer}, entry="check_kb",
                    edges=[("kb_answer", FG.END), ("live_answer", FG.END)],
                    branches={"check_kb": (after_check_reason,
                                           {"many": "kb_answer", "one": "live_answer", "none": "live_answer"})})


def test_missing_edges_counts_each_label_to_shared_target():
    # Red if: labels pointing to one node are merged by (src, dst), so testing one label reports full coverage
    app = _shared_app()
    _, p_many = FG.trace(app, {"kleads": [1, 2]})
    _, p_one = FG.trace(app, {"kleads": [1]})
    assert p_one == ["check_kb", "live_answer"]          # trace still returns the node sequence
    assert FG.missing_edges(app, [p_many, p_one]) == [("check_kb", "live_answer [none]")]
    _, p_none = FG.trace(app, {"kleads": []})
    assert FG.missing_edges(app, [p_many, p_one, p_none]) == []
    # a hand-written node sequence can't prove which label was taken: destinations with several labels all count as untested
    assert FG.missing_edges(app, [["check_kb", "kb_answer"], ["check_kb", "live_answer"]]) == [
        ("check_kb", "live_answer [none]"), ("check_kb", "live_answer [one]")]


def test_trace_labels_ignore_nested_graph_with_same_names():
    # Red if: router labels of another graph run inside a node (same start name + label) bleed into the outer one, marking an outer label it never took as covered
    inner = FG.build(S, {"check_kb": check_kb, "kb_answer": kb_answer, "live_answer": live_answer}, entry="check_kb",
                     edges=[("kb_answer", FG.END), ("live_answer", FG.END)],
                     branches={"check_kb": (after_check_reason,
                                            {"many": "kb_answer", "one": "live_answer", "none": "live_answer"})})

    def kb_via_inner(s):
        inner.invoke({"kleads": []})                     # inner takes check_kb --none--> live_answer
        return {"data": "kb data", "path": "kb"}
    outer = FG.build(S, {"check_kb": check_kb, "kb_answer": kb_via_inner, "live_answer": live_answer},
                     entry="check_kb", edges=[("kb_answer", FG.END), ("live_answer", FG.END)],
                     branches={"check_kb": (after_check_reason,
                                            {"many": "kb_answer", "one": "live_answer", "none": "live_answer"})})
    _, p_many = FG.trace(outer, {"kleads": [1, 2]})
    _, p_one = FG.trace(outer, {"kleads": [1]})
    assert p_many.labels == [("check_kb", "many")]
    assert FG.missing_edges(outer, [p_many, p_one]) == [("check_kb", "live_answer [none]")]


def test_route_during_trace_is_not_counted_as_walked():
    # Red if: calling route inside a node to check a branch records the label into the outer trace's coverage, marking an untaken label tested
    holder = {}

    def peek(s):
        FG.route(holder["app"], "check_kb", {"kleads": []})   # check where the none label goes; the graph doesn't take it
        return {"kleads": s.get("kleads", [])}
    app = FG.build(S, {"check_kb": peek, "kb_answer": kb_answer, "live_answer": live_answer}, entry="check_kb",
                   edges=[("kb_answer", FG.END), ("live_answer", FG.END)],
                   branches={"check_kb": (after_check_reason,
                                          {"many": "kb_answer", "one": "live_answer", "none": "live_answer"})})
    holder["app"] = app
    _, p_one = FG.trace(app, {"kleads": [1]})
    assert p_one.labels == [("check_kb", "one")]


class AsyncRouter:
    __name__ = "async_router_obj"

    async def __call__(self, s):
        return "kb"


def sync_returns_coro(s):
    return async_judge(s)


def test_async_callable_router_and_sync_router_returning_awaitable():
    # Red if: a callable object with async __call__ is wrapped as sync (ainvoke errors on a coroutine); a sync router returning an awaitable errors vaguely
    import asyncio
    nodes = {"judge": judge, "kb_answer": kb_answer, "live_answer": live_answer}
    kw = dict(entry="judge", edges=[("kb_answer", FG.END), ("live_answer", FG.END)])
    ok = FG.build(S, nodes, branches={"judge": (AsyncRouter(), {"kb": "kb_answer", "live": "live_answer"})}, **kw)
    assert asyncio.run(ok.ainvoke({"kleads": []}))["path"] == "kb"
    bad = FG.build(S, nodes, branches={"judge": (sync_returns_coro, {"kb": "kb_answer", "live": "live_answer"})}, **kw)
    with pytest.raises(FG.FlowError, match="async def"):
        bad.invoke({"kleads": []})


def test_build_rejects_node_named_like_start_end():
    # Red if: a business node named END / START merges with the graph's start/end in mermaid (node END → END drawn as a self-loop)
    for bad in ("END", "START", "end"):                  # lowercase end is a mermaid keyword, the whole diagram fails to render
        with pytest.raises(FG.FlowError, match="START / END"):
            FG.build(S, {bad: check_kb}, entry=bad, edges=[(bad, FG.END)])
    ok = FG.build(S, {"start": check_kb, "End": judge}, entry="start", edges=[("start", "End"), ("End", FG.END)])
    assert "    start --> End" in FG.mermaid(ok) and "    End --> END" in FG.mermaid(ok)   # ids are case-sensitive, not rejected by mistake


def test_invoke_detached_inside_a_checkpointed_graph():
    # Red if: invoke_detached goes back to plain app.invoke -- the subgraph inherits the parent's checkpoint (callbacks in state can't be stored) and sync persistence, and raises
    class Inner(TypedDict, total=False):
        cb: object
        out: str

    def call(state: Inner) -> dict:
        return {"out": state["cb"]()}
    inner = FG.build(Inner, {"call": call}, entry="call", edges=[("call", FG.END)])

    class Outer(TypedDict, total=False):
        out: str

    def nest(state: Outer) -> dict:
        return {"out": FG.invoke_detached(inner, {"cb": lambda: "ok"})["out"]}
    outer = FG.build(Outer, {"nest": nest}, entry="nest", edges=[("nest", FG.END)], checkpointer=FG.memory_checkpointer())
    got = FG.run_thread(outer, "nest-demo", "1", {})
    assert got.status == "done" and got.values["out"] == "ok"
