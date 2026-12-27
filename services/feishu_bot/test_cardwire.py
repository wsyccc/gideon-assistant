# -*- coding: utf-8 -*-
"""Wiring of course decision cards: the courseclash conflict card's buttons / thread replies reach conflict through feishu-bot; unwired buttons ⛔ must not be sent, a click says so.
The course group path (Elsa, Alex / Sam) is in test_clashgroup.py; here: historical system DM cards accept only Alex.

Replays a bug: clicking a conflict card button said "expired" — courseclash was not wired at all and fell through to the confirm card's "expired or replaced by a newer one".
Now: courseclash received by the system bot → conflict.handle_action (only Alex, executor runs as the system bot's Alex identity); a reply in the card thread → conflict.reply;
the button table decidegraph.WIRED_BUTTONS matches the bot's routing; decision cards with keys outside the table carry no buttons, the bot answers "还没接上线" (not wired yet) and ⛔ not "expired".
(Conflict-side behaviour is in services/course_change/test_conflict.py; only the wiring is locked here.)"""
from __future__ import annotations

import contextlib
import dataclasses
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT / "services", ROOT, ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from feishu_bot import bot as B
from feishu_bot import clashwire as CW
from feishu_bot import listener as L
from feishu_bot.test_bot import ALEX, FakeEx, FakeLlm, reg  # reg is a fixture
from feishu_bot.test_cardconfirm import CardFs
from feishu_bot.test_mcpgw_button import ALEX_UNION, sysreg
from feishu_bot.test_sysbot import FakeBacklog
from gideon import decidegraph as DG
from gideon.adapters import flowgraph as FG

from services.course_change import conflict as X
from services.course_change import test_conflict as TC


@pytest.fixture(autouse=True)
def mem(monkeypatch):
    """In-memory checkpointer (card sending, bot clicks and replies read the same one); the bot-side real_hooks' "today" is pinned to 12-17 (the first stopped day is checked against it)."""
    cps = {}
    monkeypatch.setattr(X, "CHECKPOINTS", lambda flow=X.CLASH_FLOW: contextlib.nullcontext(cps.setdefault(flow, FG.memory_checkpointer())))
    orig = X.real_hooks
    monkeypatch.setattr(X, "real_hooks", lambda **kw: dataclasses.replace(orig(**kw), today=TC.TODAY))
    monkeypatch.setattr(CW, "_today", lambda: TC.TODAY)
    monkeypatch.setattr(CW, "_not_clash", {})
    monkeypatch.setattr(X, "parse_reply_real", lambda text, batch, today: {"choice": "stop", "from": "2026-12-19", "resume": ""})
    return cps


def seed():
    """Really run the conflict subgraph to send one card (Phonics vs After school) → (id, card message id, value of the "stop the old one" button)."""
    cal, lark = TC.Cal(), TC.Lark()
    _h, deps = TC.wire(cal, lark)
    ask = X.gate(TC.PHONICS, deps, today=TC.TODAY)["ask"]
    assert len(lark.sent) == 1
    return ask, "om_1", TC.value(lark, "stop")


def click(r, ex, fs, v, tmp, *, union=ALEX_UNION, bot="system", event="ev1", sender="ou_x"):
    act = {"sender": sender, "union_id": union, "message_id": "om_1", "event_id": event, "value": v}
    return B.handle_card_action(act, fs=fs, reg=r, executor=ex, state=tmp, bot_id=bot)


def say(r, ex, fs, tmp, text, *, union=ALEX_UNION, root="om_1", mid="om_r1"):
    e = {"message_id": mid, "chat_type": "p2p", "sender": "ou_sys_alex", "union_id": union, "msg_type": "text",
         "text": text, "thread_id": "omt_clash", "root_id": root}
    return B.handle_event(e, fs=fs, reg=r, executor=ex, llm_factory=lambda: FakeLlm({"content": "嗯"}),
                          state=L.system_state(tmp), backlog_factory=FakeBacklog, bot_id="system", shared=tmp)


