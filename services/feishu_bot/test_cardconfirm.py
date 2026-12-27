# -*- coding: utf-8 -*-
"""Pending-confirmation card buttons: confirm executes once, double-clicks execute once, non-owner is rejected, expiry disables, cancel voids, text "做" ("do") works too. Chat inputs / reply checks are Chinese by design."""
from __future__ import annotations

import sys
import time

import pytest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B  # noqa: E402
from feishu_bot import cardconfirm as CC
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


def test_unheld_confirmation_instruction_retries_before_sending(reg, tmp_path):
    # Red if: the model only says "reply 做" and it is sent as is, without holding the user's latest request as a confirmable action.
    llm = FakeLlm({"content": "你点头我就建日历，回我一声做。"}, call("calendar__create_event", ARGS),
                  {"content": "请回复「做」执行。"})
    tag, fs, ex = run(ev("帮我建日历"), reg, llm, fs=CardFs(), tmp=tmp_path)
    assert tag == "replied-pending" and fs.replies == [] and ex.calls == []
    assert len(fs.cards) == 1 and "回复「做」" not in str(fs.cards[0][1])


def test_claimed_card_recovers_without_waiting_for_another_click(reg, tmp_path):
    # Red if: a restart between claim and execution loses the confirmed write.
    fs, ex, _, vals = pend(reg, tmp_path)
    assert click(reg, fs, ex, tmp_path, vals["confirm"])[1] is not None
    assert ex.calls == []
    assert B.recover_executions(tmp_path, fs=fs, reg=reg, executor=ex) == 1
    assert [c[:2] for c in ex.calls] == [("calendar.create_event", ARGS)]
    assert fs.replies == [] and title(fs.updates[-1][1]).startswith("✅")
    assert click(reg, fs, ex, tmp_path, vals["confirm"])[1] is None
    assert B.recover_executions(tmp_path, fs=fs, reg=reg, executor=ex) == 0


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
    # Remove the expiry check -> clicking after 24 hours still executes -> red; message not saying "not tapped for over 24 hours" (vague "expired") -> red
    fs, ex, _, vals = pend(reg, tmp_path)
    resp, job = click(reg, fs, ex, tmp_path, vals["confirm"], now=time.time() + CC.CARD_TTL + 5)
    assert job is None and ex.calls == [] and "超过 24 小时没点" in resp["toast"]["content"]
    assert title(resp["card"]["data"]).startswith("已过期")
    (tmp_path / "b").mkdir()
    assert "24 小时内可点" in str(pend(reg, tmp_path / "b")[2])              # the expiry written on the card comes from the same criterion


@pytest.mark.parametrize("turn", ["legacy", "model-down"])
def test_card_click_still_works_after_text_window(reg, tmp_path, monkeypatch, turn):
    # cards awaiting a tap expire only after 1 day. Red if: the button still expires after 30 minutes; or a typed message after 31 minutes drops the pending confirm (button dies with it)
    # two paths: the old one (no action choosing) / the owner's action-choosing turn (degraded when the model is unavailable) each read the pending confirm; deleting it in either is red
    fs, ex, _, vals = pend(reg, tmp_path)
    if turn == "model-down":
        from gideon.agents.runner import AgentResult
        monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=False))
    later = time.time() + B.PENDING_TTL + 60
    B.handle_event(ev("做", mid="om_late"), fs=fs, reg=reg, executor=ex, llm_factory=lambda: FakeLlm({"content": "嗯"}),
                   state=tmp_path, now=lambda: later)
    assert ex.calls == []                                                   # a typed 「做」 is still accepted for 30 minutes only
    resp, job = click(reg, fs, ex, tmp_path, vals["confirm"], now=later + 60)
    assert job is not None, resp
    job()
    assert len(ex.calls) == 1


