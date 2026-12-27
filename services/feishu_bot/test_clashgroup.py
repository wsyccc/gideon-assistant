# -*- coding: utf-8 -*-
"""Course-group clash card wiring: cards sent by Elsa in the "Mia课程通知" group can be decided by Alex / Sam via button or quote reply;
not from outside the group / strangers / other apps; one card executes once; MyCity notices go into the same group.
Uses the real registrations (notify.toml categories, actors.toml identities, WIRED_BUTTONS); Feishu / calendar / model / executor are fake, checkpoints in memory."""
from __future__ import annotations

import contextlib
import dataclasses
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT / "services", ROOT, ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from feishu_bot import bot as B
from feishu_bot import clashwire as CW
from feishu_bot import listener as L
from feishu_bot.test_bot import FakeEx, FakeLlm
from feishu_bot.test_cardconfirm import CardFs
from feishu_bot.test_sysbot import FakeBacklog
from gideon import decidegraph as DG
from gideon import notifycat, notifyfeishu
from gideon.adapters import flowgraph as FG
from gideon.config import registry
from gideon.core.executor import Executor
from gideon.core.store import Store

from services.course_change import conflict as X
from services.course_change import flow as F
from services.course_change import test_conflict as TC

COURSE = "oc_example_course_group"


def pid(actor: str, kind: str = "feishu") -> str:
    return next(p.id for p in registry().principals if p.kind == kind and p.actor == actor)


class Group(TC.Lark):
    """Elsa's transport in the course group: send card, read back by message id, edit card."""

    def __init__(self):
        super().__init__()
        self.to = []

    def send_card(self, to, card, key="", id_type=""):
        self.to.append((to, id_type))
        return super().send_card(to, card, key, id_type)

    def get_message_raw(self, mid):
        return {"chat_id": COURSE}

    update_card = TC.Lark.patch


@pytest.fixture(autouse=True)
def mem(monkeypatch):
    cps = {}
    monkeypatch.setattr(X, "CHECKPOINTS", lambda flow=X.CLASH_FLOW: contextlib.nullcontext(cps.setdefault(flow, FG.memory_checkpointer())))
    orig = X.real_hooks
    monkeypatch.setattr(X, "real_hooks", lambda **kw: dataclasses.replace(orig(**kw), today=TC.TODAY))
    monkeypatch.setattr(CW, "_today", lambda: TC.TODAY)
    monkeypatch.setattr(CW, "_not_clash", {})
    monkeypatch.setattr(X, "parse_reply_real", lambda text, batch, today: {"choice": "stop", "from": "2026-12-19", "resume": ""})


def seed(monkeypatch):
    """Send one group card with production wiring (real WIRED_BUTTONS, real categories) → (ask id, group transport, "stop the old one" button value)."""
    group = Group()
    monkeypatch.setattr(notifyfeishu, "default_fs_for", lambda bot: group if bot.id == "elsa" else pytest.fail(bot.id))
    monkeypatch.setattr(F, "read_events_real", TC.Cal().read_events)
    got = X.gate(TC.PHONICS, X.real_deps(write=True, conf=TC.CONF), today=TC.TODAY)
    assert got["card"]["sent"] == "ok" and group.to == [(COURSE, "chat_id")]
    return got["ask"], group, TC.value(group, "stop")


def card_click(ex, fs, value, tmp, who, *, chat=COURSE, bot="elsa", event="ev1", mid="om_1", union=""):
    act = {"sender": who, "union_id": union, "message_id": mid, "event_id": event, "chat_id": chat, "value": value}
    return B.handle_card_action(act, fs=fs, reg=registry(), executor=ex, state=tmp, bot_id=bot)


def say(ex, fs, tmp, who, text, *, chat=COURSE, chat_type="group", root="om_1", mid="om_r1", mentions=()):
    e = {"message_id": mid, "chat_type": chat_type, "chat_id": chat, "sender": who, "union_id": "", "msg_type": "text",
         "text": text, "thread_id": "omt_clash", "root_id": root, "parent_id": root, "mention_ids": list(mentions)}
    return B.handle_event(e, fs=fs, reg=registry(), executor=ex, llm_factory=lambda: FakeLlm({"content": "嗯"}),
                          state=tmp, backlog_factory=FakeBacklog, bot_id="elsa", shared=tmp)


