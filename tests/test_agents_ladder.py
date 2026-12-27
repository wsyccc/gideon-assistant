# -*- coding: utf-8 -*-
"""Escalation fallback subgraph `agents.ladder` (spec docs/design/langgraph-ladder.md): one test per conditional edge, every path through the whole graph
+ missing_edges == [], diagram checked against the spec, allowlist / unknown / claude unavailable / mistake book, and a replay of a Muse popup.
Models are injected fake single-tier calls (⛔ no real model); the phone is fake."""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.agents import ladder as L
from gideon.agents import runner as AR
from gideon.agents.base import AgentResult, AgentTask, Attempt

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs/design/langgraph-ladder.md"
ALL = ("qwen", "codex", "agy", "claude")


class World:
    """A small world that breaks: with broken=True the program tier is stuck; action fix repairs it. answers[tier] = JSON the model returns (None = tier not deployed;
    Exception = the tier raises); act_status makes the action return failed / unknown; every tier call and action is recorded."""

    def __init__(self, answers=None, *, broken=True, act_status="done", fix_works=True):
        self.answers, self.broken, self.act_status, self.fix_works = dict(answers or {}), broken, act_status, fix_works
        self.calls, self.acts, self.programs, self.checks = [], [], 0, 0
        self.check_raises = self.rerun_stuck = False

    # hooks
    def program(self, s):
        self.programs += 1
        if self.broken or (self.rerun_stuck and self.programs > 1):
            return L.Outcome(False, "屏上有个弹窗", {"title": "你的Muse现在可以讲话了"})
        return L.Outcome(True, result="聊天页")

    def ask(self, s, tier):
        return AgentTask(name="t", prompt=f"scene {s.get('scene')} tried {L.summary(s.get('tried') or [])}",
                         expect="json", required_keys=("action",), consults=0)

    def act(self, s, action):
        self.acts.append(action)
        if isinstance(self.act_status, Exception):
            raise self.act_status
        if self.act_status == "done" and action.name == "fix" and self.fix_works:
            self.broken = False
        return L.ActResult(self.act_status, f"did {action.name}")

    def check(self, s):
        self.checks += 1
        if self.check_raises:
            raise OSError("dump failed")
        return not self.broken

    def run(self, task, chain=()):
        assert len(chain) == 1                       # call one tier at a time (⛔ never let the runner degrade through the whole chain)
        tier = chain[0]
        self.calls.append(tier)
        a = self.answers.get(tier)
        if isinstance(a, Exception):
            raise a
        if a is None:
            return AgentResult(ok=False, attempts=[Attempt(tier, "unavailable", "not deployed")])
        return AgentResult(ok=True, backend=tier, text=str(a), data=a, attempts=[Attempt(tier, "ok")])

    def app(self, *, allowed=("fix", "reread"), checkpointer=None, tiers=AR.CHAIN):
        return L.ladder("t", program=self.program, ask=self.ask, act=self.act, check=self.check, allowed=allowed,
                        run=self.run, checkpointer=checkpointer, tiers=tiers)


FIX = {"action": "fix", "why": "tap 'later'"}
NOPE = {"action": "none", "why": "not sure"}


@pytest.fixture
def order(monkeypatch):
    """Pin this round's tier order (⛔ no change with the test date / month-end order); default = steady state (past MONTH_END, claude stopped)."""
    box = {"v": ("qwen", "codex", "agy")}
    monkeypatch.setattr(AR, "active_chain", lambda chain=AR.CHAIN, now=None: tuple(t for t in box["v"] if t in chain))
    return box


@pytest.fixture
def mb(monkeypatch):
    got = []
    from gideon.agents import mistakebook as MB
    monkeypatch.setattr(MB, "safe_record", lambda **kw: got.append(kw))
    return got


def walk(app, state=None, config=None, **kw):
    return FG.trace(app, state if state is not None else {"goal": "回到 Muse 聊天页"}, config, **kw)


# ---------------------------------------------------------------- each conditional edge

@pytest.fixture
def app():
    return World().app()


