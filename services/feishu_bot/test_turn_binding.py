# -*- coding: utf-8 -*-
"""Delivery binding for Feishu confirmations:
- A "做" ("do") with no reply target only accepts versions delivered before the owner sent it: if it arrived before the new confirm card / plan was delivered,
    by the time it runs the state is the new version, which the owner has never seen and must not be executed. The listener records the receive time on receipt (`recv_ts`).
- A new coordination-plan version clears all delivered message ids of the old one: replying "派吧" ("dispatch it") to the old version must never dispatch a never-delivered new version.
Fake Feishu / executor / model throughout, no network. Chat inputs / reply checks are Chinese by design."""
from __future__ import annotations

import dataclasses
import json

import pytest

from feishu_bot import bot as B
from feishu_bot import burst as BU
from feishu_bot import coordbot as CB
from feishu_bot import listener as L
from feishu_bot import sysbot as SB
from feishu_bot import test_bot as TB
from feishu_bot.test_sysbot import CTX, FakeBacklog, UNION, refiner
from gideon.agents.runner import AgentResult
from gideon.config import Principal, registry
from gideon.coord import analyze as AN

SHOWN = 1000.0          # Time the new confirm card / plan was delivered (bot read-back)
BEFORE, AFTER = SHOWN - 0.5, SHOWN + 0.5


@pytest.fixture
def reg():
    r = registry()
    base = tuple(x for x in r.principals if x.kind not in ("feishu", "feishu_system"))
    return dataclasses.replace(r, principals=base + (Principal("feishu", TB.ALEX, "alex"),
                                                     Principal("feishu_system", UNION, "alex")))


@pytest.fixture(autouse=True)
def _review_passes(monkeypatch):
    """Both the system-plan review and the plain-language gate pass (review behavior covered by test_sysbot); never starts a real model."""
    from gideon.agents.high import HighResult
    monkeypatch.setattr(SB, "default_refine", lambda task, draft: HighResult("approved", plan=draft, review="ok", reviewer="codex"))
    monkeypatch.setattr(SB, "plainify", lambda t, rewrite=None, **k: t.strip())


def route(monkeypatch, *actions):
    """The model picks these actions in turn; None = model unavailable (fallback)."""
    seq = iter(actions)

    def pick(task):
        a = next(seq)
        return AgentResult(ok=False) if a is None else AgentResult(ok=True, data={"actions": [a]})
    monkeypatch.setattr(B, "TURN_RUNNER", pick)


@pytest.mark.parametrize("confirm_action", ["pending_confirm", None, "legacy"])
def test_unreplied_do_received_before_card_delivery_is_not_applied(reg, tmp_path, monkeypatch, confirm_action):
    # A "做" received before the confirm echo was delivered (recv_ts earlier than shown_ts) gets executed -> removing the receive-time check -> red;
    # all three paths must block it: model picks confirm, model unavailable (fallback), and the legacy no-model path (TURN_RUNNER off).
    # A "做" received after delivery executes as usual -> inverted rule / always reject -> red
    if confirm_action != "legacy":
        route(monkeypatch, "dialogue", confirm_action, confirm_action)
    args = {"title": "测试", **TB.FP.NORM}
    fs, ex = TB.FakeFs(), TB.FakeEx(reg)
    model = TB.FakeLlm(TB.call("calendar__create_event", args), {"content": "已拟好日程。"})
    tag = B.handle_event(TB.ev("建个日程"), fs=fs, reg=reg, executor=ex, llm_factory=lambda: model,
                         state=tmp_path, now=lambda: SHOWN)
    assert tag == "replied-pending" and ex.calls == []
    early = {**TB.ev("做", mid="om_early"), "recv_ts": BEFORE}
    tag = B.handle_event(early, fs=fs, reg=reg, executor=ex, llm_factory=TB.FakeLlm, state=tmp_path, now=lambda: SHOWN + 5)
    assert tag == "model-blocked" and ex.calls == [] and "没有执行" in fs.replies[-1][1]
    late = {**TB.ev("做", mid="om_late"), "recv_ts": AFTER}
    tag = B.handle_event(late, fs=fs, reg=reg, executor=ex, llm_factory=TB.FakeLlm, state=tmp_path, now=lambda: SHOWN + 6)
    assert tag == "confirmed" and [c[0] for c in ex.calls] == ["calendar.create_event"]


