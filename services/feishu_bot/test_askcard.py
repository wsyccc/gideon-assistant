# -*- coding: utf-8 -*-
"""Matters Alex must decide get a "✅ confirm / ❌ cancel" button card (spec: docs/design/ask-buttons.md).

Replays: "加" (the model promised "reply 加 and I'll...", with nothing registered), "修" (a reviewed plan in the system topic);
"可以" (gap card) is in test_gap_yes_words.py. Fake Feishu / executor / model / in-memory checkpoints, ⛔ no network.
"""
from __future__ import annotations

import dataclasses
import json

import pytest

from feishu_bot import askcard as AC
from feishu_bot import bot as B
from feishu_bot import coordbot as CB
from feishu_bot import listener as L
from feishu_bot import sysbot as SB
from feishu_bot import test_bot as TB
from feishu_bot.test_sysbot import CTX, FakeBacklog, UNION, refiner
from feishu_bot.test_turn_binding import PLAN, seed_plan
from gideon import askwords
from gideon.agents.runner import AgentResult
from gideon.config import Principal, registry
from gideon.dev import backlog as backlog_mod

ROOT = "om_root"
SHOWN = 1000.0


class Fs(TB.FakeFs):
    def __init__(self):
        super().__init__()
        self.cards, self.updates = [], []

    def reply_card(self, mid, card, *, key, in_thread=True):
        self.cards.append((mid, card))
        return {"message_id": f"om_card{len(self.cards)}"}

    def update_card(self, mid, card):
        self.updates.append((mid, card))

    def parts_readback(self, first, rest):
        return ["ok"]


@pytest.fixture
def reg():
    r = registry()
    base = tuple(x for x in r.principals if x.kind != "feishu_system")
    return dataclasses.replace(r, principals=base + (Principal("feishu_system", UNION, "alex"),))


@pytest.fixture(autouse=True)
def _no_real_models(monkeypatch):
    from gideon.agents.high import HighResult
    monkeypatch.setattr(SB, "default_refine", lambda task, draft: HighResult("approved", plan=draft, review="ok", reviewer="codex"))
    monkeypatch.setattr(SB, "plainify", lambda t, rewrite=None, **k: t.strip())


@pytest.fixture
def bl(monkeypatch, tmp_path):
    """A fake backlog: topic replies (backlog_factory) and button taps (production uses Backlog()) see the same one."""
    fake = FakeBacklog()
    monkeypatch.setattr(backlog_mod, "Backlog", lambda *a, **k: fake)
    (tmp_path / "notify_ctx.json").write_text(json.dumps(CTX))
    return fake


@pytest.fixture(autouse=True)
def pick(monkeypatch):
    """Model routing on as in production (owner_turn); default "chat", cases change pick["action"] for the plan / coordination turn."""
    box = {"action": "dialogue"}
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": [box["action"]]}))
    return box


def say(reg, tmp, fs, bl, text, mid, *, answer="初稿", plan=None, ex=None, analyze=None, root=ROOT):
    e = {"message_id": mid, "chat_type": "p2p", "sender": "ou_sys_alex", "union_id": UNION, "msg_type": "text", "text": text,
         "thread_id": "omt_1", "root_id": root}
    return B.handle_event(e, fs=fs, reg=reg, executor=ex or TB.FakeEx(reg), llm_factory=lambda: TB.FakeLlm({"content": answer}),
                          state=L.system_state(tmp), backlog_factory=lambda: bl, bot_id="system", shared=tmp,
                          refine=refiner("approved", plan=plan) if plan else refiner("approved"), coord_analyze=analyze,
                          now=lambda: SHOWN)


def buttons(card: dict) -> dict:
    return {b["value"]["choice"]: (b["text"]["content"], b["value"])
            for e in card["elements"] if e.get("tag") == "action" for b in e["actions"]}