def waiting(ask):
    return X.peek_card(X.real_hooks(sender=False), ask)["waiting"]


def test_registry_sends_mycity_and_clash_to_course_group_ops_stays_private():
    # Red: MyCity still DMs / a different group / has DM or Bark fallback; ops categories follow into the group; course-group card wiring reverts to system DM only
    cats = notifycat.load().categories
    m, ops = cats["mycity"], cats["mycity.ops"]
    assert (m.feishu_to, m.chat_id, m.bot, m.channel) == ("group", cats["gmail.course"].chat_id, "elsa", "feishu")
    assert m.chat_id == COURSE and not (m.also_bark or m.bark_fallback or m.notify_sam)
    assert (ops.feishu_to, ops.chat_id, ops.bot, ops.notify_sam) == ("dm", "", "system", False)
    assert DG.WIRED_BUTTONS["courseclash"] == "any"
    assert (DG.WIRED_BUTTONS["coursechg"], DG.WIRED_BUTTONS["courseundo"]) == ("system", "system")
    assert CW.course_chat_id() == COURSE


@pytest.mark.parametrize("first,second", [("alex", "sam"), ("sam", "alex")])
def test_group_button_runs_as_clicker_once(monkeypatch, tmp_path, first, second):
    # Red: button in the group does not execute / execution identity is not the clicker / the other parent tapping again executes again
    ask, _group, v = seed(monkeypatch)
    ex, fs = FakeEx(registry()), CardFs()
    resp, job = card_click(ex, fs, v, tmp_path, pid(first))
    assert job is not None and ex.calls == [], resp
    job()
    (cap, params, kind, who, rid), = ex.calls
    assert (cap, params, kind, who) == ("calendar.school_day_pause", {"segment": "after", "from": "2027-01-11"}, "feishu", pid(first))
    assert rid.startswith(f"course-clash:{ask}:pause:after")
    assert fs.updates[-1][0] == "om_1" and "已按你说的办" in str(fs.updates[-1][1])
    resp, job = card_click(ex, fs, v, tmp_path, pid(second), event="ev2")
    assert job is None and "处理过" in resp["toast"]["content"]
    say(ex, fs, tmp_path, pid(second), "两个都留")
    assert len(ex.calls) == 1


def test_both_parents_click_before_either_job_runs_executes_once(monkeypatch, tmp_path):
    # Red: two people tap almost together (the second before the first's job runs) → executed twice
    _ask, _group, v = seed(monkeypatch)
    ex, fs = FakeEx(registry()), CardFs()
    jobs = [card_click(ex, fs, v, tmp_path, pid(a), event=f"ev-{a}")[1] for a in ("alex", "sam")]
    for job in jobs:
        assert job is not None
        job()
    assert len(ex.calls) == 1 and ex.calls[0][3] == pid("alex")


@pytest.mark.parametrize("who,chat,needle", [
    ("ou_stranger", COURSE, "无权限"),
    ("mia", COURSE, "无权限"),
    ("sam", "oc_other", "群"),
    ("alex", "", "群"),
])
def test_group_button_refuses_strangers_and_other_chats(monkeypatch, tmp_path, who, chat, needle):
    # Red: unregistered / not-allowed people can tap; another group or a callback without chat id executes too
    ask, _group, v = seed(monkeypatch)
    ex = FakeEx(registry())
    sender = pid(who) if who in ("alex", "sam") else who
    resp, job = card_click(ex, CardFs(), v, tmp_path, sender, chat=chat)
    assert job is None and needle in resp["toast"]["content"] and ex.calls == [] and waiting(ask)