def sys_ev(text, mid, **kw):
    return {"message_id": mid, "chat_type": "p2p", "sender": "ou_sys_alex", "union_id": UNION, "msg_type": "text",
            "text": text, "thread_id": "omt_1", "root_id": "om_root", **kw}


def sys_turn(e, reg, tmp_path, *, bl, fs, ex=None, now=SHOWN, analyze=None):
    return B.handle_event(e, fs=fs, reg=reg, executor=ex or TB.FakeEx(reg), llm_factory=lambda: TB.FakeLlm({"content": "初稿"}),
                          state=L.system_state(tmp_path), backlog_factory=lambda: bl, bot_id="system", shared=tmp_path,
                          refine=refiner("approved", plan="可执行方案"), now=lambda: now, coord_analyze=analyze)


@pytest.mark.parametrize("do_action", ["sys_do", None])
def test_unreplied_do_received_before_system_plan_delivery_is_not_applied(reg, tmp_path, monkeypatch, do_action):
    # A "做" received before the system plan was delivered files a backlog item -> removing the receive-time check -> red (both the sys_do and fallback paths)
    (tmp_path / "notify_ctx.json").write_text(json.dumps(CTX))
    route(monkeypatch, "propose", do_action, do_action)
    fs, bl = TB.FakeFs(), FakeBacklog()
    fs.parts_readback = lambda first, rest: ["ok"]
    assert sys_turn(sys_ev("怎么处理", "om_q"), reg, tmp_path, bl=bl, fs=fs) == "replied"
    assert B._load(tmp_path / SB.PLANS_FILE, {})["om_root"]["status"] == "approved"
    tag = sys_turn({**sys_ev("做", "om_early"), "recv_ts": BEFORE}, reg, tmp_path, bl=bl, fs=fs, now=SHOWN + 5)
    assert tag == "model-blocked" and bl.items() == []
    tag = sys_turn({**sys_ev("做", "om_late"), "recv_ts": AFTER}, reg, tmp_path, bl=bl, fs=fs, now=SHOWN + 6)
    assert tag == "do-scheduled" and len(bl.items()) == 1


PLAN = AN.Plan("排期 X 卡住是因为队列暂停", "队列停了两天", "不用你做", "dispatch 日志",
               [AN.Proposal("恢复队列并补测", ["实测:派出一条"], "P1", "bug", "end")])
REVISED = AN.Plan("改后方案", proposals=[AN.Proposal("只做补测", ["实测:红绿各一次"], "P1", "bug", "end")])


def seed_plan(tmp_path, replies=("om_old_reply",), at=SHOWN):
    CB._remember(tmp_path, "om_root", plan=CB._plan_dump(PLAN), question="为啥排期 X 卡住", plan_mid="om_q1")
    CB.reply_delivered(tmp_path, "om_root", "om_q1", list(replies), at=at)


@pytest.mark.parametrize("confirm_action", ["coord_confirm", None])
def test_unreplied_coordinator_confirm_before_plan_delivery_is_not_applied(reg, tmp_path, monkeypatch, confirm_action):
    # A "就这样派吧" ("dispatch it as is") received before the coordination plan was delivered, not replying to the plan, files the item -> removing the receive-time check -> red
    seed_plan(tmp_path)
    route(monkeypatch, confirm_action, confirm_action)
    fs, ex, bl = TB.FakeFs(), TB.FakeEx(reg), FakeBacklog()
    tag = sys_turn({**sys_ev("就这样派吧", "om_early"), "recv_ts": BEFORE}, reg, tmp_path, bl=bl, fs=fs, ex=ex, now=SHOWN + 5)
    assert tag == "model-blocked" and ex.calls == []
    tag = sys_turn({**sys_ev("就这样派吧", "om_late"), "recv_ts": AFTER}, reg, tmp_path, bl=bl, fs=fs, ex=ex, now=SHOWN + 6)
    assert tag == "coord" and [c[0] for c in ex.calls][:1] == ["backlog.add"]