def click(reg, tmp, fs, value, mid, *, event="ev1", union=UNION, ex=None):
    act = {"sender": "ou_sys_alex", "union_id": union, "message_id": mid, "event_id": event, "value": value}
    resp, job = B.handle_card_action(act, fs=fs, reg=reg, executor=ex or TB.FakeEx(reg), state=L.system_state(tmp), bot_id="system")
    if job:
        job()
    return resp["toast"]["content"]


def sent(fs) -> str:
    return "\n".join(r[1] for r in fs.replies)


def whole(card: dict) -> str:
    return json.dumps(card, ensure_ascii=False)


# ---------------------------------------------------------------- "加": promised, but nothing to confirm

PROMISE = "现在我还没有这个能力。要不要加上?回「加」我就建排期派 gideon-dev 做。"


def test_replay_1213_promise_without_object_becomes_card_and_one_click_builds_one_ticket(reg, tmp_path, bl):
    # Red if: the reply still says "回「加」"; no two buttons; confirm creates no item / two; no item id on the result card
    fs = Fs()
    say(reg, tmp_path, fs, bl, "你会自己盯这个吗", "om_1", answer=PROMISE)
    assert "回「" not in sent(fs) and askwords.template_asks(sent(fs)) == [] and "还没有这个能力" in sent(fs)
    [(_, card)] = fs.cards
    btns = buttons(card)
    assert [btns["do"][0], btns["skip"][0]] == ["✅ 确认", "❌ 取消"] and bl.items() == []
    assert "收到" in click(reg, tmp_path, fs, btns["do"][1], "om_card1")
    [it] = bl.items()
    assert it.auto and it.expert == "gideon-dev" and "机器人的回复" in it.notes
    assert fs.updates[-1][0] == "om_card1" and it.id in whole(fs.updates[-1][1]) and buttons(fs.updates[-1][1]) == {}
    assert "处理过" in click(reg, tmp_path, fs, btns["do"][1], "om_card1", event="ev2")
    assert len(bl.items()) == 1


@pytest.mark.parametrize("word", ["加", "修", "做", "可以", "好", "好的", "行"])
def test_typed_word_is_accepted_once_without_being_prompted(reg, tmp_path, bl, word):
    # Red if: typed fallback gone (habitual typing does nothing); tapping after typing creates a second; original card not turned into the result
    fs = Fs()
    say(reg, tmp_path, fs, bl, "你会自己盯这个吗", "om_1", answer=PROMISE)
    value = buttons(fs.cards[0][1])["do"][1]
    assert say(reg, tmp_path, fs, bl, word, "om_2") == "ask-reply"
    [it] = bl.items()
    assert it.id in sent(fs) and it.id in whole(fs.updates[-1][1])
    click(reg, tmp_path, fs, value, "om_card1")
    assert len(bl.items()) == 1


@pytest.mark.parametrize("word", ["取消", "不做", "撤"])
def test_typed_no_cancels_and_updates_card(reg, tmp_path, bl, word):
    fs = Fs()
    say(reg, tmp_path, fs, bl, "你会自己盯这个吗", "om_1", answer=PROMISE)
    assert say(reg, tmp_path, fs, bl, word, "om_2") == "ask-reply"
    assert bl.items() == [] and "不做了" in sent(fs) and buttons(fs.updates[-1][1]) == {}


def test_unschedulable_promise_is_just_removed(reg, tmp_path, bl):
    # an unregistrable promise (not filing / code change) is only deleted, ⛔ no card that would create the wrong item
    fs = Fs()
    say(reg, tmp_path, fs, bl, "周五几点", "om_1", answer="周五 4 点。回「好」我就加到日历。")
    assert fs.cards == [] and "4 点" in sent(fs) and "回「" not in sent(fs) and "卡片" not in sent(fs)