@pytest.mark.parametrize("state,want", [
    ({"ok": True}, FG.END),                                                    # program tier ok: ⛔ no model call
    ({"ok": False, "rnd": 1, "order": ["qwen", "codex"], "tried": []}, "qwen"),    # first available tier
    ({"ok": False, "rnd": 1, "order": ["codex", "agy"], "tried": []}, "codex"),    # tiers not in the order are skipped
    ({"ok": False, "rnd": 1, "order": ["agy"], "tried": []}, "agy"),
    ({"ok": False, "rnd": 1, "order": ["claude"], "tried": []}, "claude"),
    ({"ok": False, "rnd": 1, "order": [], "tried": []}, "ask_alex"),           # no tier at all: straight to Alex
    # round 2 (Alex tapped retry): tiers tried last round are usable again (dropping the rnd filter → red)
    ({"ok": False, "rnd": 2, "order": ["qwen"], "tried": [{"rnd": 1, "tier": "qwen", "status": "failed"}]}, "qwen"),
])
def test_after_program_routes(app, state, want):
    assert FG.route(app, "program", state) == want


def _t(*rows):
    return [{"rnd": 1, "tier": t, "status": st} for t, st in rows]


@pytest.mark.parametrize("state,want", [
    ({"fixed": True, "rnd": 1, "order": ALL, "tried": _t(("qwen", "ok"))}, "rerun"),            # readback says fixed: stop
    ({"fixed": False, "rnd": 1, "order": ALL, "tried": _t(("qwen", "unknown"))}, "ask_alex"),   # unknown stops escalation
    ({"fixed": False, "rnd": 1, "order": ALL, "tried": _t(("qwen", "failed"))}, "codex"),
    ({"fixed": False, "rnd": 1, "order": ALL, "tried": _t(("qwen", "failed"), ("codex", "refused"))}, "agy"),
    ({"fixed": False, "rnd": 1, "order": ALL, "tried": _t(("qwen", "unavailable"), ("codex", "failed"),
                                                           ("agy", "failed"))}, "claude"),
    ({"fixed": False, "rnd": 1, "order": ["codex", "qwen"], "tried": _t(("codex", "failed"))}, "qwen"),
    ({"fixed": False, "rnd": 1, "order": ["qwen", "codex"], "tried": _t(("qwen", "failed"), ("codex", "failed"))},
     "ask_alex"),                                                                                # tiers used up
])
def test_after_verify_routes(app, state, want):
    assert FG.route(app, "verify", state) == want


def test_rerun_and_alex_routes(app):
    # Red if: still stuck after rerun but END (Alex not told) / Alex picks drop yet program runs again
    assert FG.route(app, "rerun", {"ok": True}) == FG.END
    assert FG.route(app, "rerun", {"ok": False}) == "ask_alex"
    assert FG.route(app, "ask_alex", {"alex": "retry"}) == "program"
    assert FG.route(app, "ask_alex", {"alex": "drop"}) == FG.END
    assert FG.route(app, "ask_alex", {"alex": ""}) == FG.END


# ---------------------------------------------------------------- every path through the whole graph

def test_program_ok_never_calls_a_model(order):
    # Red if: a healthy program tier still calls a model
    w = World(broken=False)
    final, path = walk(w.app())
    assert path == ["program"] and final["ok"] and final["result"] == "聊天页" and w.calls == []


def test_qwen_fixes_and_later_tiers_get_zero_calls(order, mb):
    # Red if: escalating after it is fixed / no program rerun to get output / Qwen fixing it itself lands in the mistake book
    w = World({"qwen": FIX, "codex": FIX})
    final, path = walk(w.app())
    assert path == ["program", "qwen", "act", "verify", "rerun"]
    assert w.calls == ["qwen"] and final["fixed_by"] == "qwen" and final["ok"] and final["result"] == "聊天页"
    assert final["tried"][-1]["status"] == "ok" and not final["ask_alex"] and mb == []


def test_nth_tier_fixes_and_mistakebook_gets_cloud_answer(order, mb):
    # Red if: stops when Qwen fails / keeps escalating after tier N fixed it / a cloud-fixed sample is missing from the mistake book (or lacks scene + cloud solution)
    w = World({"qwen": NOPE, "codex": {"action": "reread"}, "agy": FIX, "claude": FIX})
    final, path = walk(w.app())
    assert path == ["program", "qwen", "verify", "codex", "act", "verify", "agy", "act", "verify", "rerun"]
    assert w.calls == ["qwen", "codex", "agy"] and final["fixed_by"] == "agy"
    assert [r["status"] for r in final["tried"]] == ["stuck", "failed", "failed", "ok"]   # codex reread did not fix it on readback
    assert len(mb) == 1 and mb[0]["source"] == "ladder:t"
    assert '"action": "fix"' in mb[0]["final_answer"].replace("'", '"')
    assert "none" in mb[0]["qwen_output"] and mb[0]["meta"]["scene"] == {"title": "你的Muse现在可以讲话了"}
    assert mb[0]["meta"]["fixed_by"] == "agy"