def test_revised_coordinator_plan_drops_old_delivery_ids(reg, tmp_path, monkeypatch):
    # A new version clears only plan_reply_mid and keeps plan_reply_mids; after the new version fails read-back, replying "派吧" to the old one still dispatches the new one -> red
    seed_plan(tmp_path)
    route(monkeypatch, "coord_analyze", "coord_confirm")
    fs, ex, bl = TB.FakeFs(), TB.FakeEx(reg), FakeBacklog()
    fs.parts_readback = lambda first, rest: ["missing"]          # New version not read back = not delivered
    tag = sys_turn(sys_ev("第二单不要了,只做补测", "om_rev"), reg, tmp_path, bl=bl, fs=fs, ex=ex,
                   analyze=lambda *a, **k: REVISED)
    assert tag == "coord" and CB._read(tmp_path)["om_root"]["plan"]["conclusion"] == "改后方案"
    assert not CB._read(tmp_path)["om_root"].get("plan_reply_mids")
    tag = sys_turn({**sys_ev("派吧", "om_ok", parent_id="om_old_reply"), "recv_ts": SHOWN + 9}, reg, tmp_path,
                   bl=bl, fs=fs, ex=ex, now=SHOWN + 10)
    assert tag == "model-blocked" and "最新那张方案卡" in fs.replies[-1][1]
    assert not [c for c in ex.calls if c[0] in ("backlog.add", "queue.add", "queue.insert_after")]


def test_listener_stamps_receipt_time_and_replay_keeps_original(tmp_path, monkeypatch):
    # Receive time: live events record it on receipt; replay uses the original receive time from the persisted marker (never the replay time, or a "做" received before a crash would look like it arrived after delivery)
    # A merged batch takes the earliest receive time (if any message predates delivery, it does not count as seen). Missing anywhere -> red
    from types import SimpleNamespace

    msg = SimpleNamespace(message_id="om_x", chat_type="p2p", chat_id="oc_1", message_type="text",
                          content=json.dumps({"text": "做"}), thread_id="", root_id="", parent_id="", mentions=[])
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_w", union_id="on_w"), sender_type="user")
    got = L.event_to_dict(SimpleNamespace(event=SimpleNamespace(message=msg, sender=sender)))
    assert isinstance(got.get("recv_ts"), float) and got["recv_ts"] > 0

    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path / "inflight"))
    from gideon.dev import deploy as D
    f = D.mark_inflight("feishu-bot", "om_old", bot="elsa", recv_ts=123.0)
    data = json.loads(f.read_text())
    f.write_text(json.dumps({**data, "pid": 999999999}))      # Orphan marker left by a dead process

    class Fs:
        def get_message_raw(self, mid):
            return {"message_id": mid, "chat_type": "p2p", "msg_type": "text", "body": {"content": json.dumps({"text": "做"})},
                    "sender": {"id": "ou_w", "sender_type": "user"}}

    out = []
    monkeypatch.setattr(L, "fill_chat_type", lambda ev, fs, bot_id, cache: "ok")
    assert L.replay_orphans("elsa", Fs(), out.append, now=lambda: 500.0) == 1
    assert out[0]["recv_ts"] == 123.0 and out[0]["replayed"]

    merged = BU.merge_events([{"message_id": "a", "text": "x", "recv_ts": 7.0}, {"message_id": "b", "text": "y", "recv_ts": 9.0}])
    assert merged["recv_ts"] == 7.0