def test_unrecognized_short_message_resends_card_and_both_copies_execute_once(reg, tmp_path, bl):
    # Red if: unrecognised input only gets one line and the card is lost upthread; tapping the re-sent one says mismatch; each creates one
    fs = Fs()
    say(reg, tmp_path, fs, bl, "你会自己盯这个吗", "om_1", answer=PROMISE)
    say(reg, tmp_path, fs, bl, "嗯嗯行吧那个", "om_2", answer="你是指哪件事。")
    assert len(fs.cards) == 2 and buttons(fs.cards[1][1])["do"][1] == buttons(fs.cards[0][1])["do"][1]
    click(reg, tmp_path, fs, buttons(fs.cards[1][1])["do"][1], "om_card2")
    assert len(bl.items()) == 1        # tapping the re-sent one works, ⛔ not only the first
    click(reg, tmp_path, fs, buttons(fs.cards[0][1])["do"][1], "om_card1", event="ev2")
    assert len(bl.items()) == 1 and {m for m, _ in fs.updates} == {"om_card1", "om_card2"}


def test_only_alex_can_click(reg, tmp_path, bl):
    fs = Fs()
    say(reg, tmp_path, fs, bl, "你会自己盯这个吗", "om_1", answer=PROMISE)
    assert "无权限" in click(reg, tmp_path, fs, buttons(fs.cards[0][1])["do"][1], "om_card1", union="on_someone_else")
    assert bl.items() == [] and fs.updates == []


# ---------------------------------------------------------------- "修": a reviewed plan

WITH_ASK = "结论:重启通知接收端就好。\n发生了什么:进程停了。\n要你做什么:回「修」我就建单派。"


def test_replay_1219_plan_is_a_card_and_typed_fix_schedules_once(reg, tmp_path, bl, pick):
    pick["action"] = "propose"
    # Red if: the plan still asks him to reply "修"; not one plan card with two buttons; typing "修" creates nothing; a later tap creates another
    fs = Fs()
    say(reg, tmp_path, fs, bl, "怎么处理", "om_1", plan=WITH_ASK)
    [(_, card)] = fs.cards
    assert "重启通知接收端" in whole(card) and askwords.template_asks(whole(card).replace("\\n", "\n")) == []
    assert set(buttons(card)) == {"do", "skip"} and bl.items() == []
    say(reg, tmp_path, fs, bl, "修", "om_2")
    [it] = bl.items()
    assert it.id in whole(fs.updates[-1][1])
    click(reg, tmp_path, fs, buttons(card)["do"][1], "om_card1")
    assert len(bl.items()) == 1


def test_plan_card_click_schedules_and_shows_ticket(reg, tmp_path, bl, pick):
    pick["action"] = "propose"
    fs = Fs()
    say(reg, tmp_path, fs, bl, "怎么处理", "om_1", plan=WITH_ASK)
    click(reg, tmp_path, fs, buttons(fs.cards[0][1])["do"][1], "om_card1")
    [it] = bl.items()
    assert it.id in whole(fs.updates[-1][1]) and SB.load_plans(tmp_path)[ROOT]["status"] == "scheduled"


def test_revised_plan_invalidates_old_card(reg, tmp_path, bl, pick):
    pick["action"] = "propose"
    # Red if: tapping the old card after a new plan version files the new (unconfirmed) one
    fs = Fs()
    say(reg, tmp_path, fs, bl, "怎么处理", "om_1", plan="结论:第一版。\n发生了什么:甲。\n要你做什么:看卡。")
    old = buttons(fs.cards[0][1])["do"][1]
    say(reg, tmp_path, fs, bl, "换个办法怎么处理", "om_2", plan="结论:第二版。\n发生了什么:乙。\n要你做什么:看卡。")
    assert len(fs.cards) == 2
    click(reg, tmp_path, fs, old, "om_card1")
    assert bl.items() == [] and "作废" in whole(fs.updates[-1][1])