def test_all_fail_asks_alex_in_plain_words(order):
    # Red if: all failing ends silently / the plain-words message omits where it stuck and what was tried
    w = World({"qwen": NOPE, "codex": NOPE, "agy": NOPE})
    final, path = walk(w.app())
    assert path == ["program", "qwen", "verify", "codex", "verify", "agy", "verify", "ask_alex"]
    assert not final["ok"] and "屏上有个弹窗" in final["ask_alex"] and "codex failed" in final["ask_alex"]
    assert w.acts == []


@pytest.mark.parametrize("status", ["unknown", RuntimeError("adb disconnected")])
def test_unknown_stops_escalation(order, status):
    # Red if: acted with unknown outcome yet the next tier redoes it
    w = World({"qwen": FIX, "codex": FIX, "agy": FIX}, act_status=status)
    final, path = walk(w.app())
    assert path == ["program", "qwen", "act", "verify", "ask_alex"]
    assert w.calls == ["qwen"] and len(w.acts) == 1
    assert final["tried"][-1]["status"] == "unknown" and "核不到" in final["ask_alex"]


def test_check_raising_after_action_is_unknown(order):
    # Red if: acted, readback broke, treated as not fixed and escalated (the next tier would redo it)
    w = World({"qwen": FIX, "codex": FIX})
    w.check_raises = True
    final, path = walk(w.app())
    assert path[-1] == "ask_alex" and w.calls == ["qwen"] and final["tried"][-1]["status"] == "unknown"


def test_check_raising_without_action_keeps_escalating(order):
    # Red if: handed to Alex although nothing was done and only readback broke (the next tier could try)
    w = World({"qwen": NOPE, "codex": NOPE})
    w.check_raises = True
    final, path = walk(w.app())
    assert w.calls == ["qwen", "codex", "agy"] and path[-1] == "ask_alex"


def test_action_outside_whitelist_is_never_executed(order):
    # Red if: whatever the model says gets done (an action outside the allowlist runs)
    w = World({"qwen": {"action": "enable_voice"}, "codex": {"action": "tap_anywhere"}, "agy": FIX})
    final, path = walk(w.app())
    assert [a.name for a in w.acts] == ["fix"] and final["fixed_by"] == "agy"
    assert [r["status"] for r in final["tried"][1:3]] == ["refused", "refused"]


def test_failed_action_escalates(order):
    # Red if: a failure before side effects (failed) stops as if unknown
    w = World({"qwen": FIX, "codex": FIX, "agy": FIX}, act_status="failed")
    final, path = walk(w.app())
    assert w.calls == ["qwen", "codex", "agy"] and path[-1] == "ask_alex"
    assert all(r["status"] == "failed" for r in final["tried"][1:])


def test_unavailable_and_crashing_tiers_escalate(order, mb):
    # Red if: an undeployed / raising tier breaks the whole fallback; undeployed Qwen still lands in the mistake book (no Qwen words, useless sample)
    w = World({"qwen": None, "codex": RuntimeError("boom"), "agy": FIX})
    final, path = walk(w.app())
    assert w.calls == ["qwen", "codex", "agy"] and final["fixed_by"] == "agy"
    assert [r["status"] for r in final["tried"][1:]] == ["unavailable", "failed", "ok"]
    assert "not deployed" in final["tried"][1]["detail"]           # the message to Alex carries why each tier failed (status only → red)
    assert mb == []


def test_claude_unavailable_still_walks_the_rest(order):
    # Red if: claude not in active_chain (after month end / stopped) breaks the chain or is still called (claude may be unavailable at any time)
    order["v"] = ("qwen", "codex", "agy")
    w = World({"qwen": NOPE, "codex": NOPE, "agy": NOPE, "claude": FIX})
    final, path = walk(w.app())
    assert "claude" not in w.calls and "claude" not in path and path[-1] == "ask_alex"