def test_alex_click_runs_pause_as_system_identity_and_patches_card(reg, tmp_path):
    # Red if (the original bug): courseclash falls to the confirm card saying "expired" / executing identity is not the system bot's Alex / the card is not replaced by the result
    ask, mid, v = seed()
    r, fs = sysreg(reg), CardFs()
    ex = FakeEx(r)
    resp, job = click(r, ex, fs, v, tmp_path)
    assert job is not None and ex.calls == [] and "过期" not in str(resp)
    job()
    (cap, params, kind, pid, rid), = ex.calls
    assert (cap, params, kind, pid) == ("calendar.school_day_pause", {"segment": "after", "from": "2027-01-11"}, "feishu_system", ALEX_UNION)
    assert rid.startswith(f"course-clash:{ask}:pause:after")
    assert fs.updates and fs.updates[-1][0] == mid and "已按你说的办" in str(fs.updates[-1][1])
    resp2, job2 = click(r, ex, fs, v, tmp_path, event="ev2")                # click again: only the first counts
    assert job2 is None and "处理过" in resp2["toast"]["content"] and len(ex.calls) == 1


def test_sam_and_elsa_app_clicks_do_not_execute(reg, tmp_path):
    # Red if: Sam's system-bot identity can decide; an Elsa callback outside the course group also executes (or falls to the confirm card saying expired)
    ask, _mid, v = seed()
    r = sysreg(reg)
    ex = FakeEx(r)
    resp, job = click(r, ex, CardFs(), v, tmp_path, union="on_sam")
    assert job is None and "只有 Alex" in resp["toast"]["content"]
    resp, job = click(r, ex, CardFs(), v, tmp_path, bot="elsa", sender=ALEX, union="")
    assert job is None and "课程通知" in resp["toast"]["content"] and "过期" not in resp["toast"]["content"]
    assert ex.calls == [] and X.peek_card(X.real_hooks(sender=False), ask)["waiting"]


def test_text_reply_in_card_topic_resumes_before_model_and_button_after_is_ignored(reg, tmp_path):
    # Red if: Alex's reply "12-18 是最后一天" in the card thread goes to the model (card not connected) / the first stopped day ignores the reply / the button can execute again after a reply
    ask, _mid, v = seed()
    r, fs = sysreg(reg), CardFs()
    ex = FakeEx(r)
    tag = say(r, ex, fs, tmp_path, "这周五 12-18 是 After school 最后一天,之后暂时不上")
    assert tag == "course-clash-reply"
    (cap, params, kind, pid, rid), = ex.calls
    assert (cap, params, kind, pid) == ("calendar.school_day_pause", {"segment": "after", "from": "2026-12-19"}, "feishu_system", ALEX_UNION)
    assert "已按你说的办" in fs.replies[-1][1]
    resp, job = click(r, ex, fs, v, tmp_path)
    assert job is None and "处理过" in resp["toast"]["content"] and len(ex.calls) == 1


def test_unparsed_reply_goes_to_dialogue_bad_dates_say_why_and_button_still_works(reg, tmp_path, monkeypatch):
    # Red if: words that match no choice ("为什么撞了?") are also swallowed by the conflict card with a canned line; an impossible date executes / gives no reason;
    # the buttons stop working after a reply
    _ask, _mid, v = seed()
    from feishu_bot import sysbot
    monkeypatch.setattr(sysbot, "review_reply", lambda *a, **k: "好的")    # reaching the chat step: no review / rewrite model
    r, fs = sysreg(reg), CardFs()
    ex = FakeEx(r)
    monkeypatch.setattr(X, "parse_reply_real", lambda *a: {"choice": "", "from": "", "resume": ""})
    assert say(r, ex, fs, tmp_path, "为什么撞了?") != "course-clash-reply"
    monkeypatch.setattr(X, "parse_reply_real", lambda *a: None)
    assert say(r, ex, fs, tmp_path, "嗯…", mid="om_r2") != "course-clash-reply"
    monkeypatch.setattr(X, "parse_reply_real", lambda *a: {"choice": "stop", "from": "2026-12-19", "resume": "2026-12-01"})
    assert say(r, ex, fs, tmp_path, "12-18 最后一天,12-1 恢复", mid="om_r3") == "course-clash-reply"
    assert ex.calls == [] and "不晚于" in fs.replies[-1][1]
    resp, job = click(r, ex, fs, v, tmp_path)
    assert job is not None
    job()
    assert len(ex.calls) == 1


def test_reply_superseded_while_parsing_does_not_resume(reg):
    # Red if: a new message in the thread arrives during parsing (the model may take a minute or two) and this sentence still executes the decision
    ask, _mid, _v = seed()
    calls = []
    ev = {"message_id": "om_r", "root_id": "om_1", "text": "12-18 最后一天"}
    assert CW.try_reply(ev, run=lambda *a: calls.append(a), cancelled=lambda: True) is None
    assert calls == [] and X.peek_card(X.real_hooks(sender=False), ask)["waiting"]