def test_click_before_card_send_fails_leaves_typed_fallback(reg, tmp_path, bl, pick):
    pick["action"] = "propose"
    # send failed: say honestly the button card didn't go out, ⛔ don't pretend there are buttons
    class NoCard(Fs):
        def reply_card(self, mid, card, *, key, in_thread=True):
            raise RuntimeError("boom")
    fs = NoCard()
    say(reg, tmp_path, fs, bl, "怎么处理", "om_1", plan=WITH_ASK)
    assert "按钮卡这次没发出来" in sent(fs) and askwords.template_asks(sent(fs)) == [] and bl.items() == []


# ---------------------------------------------------------------- hands-on fix / coordinator plan

def test_fix_card_failed_schedule_keeps_buttons_for_retry(tmp_path, monkeypatch):
    # Red if: the fix flow wasn't filed, yet the card shows a result and can't be tapped again
    msgs = [f"{SB.NOT_SCHEDULED}。\n发生了什么:库不通。", "已排期 bl-00000001。"]
    monkeypatch.setattr(SB, "run_fix", lambda *a, **k: msgs.pop(0))
    fs = Fs()
    env = AC.Env(tmp_path, fs=fs, clock=lambda: SHOWN)
    assert AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="要我动手修吗", version="v1") == "om_card1"
    card = fs.cards[0][1]
    for event, still_clickable in (("e1", True), ("e2", False)):
        _, job = AC.handle_action(buttons(card)["do"][1], env=env, is_owner=True, message_id="om_card1", event_id=event)
        job()
        card = fs.updates[-1][1]
        assert bool(buttons(card)) is still_clickable
        assert bool(AC.live(tmp_path, ROOT)) is still_clickable      # a failed one still counts as undecided: typing / re-send finds it
    assert "bl-00000001" in whole(fs.updates[-1][1]) and msgs == []


def test_coordinator_plan_card_click_builds_through_executor(reg, tmp_path, bl, pick):
    # Red if: coordinator plan has no buttons; confirm doesn't file via the executor; the plan stays up after tapping and can file again
    seed_plan(tmp_path, replies=("om_old",))
    pick["action"] = "coord_analyze"
    fs, ex = Fs(), TB.FakeEx(reg)
    say(reg, tmp_path, fs, bl, "重新分析一下", "om_rev", ex=ex, analyze=lambda *a, **k: PLAN)
    [(_, card)] = fs.cards
    assert set(buttons(card)) == {"do", "skip"} and askwords.template_asks(sent(fs)) == [] and ex.calls == []
    click(reg, tmp_path, fs, buttons(card)["do"][1], "om_card1", ex=ex)
    assert [c[0] for c in ex.calls][:1] == ["backlog.add"] and fs.updates


def test_coordinator_plan_cancel_drops_plan(tmp_path):
    seed_plan(tmp_path, replies=("om_old",))
    fs = Fs()
    env = AC.Env(tmp_path, fs=fs, clock=lambda: SHOWN)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="coord", body="按这版建单吗", version=AC.coord_version(CB._read(tmp_path)[ROOT]))
    _, job = AC.handle_action(buttons(fs.cards[0][1])["skip"][1], env=env, is_owner=True, message_id="om_card1", event_id="e1")
    job()
    assert not CB._read(tmp_path)[ROOT].get("plan") and "作废" in whole(fs.updates[-1][1])


# ---------------------------------------------------------------- dev-review round 1 regressions

def press(env, card, choice="do", *, mid="om_card1", event="e1"):
    _, job = AC.handle_action(buttons(card)[choice][1], env=env, is_owner=True, message_id=mid, event_id=event)
    if job:
        job()


def fix_env(tmp_path, monkeypatch, *msgs):
    runs = []
    left = list(msgs)
    monkeypatch.setattr(SB, "run_fix", lambda *a, **k: (runs.append(1) or left.pop(0)))
    fs = Fs()
    env = AC.Env(tmp_path, fs=fs, clock=lambda: SHOWN)
    return env, fs, runs


