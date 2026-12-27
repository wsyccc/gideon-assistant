# -*- coding: utf-8 -*-
"""Per-turn routing graph `feishu-turn`: routing table → graph, every edge, one message takes one path only, where exceptions go. Fake Feishu / executor / model throughout."""
from __future__ import annotations

import ast
import inspect
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

import pytest

from feishu_bot import bot as B
from feishu_bot import test_bot as TB
from feishu_bot import turnflow as TF
from gideon.adapters import flowgraph as FG
from gideon.gateway.llm import LLMUnavailable

DOC = Path(__file__).resolve().parents[2] / "docs" / "design" / "feishu-turn-flow.md"
NAMES = [r.name for r in TF.ROUTES]
FakeEx, FakeFs, FakeLlm, ev, run = TB.FakeEx, TB.FakeFs, TB.FakeLlm, TB.ev, TB.run
reg = TB.reg      # fixture


class _Turn:
    """State for the stub graph: only the two fields the fallback node records."""


def stubbed(behaviour: dict):
    """Same routing table with stub handlers: behaviour[node name] = return value / exception to raise; unset = None (carry on)."""
    def stub(name):
        def handler(turn):
            got = behaviour.get(name)
            if isinstance(got, BaseException):
                raise got
            return got
        return handler
    return TF.build(tuple(r._replace(handler=stub(r.name)) for r in TF.ROUTES),
                    tuple((r._replace(handler=stub(r.name)), nxt) for r, nxt in TF.FALLBACKS))


def walk(behaviour: dict):
    final, path = FG.trace(stubbed({"finish": "replied", **behaviour}), {"turn": _Turn()})   # the last node always finishes up
    return final, path


def test_every_edge_is_walked_and_shape_matches_the_real_graph():
    # Red if: a done / next / fail / llm_down exit of some route row is wired wrong or missing; stub and production graph differ (you'd be testing a graph that is not live)
    paths = []
    final, path = walk({})                                               # next all the way
    assert list(path) == NAMES and final["tag"] == "replied"
    paths.append(path)
    for i, r in enumerate(TF.ROUTES):
        final, path = walk({r.name: "t"})                                # done: taken and finished, ⛔ later ones don't run
        assert list(path) == NAMES[:i + 1] and final["tag"] == "t", r.name
        paths.append(path)
        if r.guard:
            final, path = walk({r.name: ValueError("x"), "failed": "error"})
            assert list(path) == [*NAMES[:i + 1], "failed"] and final["tag"] == "error", r.name
            paths.append(path)
        if r.guard == "llm":
            final, path = walk({r.name: LLMUnavailable("忙")})            # fallback tier did not finish → back to reviewing the draft, delivery continues
            assert list(path) == [*NAMES[:i + 1], "llm_down", *NAMES[NAMES.index("post_answer"):]], r.name
            paths.append(path)
    for extra in ({"llm_down": "fallback-cloud"}, {"llm_down": ValueError("x"), "failed": "error"}):
        _, path = walk({"first_ask": LLMUnavailable("忙"), **extra})
        paths.append(path)
    app = stubbed({})
    assert FG.missing_edges(app, paths) == []
    assert FG.mermaid(app) == FG.mermaid(TF.APP)


def test_errors_outside_the_answer_section_propagate():
    # Red if: an exception in the identify / fast-path section is swallowed → handle_event still marks read, Feishu redelivery never retries
    with pytest.raises(ValueError):
        walk({"gate": ValueError("x")})
    with pytest.raises(LLMUnavailable):
        walk({"pending_confirm": LLMUnavailable("忙")})
    with pytest.raises(ValueError):
        walk({"send_text": ValueError("x")})


def test_route_table_and_node_size():
    # Red if: duplicate names in the routing table / a node or internal action grows past 150 lines (a big function again)
    assert len(set(NAMES)) == len(NAMES)
    here = Path(B.__file__).parent
    long = [(p.name, n.name) for p in here.glob("turn*.py") for n in ast.walk(ast.parse(p.read_text()))
            if isinstance(n, ast.FunctionDef) and n.end_lineno - n.lineno + 1 > FG.NODE_MAX_LINES]
    assert long == []
    assert len(inspect.getsource(B._handle).splitlines()) < 20


def test_flowchart_in_doc_matches_graph():
    # Red if: the graph changed (nodes / edges) but the manual did not
    assert FG.doc_problem(TF.APP, DOC, TF.FLOW) is None


def test_nested_graphs_keep_their_own_step_limit(monkeypatch):
    # Red if: run sets recursion_limit on the outer graph → langgraph passes it to subgraphs run inside nodes (decision card, executor write graph), which throw midway when exceeding it
    class Count(TypedDict, total=False):
        n: int

    def inc(s):
        return {"n": s["n"] + 1}

    def more(s):
        return "again" if s["n"] < 300 else "stop"

    inner = FG.build(Count, {"inc": inc}, entry="inc", branches={"inc": (more, {"again": "inc", "stop": FG.END})}, name="inner")
    app = stubbed({})

    def looping(turn):
        return f"n={inner.invoke({'n': 0})['n']}"

    app = TF.build((TF.ROUTES[0]._replace(handler=looping), *TF.ROUTES[1:]))
    monkeypatch.setattr(TF, "APP", app)
    monkeypatch.setattr(TF, "Turn", lambda: _Turn())
    assert TF.run() == "n=300"