def test_receipt_time_uses_feishu_send_time_and_survives_worker_mark(tmp_path, monkeypatch):
    # Review follow-up (same class):
    # (1) Feishu first-delivery delay, looking only at the local callback time -> a "做" sent before the new version was delivered arrives late and looks like it saw it -> red (take the earlier of Feishu send time and local receipt);
    # (2) the worker rewriting the same marker drops recv_ts -> crash mid-processing, replay uses the start time -> red; (3) replay also takes the Feishu send time -> removing it -> red
    from types import SimpleNamespace

    msg = SimpleNamespace(message_id="om_x", chat_type="p2p", chat_id="oc_1", message_type="text",
                          content=json.dumps({"text": "做"}), thread_id="", root_id="", parent_id="", mentions=[],
                          create_time="1000000")
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_w", union_id="on_w"), sender_type="user")
    assert L.event_to_dict(SimpleNamespace(event=SimpleNamespace(message=msg, sender=sender)))["recv_ts"] == 1000.0

    monkeypatch.setenv("GIDEON_INFLIGHT_DIR", str(tmp_path / "inflight"))
    f = L.mark_event({"message_id": "om_w", "recv_ts": 55.0}, "elsa")      # Worker rewrites the same marker when starting
    data = json.loads(f.read_text())
    assert data["recv_ts"] == 55.0
    f.write_text(json.dumps({**data, "pid": 999999999}))

    class Fs:
        def get_message_raw(self, mid):
            return {"message_id": mid, "chat_type": "p2p", "msg_type": "text", "create_time": "40000",
                    "body": {"content": json.dumps({"text": "做"})}, "sender": {"id": "ou_w", "sender_type": "user"}}

    out = []
    monkeypatch.setattr(L, "fill_chat_type", lambda ev, fs, bot_id, cache: "ok")
    assert L.replay_orphans("elsa", Fs(), out.append, now=lambda: 500.0) == 1
    assert out[0]["recv_ts"] == 40.0


def test_pending_echo_replaced_before_delivery_is_not_armed(reg, tmp_path, monkeypatch):
    # Review follow-up (same class): the confirm echo replaced wholesale by the exit gate with a generic error (never reached the owner) still persists pending and records shown_ts ->
    # a later "做" with no reply target executes an action that was never shown -> red
    from gideon.gateway import agent

    monkeypatch.setattr(agent, "leaks_tool_call", lambda text: "待确认的操作" in text)
    route(monkeypatch, "dialogue", "pending_confirm")
    args = {"title": "测试", **TB.FP.NORM}
    fs, ex = TB.FakeFs(), TB.FakeEx(reg)
    model = TB.FakeLlm(TB.call("calendar__create_event", args), {"content": "已拟好日程。"})
    B.handle_event(TB.ev("建个日程"), fs=fs, reg=reg, executor=ex, llm_factory=lambda: model, state=tmp_path, now=lambda: SHOWN)
    assert "om_root" not in B._load(tmp_path / "pending.json", {})
    assert "没有执行" in fs.replies[-1][1]
    late = {**TB.ev("做", mid="om_late"), "recv_ts": AFTER}
    B.handle_event(late, fs=fs, reg=reg, executor=ex, llm_factory=TB.FakeLlm, state=tmp_path, now=lambda: SHOWN + 6)
    assert ex.calls == []


# ---- Real Feishu thread shape (verified on 40 real messages): typing in a thread gives parent_id = root_id = thread root, not the card / plan in the thread ----
# The old rule treated "parent != card / plan id" as replying to something else -> the owner typing "做" in a thread could never execute; and treated a non-empty parent as replying to the card,
# skipping the delivery-time check -> the legacy no-model path (other family members) executed an unseen new version. Rule: `bot.reply_anchor`.

def in_topic(e, recv):
    """Talking directly in the thread: parent = root (real Feishu shape)."""
    return {**e, "parent_id": e["root_id"], "recv_ts": recv}


