# -*- coding: utf-8 -*-
"""The coordinator's two graphs: `coord-turn` (which path a message takes) and `coord-plan` (one plan version waits for confirmation → create items → read back →
enqueue → receipt). Each conditional edge is tested and the flowchart checked; one regression lock each for leftovers fixed along the way: stale state after a version change,
read the body back before executing, queue jumping only on affirmative sentences, discussing a pause does not touch the queue. The planning-side lock is in tests/test_coord.py.
Fake Feishu / executor / in-memory checkpointer throughout, ⛔ no network."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from feishu_bot import coordbot as CB
from feishu_bot import coordflow as CF
from feishu_bot import coordplanflow as CPF
from feishu_bot import sysbot as SB
from feishu_bot import test_coordbot as TC
from feishu_bot import test_turn_binding as TBD
from feishu_bot.test_coordbot import PLAN, CoordEx, ReplayEx, say
from gideon import lark_render
from gideon.adapters import flowgraph as FG
from gideon.connectors import feishu as F
from gideon.coord import analyze as AN
from gideon.core.executor import Outcome
from gideon.dev import dispatch as D

#: fixtures borrowed from other replay files: review approval (autouse), Feishu identity, coordinator environment
_review_passes, reg, env = TBD._review_passes, TBD.reg, TC.env

DOC = Path(__file__).resolve().parents[2] / "docs" / "design" / "coordinator-graphs.md"
ROOT = "om_root"


def ctx(env, text, *, mid="om_t", action=None, analyze=None, actor="alex", **kw):
    return CF.Ctx(env.shared, ROOT, mid, actor, text, ex=env.ex, kind="feishu_system", sender="on_x",
                  bl_factory=lambda: env.bl, analyze=analyze, action=action, **kw)


def facts(**kw):
    base = {"owner": True, "cancel": False, "already": False, "confirm": False, "why": "", "pause": False,
            "resume": False, "after": None, "front": None, "refs": [], "list": False, "status": False, "revise": False}
    return {"f": {**base, **kw}}


def plan_of(n=1):
    return AN.Plan("根因", proposals=[AN.Proposal(f"第{i}件", ["实测:x"], "P1", "bug", "end") for i in range(n)])


def version(env):
    return CB._read(env.shared)[ROOT]["version"]


def thread(env, ver, plan=None):
    pid = CPF.plan_id(plan or CB._plan_load(CB._read(env.shared)[ROOT]["plan"]))
    with CPF.checkpoints() as saver:
        app = CPF.build(CPF.Deps(env.shared, ROOT), saver)
        return app.get_state(FG.thread_config(CPF.FLOW, CPF.biz_id(ROOT, ver, pid)))


# ---------------------------------------------------------------- graph structure

def test_flow_diagrams_match_the_doc(env):
    # graph changed, manual not → red
    with CPF.checkpoints() as cp:
        assert FG.doc_problem(CPF.build(CPF.Deps(env.shared, ROOT), cp), DOC, "coord-plan") is None
    assert FG.doc_problem(CF.build(), DOC, "coord-turn") is None


@pytest.mark.parametrize("given,to", [
    (dict(owner=False), "__end__"), (dict(cancel=True), "cancel"), (dict(already=True), "already"),
    (dict(confirm=True), "confirm"), (dict(why="coord"), "analyze"), (dict(why="other", pause=True), "__end__"),
    (dict(pause=True), "pause"), (dict(resume=True), "resume"), (dict(after=("a", "b")), "after"),
    (dict(front="a"), "front"), (dict(refs="提示"), "tip"), (dict(refs=["bl-1"]), "add"), (dict(list=True), "list"),
    (dict(status=True), "status"), (dict(revise=True), "analyze"), (dict(), "__end__")])
def test_turn_routes(given, to):
    # one wrong route → red
    assert FG.route(CF.build(), "classify", facts(**given)) == to


@pytest.mark.parametrize("state,to", [({"error": "X", "plan": None}, "analysis_error"),
                                      ({"error": "", "plan": None}, "analysis_none"),
                                      ({"error": "", "plan": PLAN}, "propose")])
def test_analysis_routes(state, to):
    assert FG.route(CF.build(), "analyze", state) == to


def test_turn_graph_every_conditional_edge_is_walked(env):
    # run the whole graph, every conditional edge at least once; any missing → red
    app = CF.build()
    paths = []

    def walk(text, **kw):
        _final, path = FG.trace(app, {"c": ctx(env, text, **kw)})
        paths.append(path)

    def boom(*a, **k):
        raise RuntimeError("x")

    def none(*a, **k):
        return None

    walk("看看排期", actor="sam")
    walk("今天天气")
    walk("看看排期")
    walk("派活状态")
    walk("1 去派吧")
    walk("9 去派吧")
    walk("暂停自动派")
    walk("恢复自动派")
    a, b = [i.id for i in env.bl.items()][:2]
    D.set_order([a])
    walk(f"{b} 插到 {a} 后面")
    walk(f"{b} 插到最前")
    walk("为啥排期 X", analyze=boom)
    walk("为啥排期 X", analyze=none)
    walk("为啥排期 X", analyze=lambda *a, **k: PLAN)
    walk("算了")
    walk("为啥排期 X", analyze=lambda *a, **k: PLAN)
    walk("就这样派吧", mid="om_ok")
    walk("派吧", mid="om_again")
    assert FG.missing_edges(app, paths) == []


@pytest.mark.parametrize("src,state,to", [
    ("wait", {"choice": "dispatch"}, "begin"), ("wait", {"choice": "cancel"}, "close"),
    ("wait", {"choice": "revise"}, "close"),
    ("begin", {"total": 0, "due": {}, "mid": "m"}, "receipt"),
    ("begin", {"total": 1, "due": {"p#add1": "m0"}, "mid": "m"}, "advance"),
    ("begin", {"total": 1, "due": {"p#add1": "m"}, "mid": "m"}, "create"),
    ("readback", {"i": 1, "total": 2, "created": []}, "create"),
    ("readback", {"i": 2, "total": 2, "created": [{}]}, "enqueue"),
    ("readback", {"i": 2, "total": 2, "created": []}, "receipt"),
    ("enqueue", {"j": 1, "created": [{}, {}]}, "enqueue"), ("enqueue", {"j": 2, "created": [{}, {}]}, "receipt"),
    ("receipt", {"status": "confirmed"}, "__end__"), ("receipt", {"status": "pending"}, "wait")])
def test_plan_routes(env, src, state, to):
    # the switch-number and back-to-waiting edges of tries / retry_due are conditions: one wrong → red
    with CPF.checkpoints() as cp:
        assert FG.route(CPF.build(CPF.Deps(env.shared, ROOT), cp), src, state) == to


def test_plan_graph_every_conditional_edge_is_walked(env):
    # one plan version: stops waiting for confirmation → dispatch (jump failed) → back to waiting → retry with a new number succeeds → done; the other two go revise / void
    ref = env.bl.items()[0].id
    plan = AN.Plan("c", proposals=[AN.Proposal("插在参照后", ["实测:x"], "P1", "bug", f"after:{ref}"),
                                   AN.Proposal("排末尾", ["实测:x"], "P2", "chore", "end")])
    env.ex = ReplayEx(env.bl)
    deps = CPF.Deps(env.shared, ROOT, ex=env.ex, kind="feishu_system", sender="on_x", bl_factory=lambda: env.bl, plan=plan)
    CB._remember(env.shared, ROOT, plan=CB._plan_dump(plan))
    cp = FG.memory_checkpointer()
    app, paths = CPF.build(deps, cp), []

    def run(tid, state, **kw):
        final, path = FG.trace(app, state, FG.thread_config(CPF.FLOW, tid), **kw)
        paths.append(path)
        return final

    pid = CPF.plan_id(plan)

    def hang(p, ver):                      # the begin node checks the thread currently holds this version
        with SB.txn(env.shared, CB.COORD_FILE) as d:
            d.setdefault(ROOT, {}).update(plan=CB._plan_dump(p), version=ver)
        return CPF.plan_id(p)
    hang(plan, 1)
    run("t-1", {"root": ROOT, "version": 1, "pid": pid})
    out = run("t-1", {}, resume={"choice": "dispatch", "mid": "m1"})
    assert out["status"] == "pending" and "不在队列里" in out["reply"]
    D.set_order([ref])
    out = run("t-1", {}, resume={"choice": "dispatch", "mid": "m2"})
    assert out["status"] == "confirmed" and out["tries"] and not out["due"]
    hang(plan, 9)
    run("t-0", {"root": ROOT, "version": 8, "pid": pid})      # the thread holds another version → stale edge
    assert "没执行" in run("t-0", {}, resume={"choice": "dispatch", "mid": "m"})["reply"]
    for tid, choice, want in (("t-2", "cancel", "cancelled"), ("t-3", "revise", "superseded")):
        run(tid, {"root": ROOT, "version": 2, "pid": pid})
        assert run(tid, {}, resume={"choice": choice, "mid": ""})["status"] == want
    app = CPF.build(CPF.Deps(env.shared, ROOT, ex=env.ex, bl_factory=lambda: env.bl, plan=AN.Plan("空")), cp)
    run("t-4", {"root": ROOT, "version": 3, "pid": hang(AN.Plan("空"), 3)})
    assert run("t-4", {}, resume={"choice": "dispatch", "mid": "m"})["reply"].startswith("一条都没建成")
    refuse = CoordEx(env.bl)
    refuse.execute = lambda cap, *x, **k: Outcome("failed", cap, "库不通")
    app = CPF.build(CPF.Deps(env.shared, ROOT, ex=refuse, bl_factory=lambda: env.bl, plan=plan_of()), cp)
    run("t-5", {"root": ROOT, "version": 4, "pid": hang(plan_of(), 4)})
    out = run("t-5", {}, resume={"choice": "dispatch", "mid": "m"})
    assert out["status"] == "pending" and "一条都没建成" in out["reply"]
    assert FG.missing_edges(app, paths) == []


# ---------------------------------------------------------------- version goes into state

def test_each_plan_version_has_its_own_waiting_thread(env):
    # the plan version goes into state: proposing stops at interrupt; revising → old thread finishes (superseded), new one waits; void → cancelled
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    v1 = version(env)
    snap = thread(env, v1)
    assert snap.interrupts and snap.values["version"] == v1 and snap.values["pid"] == CPF.plan_id(PLAN)
    say(env, "第二单不要了", analyze=lambda *a, **k: plan_of())
    v2 = version(env)
    assert v2 > v1 and thread(env, v1, PLAN).values["status"] == "superseded" and thread(env, v2).interrupts
    say(env, "算了")
    assert thread(env, v2, plan_of()).values["status"] == "cancelled" and not thread(env, v2, plan_of()).interrupts


def test_reset_coord_json_does_not_collide_with_an_old_thread(env):
    # coord.json lost, versions restart from 1: another plan's old thread is still in the DB, the new plan must still be confirmable (red if the thread id lacks the plan hash)
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    say(env, "就这样派吧")
    (env.shared / CB.COORD_FILE).unlink()
    say(env, "为啥排期 Y", analyze=lambda *a, **k: plan_of(1))
    assert version(env) == 1
    r = say(env, "就这样派吧")
    assert "读回过" in r and "第0件" in r


def test_confirmed_thread_is_finished(env):
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    ver = version(env)
    say(env, "就这样派吧")
    snap = thread(env, ver, PLAN)
    assert snap.values["status"] == "confirmed" and not snap.next
    assert len([i for i in env.bl.items() if "协调方案" in (i.notes or "")]) == 2


def test_crash_between_steps_resumes_from_checkpoint_without_duplicates(env):
    # process died midway through creating: the next confirmation resumes from the checkpoint, created ones not recreated → red on duplicates
    env.ex = ReplayEx(env.bl)
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    ver = version(env)
    real = CoordEx.execute
    seen = []

    def flaky(self, cap, *a, **k):
        if cap == "backlog.add":
            seen.append(cap)
            if len(seen) == 2:
                raise KeyboardInterrupt("进程被杀")
        return real(self, cap, *a, **k)
    CoordEx.execute = flaky
    try:
        with pytest.raises(KeyboardInterrupt):
            say(env, "就这样派吧")
    finally:
        CoordEx.execute = real
    assert thread(env, ver, PLAN).next == ("create",)
    r = say(env, "就这样派吧")
    new = [i for i in env.bl.items() if "协调方案" in (i.notes or "")]
    assert len(new) == 2 and "读回过" in r and sorted(D.order_ids()) == sorted(i.id for i in new)
    assert [p["title"] for c, p, _ in env.ex.ran if c == "backlog.add"].count(PLAN.proposals[0].title) == 1


def test_checkpoint_store_down_keeps_the_plan_and_writes_nothing(env, monkeypatch):
    # checkpoint DB unreachable: confirmation says honestly it cannot confirm, ⛔ bypassing the graph to create items, ⛔ losing the plan
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)

    @contextlib.contextmanager
    def down(flow):
        raise FG.FlowError("连不上 PG")
        yield
    monkeypatch.setattr(CPF, "CHECKPOINTS", down)
    r = say(env, "就这样派吧")
    assert "读写不了" in r and not [c for c in env.ex.calls if c[0] == "backlog.add"]
    assert CB._read(env.shared)[ROOT].get("plan")


def test_plan_is_still_offered_when_its_thread_cannot_be_opened(env, monkeypatch):
    # checkpoint DB unreachable while proposing: still give the plan, open the thread at confirmation
    real = CPF.CHECKPOINTS

    @contextlib.contextmanager
    def down(flow):
        raise FG.FlowError("连不上 PG")
        yield
    monkeypatch.setattr(CPF, "CHECKPOINTS", down)
    assert "这么修对不对" in say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    monkeypatch.setattr(CPF, "CHECKPOINTS", real)
    assert "读回过" in say(env, "就这样派吧")


# ---------------------------------------------------------------- stale state cleared after a version change

def test_new_version_forgets_that_an_older_plan_was_filed(env):
    # Red if: the previous version's "created" is kept and after voiding the new plan "派吧" answers "已经建单入队了" (this version created nothing)
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    say(env, "就这样派吧")
    say(env, "为啥排期 Y", analyze=lambda *a, **k: plan_of())
    assert CB._read(env.shared)[ROOT].get("confirmed") is False
    say(env, "算了")
    assert say(env, "派吧") is None


# ---------------------------------------------------------------- queue commands

@pytest.mark.parametrize("text", ["{b} 无需插到队首", "{b} 不需要插到队首", "{b} 没必要插到最前", "{b} 插到队首就不用了",
                                  "{b} 能插到队首就插到队首", "{b} 无需插到 {a} 后面", "{b} 这单先别急着插到最前"])
@pytest.mark.parametrize("action", [None, "front", "after"])
def test_only_direct_affirmative_queue_jumps_write(env, text, action):
    # any text allowed between item id and verb → red (queue written, item set to auto dispatch)
    a, b = [i.id for i in env.bl.items()][:2]
    D.set_order([a])
    CB.handle(env.shared, ROOT, "om_q", "alex", text.format(a=a, b=b), ex=env.ex, kind="feishu_system", sender="on_x",
              bl_factory=lambda: env.bl, action=action, strict_writes=True)
    assert D.order_ids() == [a] and not env.bl.get(b).auto and not env.ex.calls


@pytest.mark.parametrize("text,action", [("把 {b} 插到最前", "front"), ("{b} 排到队首吧", None), ("请把 {b} 插队到最前面", None),
                                         ("把 {b} 放到 {a} 后面", "after"), ("{b} 插到 {a} 之后,谢谢", None)])
def test_direct_queue_jump_still_works(env, text, action):
    a, b = [i.id for i in env.bl.items()][:2]
    D.set_order([a])
    r = CB.handle(env.shared, ROOT, "om_q", "alex", text.format(a=a, b=b), ex=env.ex, kind="feishu_system",
                  sender="on_x", bl_factory=lambda: env.bl, action=action, strict_writes=True)
    assert "读回确认" in r and b in D.order_ids()


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("text,action", [("继续讨论暂停自动派", "resume"), ("继续讨论暂停自动派", None),
                                         ("研究一下恢复自动派", None), ("考虑暂停自动派", None), ("继续讨论暂停自动派", "pause")])
def test_talking_about_pause_never_changes_the_drain_switch(env, text, action, strict):
    # words discussing a pause resume / pause auto dispatch → red (both switch states checked)
    for drained in (True, False):
        D.set_drain(drained, "")
        CB.handle(env.shared, ROOT, f"om_{drained}", "alex", text, ex=env.ex, kind="feishu_system", sender="on_x",
                  bl_factory=lambda: env.bl, action=action, strict_writes=strict)
        assert D.drained() is drained
    assert not [c for c in env.ex.calls if c[0].startswith("queue.")]


# ---------------------------------------------------------------- read the body back before executing

def raw_card(*elements, title="标题"):
    """Raw card as read back (shape captured read-only on server: body.property.elements, text in content)."""
    card = {"schema": "2.0", "body": {"tag": "body", "property": {"elements": list(elements)}},
            "header": {"property": {"title": {"tag": "plain_text", "property": {"content": title}}}}}
    return {"message_id": "om_a", "msg_type": "interactive",
            "body": {"content": json.dumps({"json_card": json.dumps(card, ensure_ascii=False)}, ensure_ascii=False)}}


def plain(text):
    return {"tag": "div", "property": {"text": {"tag": "plain_text", "property": {"content": text}}}}


def md(*parts):
    return {"tag": "markdown", "property": {"elements": [{"tag": "plain_text", "property": {"content": p}} for p in parts]}}


class Readback(F.Feishu):
    def __init__(self, **messages):
        self.messages = messages

    def _raw_or_error(self, mid, *, raw_card=False):
        return self.messages.get(mid, "error:FeishuError")


BODY = "结论:队列停了两天\n发生了什么:没人派\n打算这么修(还没建单):\n1. [P1] 恢复队列(排队末尾;验收:实测:派出一条)"


def test_content_readback_accepts_the_whole_body_and_rejects_missing_or_replaced():
    # only checking the message exists → red: a missing line / replaced body still counts as delivered
    whole = raw_card(*[plain(x) for x in BODY.split("\n")])
    assert Readback(om_a=whole).content_readback(["om_a"], BODY) == ["ok"]
    cut = raw_card(*[plain(x) for x in BODY.split("\n")[:2]])
    assert Readback(om_a=cut).content_readback(["om_a"], BODY) == ["missing-content"]
    other = raw_card(plain("这条消息被换掉了"))
    assert Readback(om_a=other).content_readback(["om_a"], BODY) == ["missing-content"]
    preview = {"message_id": "om_a", "msg_type": "interactive",
               "body": {"content": json.dumps({"title": "结论", "elements": [[{"tag": "img", "image_key": "k"}]]})}}
    assert Readback(om_a=preview).content_readback(["om_a"], BODY) == ["missing-content"]
    assert Readback().content_readback(["om_a"], BODY) == ["unverified"]
    assert Readback(om_a={**whole, "deleted": True}).content_readback(["om_a"], BODY) == ["unverified"]


def test_content_readback_understands_rich_cards_posts_and_text():
    # bold / lists / links / collapsed "细节:" / tables must still match after rendering; a mistake judges a well-delivered plan as not delivered → red
    body = "# 处理方案\n**先停** [看板](https://x.example/a)\n- 第一步\n- 第二步\n| 项 | 值 |\n|---|---|\n| 余额 | 零元 |\n细节:改 `a.py`"
    table = {"tag": "table", "property": {"columns": [{"name": "c0", "displayName": "项"}, {"name": "c1", "displayName": "值"}],
                                          "rows": [{"c0": {"data": "余额"}, "c1": {"data": "零元"}}]}}
    listed = {"tag": "markdown", "property": {"elements": [{"tag": "list", "property": {"items": [
        {"elements": [{"tag": "plain_text", "property": {"content": t}}], "type": "ul"} for t in ("第一步", "第二步")]}}]}}
    panel = {"tag": "collapsible_panel", "property": {"elements": [md("改 ", "a.py")]}}
    link = {"tag": "link", "property": {"content": "看板", "url": {"url": "https://x.example/a"}}}
    head = {"tag": "markdown", "property": {"elements": [{"tag": "plain_text", "property": {"content": "先停"}},
                                                         {"tag": "plain_text", "property": {"content": " "}}, link]}}
    card = raw_card(head, listed, table, panel, title="处理方案")
    assert Readback(om_a=card).content_readback(["om_a"], body) == ["ok"]
    lost = json.loads(json.dumps(table))
    lost["property"]["rows"][0].pop("c1")
    cut = raw_card(head, listed, lost, panel, title="处理方案")
    assert Readback(om_a=cut).content_readback(["om_a"], body) == ["missing-content"]
    for kind, content in (("text", {"text": lark_render.strip_md(body)}),
                          ("post", {"title": "处理方案", "content": [[{"tag": "text", "text": lark_render.strip_md(body)}]]})):
        got = {"message_id": "om_a", "msg_type": kind, "body": {"content": json.dumps(content, ensure_ascii=False)}}
        assert Readback(om_a=got).content_readback(["om_a"], body) == ["ok"], kind


def test_wider_table_rows_are_not_dropped_by_the_renderer():
    # dropping the extra column when a data row has one more than the header → red (a plan with missing content marked executable)
    card = lark_render.build_card("| 步骤 | 动作 |\n|---|---|\n| 1 | 停服务 | ⛔ 先备份 |")
    [table] = [e for e in card["body"]["elements"] if e.get("tag") == "table"]
    assert len(table["columns"]) == 3 and "⛔ 先备份" in table["rows"][0].values()


def test_coordinator_plan_with_lost_text_gets_no_button_and_cannot_be_typed_confirmed(reg, tmp_path, monkeypatch):
    # recording delivery / attaching buttons when the read-back is missing words → red: "就这样派吧" creates items from a plan they did not fully see
    TBD.route(monkeypatch, "coord_analyze", "coord_confirm")
    fs, ex, bl = TBD.TB.FakeFs(), TBD.TB.FakeEx(reg), TBD.FakeBacklog()
    fs.parts_readback = lambda first, rest: ["ok"] * (1 + len(rest))
    fs.content_readback = lambda mids, text: ["missing-content"] * len(mids)
    tag = TBD.sys_turn(TBD.sys_ev("为啥排期 X 卡住", "om_q"), reg, tmp_path, bl=bl, fs=fs, ex=ex,
                       analyze=lambda *a, **k: PLAN)
    assert tag == "coord" and not CB._read(tmp_path)["om_root"].get("plan_reply_mids")
    assert any("没有确认完整送达" in t for _, t, *_ in fs.replies)
    tag = TBD.sys_turn({**TBD.sys_ev("就这样派吧", "om_ok"), "recv_ts": TBD.AFTER}, reg, tmp_path, bl=bl, fs=fs,
                       ex=ex, now=TBD.SHOWN + 6)
    assert tag == "model-blocked" and not [c for c in ex.calls if c[0] == "backlog.add"]


def test_system_plan_with_lost_text_cannot_be_executed(reg, tmp_path, monkeypatch):
    # system plans likewise: ⛔ marked "做"-able when the read-back lacks the body
    (tmp_path / "notify_ctx.json").write_text(json.dumps(TBD.CTX))
    TBD.route(monkeypatch, "propose", "sys_do")
    fs, bl = TBD.TB.FakeFs(), TBD.FakeBacklog()
    fs.parts_readback = lambda first, rest: ["ok"] * (1 + len(rest))
    fs.content_readback = lambda mids, text: ["missing-content"] * len(mids)
    TBD.sys_turn(TBD.sys_ev("怎么处理", "om_q"), reg, tmp_path, bl=bl, fs=fs)
    assert SB.load_plans(tmp_path)["om_root"]["status"] != "approved"
    TBD.sys_turn({**TBD.sys_ev("做", "om_do"), "recv_ts": TBD.AFTER}, reg, tmp_path, bl=bl, fs=fs, now=TBD.SHOWN + 6)
    assert bl.items() == []


# ---------------------------------------------------------------- dev-review round 1

def test_retiring_a_half_run_thread_drops_it(env):
    # crashed midway then revised: the old thread is never resumed and must be deleted → red if it stays (cleanup cannot collect it)
    env.ex = ReplayEx(env.bl)
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    ver = version(env)
    real = CoordEx.execute

    def die(self, cap, *a, **k):
        if cap == "backlog.add":
            raise KeyboardInterrupt("进程被杀")
        return real(self, cap, *a, **k)
    CoordEx.execute = die
    try:
        with pytest.raises(KeyboardInterrupt):
            say(env, "就这样派吧")
    finally:
        CoordEx.execute = real
    say(env, "算了")
    assert thread(env, ver, PLAN).created_at is None


def test_new_message_finishing_a_half_run_returns_that_receipt_once(env):
    # resume with another confirmation message: the receipt is this one's result, ⛔ dropping it and rerunning on a new thread
    env.ex = ReplayEx(env.bl)
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    ver = version(env)
    real = CoordEx.execute
    calls = []

    def die_once(self, cap, *a, **k):
        calls.append(cap)
        if calls.count("backlog.add") == 2 and cap == "backlog.add":
            raise KeyboardInterrupt("进程被杀")
        return real(self, cap, *a, **k)
    CoordEx.execute = die_once
    try:
        with pytest.raises(KeyboardInterrupt):
            say(env, "就这样派吧")
        r = say(env, "就这样派吧")
    finally:
        CoordEx.execute = real
    assert "读回过" in r and version(env) == ver + 1          # +1 only from clearing the plan after creation, no extra version rerun


def test_confirm_with_a_replaced_plan_writes_nothing(env):
    # confirming an old plan after the thread changed version: not executed → red if items are created anyway
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    say(env, "第二单不要了", analyze=lambda *a, **k: plan_of())
    before = len(env.bl.items())
    r = CB.confirm(env.shared, ROOT, "om_late", PLAN, ex=env.ex, kind="feishu_system", sender="on_x", question="q",
                   bl_factory=lambda: env.bl)
    assert "没执行" in r and len(env.bl.items()) == before


def test_plan_replaced_while_running_is_not_cleared(env):
    # they revise while it runs: the old version finishing ⛔ clears the new plan
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    real = CoordEx.execute

    def revise_midway(self, cap, *a, **k):
        if cap == "backlog.add":
            CB._remember(env.shared, ROOT, plan=CB._plan_dump(plan_of()))
        return real(self, cap, *a, **k)
    CoordEx.execute = revise_midway
    try:
        say(env, "就这样派吧")
    finally:
        CoordEx.execute = real
    assert CB._read(env.shared)[ROOT]["plan"] == CB._plan_dump(plan_of())


@pytest.mark.parametrize("sent,shown", [("改 a.py\n改 a.py", "改 a.py"), ("| 甲 | 开 |\n| 乙 | 开 |", "甲乙开"),
                                        ("把开关打开\n开", "把开关打开")])
def test_each_shown_piece_counts_once(sent, shown):
    # one of two repeated values missing, or a short word only present inside a long sentence → counts as missing (red with whole-substring matching)
    from gideon.connectors.feishu import missing_lines
    assert missing_lines(sent, shown)


def test_connection_string_password_is_masked_in_evidence():
    from gideon.coord import analyze
    assert "s3cretpw" not in analyze.mask("连不上 postgres://gideon:s3cretpw@nas:5432/gideon")


def test_evidence_is_read_even_when_state_db_is_down(env, monkeypatch):
    # state DB down on the dispatch host, file logs still readable → red if the DB is required first
    from gideon.coord import analyze, ops

    def down():
        raise D.DS.StateDown("连不上")
    monkeypatch.setattr(D, "state_in_db", down)
    monkeypatch.setattr(D, "server_gate", lambda: "")
    monkeypatch.setattr(analyze, "local_evidence", lambda ids, bl, sd: "日志在")
    assert ops.run_local("field_evidence", {"ids": []}) == {"ok": True, "result": "日志在"}


# ---------------------------------------------------------------- dev-review round 2

def test_revision_between_check_and_run_executes_nothing(env, monkeypatch):
    # they revise after the check and before the run: the old confirmation ⛔ moves to the new version number and runs the old plan
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    real = CPF._waiting

    def revised_first(app, deps, *a):
        CB.set_plan(env.shared, ROOT, CB._plan_dump(plan_of()))
        return real(app, deps, *a)
    monkeypatch.setattr(CPF, "_waiting", revised_first)
    before = len(env.bl.items())
    r = say(env, "就这样派吧")
    assert "没执行" in r and len(env.bl.items()) == before
    assert CB._read(env.shared)[ROOT]["plan"] == CB._plan_dump(plan_of())


def test_same_text_reissued_while_running_is_not_cleared(env):
    # another version with the same text appears while running: the old version finishing ⛔ clears the new one by content hash
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    real = CoordEx.execute

    def reissue(self, cap, *a, **k):
        if cap == "backlog.add":
            CB._remember(env.shared, ROOT, plan=CB._plan_dump(PLAN))
        return real(self, cap, *a, **k)
    CoordEx.execute = reissue
    try:
        say(env, "就这样派吧")
    finally:
        CoordEx.execute = real
    assert CB._read(env.shared)[ROOT]["plan"] == CB._plan_dump(PLAN)


def test_drop_half_run_keeps_a_finished_thread(env):
    # the thread just finished before the lock was taken: receipt and registration must stay → red if deleted by the old snapshot
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    ver = version(env)
    say(env, "就这样派吧")
    with CPF.checkpoints() as cp:
        app = CPF.build(CPF.Deps(env.shared, ROOT), cp)
        cfg = FG.thread_config(CPF.FLOW, CPF.biz_id(ROOT, ver, CPF.plan_id(PLAN)))
        CPF._drop_half_run(app, cp, cfg)
        assert app.get_state(cfg).values["reply"]


def test_long_single_card_is_checked_whole_not_split():
    # one card holds 4000+ chars: checking by long-message segments would just "cannot read", buttons clickable with content missing
    body = "\n".join(f"第 {i} 步:改第 {i} 个文件并读回确认,保证不重复执行" for i in range(220))
    assert len(body) > 4000
    card = {"message_id": "om_a", "msg_type": "interactive", "body": {"content": json.dumps(
        {"body": {"elements": [{"tag": "markdown", "content": body[:-200]}]}}, ensure_ascii=False)}}
    assert Readback(om_a=card).content_readback(["om_a"], body) == ["missing-content"]


def test_card_title_does_not_stand_in_for_a_lost_body_line():
    content = {"json_card": json.dumps({"header": {"title": {"tag": "plain_text", "content": "先备份生产库"}},
                                        "body": {"elements": [{"tag": "markdown", "content": "停服务"},
                                                              {"tag": "button", "text": {"tag": "plain_text", "content": "取消"}}]}},
                                       ensure_ascii=False)}
    card = {"message_id": "om_a", "msg_type": "interactive", "body": {"content": json.dumps(content, ensure_ascii=False)}}
    for lost in ("先备份生产库", "取消"):
        assert Readback(om_a=card).content_readback(["om_a"], f"停服务\n{lost}", body_only=True) == ["missing-content"], lost
    assert Readback(om_a=card).content_readback(["om_a"], "停服务", body_only=True) == ["ok"]


def test_matching_follows_text_order_across_line_boundaries():
    from gideon.connectors.feishu import missing_lines
    assert missing_lines("XY\nABC\nXYAB", "XYABCXYAB") == []


@pytest.mark.parametrize("sent,shown", [("先备份\n再停服务", "再停服务先备份"), ("| 甲 | 开 |\n| 乙 | 关 |", "甲关乙开")])
def test_swapped_steps_or_cells_are_not_accepted(sent, shown):
    from gideon.connectors.feishu import missing_lines
    assert missing_lines(sent, shown)


def test_header_is_read_first_whatever_the_key_order():
    # the API returns keys alphabetically (body before header): the title line must still match
    content = {"json_card": '{"body":{"elements":[{"tag":"markdown","content":"停服务"}]},'
                            '"header":{"title":{"tag":"plain_text","content":"变更清单"}}}'}
    card = {"message_id": "om_a", "msg_type": "interactive", "body": {"content": json.dumps(content, ensure_ascii=False)}}
    assert Readback(om_a=card).content_readback(["om_a"], "# 变更清单\n停服务") == ["ok"]


def test_flat_card_title_does_not_stand_in_for_a_lost_line():
    card = {"message_id": "om_a", "msg_type": "interactive",
            "body": {"content": json.dumps({"title": "先备份", "elements": [[{"tag": "text", "text": "停服务"}]]}, ensure_ascii=False)}}
    assert Readback(om_a=card).content_readback(["om_a"], "先备份\n停服务", body_only=True) == ["missing-content"]


def test_replaced_link_target_is_missing():
    def card(url):
        inner = {"body": {"elements": [{"tag": "link", "content": "文档", "url": {"url": url}}]}}
        return {"message_id": "om_a", "msg_type": "interactive",
                "body": {"content": json.dumps({"json_card": json.dumps(inner)})}}
    text = "[文档](https://example.com/a)"
    assert Readback(om_a=card("https://example.com/a")).content_readback(["om_a"], text) == ["ok"]
    assert Readback(om_a=card("https://evil.example/b")).content_readback(["om_a"], text) == ["missing-content"]


def test_card_body_is_read_once():
    # read twice: unreadable the first time, missing body found only on the second, buttons not voided
    from feishu_bot.turn import Turn
    reads = []

    class Fs:
        def content_readback(self, mids, text, **kw):
            reads.append(kw)
            return ["unverified"]
    assert Turn.card_body(SimpleNamespace(fs=Fs()), "om_a", "x") == "unverified" and reads == [{"body_only": True}]


def test_evidence_rejects_a_non_dispatch_host_and_survives_a_broken_backlog(env, monkeypatch):
    from gideon.coord import analyze, ops
    monkeypatch.setattr(D, "state_in_db", lambda: False)
    monkeypatch.setattr(D, "server_gate", lambda: "⛔ 不是派活机")
    assert ops.run_local("field_evidence", {"ids": []})["ok"] is False
    monkeypatch.setattr(D, "server_gate", lambda: "")

    def broken():
        raise KeyError("backlog.toml")
    monkeypatch.setattr(ops.B, "Backlog", broken)
    monkeypatch.setattr(analyze, "local_evidence", lambda ids, bl, sd: f"日志在 {bl}")
    assert ops.run_local("field_evidence", {"ids": []}) == {"ok": True, "result": "日志在 None"}


# ---------------------------------------------------------------- before dev-review round 3

def test_cancel_before_the_thread_exists_executes_nothing(env, monkeypatch):
    # they voided the plan while the old thread failed to open (or was just deleted): the rebuilt thread must re-check on entry → red if it creates directly
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    with CPF.checkpoints() as cp:
        cp.delete_thread(FG.thread_config(CPF.FLOW, CPF.biz_id(ROOT, version(env), CPF.plan_id(PLAN)))["configurable"]["thread_id"])
        cp.forget(FG.thread_config(CPF.FLOW, CPF.biz_id(ROOT, version(env), CPF.plan_id(PLAN)))["configurable"]["thread_id"],
                  any_status=True)
    real = CPF._waiting

    def cancelled_first(app, deps, *a):
        CB.set_plan(env.shared, ROOT, None, "cancel")
        return real(app, deps, *a)
    monkeypatch.setattr(CPF, "_waiting", cancelled_first)
    before = len(env.bl.items())
    assert "没执行" in say(env, "就这样派吧") and len(env.bl.items()) == before


def test_retry_ledger_of_another_version_is_kept(env):
    # two thread versions write back one after another: the later one holds an old reading ⛔ erasing / rewinding what others recorded
    def ledger():
        st = CB._read(env.shared)[ROOT]
        return st["tries"], st["retry_due"]
    CB.save_retry(env.shared, ROOT, {"a#add1": 1}, {"a#add1": "om_1"})
    CB.save_retry(env.shared, ROOT, {"b#add1": 2}, {})
    assert ledger() == ({"a#add1": 1, "b#add1": 2}, {"a#add1": "om_1"})
    CB.save_retry(env.shared, ROOT, {"a#add1": 2}, {})                  # number switched: pending record deleted
    assert ledger() == ({"a#add1": 2, "b#add1": 2}, {})
    CB.save_retry(env.shared, ROOT, {"a#add1": 1}, {"a#add1": "om_1"})  # an old reading arrives late
    assert ledger() == ({"a#add1": 2, "b#add1": 2}, {})


def test_reply_lines_mask_connection_string_passwords():
    assert "s3cretpw" not in CPF.scrub("修 postgres://gideon:s3cretpw@nas/gideon 连不上")


def test_private_key_blocks_are_masked_even_when_cut_off():
    mark = "PRIVATE " + "KEY"                       # assembled: ⛔ no private-key-shaped literal in the repo
    key = f"-----BEGIN OPENSSH {mark}-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH {mark}-----"
    for cut in (key, key.split("\n", 1)[1], key.rsplit("\n", 1)[0]):
        assert "b3BlbnNz" not in AN.mask(f"{cut}") and "b3BlbnNz" not in AN.mask(cut)


def test_unreachable_dispatch_host_still_reads_shared_history(env, monkeypatch):
    class Store:
        def current(self):
            return {"item": ""}

        def history(self, n, item):
            return [{"at": "2026-12-26T00:00", "item": "bl-00000001", "result": "verified", "detail": "库里的"}]
    monkeypatch.setattr(D, "state_store", lambda *a, **k: Store())
    out = AN._unreachable_evidence([], env.bl)
    assert "库里的" in out and "派活机连不上" in out


def test_evidence_host_check_holds_with_db_state(env, monkeypatch):
    from gideon.coord import ops
    monkeypatch.setattr(D, "state_in_db", lambda: True)
    monkeypatch.setattr(D, "server_gate", lambda: "⛔ 不是派活机")
    assert ops.run_local("field_evidence", {"ids": []})["ok"] is False
    monkeypatch.setattr(D, "server_gate", lambda: "")
    assert ops.run_local("field_evidence", {"ids": 5})["ok"] is False      # bad arguments also return JSON, no raise