def test_other_people_and_other_topics_fall_through_to_dialogue(reg, tmp_path, monkeypatch):
    # Red if: Sam talking in the card thread also enters the conflict-card fast path (can decide); replies in other threads are treated as conflict cards
    ask, _mid, _v = seed()
    r = sysreg(reg)
    ex, tried = FakeEx(r), []
    real = CW.try_reply
    monkeypatch.setattr(CW, "try_reply", lambda *a, **k: tried.append(1) or real(*a, **k))
    from feishu_bot import sysbot
    monkeypatch.setattr(sysbot, "review_reply", lambda *a, **k: "好的")    # reaching the chat step: no review / rewrite model
    assert say(r, ex, CardFs(), tmp_path, "停吧", union="on_sam") != "course-clash-reply" and tried == []
    assert real({"message_id": "om_r2", "root_id": "om_other", "text": "停吧"}, run=ex.execute) is None
    assert ex.calls == [] and X.peek_card(X.real_hooks(sender=False), ask)["waiting"]


def test_board_unreadable_falls_through(monkeypatch):
    # Red if: an unreadable decision store raises and blocks the turn (the words should still go to chat)
    def boom(flow=X.CLASH_FLOW):
        raise RuntimeError("pg down")
    monkeypatch.setattr(X, "CHECKPOINTS", boom)
    ev = {"message_id": "om_r", "root_id": "om_1", "text": "停"}
    assert CW.try_reply(ev, run=lambda *a: None) is None


def test_listener_does_not_hold_course_cards_behind_topic_barrier():
    # Red if: the course decision card button is blocked by the thread barrier (it hangs on no thread, the value has no key)
    class Busy:
        def when_idle(self, key, fn):
            raise AssertionError("must not reach the thread barrier")
    for k in CW.KEYS:
        assert L.claim_card({"value": {k: "cx-x", "choice": "stop"}}, Busy(), lambda: ("resp", None)) == ("resp", None)


def test_wired_table_matches_bot_routes(reg, tmp_path, monkeypatch):
    # Red if: a key registered in WIRED_BUTTONS is not forwarded by the bot to its module (or to the wrong app); a key outside the table says "expired" instead of "not wired yet"
    from feishu_bot import askcard, gapdecide, mailcompose
    from gideon import ownerdecide
    from gideon.mcpgw import confirm as mcpconfirm, killswitch
    from services.gmail_watch import caldiff_cards
    hit = []
    mark = lambda name: (lambda *a, **k: (hit.append(name) or ({"toast": {"content": name}}, None)))
    for mod, name in ((caldiff_cards, "caldiff"), (killswitch, "mcpgw"), (gapdecide, "capgap"), (ownerdecide, "ownerdecide"), (mailcompose, "mailpick"), (CW, "course"),
                      (askcard, "topicask"), (mcpconfirm, "mcpconfirm")):
        monkeypatch.setattr(mod, "handle_action", mark(name))
    monkeypatch.setattr(B, "handle_idle_action", lambda *a, **k: hit.append("idle") or {"toast": {"content": "idle"}})
    r = sysreg(reg)
    expect = {"coursechg": "course", "courseundo": "course", "courseclash": "course"}
    for key, app in DG.WIRED_BUTTONS.items():
        for bot in (("elsa", "system") if app == "any" else (app,)):
            hit.clear()
            click(r, FakeEx(r), CardFs(), {key: "x-1", "choice": "do"}, tmp_path, bot=bot)
            assert hit == [expect.get(key, key)], (key, bot)
    resp, job = click(r, FakeEx(r), CardFs(), {"newkey": "x-1", "choice": "do"}, tmp_path)
    assert job is None and "还没接上线" in resp["toast"]["content"] and "过期" not in resp["toast"]["content"].replace("不是过期", "")


def test_unwired_button_key_card_goes_out_without_buttons():
    # ⛔ no card with buttons before wiring. Red if: a decision card whose button key is not in WIRED_BUTTONS still goes out with (dead) buttons
    lark = TC.Lark()
    h = X.ClashHooks(run_cap=lambda *a: {}, sys_fs=lark, target=("alex", "union_id"), patcher=lark.patch, today=TC.TODAY,
                     button_key="notwired")
    X.start_card(h, {"new": TC.PHONICS, "clashes": [], "day": "2027-01-11", "ask": "cx-unwired"})
    card = lark.sent[-1][1]
    assert "tag': 'action'" not in str(card) and DG.UNWIRED_NOTE in str(card)
    h2 = dataclasses.replace(h, button_key=X.CLASH_KEY)                      # a wired key carries buttons as usual
    X.start_card(h2, {"new": TC.PHONICS, "clashes": [], "day": "2027-01-11", "ask": "cx-wired"})
    assert "tag': 'action'" in str(lark.sent[-1][1]) and DG.UNWIRED_NOTE not in str(lark.sent[-1][1])