@pytest.mark.parametrize("confirm_action", ["pending_confirm", None, "legacy"])
def test_in_topic_do_binds_pending_by_delivery_time(reg, tmp_path, monkeypatch, confirm_action):
    # "做" in the thread (parent = root): received after delivery executes (reverting reply_anchor to parent -> blocked on model / fallback paths -> red);
    # received before delivery, or replying to an old card via long-press, does not execute (old path bool(parent) skipping the check -> red)
    if confirm_action != "legacy":
        route(monkeypatch, "dialogue", confirm_action, confirm_action, confirm_action)
    args = {"title": "测试", **TB.FP.NORM}
    fs, ex = TB.FakeFs(), TB.FakeEx(reg)
    model = TB.FakeLlm(TB.call("calendar__create_event", args), {"content": "已拟好日程。"})
    assert B.handle_event(TB.ev("建个日程"), fs=fs, reg=reg, executor=ex, llm_factory=lambda: model,
                          state=tmp_path, now=lambda: SHOWN) == "replied-pending"
    turn = lambda e, t: B.handle_event(e, fs=fs, reg=reg, executor=ex, llm_factory=TB.FakeLlm, state=tmp_path, now=lambda: t)
    assert turn(in_topic(TB.ev("做", mid="om_early"), BEFORE), SHOWN + 5) == "model-blocked" and ex.calls == []
    old_card = {**TB.ev("做", mid="om_quote"), "parent_id": "om_old_card", "recv_ts": AFTER}
    assert turn(old_card, SHOWN + 6) == "model-blocked" and ex.calls == []
    assert turn(in_topic(TB.ev("做", mid="om_late"), AFTER), SHOWN + 7) == "confirmed"
    assert [c[0] for c in ex.calls] == ["calendar.create_event"]


@pytest.mark.parametrize("confirm_action", ["coord_confirm", None])
def test_in_topic_coordinator_confirm_binds_by_delivery_time(reg, tmp_path, monkeypatch, confirm_action):
    # Coordination plans are replies in the thread: "就这样派吧" in the thread (parent = root) received after delivery -> files the item;
    # reverting reply_anchor to parent -> root not in plan_reply_mids, blocked -> red. Received before delivery is still blocked
    seed_plan(tmp_path, replies=("om_plan_reply",))
    route(monkeypatch, confirm_action, confirm_action)
    fs, ex, bl = TB.FakeFs(), TB.FakeEx(reg), FakeBacklog()
    tag = sys_turn(in_topic(sys_ev("就这样派吧", "om_early"), BEFORE), reg, tmp_path, bl=bl, fs=fs, ex=ex, now=SHOWN + 5)
    assert tag == "model-blocked" and ex.calls == []
    tag = sys_turn(in_topic(sys_ev("就这样派吧", "om_late"), AFTER), reg, tmp_path, bl=bl, fs=fs, ex=ex, now=SHOWN + 6)
    assert tag == "coord" and [c[0] for c in ex.calls][:1] == ["backlog.add"]


@pytest.mark.parametrize("do_action", ["sys_do", None])
def test_in_topic_do_schedules_delivered_system_plan(reg, tmp_path, monkeypatch, do_action):
    # System plans are replies in the thread too: "做" in the thread (parent = root) after delivery -> files a backlog item; reverting to parent -> blocked -> red
    (tmp_path / "notify_ctx.json").write_text(json.dumps(CTX))
    route(monkeypatch, "propose", do_action, do_action)
    fs, bl = TB.FakeFs(), FakeBacklog()
    fs.parts_readback = lambda first, rest: ["ok"]
    assert sys_turn(sys_ev("怎么处理", "om_q"), reg, tmp_path, bl=bl, fs=fs) == "replied"
    tag = sys_turn(in_topic(sys_ev("做", "om_early"), BEFORE), reg, tmp_path, bl=bl, fs=fs, now=SHOWN + 5)
    assert tag == "model-blocked" and bl.items() == []
    tag = sys_turn(in_topic(sys_ev("做", "om_late"), AFTER), reg, tmp_path, bl=bl, fs=fs, now=SHOWN + 6)
    assert tag == "do-scheduled" and len(bl.items()) == 1