@pytest.mark.parametrize("first", ["bot", "turnflow", "turn", "turnintake", "turnprompt", "turndeliver", "turnfallback"])
def test_any_module_can_be_imported_first(first):
    # Red if: bot and node modules import each other at module top again → importing a node module first in a fresh process raises ImportError
    root = Path(__file__).resolve().parents[2]
    code = f"import sys; sys.path[:0] = [{str(root / 'src')!r}, {str(root / 'services')!r}]; import feishu_bot.{first}"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-600:]


def test_listener_compiles_the_graph_at_startup():
    # Red if: the resident process does not import turnflow at startup → the graph compiles on the first message and reads mismatched source after a version swap
    from feishu_bot import listener as L
    assert 'import_module("feishu_bot.turnflow")' in inspect.getsource(L.run_bot)


# ---------------------------------------------------------------- real handlers: one message takes one path only
def recorded(monkeypatch) -> list:
    """Production graph with recording handlers → [(node name, returned label), …] (what actually ran for this message)."""
    seen: list = []

    def wrap(r):
        def handler(turn):
            tag = r.handler(turn)
            seen.append((r.name, tag))
            return tag
        return r._replace(handler=handler)

    monkeypatch.setattr(TF, "APP", TF.build(tuple(map(wrap, TF.ROUTES)), tuple((wrap(r), n) for r, n in TF.FALLBACKS)))
    return seen


def only_one_took_it(seen: list, name: str) -> None:
    took = [(n, t) for n, t in seen if t is not None]
    assert [n for n, _ in took] == [name] and seen[-1][0] == name, seen


def test_plain_chat_passes_every_route_once(reg, tmp_path, monkeypatch):
    # Red if: a plain sentence is taken midway by some fast path, or a node runs twice
    seen = recorded(monkeypatch)
    tag, fs, _ = run(ev("今天天气不错"), reg, FakeLlm({"content": "是啊。"}), tmp=tmp_path)
    assert tag == "replied" and [n for n, _ in seen] == NAMES
    only_one_took_it(seen, "finish")
    assert fs.replies == [("om_1", "是啊。")]


def test_cancel_with_both_pending_and_gap_takes_one_path(reg, tmp_path, monkeypatch):
    # Red if: a thread has both a gap proposal and a pending card, and one "不做" is handled twice (approve / reject plan + withdraw pending)
    B._save(tmp_path / B.gaps.FILE, {"gaps": {"cg-1": {"id": "cg-1", "status": "proposed", "proposal_mid": "om_root",
                                                       "question": "q", "asked_by": "alex"}}})
    B._save(tmp_path / "pending.json", {"om_root": {"ts": B.time.time(), "src": "om_0", "actor": "alex",
                                                   "items": [{"cap": "calendar.create_event", "args": {}}]}})
    seen = recorded(monkeypatch)
    tag, fs, _ = run(ev("取消", parent_id="om_root"), reg, FakeLlm(), tmp=tmp_path)
    took = [n for n, t in seen if t is not None]
    assert len(took) == 1 and seen[-1][1] == tag and len(fs.replies) == 1, (seen, fs.replies)


def test_flag_word_wins_before_any_model_call(reg, tmp_path, monkeypatch):
    # Red if: the graph goes on after a code fast path took it (asks the model again, one extra reply)
    seen = recorded(monkeypatch)
    llm = FakeLlm()
    tag, fs, _ = run(ev("标错 说错了"), reg, llm, tmp=tmp_path)
    assert tag == "mistakebook-flagged" and llm.seen == [] and len(fs.replies) == 1
    only_one_took_it(seen, "observe")


def test_model_down_takes_the_fallback_branch_once(reg, tmp_path, monkeypatch):
    # Red if: the local model hits rate limiting and the fallback node is not entered / after the fallback answer the normal reply is sent again
    class Down:
        def chat(self, *a, **k):
            raise LLMUnavailable("限流")

    monkeypatch.setattr(B, "RUN_AGENT", lambda *a, **k: None)
    monkeypatch.setattr(B.fallback, "cloud_answer", lambda *a, **k: "云端答的")
    seen = recorded(monkeypatch)
    tag, fs, _ = run(ev("今天天气不错"), reg, Down(), tmp=tmp_path)
    assert tag == "fallback-cloud" and len(fs.replies) == 1, (seen, fs.replies)
    assert [n for n, _ in seen][-2:] == ["first_ask", "llm_down"] or seen[-1][0] == "llm_down", seen
    only_one_took_it(seen, "llm_down")


def test_answer_section_bug_replies_once_and_reports_error(reg, tmp_path, monkeypatch):
    # Red if: an error in the Q&A section does not reach the failed node (exception leaves the graph = the message vanishes silently in the resident process)
    class Boom:
        def chat(self, *a, **k):
            raise KeyError("boom")

    seen = recorded(monkeypatch)
    tag, fs, _ = run(ev("今天天气不错"), reg, Boom(), tmp=tmp_path)
    assert tag == "error" and fs.replies == [("om_1", B.fallback.GENERIC_FAIL)]
    assert seen[-1] == ("failed", "error")