def test_unwired_key_retry_card_also_has_no_buttons():
    # Red if: an unwired decision card draws the (dead) buttons back when it returns to pending after a failed execution (the again path did not check wiring)
    lark = TC.Lark()
    h = X.ClashHooks(run_cap=lambda *a: {"status": "failed", "message": "x"}, sys_fs=lark, target=("alex", "union_id"),
                     patcher=lark.patch, today=TC.TODAY, button_key="notwired")
    clashes = X.clashes(TC.PHONICS, TC.Cal().events, TC.CONF)
    X.start_card(h, {"new": TC.PHONICS, "clashes": clashes, "day": "2027-01-11", "ask": "cx-unwired2"})
    ok, _msg = X.reply("cx-unwired2", "停", hooks=h, today=TC.TODAY, parse=lambda *a: {"choice": "stop", "from": "", "resume": ""})
    assert ok and lark.patched
    card = lark.patched[-1][1]
    assert "tag': 'action'" not in str(card) and DG.UNWIRED_NOTE in str(card) and "没成" in str(card)


def test_reply_error_after_claim_says_result_unknown(monkeypatch):
    # Red if: an error after the decision is connected (the calendar may already be changed) still answers "not executed"
    seed()
    def boom(*a, **k):
        raise RuntimeError("conn dropped")
    monkeypatch.setattr(X, "reply", boom)
    msg = CW.try_reply({"message_id": "om_r", "root_id": "om_1", "text": "停"}, run=lambda *a: None)
    assert "可能已经改了" in msg and "没执行" not in msg


def test_result_still_delivered_when_superseded_after_resume(reg, tmp_path):
    # Red if: the connected decision changed the calendar and a new message happens to arrive in the thread, so say drops this result as void and Alex never gets it
    seed()
    r, fs = sysreg(reg), CardFs()
    ex = FakeEx(r)
    e = {"message_id": "om_r1", "chat_type": "p2p", "sender": "ou_sys_alex", "union_id": ALEX_UNION, "msg_type": "text",
         "text": "12-18 最后一天", "thread_id": "omt_clash", "root_id": "om_1", "cancelled": lambda: bool(ex.calls)}
    tag = B.handle_event(e, fs=fs, reg=r, executor=ex, llm_factory=lambda: FakeLlm(), state=L.system_state(tmp_path),
                         backlog_factory=FakeBacklog, bot_id="system", shared=tmp_path)
    assert tag == "course-clash-reply" and len(ex.calls) == 1 and "已按你说的办" in fs.replies[-1][1]


def test_non_clash_topic_is_remembered_not_rescanned(monkeypatch):
    # Red if: the system bot scans the decision store on every thread reply; a just-sent card without a recorded message id is recorded as "not a conflict card"
    opened = []
    real = X.CHECKPOINTS
    monkeypatch.setattr(X, "CHECKPOINTS", lambda flow=X.CLASH_FLOW: opened.append(1) or real(flow))
    ev = {"message_id": "om_r", "root_id": "om_plain", "text": "看一下"}
    assert CW.try_reply(ev, run=lambda *a: None) is None and CW.try_reply(ev, run=lambda *a: None) is None
    assert len(opened) == 1
    class Flaky(TC.Lark):                       # card send reply lost: the card may have arrived, the thread waits but has no message id
        def send_card(self, *a, **k):
            raise TimeoutError("lost")
    h = X.ClashHooks(run_cap=lambda *a: {}, sys_fs=Flaky(), target=("alex", "union_id"), today=TC.TODAY)
    X.start_card(h, {"new": TC.PHONICS, "clashes": [], "day": "2027-01-11", "ask": "cx-nomid"})
    assert CW.find_ask("om_fresh", h) == ("", {"_any_thread_without_mid": True})
    CW.try_reply({**ev, "root_id": "om_fresh"}, run=lambda *a: None)
    assert ("system", "om_fresh") not in CW._not_clash and ("system", "om_plain") in CW._not_clash