def test_superseded_fix_card_is_dead_even_if_old_copy_is_clicked(tmp_path, monkeypatch):
    # Red if: a new diagnosis posted a new card but the old button still starts a fix with the replaced diagnosis
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="旧诊断", version="v1")
    old = fs.cards[0][1]
    AC.offer(env, root=ROOT, reply_to="om_2", kind="fix", body="新诊断", version="v2")
    assert fs.updates[-1][0] == "om_card1" and buttons(fs.updates[-1][1]) == {} and "作废" in whole(fs.updates[-1][1])
    press(env, old)
    assert runs == []


def test_fix_interrupted_mid_run_is_not_rerun(tmp_path, monkeypatch):
    # Red if: the fix program may have changed devices, the process died, and resume starts it again
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    [(ask, _)] = AC.live(tmp_path, ROOT)
    AC._record(tmp_path, ask, fix_started=True)      # the last run died after starting the fix program
    press(env, fs.cards[0][1])
    assert runs == [] and "不确定" in whole(fs.updates[-1][1]) and buttons(fs.updates[-1][1]) == {}


def test_replayed_typed_event_does_not_retry(tmp_path, monkeypatch):
    # Red if: after returning to waiting, a restart replaying the same "做" runs again
    env, fs, runs = fix_env(tmp_path, monkeypatch, f"{SB.NOT_SCHEDULED}。", "已排期。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    AC.typed(env, ROOT, "做", event="om_9")
    again = AC.typed(env, ROOT, "做", event="om_9")
    assert len(runs) == 1 and "处理过" in again[0]


def test_cancelled_card_can_be_offered_again(tmp_path, monkeypatch):
    # Red if: raising the same content after cancel hits the finished thread and no card can ever be sent
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    press(env, fs.cards[0][1], "skip")
    assert AC.offer(env, root=ROOT, reply_to="om_2", kind="fix", body="诊断", version="v1") == "om_card2"
    press(env, fs.cards[1][1], mid="om_card2", event="e2")
    assert runs == [1]
    assert AC.offer(env, root=ROOT, reply_to="om_3", kind="fix", body="诊断", version="v1") == ""      # ⛔ never redo a completed one


def test_buttons_carry_topic_key_so_other_topics_do_not_block(tmp_path, monkeypatch):
    env, fs, _ = fix_env(tmp_path, monkeypatch)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    assert {v["key"] for _, v in buttons(fs.cards[0][1]).values()} == {ROOT}
    waited = []

    class Burst:
        def when_idle(self, topics, fn):
            waited.append(topics)
            return True, fn()
    L.claim_card({"value": buttons(fs.cards[0][1])["do"][1]}, Burst(), lambda: ({"toast": {}}, None))
    assert waited and set(waited) == {ROOT}


def test_word_received_while_card_was_being_sent_does_not_execute(tmp_path, monkeypatch):
    # Red if: delivery time recorded before sending, so a "好" typed mid-send executes what he hasn't seen
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    t = [SHOWN]

    class Slow(Fs):
        def reply_card(self, mid, card, *, key, in_thread=True):
            t[0] = SHOWN + 10                       # sending took 10 s
            return super().reply_card(mid, card, key=key, in_thread=in_thread)
    env = AC.Env(tmp_path, fs=Slow(), clock=lambda: t[0])
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    said, resend = AC.typed(env, ROOT, "好", seen=lambda shown: shown < SHOWN + 5)
    assert runs == [] and resend


def test_reply_to_plan_text_only_targets_the_plan_card(tmp_path, monkeypatch):
    # Red if: "取消 / 做" replying to the plan body lands on another card posted later in the topic
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    assert AC.typed(env, ROOT, "做", aimed="om_plan_text", also={"plan": ["om_plan_text"]}) is None and runs == []


def test_card_bound_to_version_cannot_dispatch_newer_plan(tmp_path, bl):
    (tmp_path / SB.PLANS_FILE).write_text(json.dumps({ROOT: {"status": "approved", "plan": "新版", "src_mid": "om_1"}}))
    ok, msg = SB.do_plan(tmp_path, ROOT, "om_2", "确认", lambda: bl, delivered=True, same=lambda p: p == "旧版")
    assert not ok and "作废" in msg and bl.items() == []


def test_ticket_only_in_outbox_is_not_reported_as_scheduled(tmp_path, bl):
    # Red if: DB unreachable, only in the local outbox, yet the card says filed and the dispatcher will take it
    bl.read_back = lambda i: None
    fs = Fs()
    env = AC.Env(tmp_path, fs=fs, clock=lambda: SHOWN)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="backlog", body="建吗", version="v1", title="t", data={"title": "t"})
    press(env, fs.cards[0][1])
    assert "还没进库" in whole(fs.updates[-1][1]) and "自动接手" not in whole(fs.updates[-1][1])