def test_typed_cancel_after_text_window_still_voids_live_card(reg, tmp_path):
    # Red if: a "取消" replied after 31 minutes doesn't void it (and doesn't say so) while the card's ✅ can still run what they wanted stopped
    fs, ex, _, vals = pend(reg, tmp_path)
    later = time.time() + B.PENDING_TTL + 60
    tag = B.handle_event(ev("取消", mid="om_late"), fs=fs, reg=reg, executor=ex, llm_factory=lambda: FakeLlm({"content": "嗯"}),
                         state=tmp_path, now=lambda: later)
    assert tag == "pending-cancelled" and "已取消" in fs.replies[-1][1]
    resp, job = click(reg, fs, ex, tmp_path, vals["confirm"], now=later + 60)
    assert job is None and ex.calls == [] and "处理过" in resp["toast"]["content"]
    assert fs.updates and title(fs.updates[-1][1]) == "已取消"


@pytest.mark.parametrize("case", ["aimed-elsewhere", "gap-in-topic", "already-clicked"])
def test_typed_cancel_after_text_window_only_when_aimed_at_this_card(reg, tmp_path, monkeypatch, case):
    # Red if: a "取消" replying to another message / while the thread also has a gap proposal awaiting them voids the old confirm card;
    # or an already tapped one (recorded in cards_done) gets changed to "cancelled, not executed"
    fs, ex, _, vals = pend(reg, tmp_path)
    later = time.time() + B.PENDING_TTL + 60
    kw = {}
    if case == "aimed-elsewhere":
        kw = {"parent_id": "om_other_msg"}
    elif case == "gap-in-topic":
        monkeypatch.setattr(B.gaps, "find_by_proposal", lambda *a: {"status": "proposed", "id": "g1"})
    else:
        CC.mark_done(tmp_path, vals["confirm"]["pid"], "claimed")
    tag = B.handle_event(ev("取消", mid="om_late", **kw), fs=fs, reg=reg, executor=ex,
                         llm_factory=lambda: FakeLlm({"content": "嗯"}), state=tmp_path, now=lambda: later)
    assert tag != "pending-cancelled" and not [u for u in fs.updates if title(u[1]) == "已取消"]
    if case != "already-clicked":
        resp, job = click(reg, fs, ex, tmp_path, vals["confirm"], now=later + 60)
        assert job is not None, resp


def test_superseded_or_gone_card_says_why(reg, tmp_path):
    # Red if: replaced by a newer card / no longer there both get the vague "expired or replaced" (the reason must be stated)
    fs, ex, _, vals = pend(reg, tmp_path)
    resp, job = click(reg, fs, ex, tmp_path, {**vals["confirm"], "pid": "pc-old"})
    assert job is None and "更新的一张" in resp["toast"]["content"]
    resp, job = click(reg, fs, ex, tmp_path, {**vals["confirm"], "key": "另一个话题"})
    assert job is None and "已在对话里回过" in resp["toast"]["content"] and "24 小时" in resp["toast"]["content"]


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
    assert tag == "replied-pending" and "按钮卡这次没发出来" in fs.replies[0][1]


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


