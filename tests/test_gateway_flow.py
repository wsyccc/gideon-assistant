# -*- coding: utf-8 -*-
"""The graph `gateway-handle` for one assistant turn: one lock per edge, a full-graph walk covering every edge, flowchart reconciliation, deal tracking bounce adding the tool.
Fake model / fake executor, no network."""
from __future__ import annotations

import inspect

import pytest

from gideon import config as C
from gideon.adapters import flowgraph as FG
from gideon.core.executor import Executor
from gideon.core.store import Store
from gideon.gateway import agent, handleflow as HF, turngates as G
from gideon.gateway.turnstate import Request, Turn
from tests.test_gateway import NOW, ROOT, ScriptedLLM, call, make

LEAK = "<tool_call><function=t__read><parameter=n>9</parameter></function></tool_call>"
DOC = ROOT / "docs/design/gateway-graph.md"
BAD_CALL = {"tool_calls": [{"id": "b", "type": "function", "function": {"name": "", "arguments": "{}"}}]}


class Boom(ScriptedLLM):
    """Exception objects in the reply table are raised as is."""

    def chat(self, messages, tools_, effort=None):
        if self.replies and isinstance(self.replies[0], Exception):
            raise self.replies.pop(0)
        return super().chat(messages, tools_, effort)


def turn_of(tmp_path, llm, text="查一下", principal=("cli", "alex"), **kw) -> Turn:
    tmp_path.mkdir(exist_ok=True)
    ex, _ = make(tmp_path)
    return Turn(Request(prompt=text, principal_kind=principal[0], principal_id=principal[1], message_id="m", llm=llm,
                        executor=ex, now=NOW, **kw))


def walk(tmp_path, replies, llm=ScriptedLLM, **kw):
    turn = turn_of(tmp_path, llm(replies), **kw)
    _, path = FG.trace(HF.APP, {"turn": turn}, {"recursion_limit": HF.step_limit(turn.req.max_rounds)})
    return turn, path


# ---------------------------------------------------------------- edge by edge

@pytest.mark.parametrize("src,verdict,dst", [
    ("identify", "ok", "select_tools"), ("identify", "denied", "__end__"),
    ("model", "tools", "run_tools"), ("model", "reply", "gate_leak"), ("model", "overflow", "compact"), ("model", "done", "finish"),
    ("gate_leak", "pass", "gate_bypass"), ("gate_leak", "bounce", "bounce"), ("gate_leak", "run_text", "run_text_tools"),
    ("gate_leak", "done", "finish"),
    ("gate_bypass", "pass", "gate_mail"), ("gate_bypass", "bounce", "bounce"), ("gate_bypass", "done", "finish"),
    ("gate_mail", "pass", "gate_deals"), ("gate_mail", "bounce", "bounce"),
    ("gate_deals", "pass", "gate_exhaust"), ("gate_deals", "bounce", "bounce"), ("gate_deals", "code", "deals_answer"),
    ("gate_deals", "done", "finish"),
    ("gate_exhaust", "pass", "gate_source"), ("gate_exhaust", "bounce", "bounce"),
    ("gate_source", "pass", "gate_link"), ("gate_source", "bounce", "bounce"), ("gate_source", "done", "finish"),
    ("gate_link", "pass", "gate_gap"), ("gate_link", "bounce", "bounce"), ("gate_link", "done", "finish"),
    ("gate_gap", "pass", "deliver"), ("gate_gap", "bounce", "bounce"),
])
def test_verdict_edges(src, verdict, dst):
    # Red if: any gate's exit is wired wrong (bounce connected to output, full search ahead of deals…)
    assert FG.route(HF.APP, src, {"verdict": verdict}) == dst


@pytest.mark.parametrize("src", ["compact", "run_text_tools"])
def test_round_cap_is_an_edge(tmp_path, src):
    # Red if: the round cap is not on an edge → bounce / tools can loop forever; or the two wrap-up rounds are missing
    turn = turn_of(tmp_path, ScriptedLLM([]), max_rounds=3)
    for rnd, want in ((4, "model"), (5, "out_of_rounds")):
        turn.rnd = rnd
        assert FG.route(HF.APP, src, {"turn": turn}) == want