def test_claude_reached_when_active(order):
    # Red if: claude is in the order but has no node / is skipped (claude before agy: the order comes from active_chain only)
    order["v"] = ("qwen", "codex", "claude", "agy")
    w = World({"qwen": NOPE, "codex": NOPE, "claude": FIX, "agy": FIX})
    final, path = walk(w.app())
    assert path == ["program", "qwen", "verify", "codex", "verify", "claude", "act", "verify", "rerun"]
    assert w.calls == ["qwen", "codex", "claude"] and final["fixed_by"] == "claude"


@pytest.mark.parametrize("v,first", [(("codex", "qwen"), "codex"), (("agy",), "agy"), (("claude",), "claude")])
def test_first_tier_follows_active_chain(order, v, first):
    # Red if: tier order is hard-coded in the subgraph (⛔ must follow active_chain)
    order["v"] = v
    w = World({t: NOPE for t in ALL})
    final, path = walk(w.app())
    assert path[1] == first and w.calls == list(v) and path[-1] == "ask_alex"


def test_no_tier_available_goes_straight_to_alex(order):
    order["v"] = ()
    w = World()
    final, path = walk(w.app())
    assert path == ["program", "ask_alex"] and "没有能用的模型档" in final["ask_alex"]


def test_popup_gone_by_itself_counts_as_self(order):
    # Red if: fixed without acting yet credited to a tier / still escalates
    w = World({"qwen": NOPE})

    def ask(s, tier):
        w.broken = False                         # the popup went away by itself while the model was thinking
        return World.ask(w, s, tier)
    app = L.ladder("t", program=w.program, ask=ask, act=w.act, check=w.check, allowed={"fix"}, run=w.run)
    final, path = walk(app)
    assert path == ["program", "qwen", "verify", "rerun"] and final["fixed_by"] == "self" and final["ok"]


def test_rerun_still_stuck_asks_alex(order):
    # Red if: readback says fixed, the program rerun is still stuck, yet success is reported
    w = World({"qwen": FIX})
    w.rerun_stuck = True
    final, path = walk(w.app())
    assert path == ["program", "qwen", "act", "verify", "rerun", "ask_alex"]
    assert not final["ok"] and "程序重跑还是不行" in final["ask_alex"]


def test_program_raising_is_stuck_with_error_as_scene(order):
    w = World({"qwen": NOPE, "codex": NOPE, "agy": NOPE})

    def program(s):
        raise ValueError("parse failed: unexpected JSON")
    app = L.ladder("t", program=program, ask=w.ask, act=w.act, check=w.check, allowed={"fix"}, run=w.run)
    final, path = walk(app)
    assert "ValueError" in final["stuck"] and "unexpected JSON" in str(final["scene"]) and path[-1] == "ask_alex"


# ---------------------------------------------------------------- waiting for Alex (interrupt)

def test_alex_retry_reruns_program_then_drop(order):
    # Red if: all failing does not interrupt (with checkpoint it should wait for Alex) / "done, retry" does not go back to program / the new round is blocked by last round's tried
    w = World({"qwen": NOPE, "codex": NOPE, "agy": NOPE})
    app = w.app(checkpointer=FG.memory_checkpointer())
    run = FG.run_thread(app, "ladder-t", "case1", {"goal": "回到 Muse 聊天页"})
    assert run.status == "interrupted" and run.interrupts[0]["reason"] and "codex failed" in run.interrupts[0]["tried"]
    assert run.interrupts[0]["scene"] == {"title": "你的Muse现在可以讲话了"}
    w.calls.clear()
    run2 = FG.run_thread(app, "ladder-t", "case1", resume={"choice": "retry"})   # Alex taps retry before actually fixing it
    assert run2.status == "interrupted" and w.calls == ["qwen", "codex", "agy"] and run2.values["rnd"] == 2
    w.broken = False                                                                 # this time Alex really fixed it
    run3 = FG.run_thread(app, "ladder-t", "case1", resume={"choice": "retry"})
    assert run3.status == "done" and run3.values["ok"] and run3.values["result"] == "聊天页"

    w2 = World({"qwen": NOPE, "codex": NOPE, "agy": NOPE})
    app2 = w2.app(checkpointer=FG.memory_checkpointer())
    FG.run_thread(app2, "ladder-t", "case2", {"goal": "x"})
    r = FG.run_thread(app2, "ladder-t", "case2", resume={"choice": "drop"})
    assert r.status == "done" and not r.values["ok"] and w2.programs == 1