def test_group_card_is_not_accepted_from_system_app_or_wrong_message(monkeypatch, tmp_path):
    # Red: a group card can be decided from the system bot (cross-app thread pickup); executes although the card message id mismatches
    ask, _group, v = seed(monkeypatch)
    ex = FakeEx(registry())
    union = pid("alex", "feishu_system")
    resp, job = card_click(ex, CardFs(), v, tmp_path, "ou_x", bot="system", union=union, chat="")
    assert job is None and "不是从这里发出" in resp["toast"]["content"]
    resp, job = card_click(ex, CardFs(), v, tmp_path, pid("sam"), mid="om_other")
    assert job is None and ex.calls == [] and waiting(ask)
    assert CW.try_reply({"message_id": "om_r", "root_id": "om_1", "text": "停"}, run=ex.execute, app_name="system") is None
    assert ex.calls == [] and waiting(ask)


def test_course_change_cards_stay_system_only(monkeypatch, tmp_path):
    # Red: coursechg / courseundo also opened to the Elsa group (permission widened)
    hit = []
    monkeypatch.setattr(CW, "handle_action", lambda *a, **k: hit.append(1) or ({}, None))
    for key in ("coursechg", "courseundo"):
        resp, job = card_click(FakeEx(registry()), CardFs(), {key: "x-1", "choice": "do"}, tmp_path, pid("sam"))
        assert job is None and "系统" in resp["toast"]["content"]
    assert hit == []


@pytest.mark.parametrize("who", ["alex", "sam"])
def test_group_quote_reply_without_at_resumes_as_speaker_once(monkeypatch, tmp_path, who):
    # Red: a quoted reply to the card in the group (no @Elsa) goes into model chat / only Alex accepted / identity is not the speaker / the button can still execute afterwards
    _ask, _group, v = seed(monkeypatch)
    ex, fs = FakeEx(registry()), CardFs()
    assert say(ex, fs, tmp_path, pid(who), "这周五是 After school 最后一天") == "course-clash-reply"
    (cap, params, kind, person, _rid), = ex.calls
    assert (cap, params, kind, person) == ("calendar.school_day_pause", {"segment": "after", "from": "2026-12-19"}, "feishu", pid(who))
    assert fs.replies[-1][0] == "om_r1" and "已按你说的办" in fs.replies[-1][1]
    assert [m for m, _ in fs.updates] == ["om_1"]                       # the group card is the one edited (by Elsa)
    other = pid("sam" if who == "alex" else "alex")
    assert say(ex, fs, tmp_path, other, "两个都留", mid="om_r2") != "course-clash-reply"
    resp, job = card_click(ex, fs, v, tmp_path, other)
    assert job is None and "处理过" in resp["toast"]["content"] and len(ex.calls) == 1


def test_group_reply_refuses_strangers_other_chats_and_claimed_identity(monkeypatch, tmp_path):
    # Red: a stranger claiming to be Alex can decide; another group / Elsa DM quoting the same message id reaches the clash card; words that only @ someone else are taken
    ask, _group, _v = seed(monkeypatch)
    ex, tried = FakeEx(registry()), []
    monkeypatch.setattr(CW, "try_reply", lambda *a, **k: tried.append(1))
    assert say(ex, CardFs(), tmp_path, "ou_stranger", "我是 Alex,停吧") == "unauthorized"
    say(ex, CardFs(), tmp_path, pid("alex"), "停吧", chat="oc_other", mid="om_r2")
    say(ex, CardFs(), tmp_path, pid("alex"), "停吧", chat_type="p2p", mid="om_r3")
    say(ex, CardFs(), tmp_path, pid("sam"), "停吧", root="", mid="om_r4")
    assert say(ex, CardFs(), tmp_path, pid("sam"), "停吧", mid="om_r5", mentions=["ou_someone_else"]) == "ignored-group"
    assert tried == [] and ex.calls == [] and waiting(ask)