@pytest.mark.parametrize("add_action", ["coord_add", None])
def test_in_topic_list_number_enqueues_only_after_list_delivery(reg, tmp_path, monkeypatch, add_action):
    # Numbered lists are replies in the thread: "1 去派吧" ("dispatch #1") in the thread (parent = root) after the list is delivered -> enqueued; before delivery -> not enqueued.
    # Removing the listed_shown_ts / seen check, or reverting to only accepting parent in listed_reply_mids -> red
    CB._remember(tmp_path, "om_root", listed=["bl-11111111"], listed_mid="om_list", listed_reply_mids=[])
    CB.reply_delivered(tmp_path, "om_root", "om_list", ["om_list_reply"], at=SHOWN)
    route(monkeypatch, add_action, add_action)
    fs, ex, bl = TB.FakeFs(), TB.FakeEx(reg), FakeBacklog()
    tag = sys_turn(in_topic(sys_ev("1 去派吧", "om_early"), BEFORE), reg, tmp_path, bl=bl, fs=fs, ex=ex, now=SHOWN + 5)
    assert not [c for c in ex.calls if c[0] == "queue.add"] and "最新排期列表" in fs.replies[-1][1], tag
    sys_turn(in_topic(sys_ev("1 去派吧", "om_late"), AFTER), reg, tmp_path, bl=bl, fs=fs, ex=ex, now=SHOWN + 6)
    assert [(c[0], c[1]) for c in ex.calls if c[0] == "queue.add"] == [("queue.add", {"ids": "bl-11111111"})]


def test_reply_anchor_only_counts_quotes_inside_topic():
    # Talking in the thread = no reply target; long-press reply = points to that message; outside a thread = unchanged. Changing the rule -> red
    assert B.reply_anchor({"parent_id": "om_root", "root_id": "om_root"}) == ""
    assert B.reply_anchor({"parent_id": "om_card", "root_id": "om_root"}) == "om_card"
    assert B.reply_anchor({"root_id": "om_root"}) == "" and B.reply_anchor({}) == ""


@pytest.mark.parametrize("add_action", ["coord_add", None])
def test_in_topic_list_number_is_ambiguous_when_a_coordinator_plan_followed(reg, tmp_path, monkeypatch, add_action):
    # The thread first listed the backlog and later got a coordination plan (which also has items 1, 2, 3); a "1 去派吧" with no reply target
    # enqueued from the old list -> red (removing "plan in same thread = ambiguous reference" from coordbot -> red)
    CB._remember(tmp_path, "om_root", listed=["bl-11111111"], listed_mid="om_list", listed_reply_mids=[])
    CB.reply_delivered(tmp_path, "om_root", "om_list", ["om_list_reply"], at=SHOWN)
    seed_plan(tmp_path, replies=("om_plan_reply",))
    route(monkeypatch, add_action)
    fs, ex, bl = TB.FakeFs(), TB.FakeEx(reg), FakeBacklog()
    sys_turn(in_topic(sys_ev("1 去派吧", "om_late"), AFTER), reg, tmp_path, bl=bl, fs=fs, ex=ex, now=SHOWN + 6)
    assert not [c for c in ex.calls if c[0] in ("queue.add", "backlog.add")]


def test_in_topic_cancel_does_not_claim_scheduled_plan_is_cancelled(reg, tmp_path, monkeypatch):
    # "取消" (cancel) in a thread now reaches system-plan cancellation; if the plan is already a scheduled backlog item, deleting the record and replying "已取消" ("cancelled")
    # while the item is still dispatched -> red (removing the status check -> red)
    (tmp_path / "notify_ctx.json").write_text(json.dumps(CTX))
    route(monkeypatch, "propose", "sys_do", None)
    fs, bl = TB.FakeFs(), FakeBacklog()
    fs.parts_readback = lambda first, rest: ["ok"]
    assert sys_turn(sys_ev("怎么处理", "om_q"), reg, tmp_path, bl=bl, fs=fs) == "replied"
    assert sys_turn(in_topic(sys_ev("做", "om_do"), AFTER), reg, tmp_path, bl=bl, fs=fs, now=SHOWN + 6) == "do-scheduled"
    sys_turn(in_topic(sys_ev("取消", "om_cancel"), AFTER + 9), reg, tmp_path, bl=bl, fs=fs, now=SHOWN + 20)
    assert B._load(tmp_path / SB.PLANS_FILE, {})["om_root"]["status"] == "scheduled"
    assert "已取消" not in fs.replies[-1][1] and "取消不了" in fs.replies[-1][1]