def test_trace_through_interrupt_and_retry(order):
    # covers the ask_alex → program edge (for missing_edges)
    w = World({"qwen": NOPE, "codex": NOPE, "agy": NOPE})
    app = w.app(checkpointer=FG.memory_checkpointer())
    cfg = FG.thread_config("ladder-t", "tr1")
    _, p1 = walk(app, {"goal": "x"}, cfg)
    assert p1[-2:] == ["ask_alex", "__interrupt__"]
    w.broken = False
    final, p2 = walk(app, {}, cfg, resume={"choice": "retry"})
    assert p2 == ["ask_alex", "program"] and final["ok"]


# ---------------------------------------------------------------- graph building / allowlist / structure

@pytest.mark.parametrize("bad", ["enable_voice", "send_msg", "sendMessage", "pay", "delete_item", "approve",
                                 "turn_on", "post", "resend", "repost", "email_owner", "打开功能", "none", ""])
def test_dangerous_action_names_cannot_be_whitelisted(bad):
    # Red if: enable feature / send external message / pay / delete can enter the allowlist
    with pytest.raises(ValueError):
        World().app(allowed=("fix", bad))


@pytest.mark.parametrize("ok", ["tap", "dismiss", "reread", "retry", "back", "later", "wait", "scroll", "restart_app"])
def test_safe_action_names_allowed(ok):
    # Red if: NEVER is too broad and blocks common safe action names
    assert L.bad_allowed([ok]) == []


def test_empty_whitelist_and_bad_tiers_rejected():
    with pytest.raises(ValueError):
        World().app(allowed=())
    with pytest.raises(ValueError):
        World().app(tiers=("qwen", "qwen"))
    with pytest.raises(ValueError):
        World().app(tiers=("qwen", "verify"))


def test_graph_has_one_node_per_chain_tier_and_a_recursion_cap(app):
    # Red if: tier nodes not generated from CHAIN (a new tier gets no node) / recursion_limit removed (broken routing runs 10k steps)
    assert set(AR.CHAIN) <= set(app.builder.nodes)
    assert app.config.get("recursion_limit") == 3 * len(AR.CHAIN) + 8


def test_parse_action_args():
    a, _ = L.parse_action({"action": "tap", "index": 1, "why": "x"})
    assert a == L.Action("tap", {"index": 1}, "x")
    a, _ = L.parse_action({"action": "tap", "args": {"i": 2}})
    assert a.args == {"i": 2}
    assert L.parse_action("tap")[0] is None and L.parse_action({"why": "x"})[0] is None


def test_doc_mermaid_matches(app):
    # Red if: the graph changed but not the spec (or the reverse)
    assert FG.doc_problem(app, DOC, "ladder") is None


# ---------------------------------------------------------------- Muse popup replay (first case)

def test_1207_muse_popup_replay_heals_with_later(order, mb):
    # Red if: replaying "你的Muse现在可以讲话了": the model tier cannot pick "以后再说" / taps "与Muse对话" / reports fixed without reading back the chat page
    from gideon.connectors import musechat as M
    from gideon.connectors import musepopup as MP
    from tests.test_musepopup import LATER_XY, POPUP_1207, TALK_XY, PopupPhone

    phone = PopupPhone(POPUP_1207, close_xy=[LATER_XY])

    def sleep(_s):
        return None
    seen: dict = {}

    def program(s):
        xml = phone.dump()
        sc = M.parse(xml)
        if sc.chat and sc.input_xy:
            return L.Outcome(True, result="chat")
        return L.Outcome(False, "Muse 聊天页被弹窗挡住", {"title": MP.parse(xml).title})

    def ask(s, tier):
        p = MP.parse(phone.dump())
        seen[tier] = p
        if not MP.options(p, []):
            return None
        return AgentTask(name="muse-popup", prompt=MP.build_prompt(p, []), expect="json", required_keys=("action",),
                         consults=0)

    def act(s, action):
        p = seen[next(reversed(seen))]
        btn, why = MP.check_choice({"action": "tap", **action.args}, MP.options(p, []))
        if btn is None:
            return L.ActResult("failed", why)
        phone.tap(*btn.xy)
        return L.ActResult("done", f"点了「{MP.plain(btn.label)}」")

    def check(s):
        return M._settle(phone, sleep)[0]

    prompts = {}

    def run(task, chain=()):
        prompts[chain[0]] = task.prompt
        if chain[0] == "qwen":                  # the local tier is unsure
            return AgentResult(ok=True, backend="qwen", text="{}", data={"action": "none", "why": "not sure"},
                               attempts=[Attempt("qwen", "ok")])
        later = next(i for i, b in enumerate(MP.options(seen[chain[0]], [])) if MP.plain(b.label) == "以后再说")
        data = {"action": "tap", "index": later, "why": "later = close the popup"}
        return AgentResult(ok=True, backend=chain[0], text=str(data), data=data, attempts=[Attempt(chain[0], "ok")])

    app = L.ladder("muse-popup", program=program, ask=ask, act=act, check=check, allowed={"tap"}, run=run)
    final, path = walk(app)
    assert path == ["program", "qwen", "verify", "codex", "act", "verify", "rerun"]
    assert final["ok"] and final["fixed_by"] == "codex" and final["result"] == "chat"
    assert phone.taps == [LATER_XY] and TALK_XY not in phone.taps
    assert "你的Muse现在可以讲话了" in prompts["qwen"] and ": 与Muse对话" not in prompts["codex"]   # enabling buttons never enter the tappable list
    assert len(mb) == 1 and mb[0]["source"] == "ladder:muse-popup"


