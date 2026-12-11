# -*- coding: utf-8 -*-
"""Pending-confirmation card buttons: confirm executes once, double-clicks execute once, non-owner is rejected, expiry disables, cancel voids, text "做" ("do") works too. Chat inputs / reply checks are Chinese by design."""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B  # noqa: E402
from feishu_bot.test_bot import FakeEx, FakeFs, FakeLlm, ALEX, call, ev, reg, run  # noqa: E402,F401
from gideon.core.executor import Outcome  # noqa: E402

ARGS = {"title": "x", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}


class CardFs(FakeFs):
    def __init__(self):
        super().__init__()
        self.cards, self.updates = [], []

    def reply_card(self, mid, card, *, key, in_thread=True):
        self.cards.append((mid, card))
        return {"message_id": "om_card"}

    def update_card(self, mid, card):
        self.updates.append((mid, card))


def pend(reg, tmp):
    fs = CardFs()
    tag, fs, ex = run(ev("建个日程"), reg, FakeLlm(call("calendar__create_event", ARGS), {"content": "我打算建个日程"}), fs=fs, tmp=tmp)
    assert tag == "replied-pending" and ex.calls == []
    card = fs.cards[0][1]
    btns = [a for e in card["elements"] if e["tag"] == "action" for a in e["actions"]]
    return fs, ex, card, {b["value"]["act"]: b["value"] for b in btns}


def click(reg, fs, ex, tmp, value, sender=ALEX, now=None, mid="om_card"):
    act = {"sender": sender, "union_id": "", "message_id": mid, "value": value}
    kw = {"now": now} if now is not None else {}
    return B.handle_card_action(act, fs=fs, reg=reg, executor=ex, state=tmp, **kw)


def title(card) -> str:
    return card["header"]["title"]["content"]


def test_pending_sent_as_card_with_two_buttons(reg, tmp_path):
    # Remove the card and fall back to the text echo -> red
    fs, ex, card, vals = pend(reg, tmp_path)
    assert set(vals) == {"confirm", "cancel"} and fs.replies == []          # Card replaces the text echo
    assert vals["confirm"]["pid"] == vals["cancel"]["pid"] and vals["confirm"]["rid"].startswith("fs-")
    assert "x" in str(card["elements"])                                     # Key arguments


def test_confirm_click_executes_once_and_updates_card(reg, tmp_path):
    # Confirm click does not execute / does not update the card -> red
    fs, ex, _, vals = pend(reg, tmp_path)
    resp, job = click(reg, fs, ex, tmp_path, vals["confirm"])
    assert ex.calls == [] and job is not None and title(resp["card"]["data"]).startswith("⏳")
    job()
    assert [c[:2] for c in ex.calls] == [("calendar.create_event", ARGS)] and ex.calls[0][4].startswith("fs-")
    assert fs.updates[-1][0] == "om_card" and title(fs.updates[-1][1]).startswith("✅")
    assert not any(e["tag"] == "action" for e in fs.updates[-1][1]["elements"])      # Result card has no buttons


def test_double_click_executes_once(reg, tmp_path):
    # Remove claim (click does not delete pending / record cards_done) -> double-click executes twice -> red
    fs, ex, _, vals = pend(reg, tmp_path)
    _, job1 = click(reg, fs, ex, tmp_path, vals["confirm"])
    resp2, job2 = click(reg, fs, ex, tmp_path, vals["confirm"])          # Click again before the first job has finished
    assert job2 is None and "处理过" in resp2["toast"]["content"]
    job1()
    _, job3 = click(reg, fs, ex, tmp_path, vals["confirm"])
    assert job3 is None and len(ex.calls) == 1
    run(ev("做", mid="om_9"), reg, FakeLlm({"content": "没有待办"}), ex=ex, fs=fs, tmp=tmp_path)
    assert len(ex.calls) == 1                                           # Replying "做" afterwards does not execute again either


def test_non_alex_click_refused(reg, tmp_path):
    # Remove the identity / initiator check -> strangers / the child can click -> red
    fs, ex, _, vals = pend(reg, tmp_path)
    resp, job = click(reg, fs, ex, tmp_path, vals["confirm"], sender="ou_stranger")
    assert job is None and resp["toast"]["type"] == "error" and "无权限" in resp["toast"]["content"]
    resp, job = click(reg, fs, ex, tmp_path, vals["confirm"], sender="ou_mia")      # The child cannot invoke
    assert job is None and ex.calls == []
    _, job = click(reg, fs, ex, tmp_path, vals["confirm"])               # A rejection does not consume the pending entry; the owner can still click
    assert job is not None


def test_expired_click_invalid(reg, tmp_path):
    # Remove the expiry check -> clicking after 30 minutes still executes -> red
    fs, ex, _, vals = pend(reg, tmp_path)
    resp, job = click(reg, fs, ex, tmp_path, vals["confirm"], now=time.time() + B.PENDING_TTL + 5)
    assert job is None and ex.calls == [] and "过期" in resp["toast"]["content"]
    assert title(resp["card"]["data"]).startswith("已过期")