def test_caldiff_button_routes_to_owner_only_and_recovers(reg, tmp_path, monkeypatch):
    # Red if: the mail-calendar confirm card button (value.caldiff) is handled as a normal pending card / the system bot or a non-owner can tap /
    # recover_caldiff not wired (a restart while writing the calendar doesn't resume) / the in-flight marker is re-fetched as a Feishu message
    import contextlib
    from datetime import date
    from services.gmail_watch import caldiff as CD, caldiff_cards as CDC
    from feishu_bot import listener as L
    from gideon.adapters import flowgraph as FG
    from gideon.dev import deploy as D
    monkeypatch.setattr(D, "_inflight_dir", lambda name: tmp_path / "inflight" / name)
    cp = FG.memory_checkpointer()
    monkeypatch.setattr(CDC, "CHECKPOINTS", lambda flow: contextlib.nullcontext(cp))

    sent = []
    st, prop = CD.process(
        {"from_name": "Jamie", "from_addr": "teacher.jamie@example.org", "subject": "Winter break",
         "date": "Tue, 1 Dec 2026 23:15:32 -0700", "message_id": "<m-caldiff-1@x>"},
        {"text": "Winter break runs from Saturday, December 19th, to Friday, January 1st."},
        child_sender=True, today=date(2026, 12, 12), now_ts=1000.0,
        read_events=lambda s, d: [{"summary": "钢琴课", "start": "2026-12-26T17:15:00-07:00",
                                   "end": "2026-12-26T17:45:00-07:00", "uid": "u-p",
                                   "recurrence_id": "2026-12-27 00:15:00+00:00"}],
        extract=lambda _: {"has_schedule_change": True, "topic": "钢琴课", "summary": "取消 12-26",
                           "changes": [{"kind": "cancel_range", "series_id": "S1", "date_from": "2026-12-19",
                                        "date_to": "2027-01-01",
                                        "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "high"}],
                           "questions": []},
        send_card=lambda c, k: sent.append(c) or "om_cd1",
    )
    assert st == "sent"
    val = next(b["value"] for e in sent[0]["elements"] if e["tag"] == "action" for b in e["actions"] if b["value"]["choice"] == "confirm")

    # listener.claim_card lets caldiff through directly (not blocked on topic bursts)
    class BusyBurst:
        def when_idle(self, key, fn):
            return False, None
    assert L.claim_card({"value": val}, BusyBurst(), lambda: ({"ok": 1}, None)) == ({"ok": 1}, None)

    fs, ex = CardFs(), FakeEx(reg)
    # non-Alex rejected; the system bot ignores a caldiff value
    r_stranger, j_stranger = B.handle_card_action(
        {"sender": "ou_stranger", "union_id": "", "message_id": "om_cd1", "value": val},
        fs=fs, reg=reg, executor=ex, state=tmp_path, now=lambda: 1100.0)
    assert j_stranger is None and r_stranger["toast"]["type"] == "error" and ex.calls == []

    # Alex taps -> toast only (no card) + job; the process is killed after claiming in the job (before writing the calendar)
    r_ok, j_ok = B.handle_card_action(
        {"sender": ALEX, "union_id": "", "message_id": "om_cd1", "value": val},
        fs=fs, reg=reg, executor=lambda: (_ for _ in ()).throw(SystemExit("killed")), state=tmp_path, now=lambda: 1100.0)
    assert j_ok is not None and "card" not in r_ok and "正在写入" in r_ok["toast"]["content"]
    with pytest.raises(SystemExit):
        j_ok()
    assert ex.calls == []
    # recover_caldiff at startup resumes: writes once as Alex's Elsa identity and updates the result card; recovering again doesn't rewrite
    n = B.recover_caldiff(tmp_path, fs=fs, reg=reg, executor=ex, bot_id="elsa", today_fn=lambda: date(2026, 12, 12))
    writes = [c for c in ex.calls if c[0] != "calendar.events"]
    assert n == 1 and len(writes) == 1 and writes[0][0] == "calendar.cancel_occurrence" and writes[0][4] == prop["actions"][0]["rid"]
    assert fs.updates[-1][0] == "om_cd1" and fs.updates[-1][1]["header"]["title"]["content"].startswith("✅")
    assert B.recover_caldiff(tmp_path, fs=fs, reg=reg, executor=ex, bot_id="elsa") == 0
    assert B.recover_caldiff(tmp_path, fs=fs, reg=reg, executor=ex, bot_id="system") == 0

    # _caldiff_inflight yields a heartbeat callback to refresh mtime per item of a multi-operation
    with B._caldiff_inflight("mcd-hb", "elsa") as hb:
        assert callable(hb)
        hb()

    # the caldiff in-flight marker (kind=caldiff) is not fetched by replay_orphans as a Feishu message id
    import json as _json
    m = D.mark_inflight("feishu-bot", "caldiff-mcd-x", bot="elsa", kind="caldiff")
    dead = m.with_name("999999-caldiff-mcd-x")
    data = _json.loads(m.read_text("utf-8"))
    data["pid"] = 999999
    dead.write_text(_json.dumps(data), "utf-8")
    m.unlink()
    got_raw = []
    class RawFs(CardFs):
        def get_message_raw(self, mid):
            got_raw.append(mid)
            return None
    assert L.replay_orphans("elsa", RawFs(), lambda e: None) == 0
    assert got_raw == [] and not dead.exists()