# ---------------------------------------------------------------- coverage check (all in one case: xdist splits processes, ⛔ no path collection across cases)

def test_every_conditional_edge_walked(order):
    # Red if: no whole-graph path walks a new edge (missing_edges non-empty), or a scenario takes the wrong node
    app0 = World().app()
    cases = [   # (order, answer per tier, World setup, expected path tail)
        (("qwen",), {}, {"broken": False}, ["program"]),
        ((), {}, {}, ["program", "ask_alex"]),
        (("codex", "qwen"), {"codex": NOPE, "qwen": NOPE}, {}, ["codex", "verify", "qwen", "verify", "ask_alex"]),
        (("agy", "claude"), {"agy": NOPE, "claude": NOPE}, {}, ["agy", "verify", "claude", "verify", "ask_alex"]),
        (("claude", "agy"), {"claude": NOPE, "agy": FIX}, {}, ["claude", "verify", "agy", "act", "verify", "rerun"]),
        (("agy",), {"agy": FIX}, {}, ["agy", "act", "verify", "rerun"]),
        (("claude",), {"claude": FIX}, {}, ["claude", "act", "verify", "rerun"]),
        (("codex",), {"codex": NOPE}, {}, ["codex", "verify", "ask_alex"]),
        (("qwen", "codex"), {"qwen": NOPE, "codex": FIX}, {}, ["qwen", "verify", "codex", "act", "verify", "rerun"]),
        (("qwen", "codex"), {"qwen": FIX}, {"act_status": "unknown"}, ["qwen", "act", "verify", "ask_alex"]),
        (("qwen",), {"qwen": FIX}, {"rerun_stuck": True}, ["qwen", "act", "verify", "rerun", "ask_alex"]),
    ]
    paths = []
    for v, answers, setup, tail in cases:
        order["v"] = v
        w = World(answers, **{k: x for k, x in setup.items() if k != "rerun_stuck"})
        w.rerun_stuck = bool(setup.get("rerun_stuck"))
        _, path = walk(w.app())
        assert path[-len(tail):] == tail, (v, path)
        paths.append(path)
    order["v"] = ("qwen",)
    w = World({"qwen": NOPE})
    app = w.app(checkpointer=FG.memory_checkpointer())
    cfg = FG.thread_config("ladder-t", "cov")
    paths.append(walk(app, {"goal": "x"}, cfg)[1])
    w.broken = False
    paths.append(walk(app, {}, cfg, resume={"choice": "retry"})[1])          # ask_alex → program → END
    w2 = World({"qwen": NOPE})
    app2 = w2.app(checkpointer=FG.memory_checkpointer())
    cfg2 = FG.thread_config("ladder-t", "cov2")
    paths.append(walk(app2, {"goal": "x"}, cfg2)[1])
    paths.append(walk(app2, {}, cfg2, resume={"choice": "drop"})[1])          # ask_alex → END
    assert FG.missing_edges(app0, paths) == []


# ---------------------------------------------------------------- review round 1 fixes (red / green each)

TOKEN = "Bearer sk-" + "a1b2c3d4e5" * 3