@pytest.mark.parametrize("picked", ["sys_do", None])
def test_typed_word_with_pending_write_does_not_dispatch_plan(reg, tmp_path, bl, pick, picked):
    # Red if: typing "加" with another pending op in the topic, the model picks sys_do and the plan is filed (execution accepts "加", the check missed it)
    pick["action"] = "propose"
    fs = Fs()
    say(reg, tmp_path, fs, bl, "怎么处理", "om_1", plan=WITH_ASK)
    st = L.system_state(tmp_path)
    B._save(st / "pending.json", {ROOT: {"pid": "p1", "ts": SHOWN, "items": [], "actor": "alex", "card_mid": "om_other",
                                         "shown_ts": SHOWN}})
    pick["action"] = picked or "sys_do"
    say(reg, tmp_path, fs, bl, "加", "om_2")
    assert bl.items() == []


def test_long_plan_without_full_readback_gets_no_button(reg, tmp_path, bl, pick, monkeypatch):
    # Red if: an over-long plan body is missing parts and the executable "full plan above" button is still attached
    pick["action"] = "propose"
    monkeypatch.setattr(AC, "BODY_MAX", 10)

    class Partial(Fs):
        def parts_readback(self, first, rest):
            return ["missing"]
    fs = Partial()
    say(reg, tmp_path, fs, bl, "怎么处理", "om_1", plan=WITH_ASK)
    assert fs.cards == [] and "没有完整送达" in sent(fs) and bl.items() == []


# ---------------------------------------------------------------- dev-review round 2 regressions

def test_fix_that_ran_but_failed_to_schedule_is_not_rerun(tmp_path, monkeypatch):
    # Red if: the fix program ran (devices may have changed), only filing failed, and a re-tap reruns the whole fix
    runs = []

    def run_fix(shared, root, mid, text, bl, *, fixer=None, **kw):
        fixer("ctx", "", text)
        return f"{SB.NOT_SCHEDULED}。"
    monkeypatch.setattr(SB, "run_fix", run_fix)
    fs = Fs()
    env = AC.Env(tmp_path, fs=fs, clock=lambda: SHOWN, fixer=lambda *a: runs.append(1))
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    old = fs.cards[0][1]
    press(env, old)
    press(env, old, event="e2")
    assert runs == [1] and buttons(fs.updates[-1][1]) == {} and "不再自动重跑" in whole(fs.updates[-1][1])


def test_reverting_to_older_diagnosis_kills_the_middle_card(tmp_path, monkeypatch):
    # Red if: A -> B -> A, reviving A doesn't void B and B's button still starts the replaced fix
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    for v, m in (("a", "om_1"), ("b", "om_2"), ("a", "om_3")):
        AC.offer(env, root=ROOT, reply_to=m, kind="fix", body=v, version=v)
    press(env, fs.cards[1][1], mid="om_card2")
    assert runs == []


def test_pruning_keeps_unfinished_cards(tmp_path, monkeypatch):
    # Red if: a full record evicts undecided / voided ones; the old card loses its void mark and can act again
    monkeypatch.setattr(AC, "KEEP", 2)
    AC._record(tmp_path, "ta-old", state="superseded", ts=1.0, root=ROOT)
    for i in range(4):
        AC._record(tmp_path, f"ta-done{i}", state="done", ts=2.0 + i, root=ROOT)
    assert "ta-old" in AC._load(tmp_path) and len(AC._load(tmp_path)) == 2