def test_cancel_voids(reg, tmp_path):
    # After cancel, a text "做" can still execute it -> red
    fs, ex, _, vals = pend(reg, tmp_path)
    resp, job = click(reg, fs, ex, tmp_path, vals["cancel"])
    assert job is None and title(resp["card"]["data"]) == "已取消"
    run(ev("做", mid="om_9"), reg, FakeLlm({"content": "没有待办"}), ex=ex, fs=fs, tmp=tmp_path)
    assert ex.calls == []


def test_text_confirm_still_works_and_updates_card(reg, tmp_path):
    # Text "做" not working / card not synced / button can execute again afterwards -> red
    fs, ex, _, vals = pend(reg, tmp_path)
    tag, *_ = run(ev("做", mid="om_2"), reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    assert tag == "confirmed" and len(ex.calls) == 1
    assert title(fs.updates[-1][1]).startswith("✅")
    _, job = click(reg, fs, ex, tmp_path, vals["confirm"])               # Card buttons are disabled by now
    assert job is None and len(ex.calls) == 1


def test_result_status_failed_and_unknown(reg, tmp_path):
    # Overall status does not distinguish failed vs unknown -> red
    class StatusEx(FakeEx):
        status = "failed"

        def execute(self, cid, args, **kw):
            super().execute(cid, args, **kw)
            return Outcome(self.status, cid, "boom")
    for st, head in (("failed", "❌"), ("unknown", "⚠️")):
        d = tmp_path / st
        d.mkdir()
        fs, ex, _, vals = pend(reg, d)
        bad = StatusEx(reg)
        bad.status = st
        _, job = click(reg, fs, bad, d, vals["confirm"])
        job()
        assert title(fs.updates[-1][1]).startswith(head)


def test_card_send_failure_falls_back_to_text(reg, tmp_path):
    # Card send failure does not fall back to text -> the owner never sees the pending action -> red
    class Boom(CardFs):
        def reply_card(self, *a, **k):
            raise RuntimeError("x")
    tag, fs, ex = run(ev("建个日程"), reg, FakeLlm(call("calendar__create_event", ARGS), {"content": "打算建"}), fs=Boom(), tmp=tmp_path)
    assert tag == "replied-pending" and "回复「做」" in fs.replies[0][1]


def test_idle_draft_buttons_route_to_idle_store_owner_only(reg, tmp_path):
    # Resale draft card buttons handled as pending cards / non-owner can approve -> red
    from gideon.idle.store import Conflict
    from gideon.idle.scrub import pickup_line

    class St:
        def __init__(self):
            self.got = []

        def get(self, iid):
            return {"id": iid, "rev": 2, "status": "drafted", "name": "Lamp",
                    "draft": {"title": "Lamp", "price_cad": 20, "pickup_en": pickup_line()}}

        def transition(self, iid, to, expect=(), expect_rev=None):
            self.got.append((iid, to, expect, expect_rev))
            return {**self.get(iid), "status": to}
    st = St()
    val = {"idle": "idle-0a1b2c3d", "act": "approve"}
    act = {"sender": ALEX, "union_id": "", "message_id": "om", "value": val}
    resp, job = B.handle_card_action(act, fs=CardFs(), reg=reg, executor=FakeEx(reg), state=tmp_path, idle_store=st)
    assert job is None and resp["toast"]["type"] == "success" and resp["card"]["data"]["header"]["title"]["content"].startswith("✅")
    assert st.got == [("idle-0a1b2c3d", "approved", "drafted", 2)]
    resp, _ = B.handle_card_action({**act, "sender": "ou_stranger"}, fs=CardFs(), reg=reg, executor=FakeEx(reg), state=tmp_path, idle_store=st)
    assert resp["toast"]["type"] == "error" and len(st.got) == 1
    assert Conflict  # Repeated clicks are prevented by the store's expect (covered in tests/test_idle.py)


def test_idle_revise_reply_routes_before_model_and_only_for_alex(reg, tmp_path):
    # Red: the owner's "改一下" ("tweak it") feedback goes to the general model / a reply in an unrelated thread is treated as a revision / route not wired into _handle
    import gideon.idle.revise as RV

    seen = []
    orig = RV.handle_reply
    RV.handle_reply = lambda store, e, **kw: (seen.append((e["text"], kw["is_owner"])) or "已按意见改好(idle-x)")
    try:
        llm = FakeLlm()
        tag, fs, _ = None, None, None
        fs = CardFs()
        tag = B.handle_event({**ev("价格改成 35"), "root_id": "om_card"}, fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm,
                             state=tmp_path, idle_store=object())
    finally:
        RV.handle_reply = orig
    assert tag == "idle-revise" and seen == [("价格改成 35", True)] and llm.seen == []