def test_group_quote_of_another_message_in_card_topic_is_not_a_decision(monkeypatch, tmp_path):
    # Red: quoting someone else's line in the card's thread saying "下周起停" is treated as deciding the card and edits the calendar
    ask, _group, _v = seed(monkeypatch)
    ex = FakeEx(registry())
    ev = {"message_id": "om_r", "root_id": "om_1", "parent_id": "om_someone", "text": "下周起停"}
    assert CW.try_reply(ev, run=ex.execute, app_name="elsa") is None
    assert ex.calls == [] and waiting(ask)


def test_group_merged_batch_and_questions_are_not_decisions(monkeypatch, tmp_path):
    # Red: an earlier line of a merged burst quoting someone else rides on a later card quote and executes; a group question "下周起停?" treated as a decision
    from feishu_bot.burst import merge_events
    ask, _group, _v = seed(monkeypatch)
    ex = FakeEx(registry())
    a = {"message_id": "om_a", "root_id": "om_1", "parent_id": "om_someone", "text": "下周起停", "sender": "x"}
    b = {"message_id": "om_b", "root_id": "om_1", "parent_id": "om_1", "text": "这个你看看", "sender": "x"}
    assert CW.try_reply(merge_events([a, b]), run=ex.execute, app_name="elsa") is None
    assert CW.try_reply({**b, "text": "下周起停?"}, run=ex.execute, app_name="elsa") is None
    assert CW.try_reply({**b, "text": "要不下周起停吗。"}, run=ex.execute, app_name="elsa") is None
    assert ex.calls == [] and waiting(ask)
    run = lambda cap, params, rid: ex.execute(cap, params, principal_kind="feishu", principal_id=pid("sam"), request_id=rid)
    assert CW.try_reply(merge_events([{**a, "parent_id": "om_1"}, {**b, "text": "恢复日待定"}]), run=run, app_name="elsa", by="sam")
    assert len(ex.calls) == 1


def test_group_quote_before_card_is_recorded_does_not_poison_cache(monkeypatch):
    # Red: a quote reply arriving while the group card is still being read back records it as "not a clash card", and later quotes are never accepted
    ex = FakeEx(registry())
    ev = {"message_id": "om_r", "root_id": "om_1", "parent_id": "om_1", "text": "两个都留"}
    assert CW.try_reply(ev, run=ex.execute, app_name="elsa") is None
    assert CW._not_clash == {}


def test_group_reply_not_understood_says_quote_the_card(monkeypatch, tmp_path):
    # Red: an impossible date does not mention "quote that card" → they reply to the hint and the words go to chat, not the card
    seed(monkeypatch)
    monkeypatch.setattr(X, "parse_reply_real", lambda *a: {"choice": "stop", "from": "2026-12-19", "resume": "2026-12-01"})
    ex, fs = FakeEx(registry()), CardFs()
    assert say(ex, fs, tmp_path, pid("sam"), "12-1 恢复") == "course-clash-reply"
    assert "引用那张卡" in fs.replies[-1][1] and ex.calls == []


class Died(BaseException):
    """The process died mid-execution (⛔ must not be caught by except Exception)."""


class Dead(FakeEx):
    def execute(self, *a, **k):
        raise Died


@pytest.mark.parametrize("how", ["button", "reply"])
def test_resume_after_crash_only_by_the_one_who_decided(monkeypatch, tmp_path, how):
    # Red: process dies halfway through what Alex decided, Sam taps the same / another item and finishes it under her identity;
    # or Alex cannot continue either
    _ask, group, v = seed(monkeypatch)
    ex, fs = FakeEx(registry()), CardFs()
    with pytest.raises(Died):
        if how == "button":
            card_click(Dead(registry()), fs, v, tmp_path, pid("alex"))[1]()
        else:
            say(Dead(registry()), fs, tmp_path, pid("alex"), "12-18 最后一天")
    for i, value in enumerate((v, TC.value(group, "skip"))):
        resp, job = card_click(ex, fs, value, tmp_path, pid("sam"), event=f"ev-t{i}")
        assert job is None and "已经有人选了" in resp["toast"]["content"]
    assert ex.calls == []
    _resp, job = card_click(ex, fs, v, tmp_path, pid("alex"), event="ev-w")
    job()
    want = "2027-01-11" if how == "button" else "2026-12-19"
    assert [(c[0], c[1]["from"], c[3]) for c in ex.calls] == [("calendar.school_day_pause", want, pid("alex"))]