def test_bad_tool_call_ends_the_turn(tmp_path):
    # Red if: the model is asked again after a bad call settled on a degraded result; or no return to the model after a normal tool round
    turn = turn_of(tmp_path, ScriptedLLM([]))
    assert FG.route(HF.APP, "run_tools", {"turn": turn}) == "model"
    turn.out = agent.Reply(text="x")
    assert FG.route(HF.APP, "run_tools", {"turn": turn}) == "finish"


# ---------------------------------------------------------------- full-graph walk

def test_whole_graph_walks_every_edge(tmp_path):
    # Red if: an edge cannot be reached in a real run (gate wired backwards / node does not return that verdict), or a new edge has no scenario
    paths = []

    def go(name, replies, **kw):
        turn, path = walk(tmp_path / name, replies, **kw)
        paths.append(path)
        return turn, path

    turn, _ = go("denied", [], principal=("ha_user", "stranger"))
    assert turn.out.degraded == "identity"
    _, path = go("plain", [call("t__read", {"n": 1}), {"content": "查好了"}])
    assert path == ["identify", "select_tools", "model", "run_tools", "model", "gate_leak", "gate_bypass", "gate_mail",
                    "gate_deals", "gate_exhaust", "gate_source", "gate_link", "gate_gap", "deliver", "finish"]
    go("leak", [{"content": LEAK}, {"content": "好了"}])
    turn, path = go("leak_text", [call("t__read", {"n": 1}), call("t__read", {"n": 2}), {"content": LEAK}, {"content": LEAK}],
                    max_rounds=2)
    assert "run_text_tools" in path and turn.out.degraded == "tool_leak"
    turn, _ = go("bypass", [{"content": "有课"}] * 2, cache_bypass=True)
    assert turn.out.degraded == "bypass_no_live"
    go("mail", [{"content": "扣了 $5。"}] * 4, text="这笔扣了多少钱", exhaust={"question": "这笔扣了多少钱", "mail": True})
    go("exhaust", [{"content": "我不确定。"}] * 4, text="明天有课吗", exhaust={"question": "明天有课吗", "school": True})
    turn, _ = go("source", [{"content": "明天没课。"}] * 2, source_guard={"high_evidence": False})
    assert turn.out.degraded == "source_unsupported"
    q = "Amex 开卡奖励还能申请吗"
    turn, path = go("deals", [{"content": "现在可以去官网申请开卡奖励。"}] * 3, text=q, deals_question=q)
    assert path.count("bounce") == 2 and path[-2:] == ["deals_answer", "finish"] and turn.out.degraded == "deals_gate"
    said = {"content": "Rogers 现在还能申请,去官网办。"}
    turn, _ = go("deals_school", [call("deals__search", {"query": "x"}), said, said, said], text="明天有课吗",
                 deals_question="明天有课吗", source_guard={"high_evidence": True})
    assert turn.out.degraded == "deals_gate" and "Rogers" not in turn.out.text
    turn, _ = go("link", [{"content": "去官网点 DONATE。"}, {"content": "去官网点 DONATE:https://made.up/x"}], lark_style="elsa")
    assert turn.out.text == "去官网点 DONATE。"
    go("gap", [{"content": "这个我还不会。"}] * 2, gap_reporter=lambda q, m: {"gap_id": "g"},
       read_tools={"knowledge_search": lambda a: {"status": "ok", "content": ""}})
    go("overflow", [call("t__read", {"n": 1}), RuntimeError("context_overflow"), {"content": "好了"}], llm=Boom)
    two = [call("t__read", {"n": 1}), call("t__read", {"n": 2})]
    # in the wrap-up rounds: context overflow / rounds used up after parsing and executing text calls → fallback
    turn, path = go("spent_compact", two + [{"content": LEAK}, RuntimeError("context_overflow")], llm=Boom, max_rounds=2)
    assert path[-3:] == ["compact", "out_of_rounds", "finish"] and turn.out.degraded == "max_rounds"
    turn, path = go("spent_text", two + [RuntimeError("context_overflow"), {"content": LEAK}], llm=Boom, max_rounds=2)
    assert path[-3:] == ["run_text_tools", "out_of_rounds", "finish"] and turn.out.rounds == 3
    # wrap-up round (no tools) and the model still sends tool calls → the model node ends directly
    turn, path = go("tools_when_none", two + [call("t__read", {"n": 3})], max_rounds=2)
    assert path[-2:] == ["model", "finish"] and turn.out.degraded == "max_rounds"
    turn, _ = go("malformed", [BAD_CALL])
    assert turn.out.degraded == "malformed_tool"
    assert FG.missing_edges(HF.APP, paths) == []