def test_secrets_in_scene_args_and_act_detail_never_reach_checkpoint(order):
    # Red if: scene / action args / action result enter state as is → with checkpoint _Guard rejects the write after act, and resume redoes the side effect
    w = World({"qwen": FIX})

    def program(s):
        if w.broken:
            return L.Outcome(False, f"error {TOKEN}", {"raw": TOKEN, "api_key": "x" * 8})
        return L.Outcome(True, result="ok")

    def act(s, a):
        w.broken = False
        return L.ActResult("done", f"used {TOKEN}")
    app = L.ladder("t", program=program, ask=w.ask, act=act, check=w.check, allowed={"fix"}, run=w.run,
                   checkpointer=FG.memory_checkpointer())
    run = FG.run_thread(app, "ladder-t", "sec", {"goal": "x"})
    assert run.status == "done" and run.values["ok"]
    assert "a1b2c3d4e5" not in repr(run.values) and "api_key" not in run.values["scene"]


def test_reentered_act_reads_back_before_acting(order):
    # Red if: the process dies after the action but before the checkpoint and resume redoes act (with checkpoint act reads back first and does nothing if fine)
    w = World()
    lad = L.Ladder("t", program=w.program, ask=w.ask, act=w.act, check=w.check, allowed={"fix"}, run=w.run,
                   checkpointer=FG.memory_checkpointer())
    w.broken = False                                      # the previous process already did it
    row = {"rnd": 1, "tier": "codex", "status": "picked", "action": {"name": "fix", "args": {}, "why": "",
                                                                     "request_id": "ladder:t:r:1:codex"}}
    out = lad.act({"tried": [row]})
    assert w.acts == [] and out["tried"][-1]["status"] == "done"
    w.broken = True                                       # not done yet: acts as usual, with request_id
    lad.act({"tried": [row]})
    assert [a.request_id for a in w.acts] == ["ladder:t:r:1:codex"]


def test_no_checkpointer_acts_without_extra_readback(order):
    # Red if: without checkpoint (sync call sites) there is an extra readback before every action (Muse readback takes seconds, wasted wait)
    w = World({"qwen": FIX})
    walk(w.app())
    assert w.checks == 1


def test_request_ids_are_per_run_round_and_tier(order):
    # Red if: request_id lacks run_id / round / tier → two runs or two tiers share an idempotency key and the executor treats it as replay
    ids = []
    for _ in range(2):
        w = World({"qwen": FIX}, act_status="failed")
        w.answers.update(codex=FIX, agy=FIX)
        walk(w.app())
        ids += [a.request_id for a in w.acts]
    assert len(ids) == 6 and len(set(ids)) == 6 and all(i.startswith("ladder:t:") for i in ids)


@pytest.mark.parametrize("status", ["unknown", RuntimeError("adb disconnected")])
def test_unknown_then_fixed_credits_the_tier(order, status):
    # Red if: unknown action outcome but readback says fixed is credited to self (nothing done) and missed by the mistake book
    w = World({"qwen": FIX})

    def act(s, a):
        w.broken = False
        if isinstance(status, Exception):
            raise status
        return L.ActResult(status)
    app = L.ladder("t", program=w.program, ask=w.ask, act=act, check=w.check, allowed={"fix"}, run=w.run)
    final, _ = walk(app)
    assert final["fixed_by"] == "qwen" and final["ok"]


@pytest.mark.parametrize("bad", ["ask", "run"])
def test_bad_hook_return_types_fail_the_tier_not_the_ladder(order, bad):
    # Red if: ask returns a non-AgentTask / the single-tier call a non-AgentResult and the whole graph raises (should be: this tier failed, escalate)
    w = World({"codex": FIX})

    def ask(s, tier):
        return "not a task" if bad == "ask" and tier == "qwen" else World.ask(w, s, tier)

    def run(task, chain=()):
        return {"ok": True} if bad == "run" and chain[0] == "qwen" else World.run(w, task, chain)
    app = L.ladder("t", program=w.program, ask=ask, act=w.act, check=w.check, allowed={"fix"}, run=run)
    final, _ = walk(app)
    assert final["fixed_by"] == "codex" and final["tried"][1]["status"] == "failed"
    assert ("AgentTask" if bad == "ask" else "AgentResult") in final["tried"][1]["detail"]   # the message says the hook returned the wrong type


def test_dangerous_words_in_args_are_refused(order):
    # Red if: the allowlist has a generic tap and the model's args point at "Enable / 发送" and it is done anyway
    w = World({"qwen": {"action": "fix", "args": {"label": "Enable voice"}}, "codex": {"action": "fix", "target": "发送"},
               "agy": FIX})
    final, _ = walk(w.app())
    assert [r["status"] for r in final["tried"][1:]] == ["refused", "refused", "ok"] and len(w.acts) == 1