def test_unconfirmed_delivery_cannot_be_typed_but_click_works(tmp_path, monkeypatch):
    # Red if: send timed out without a message id (he may not have seen it) and one "好" executes
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    sent_cards = []

    class Lost(Fs):
        def reply_card(self, mid, card, *, key, in_thread=True):
            sent_cards.append(card)
            raise RuntimeError("timeout")
    env = AC.Env(tmp_path, fs=Lost(), clock=lambda: SHOWN, patcher=lambda m, c: True)
    assert AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1") == ""
    said, again = AC.typed(env, ROOT, "好")          # don't execute, re-send the card (⛔ don't pass to the old path)
    assert runs == [] and "没有执行" in said and again
    press(env, sent_cards[0], mid="om_arrived")
    assert runs == [1]


def test_unrelated_promise_is_not_bound_to_the_live_plan(tmp_path, monkeypatch):
    # Red if: "回「加」我就加到日历" becomes "tap the button" and the button actually dispatches the old plan of the topic
    env, fs, _ = fix_env(tmp_path, monkeypatch)
    plan = {"status": "approved", "plan": "重启服务"}
    assert AC.promise_card(env, ROOT, ["回「加」我就加到日历。"], owner=True, plan=plan) == ""
    assert AC.promise_card(env, ROOT, ["回「做」我就执行。"], owner=True, plan=plan) == "plan"


def test_coordinator_card_does_not_build_a_newer_plan_on_resume(tmp_path, monkeypatch):
    # Red if: the process died after the old coordinator card passed the version check; resume reads the current plan and files the unconfirmed new one
    seed_plan(tmp_path, replies=("om_old",))
    old = AC.coord_version(CB._read(tmp_path)[ROOT])
    monkeypatch.setattr(CB, "confirm", lambda *a, **k: pytest.fail("换版了不能建单"))
    CB._remember(tmp_path, ROOT, plan={**CB._read(tmp_path)[ROOT]["plan"], "conclusion": "换过的"})
    env = AC.Env(tmp_path, fs=Fs(), clock=lambda: SHOWN)
    status, msg = AC._coord_run(env, {"root": ROOT, "version": old, "ask": "ta-x"})
    assert status == "stale" and "作废" in msg


def test_typed_word_with_topic_card_does_not_confirm_another_pending_write(reg, tmp_path, bl, pick, monkeypatch):
    # Red if: the topic has both a card and a pending write; typing "好" executes the write
    env, fs, _ = fix_env(tmp_path, monkeypatch)
    AC.offer(AC.Env(tmp_path, fs=fs, clock=lambda: SHOWN), root=ROOT, reply_to="om_0", kind="fix", body="诊断", version="v1")
    st = L.system_state(tmp_path)
    B._save(st / "pending.json", {ROOT: {"pid": "p1", "ts": SHOWN, "items": [], "actor": "alex", "card_mid": "om_other",
                                         "shown_ts": SHOWN}})
    pick["action"] = "pending_confirm"
    ex = TB.FakeEx(reg)
    say(reg, tmp_path, fs, bl, "好", "om_2", ex=ex)
    assert ex.calls == [] and "没有执行" in sent(fs)


# ---------------------------------------------------------------- dev-review round 4 (2nd counted) regressions

def test_new_fix_diagnosis_drops_old_plan_so_fix_word_cannot_dispatch_it(tmp_path):
    # Red if: the old plan is still approved, the new diagnosis needs a fix, and typing "修" dispatches the old plan
    (tmp_path / SB.PLANS_FILE).write_text(json.dumps({ROOT: {"status": "approved", "plan": "旧"}, "om_done": {"status": "scheduled"}}))
    SB.drop_open_plan(tmp_path, ROOT)
    SB.drop_open_plan(tmp_path, "om_done")
    assert not SB.takes_do(tmp_path, ROOT, "可以") and SB.load_plans(tmp_path)["om_done"]["status"] == "scheduled"