def test_flow_doc_matches_graph():
    # Red if: the graph changed (gate added / reordered) without the manual following
    assert FG.doc_problem(HF.APP, DOC, HF.FLOW) is None


def test_every_node_is_small():
    # Red if: the graph grows back into one big function
    for name, fn in HF.NODES.items():
        assert len(inspect.getsourcelines(fn)[0]) <= FG.NODE_MAX_LINES, name
    assert len(inspect.getsourcelines(agent.handle)[0]) <= FG.NODE_MAX_LINES


def test_long_conversation_within_step_limit(tmp_path):
    # Red if: the step limit uses LangGraph's default 25 → long multi-tool-round conversations raise midway
    turn, _ = walk(tmp_path, [call("t__read", {"n": i}, f"c{i}") for i in range(14)], max_rounds=12)
    assert turn.out.degraded == "max_rounds" and len(turn.calls) == 12


# ---------------------------------------------------------------- tracking tool added when the deals gate bounces a tracking intent

def test_track_intent_retry_brings_track_tools(tmp_path):
    # Red if: the bounce only adds deals.search → in the "取消" (cancel) round of a tracking thread the model has no deals.untrack
    ex = Executor(C.load(ROOT / "config"), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW)
    llm = ScriptedLLM([{"content": "好的,已经取消了。"}, {"content": "好的。"}, {"content": "好的。"}])
    q = "取消追踪那个机票"
    agent.handle(q, principal_kind="cli", principal_id="alex", message_id="m", llm=llm, executor=ex, now=NOW, deals_question=q)
    retry = llm.seen[1][1]
    assert {"deals__search", "deals__untrack", "deals__tracks"} <= set(retry), retry


def test_track_retry_skips_done_writes_and_after_link_retry(tmp_path):
    # Red if: a write already done / held for confirmation this turn is offered again (different args = done twice); tracking creation added for a list / cancel question only;
    # write capabilities return to the tool table after the add-link bounce
    class Ctx:
        track = ("cancel", {})

    turn = turn_of(tmp_path, ScriptedLLM([]))
    turn.reg = C.load(ROOT / "config")
    assert G.deals_retry_caps(turn, Ctx()) == ["deals.search", "deals.untrack", "deals.tracks"]
    for status in ("succeeded", "needs_clarification"):
        turn.calls = [{"capability": "deals.untrack", "status": status}]
        assert G.deals_retry_caps(turn, Ctx()) == ["deals.search", "deals.tracks"], status
    turn.calls = []
    Ctx.track = ("create", {})
    assert G.deals_retry_caps(turn, Ctx()) == ["deals.search", "deals.track", "deals.tracks"]
    turn.link_retried = True
    assert G.deals_retry_caps(turn, Ctx()) == ["deals.search", "deals.tracks"]
    turn.link_retried = False
    Ctx.track = ("list", {})
    assert G.deals_retry_caps(turn, Ctx()) == ["deals.search", "deals.tracks"]
    Ctx.track = None
    assert G.deals_retry_caps(turn, Ctx()) == ["deals.search"]