def test_mistakebook_needs_a_real_qwen_answer(order, mb):
    # Red if: Qwen was never asked (ask raised / returned None) yet stored as a "Qwen failed" sample with empty qwen_output, polluting distillation data
    w = World({"codex": FIX})

    def ask(s, tier):
        if tier == "qwen":
            raise KeyError("scene lacks a field")
        return World.ask(w, s, tier)
    app = L.ladder("t", program=w.program, ask=ask, act=w.act, check=w.check, allowed={"fix"}, run=w.run)
    final, _ = walk(app)
    assert final["fixed_by"] == "codex" and mb == []


# ---------------------------------------------------------------- review round 2 fixes

@pytest.mark.parametrize("args", [{"note": TOKEN}, {"token": "abc"}, {"bypass": 1}])
def test_args_changed_by_scrub_are_refused_not_altered(order, args):
    # Red if: args shaped like secrets / secret key names are acted on after masking (not what the model picked)
    w = World({"qwen": {"action": "fix", "args": args}, "codex": FIX})
    final, _ = walk(w.app())
    assert final["tried"][1]["status"] == "refused" and final["fixed_by"] == "codex" and len(w.acts) == 1


def test_deep_args_are_refused(order):
    # Red if: deeply nested args hide dangerous words / escape masking and are executed
    deep = {"a": {"b": {"c": {"d": {"e": "x"}}}}}
    w = World({"qwen": {"action": "fix", "args": deep}, "codex": FIX})
    final, _ = walk(w.app())
    assert final["tried"][1]["status"] == "refused" and len(w.acts) == 1
    w = World({"qwen": {"action": "fix", "args": {"a": {"b": {"c": [{"d": "Enable voice"}]}}}}, "codex": FIX})
    final, _ = walk(w.app())                         # dangerous words within 4 levels are still found
    assert final["tried"][1]["status"] == "refused" and len(w.acts) == 1


@pytest.mark.parametrize("tools", ["write", "device"])
def test_tier_tasks_must_be_read_only(order, tools):
    # Red if: ask gives a task that can write / drive a device and the model acts inside the tier node (bypassing allowlist / request_id / readback)
    w = World({t: FIX for t in ALL})
    seen = []

    def ask(s, tier):
        return dataclasses.replace(World.ask(w, s, tier), tools=tools)

    def run(task, chain=()):
        seen.append(chain[0])
        return World.run(w, task, chain)
    app = L.ladder("t", program=w.program, ask=ask, act=w.act, check=w.check, allowed={"fix"}, run=run)
    final, _ = walk(app)
    assert seen == [] and w.acts == [] and "只读" in final["tried"][1]["detail"]


def test_level_high_is_forced_to_one_tier(order):
    # Red if: ask gives level=high and run_agent drafts + reviews over the whole chain, turning one tier into many (chain=(tier,) ignored)
    w = World({"qwen": FIX})
    levels = []

    def ask(s, tier):
        return dataclasses.replace(World.ask(w, s, tier), level="high")

    def run(task, chain=()):
        levels.append(task.level)
        return World.run(w, task, chain)
    app = L.ladder("t", program=w.program, ask=ask, act=w.act, check=w.check, allowed={"fix"}, run=run)
    walk(app)
    assert levels == ["normal"]


def test_wait_flag_for_parent_checkpointed_graph(order):
    # Red if: mounted in a checkpointed parent graph (own checkpointer=None) it cannot interrupt / read back on re-entry — wait=True turns it on
    w = World({"qwen": NOPE, "codex": NOPE, "agy": NOPE})
    lad = L.Ladder("t", program=w.program, ask=w.ask, act=w.act, check=w.check, allowed={"fix"}, run=w.run, wait=True)
    assert lad.wait and lad.checkpointer is None
    assert not L.Ladder("t", program=w.program, ask=w.ask, act=w.act, check=w.check, allowed={"fix"}).wait


def test_mistakebook_meta_has_request_id_for_dedupe(order, mb):
    # Red if: re-entering verify on resume records again with no way to dedupe (meta lacks the fixing tier's request_id)
    w = World({"qwen": NOPE, "codex": FIX})
    walk(w.app())
    assert mb[0]["meta"]["request_id"].startswith("ladder:t:") and mb[0]["meta"]["request_id"].endswith(":codex")