def test_schedulable_promise_makes_its_own_card_not_the_old_plan(tmp_path):
    # Red if: "回加我就建排期调查备份" is attached to the reviewed restart plan, so confirm does something else
    plan = {"status": "approved", "plan": "重启服务"}
    assert AC.promise_card(AC.Env(tmp_path), ROOT, ["回「加」我就建排期调查备份。"], owner=True, plan=plan) == "backlog"


def test_resumed_cancel_keeps_a_plan_that_got_scheduled(tmp_path):
    # Red if: cancel stopped half way, the plan was already filed from typing, resume deletes the record and says nothing was filed
    (tmp_path / SB.PLANS_FILE).write_text(json.dumps({ROOT: {"status": "scheduled", "plan": "p", "backlog_id": "bl-00000001"}}))
    status, msg = AC._plan_cancel(AC.Env(tmp_path), {"root": ROOT, "version": AC.version_of("p")})
    assert status == "skipped" and "bl-00000001" in msg and SB.load_plans(tmp_path)[ROOT]["status"] == "scheduled"


def test_fix_word_after_interrupted_card_does_not_rerun_through_old_entry(reg, tmp_path, bl, pick, monkeypatch):
    # Red if: a fix started from the card left no result; replay / typing "修" again starts it once more via the old path
    monkeypatch.setattr(SB, "run_fix", lambda *a, **k: pytest.fail("不能重跑修复"))
    AC._record(tmp_path, "ta-x", root=ROOT, state="done", fix_started=True, ts=1.0)
    pick["action"] = "sys_fix"
    fs = Fs()
    say(reg, tmp_path, fs, bl, "修", "om_2")
    assert "不会自动再跑" in sent(fs)


def test_plan_card_with_missing_body_is_voided(reg, tmp_path, bl, pick):
    # Red if: the card reads back without its body, the button stays live and confirm still files
    pick["action"] = "propose"

    class Lost(Fs):
        def content_readback(self, mids, text, *, body_only=False):
            return ["missing-content"] * len(mids)
    fs = Lost()
    say(reg, tmp_path, fs, bl, "怎么处理", "om_1", plan=WITH_ASK)
    click(reg, tmp_path, fs, buttons(fs.cards[0][1])["do"][1], "om_card1")
    assert bl.items() == [] and "缺正文" in sent(fs)


def test_voided_card_is_not_revived_by_reoffering_the_same_body(tmp_path, monkeypatch):
    # a card voided for missing body: re-raising the same text must get a new id (fails if the old one revives and its button works)
    env, fs, _ = fix_env(tmp_path, monkeypatch, "修好了。")
    first = AC.offer(env, root=ROOT, reply_to="om_1", kind="plan", body="方案甲", version="v1")
    old = next(iter(AC._load(tmp_path)))
    AC.lost(env, ROOT, first)
    AC.offer(env, root=ROOT, reply_to="om_2", kind="plan", body="方案甲", version="v1")
    cards = AC._load(tmp_path)
    assert cards[old]["state"] == "superseded" and len(cards) == 2


def test_resent_plan_card_with_missing_body_is_voided(tmp_path, monkeypatch):
    env, fs, _ = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="plan", body="方案甲", version="v1")
    ask = next(iter(AC._load(tmp_path)))
    fs.content_readback = lambda mids, text, **kw: ["missing-content"]
    assert AC.resend(env, ask, "om_2") == "" and AC._load(tmp_path)[ask]["lost"]


def test_coordinator_card_version_changes_when_the_same_plan_is_reissued():
    plan = {"conclusion": "甲"}
    assert AC.coord_version({"plan": plan, "version": 1}) != AC.coord_version({"plan": plan, "version": 2})
    assert AC.coord_version({"plan": plan}) == AC.version_of(plan)          # old record without version: the old card still counts