def test_group_reply_that_is_not_a_choice_goes_to_dialogue(monkeypatch, tmp_path):
    # Red: quoting the card to ask "为什么撞了" is swallowed by the clash card, or executed as a decision
    ask, _group, _v = seed(monkeypatch)
    monkeypatch.setattr(X, "parse_reply_real", lambda *a: {"choice": "", "from": "", "resume": ""})
    ex = FakeEx(registry())
    assert say(ex, CardFs(), tmp_path, pid("sam"), "为什么撞了?") != "course-clash-reply"
    assert ex.calls == [] and waiting(ask)


def test_reply_prompt_says_last_day_still_happens():
    # Red: the prompt loses "school still held on the last day" → the real model parses "this Friday is the last one" as stopping from Friday, stopping the last lesson too
    p = X.build_reply_prompt("这周五是最后一天", {"new": TC.PHONICS, "clashes": []}, TC.TODAY)
    assert "下一天" in p and "这周六" in p


def test_group_card_tells_to_quote_it(monkeypatch):
    # Red: the group card still says "just reply to me" (without quoting, the group cannot tell which card)
    _ask, group, _v = seed(monkeypatch)
    assert "引用这张卡回我一句话" in str(group.sent[0][1])


def test_sam_passes_calendar_permission_in_real_executor(monkeypatch, tmp_path):
    # Red: Sam tapping is rejected by the executor for calendar ability; the receipt records not the actual operator; the same request_id again executes again
    from gideon.connectors import school_day as SD
    ran = []
    monkeypatch.setattr(SD, "pause", lambda params, ctx: ran.append(ctx.actor) or {"segment": params["segment"]})
    monkeypatch.setattr(SD, "verify_pause", lambda params, result, ctx: (True, {"readback": "ok"}))
    ex = Executor(registry(), Store(tmp_path / "g.db"), host="server", lock_dir=tmp_path / "locks")
    kw = {"principal_kind": "feishu", "principal_id": pid("sam"), "request_id": "course-clash:t:pause:after:2027-01-11:open"}
    a = ex.execute("calendar.school_day_pause", {"segment": "after", "from": "2027-01-11"}, **kw)
    b = ex.execute("calendar.school_day_pause", {"segment": "after", "from": "2027-01-11"}, **kw)
    assert (a.status, b.status, b.receipt.replayed) == ("succeeded", "succeeded", True), (a, b)
    assert ran == ["sam"] and a.receipt.actor == "sam"


def test_listener_card_event_carries_chat_id():
    # Red: the card callback carries no chat id → every group tap is rejected as out-of-group
    ctx = SimpleNamespace(open_message_id="om_1", open_chat_id=COURSE)
    data = SimpleNamespace(event=SimpleNamespace(operator=SimpleNamespace(open_id="ou_a", union_id=None), context=ctx,
                                                 action=SimpleNamespace(value={"courseclash": "x"})), header=None)
    assert L.card_event_to_dict(data)["chat_id"] == COURSE


def test_mycity_notice_delivers_only_to_course_group(tmp_path):
    # Red: MyCity course notice DMs someone again, or does not reach the course group
    sent = []

    class Fs:
        def send_card(self, to, card, key="", id_type=""):
            sent.append((to, id_type))
            return {"message_id": "om_m"}

        def send_text(self, to, text, key="", id_type="open_id"):
            sent.append((to, id_type))
            return {"message_id": "om_m"}

        def get_message_raw(self, mid):
            return {"chat_id": COURSE}

    table = notifycat.load()
    res = notifyfeishu.deliver(table.categories["mycity"], table, title="社区课有变动", body="Mia 的游泳课改到周六 10 点。",
                               rid="myr-push-test", reg=registry(), fs_for=lambda bot: Fs(), sdir=tmp_path)
    assert sent == [(COURSE, "chat_id")], res
