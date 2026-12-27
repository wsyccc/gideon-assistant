# -*- coding: utf-8 -*-
"""Mail schedule confirm card = a decidegraph decision thread. Ported case by case from the old file state machine's tests, asserting the same behaviour:
send rejected / unknown / idempotent, Alex only, double taps write once, result card with read-back, ignore / acknowledge, expiry, pre-write check (moved / renamed / past / stand-in occurrence / already added),
executor not built, crash mid calendar write resumed on startup (receipts replayed first), old cards void, immediate card-update retry + background fill."""
from __future__ import annotations

import contextlib
from datetime import date
from types import SimpleNamespace

import pytest

from gideon.adapters import flowgraph as FG
from gideon.connectors.feishu import FeishuError
from gideon.core.executor import Outcome
from services.gmail_watch import caldiff as CD
from services.gmail_watch import caldiff_cards as CC
from services.gmail_watch.test_caldiff import JAMIE_BODY, JAMIE_HEADER, PIANO_UID, FakeEx, _piano_ev, _reader

TODAY = date(2026, 12, 12)
CANCEL_EXTRACT = {
    "has_schedule_change": True, "topic": "钢琴课", "summary": "取消 12-26",
    "changes": [{"kind": "cancel_range", "series_id": "S1", "date_from": "2026-12-19", "date_to": "2027-01-01",
                 "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "high"}],
    "questions": [],
}


@pytest.fixture(autouse=True)
def cp(monkeypatch):
    c = FG.memory_checkpointer()
    monkeypatch.setattr(CC, "CHECKPOINTS", lambda flow: contextlib.nullcontext(c))
    return c


def make(*, now_ts=1000.0, ttl=None, extract=None, events=None, mid="om_card1", h=None):
    """Run the graph for real to send a card (in-memory checkpoint + fake Feishu) -> (proposals, card)."""
    cards = []
    read_ev, _ = _reader(events if events is not None else [_piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00")])
    st, prop = CD.process(h or JAMIE_HEADER, JAMIE_BODY, child_sender=True, today=TODAY, now_ts=now_ts,
                          conf={"schedule_diff": {"ttl_days": ttl}} if ttl else None,
                          read_events=read_ev, extract=lambda _: extract or CANCEL_EXTRACT,
                          send_card=lambda c, k: (cards.append(c) or mid))
    assert st == "sent"
    return prop, cards[-1]


def btn(card, choice):
    return dict(next(b["value"] for e in card["elements"] if e["tag"] == "action" for b in e["actions"]
                     if b["value"]["choice"] == choice))


def hooks(ex, *, now=1100.0, today=TODAY, patched=None, patcher=None, late=None):
    patched = patched if patched is not None else []
    return CC.CardHooks(patcher=patcher or (lambda m, c: patched.append((m, c)) or True), executor=ex, kind="feishu",
                        pid="ou_w", now_fn=lambda: now, today_fn=lambda: today, patch_delays=(0.0,), sleep=lambda _: None,
                        late_patch=late or (lambda *a: None))


def click(value, ex, *, owner=True, mid="om_card1", **kw):
    return CC.handle_action(value, is_owner=owner, message_id=mid, hooks=hooks(ex, **kw))


def values(ask):
    with CC.checkpoints() as c:
        from gideon import decidegraph as DG
        return DG.peek(CC.build(CC.CardHooks(), c), CC.FLOW, ask)[1]


def writes(ex):
    return [c for c in ex.calls if c[0] != "calendar.events"]


# ---------------------------------------------------------------- sending: rejected / unknown / idempotent

def test_send_error_api_vs_unknown_and_idempotency():
    # Red if: explicit API rejection (api=True) doesn't return retry or leaves the thread counted as sent; network error (api=False) rerun re-sends; an already sent one is re-sent on rerun
    read_ev, _ = _reader([_piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00")])
    ext_calls, sent = [], []

    def fake_extract(_):
        ext_calls.append(1)
        return CANCEL_EXTRACT

    def run(send):
        return CD.process(JAMIE_HEADER, JAMIE_BODY, child_sender=True, today=TODAY, read_events=read_ev,
                          extract=fake_extract, send_card=send)[0]
    api_err = FeishuError("rejected")
    api_err.api = True
    assert run(lambda c, k: (_ for _ in ()).throw(api_err)) == "retry"
    assert CC.existing(CD.proposal_id(JAMIE_HEADER["message_id"])) == "none"     # thread deleted, restarts next round
    assert run(lambda c, k: (sent.append(k) or "om_ok")) == "sent" and len(sent) == 1 and len(ext_calls) == 2
    assert run(lambda c, k: (sent.append(k) or "om_dup")) == "sent" and len(sent) == 1 and len(ext_calls) == 2   # already sent: lookup stops it

    h2 = {**JAMIE_HEADER, "message_id": "<net@x>"}
    net_err = FeishuError("timeout")
    net_err.api = False
    st_u, _ = CD.process(h2, JAMIE_BODY, child_sender=True, today=TODAY, read_events=read_ev, extract=fake_extract,
                         send_card=lambda c, k: (_ for _ in ()).throw(net_err))
    sent2 = []
    st_u2, _ = CD.process(h2, JAMIE_BODY, child_sender=True, today=TODAY, read_events=read_ev, extract=fake_extract,
                          send_card=lambda c, k: (sent2.append(k) or "om_bad"))
    assert st_u == "unknown" and st_u2 == "unknown" and sent2 == []


def test_card_buttons_come_from_choices_and_questions_only_card_has_ack():
    # Red if: button values carry no thread / round / version (old cards can't be voided); a questions-only card offers "确认写入"
    prop, card = make()
    v = btn(card, "confirm")
    assert v["caldiff"] == prop["id"] and v["thread"] == f"caldiff:{prop['id']}" and v["wait"] == 1 and v["ver"]
    labels = [b["text"]["content"] for e in card["elements"] if e["tag"] == "action" for b in e["actions"]]
    assert labels == [CC.CHOICES[0].label, CC.CHOICES[1].label]
    q_only = {**CANCEL_EXTRACT, "changes": [], "questions": ["1 月 9 日那节课是不是取消?"], "has_schedule_change": True}
    _, qcard = make(extract=q_only, h={**JAMIE_HEADER, "message_id": "<q@x>"})
    assert [b["value"]["choice"] for e in qcard["elements"] if e["tag"] == "action" for b in e["actions"]] == ["ack"]


# ---------------------------------------------------------------- tap: Alex only / double tap / read-back

def test_button_confirm_owner_only_idempotent_and_readback():
    # Red if: non-Alex can confirm / double tap runs twice / card not replaced by a button-less result card after execution / tapping after done writes again
    prop, card = make()
    v, ex, patched = btn(card, "confirm"), FakeEx("succeeded"), []
    r_bad, j_bad = click(v, ex, owner=False)
    assert j_bad is None and r_bad["toast"]["type"] == "error" and ex.calls == []
    r1, j1 = click(v, ex, patched=patched)
    r2, j2 = click(v, ex, patched=patched)                      # tap again before job has run
    assert "card" not in r1 and "正在写入" in r1["toast"]["content"] and j1 is not None and j2 is not None
    j1()
    j2()                                                         # second claim: interrupt already consumed -> ran=False, ⛔ no second write
    (w,) = writes(ex)
    assert w[0] == "calendar.cancel_occurrence" and w[1] == {"uid": PIANO_UID, "occurrence": "2026-12-26T17:15:00-07:00"}
    assert w[4] == prop["actions"][0]["rid"]
    assert patched[0][1]["header"]["title"]["content"].startswith("⏳")
    assert patched[-1][0] == "om_card1" and patched[-1][1]["header"]["title"]["content"].startswith("✅")
    assert not any(e["tag"] == "action" for e in patched[-1][1]["elements"])
    r3, j3 = click(v, ex)
    assert j3 is None and "已经处理过" in r3["toast"]["content"] and len(writes(ex)) == 1


def test_button_cancel_ack_expired_and_legacy():
    # Red if: can confirm after ignore / writes after expiry / "知道了" writes the calendar / an old-version card (no wait) still executes
    prop, card = make()
    ex, patched = FakeEx(), []
    _, j = click(btn(card, "cancel"), ex, patched=patched)
    j()
    assert patched[-1][1]["header"]["title"]["content"].startswith("已忽略") and ex.calls == []
    r2, j2 = click(btn(card, "confirm"), ex)
    assert j2 is None and ex.calls == [] and "已经处理过" in r2["toast"]["content"]

    prop_e, card_e = make(h={**JAMIE_HEADER, "message_id": "<exp@x>"})
    ex_e, pe = FakeEx(), []
    _, je = click(btn(card_e, "confirm"), ex_e, now=1000.0 + 8 * 86400, patched=pe)
    je()
    assert ex_e.calls == [] and pe[-1][1]["header"]["title"]["content"].startswith("已过期")

    q_only = {**CANCEL_EXTRACT, "changes": [], "questions": ["1 月 9 日那节课是不是取消?"]}
    _, qcard = make(extract=q_only, h={**JAMIE_HEADER, "message_id": "<ack@x>"})
    ex_q, pq = FakeEx(), []
    _, jq = click(btn(qcard, "ack"), ex_q, patched=pq)
    jq()
    assert ex_q.calls == [] and pq[-1][1]["header"]["title"]["content"].startswith("已忽略")

    r_l, j_l = click({"caldiff": prop["id"], "act": "confirm", "n": "abc"}, FakeEx())
    assert j_l is None and "旧版" in r_l["toast"]["content"]


def test_card_binding_wrong_message_or_version_not_executed():
    # Red if: another card (message_id mismatch) or an old round / version button can trigger execution
    prop, card = make()
    ex = FakeEx()
    r_mid, j_mid = click(btn(card, "confirm"), ex, mid="om_other")
    assert j_mid is None and "旧卡片" in r_mid["toast"]["content"]
    r_v, j_v = click({**btn(card, "confirm"), "ver": "stale"}, ex)
    assert j_v is None and ex.calls == [] and values(prop["id"])["state"] == "pending"


# ---------------------------------------------------------------- pre-write check

class CalEx:
    """calendar.events returns the given calendar; write capabilities are recorded."""

    def __init__(self, events, *, store=None):
        self.events, self.writes, self.chk = events, [], []
        if store is not None:
            self.store = store

    def execute(self, cap, params, *, request_id, **kw):
        if cap == "calendar.events":
            self.chk.append(request_id)
            return Outcome("succeeded", cap, "", receipt=SimpleNamespace(result={"events": list(self.events)}))
        self.writes.append((cap, params, request_id))
        return Outcome("succeeded", cap, "ok")


@pytest.mark.parametrize("live", [
    {"start": "2026-12-27T10:00:00-07:00"},              # already moved by hand
    {"summary": "改名后的私教课"},                         # already renamed
    {"end": "2026-12-26T18:30:00-07:00"},                 # end time changed
    {"recurrence_id": "2026-12-20 00:15:00+00:00"},       # another occurrence of the series (rid=12-19) moved to 12-26 17:15 posing as it
])
def test_preflight_refuses_when_calendar_changed(live):
    # Red if: the calendar was changed by hand before confirm (moved / renamed / re-timed / stand-in) and confirm still overwrites
    prop, card = make()
    ex = CalEx([{**_piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00"), **live}])
    patched = []
    _, j = click(btn(card, "confirm"), ex, patched=patched)
    j()
    assert ex.writes == [] and len(ex.chk) == 1
    assert patched[-1][1]["header"]["title"]["content"].startswith("❌")
    assert values(prop["id"])["state"] == "done"                 # per-action failure = final state (as before), ⛔ no endless re-tap


def test_preflight_past_target_and_existing_add():
    # Red if: writes although the target day passed / a past moved occurrence passes by its original date / add duplicates an event already added by hand
    prop, card = make(ttl=30)
    ex = FakeEx()
    _, j = click(btn(card, "confirm"), ex, today=date(2026, 12, 28), now=1000.0 + 16 * 86400)
    j()
    assert ex.calls == [] and CC.outcome(values(prop["id"]))[0] == "failed"
    moved_future = {"op": "cancel", "cap": "calendar.cancel_occurrence",
                    "params": {"uid": PIANO_UID, "occurrence": "2026-12-10T17:15:00-07:00"},
                    "expected_start": "2026-12-20T17:15:00-07:00", "rid": "r-mf", "label": "x"}
    assert CD._action_target_date(moved_future) == date(2026, 12, 20)
    moved_past = {**moved_future, "params": {"uid": PIANO_UID, "occurrence": "2026-12-26T17:15:00-07:00"},
                  "expected_start": "2026-12-10T17:15:00-07:00"}
    assert CD._preflight_check(moved_past, FakeEx(), kind="feishu", pid="ou_w", today=date(2026, 12, 13)) is not None
    add_act = {"op": "add", "cap": "calendar.create_event", "rid": "r-add1", "label": "新增音乐会",
               "params": {"title": "钢琴冬季音乐会", "date": "2026-12-20", "start": "15:45", "force_new": True}}
    pre = CD._preflight_check(add_act, CalEx([{"summary": "钢琴冬季音乐会", "start": "2026-12-20T15:45:00-07:00",
                                                 "end": "2026-12-20T16:45:00-07:00", "uid": "u-man"}]),
                              kind="feishu", pid="ou_w", today=TODAY)
    assert pre is not None and "避免重复" in pre[1]


def test_executor_init_failure_is_retryable_not_stuck():
    # Red if: executor not built hangs / counts as written; after returning to pending the new-round button can't be tapped
    prop, card = make()
    patched = []
    _, j = click(btn(card, "confirm"), lambda: (_ for _ in ()).throw(RuntimeError("db locked")), patched=patched)
    j()
    v = values(prop["id"])
    assert v["state"] == "pending" and v["wait"] == 2 and "执行器初始化失败" in v["note"]
    assert len(patched) == 1                                    # executor not built -> ⛔ don't first switch to the button-less "正在写入" card
    new_card = patched[-1][1]
    ex = FakeEx()
    _, j2 = click(btn(new_card, "confirm"), ex)
    j2()
    assert len(writes(ex)) == 1 and values(prop["id"])["state"] == "done"


# ---------------------------------------------------------------- crash mid calendar write: resume on startup

def test_crash_mid_execute_recover_replays_receipt_first():
    # Red if: crash in executing not resumed / resume runs the pre-write check and fails a receipted change / resuming twice writes twice / an untapped card gets resumed
    prop, card = make()
    _, j = click(btn(card, "confirm"), lambda: (_ for _ in ()).throw(SystemExit("process killed")))
    with pytest.raises(SystemExit):
        j()
    make(h={**JAMIE_HEADER, "message_id": "<idle@x>"})        # another card nobody tapped: ⛔ not resumed
    rid = prop["actions"][0]["rid"]
    ex = CalEx([], store=SimpleNamespace(get=lambda r: SimpleNamespace(status="succeeded") if r == rid else None))
    tries = []
    h = hooks(ex, patcher=lambda m, c: (tries.append(c["header"]["title"]["content"]) or len(tries) >= 4))
    h.patch_delays = (0.0, 0.0, 0.0)
    assert CC.recover(h) == 1
    assert ex.chk == [] and [w[2] for w in ex.writes] == [rid]   # receipt exists -> no calendar re-check, replay with the original rid
    assert values(prop["id"])["state"] == "done" and tries[-1].startswith("✅")
    assert CC.recover(h) == 0 and len(ex.writes) == 1


def test_recover_checks_today_live_so_past_actions_not_written():
    # Red if: restart resume doesn't re-check against today and writes a past event
    prop, card = make()
    _, j = click(btn(card, "confirm"), lambda: (_ for _ in ()).throw(SystemExit("process killed")))
    with pytest.raises(SystemExit):
        j()
    ex = FakeEx()
    assert CC.recover(hooks(ex, today=date(2027, 2, 1))) == 1
    assert writes(ex) == [] and CC.outcome(values(prop["id"]))[0] == "failed"


def test_unknown_write_shows_do_not_click_and_result_patch_falls_back_to_background():
    # Red if: unknown executor result marked success / failed immediate card retry not handed to the background
    prop, card = make()
    late = []
    _, j = click(btn(card, "confirm"), FakeEx("unknown", "readback timeout"),
                 patcher=lambda m, c: not c["header"]["title"]["content"].startswith("⚠️"), late=lambda p, m, c: late.append(m))
    j()
    assert CC.outcome(values(prop["id"]))[0] == "unknown" and late == ["om_card1"]
    assert CC._late_patch(lambda m, c: True, "om_card1", {}, delays=(0.0,), sleep=lambda _: None) is True


def test_again_card_patch_failure_stays_on_old_round_without_background_patch():
    # Red if: next round's button card update failure also handed to background -> the background card's new-round buttons don't match the thread (tap says "已处理过") and covers the old ones
    prop, card = make()
    late = []
    _, j = click(btn(card, "confirm"), lambda: (_ for _ in ()).throw(RuntimeError("db locked")),
                 patcher=lambda m, c: False, late=lambda p, m, c: late.append(m))
    j()
    assert values(prop["id"])["wait"] == 1 and late == []
    ex = FakeEx()
    _, j2 = click(btn(card, "confirm"), ex)                     # the button on the old card still works
    j2()
    assert len(writes(ex)) == 1 and values(prop["id"])["state"] == "done"


def test_start_does_not_resume_thread_stuck_in_send():
    # Red if: process died mid-send (thread stopped at send) and the next round's start resume sends the card again
    read_ev, _ = _reader([_piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00")])
    kw = dict(child_sender=True, today=TODAY, read_events=read_ev, extract=lambda _: CANCEL_EXTRACT)
    with pytest.raises(SystemExit):
        CD.process(JAMIE_HEADER, JAMIE_BODY, send_card=lambda c, k: (_ for _ in ()).throw(SystemExit("killed")), **kw)
    pid = CD.proposal_id(JAMIE_HEADER["message_id"])
    sent = []
    r = CC.start(CC.CardHooks(sender=lambda c, k: sent.append(k) or "om_x"), {**CANCEL_EXTRACT, "id": pid, "actions": [], "questions": []})
    assert sent == [] and r["state"] == "sending" and r["sent"] == "unknown" and CC.existing(pid) == "unknown"


# ---------------------------------------------------------------- confirmed write records own_cal

def test_confirmed_writes_go_to_own_cal_and_later_caldiff_treats_them_as_ours():
    # Red if: written card not recorded as own_cal in the ledger (later diffs see one lesson fewer on 12-26 as an external change and ask again);
    # replaying records twice; unknown / failed also recorded as "ours"; a ledger failure fails the write; the entry graph passing own still reads the ledger
    from gideon.msgentry import ledger as L
    from services.gmail_watch import caldiff_flow as CF
    prop, card = make()
    lg, ex, patched = L.memory_ledger(now=2000.0), FakeEx("succeeded"), []
    hk = hooks(ex, patched=patched)
    hk.own_ledger = lg
    _, j = CC.handle_action(btn(card, "confirm"), is_owner=True, message_id="om_card1", hooks=hk)
    j()
    with lg() as g:
        (own,) = g.own()
    a = prop["actions"][0]
    assert own["rid"] == a["rid"] and own["op"] == "cancel" and own["day"] == "2026-12-26" and own["by"] == "caldiff"
    assert own["start"].startswith("2026-12-26T17:15") and own["uid"] == PIANO_UID and JAMIE_HEADER["subject"][:20] in own["source"]
    assert CC.record_own(prop, [{"rid": a["rid"], "status": "succeeded"}], lg) == 1   # crash recovery replays the same one
    with lg() as g:
        assert len(g.own()) == 1

    for st in ("unknown", "failed"):                              # ⛔ unwritten ones are not recorded
        p2, c2 = make(h={**JAMIE_HEADER, "message_id": f"<{st}@x>"})
        lg2, hk2 = L.memory_ledger(now=2000.0), hooks(FakeEx(st))
        hk2.own_ledger = lg2
        _, j2 = CC.handle_action(btn(c2, "confirm"), is_owner=True, message_id="om_card1", hooks=hk2)
        j2()
        with lg2() as g:
            assert g.own() == []

    def busy():
        raise L.LedgerBusy("lock busy")
    p3, c3 = make(h={**JAMIE_HEADER, "message_id": "<busy@x>"})
    pb = []
    hk3 = hooks(FakeEx("succeeded"), patched=pb)
    hk3.own_ledger = busy
    _, j3 = CC.handle_action(btn(c3, "confirm"), is_owner=True, message_id="om_card1", hooks=hk3)
    j3()
    assert pb[-1][1]["header"]["title"]["content"].startswith("✅")   # ledger failure doesn't block the result

    # a later mail (not via the entry graph, no known): the diff reads the ledger and tells the model "Gideon 取消了" the 12-26 lesson
    prompts, reads = [], []
    read_ev, _ = _reader([_piano_ev("2026-12-19", "2026-12-20 00:15:00+00:00")])
    no_change = {**CANCEL_EXTRACT, "has_schedule_change": False, "changes": []}
    deps = CF.Deps(read_events=read_ev, extract=lambda p: prompts.append(p) or no_change, start_card=lambda p: {},
                   own=lambda: reads.append(1) or [own])
    h2 = {**JAMIE_HEADER, "message_id": "<later@x>", "subject": "Piano lesson next week"}
    assert CF.run(h2, JAMIE_BODY, deps, today=TODAY, child_sender=True)[0] == "skip"
    assert "Gideon 取消了" in prompts[0] and "12-26" in prompts[0].split("Gideon 自己最近")[1]
    CF.run({**h2, "message_id": "<later2@x>"}, JAMIE_BODY, deps, today=TODAY, child_sender=True, known={"own": [own]})
    assert len(reads) == 2 and prompts[1].count("Gideon 取消了") == 1   # from the entry graph (maybe last round's snapshot) ∪ read now; one entry listed once
    CF.run({**h2, "message_id": "<later3@x>"}, JAMIE_BODY, deps, today=TODAY, child_sender=True, known={"own": []})
    assert "Gideon 取消了" in prompts[2]                              # rerun with an old empty snapshot: what the card wrote later is still recognised


def test_own_rows_move_keeps_new_day_and_all_day_add_has_no_time(monkeypatch):
    # Red if: a move records only the original day (after it passes, the new-day lesson looks externally added and is asked again); an all-day add recorded as a timed 00:00 event;
    # the default ledger lock waits 30 s and stalls the result card
    prop = {"subject": "Lesson change", "actions": [
        {"op": "move", "cap": "calendar.update_event", "rid": "m1", "label": "改时间: 12-13 → 12-20",
         "expected_start": "2026-12-13T17:15:00-07:00",
         "params": {"uid": "U1", "scope": "occurrence", "start": "2026-12-20T10:00:00-07:00"}},
        {"op": "add", "cap": "calendar.create_event", "rid": "a1", "label": "新增 12-24 全天「演出」",
         "params": {"title": "演出", "date": "2026-12-24", "start": "00:00", "all_day": True}},
        {"op": "add", "cap": "calendar.create_event", "rid": "a2", "label": "新增 12-27 10:00「补课」",
         "params": {"title": "补课", "date": "2026-12-27", "start": "10:00"}}]}
    rows = {r["rid"]: r for r in CC.own_rows(prop, [{"rid": x, "status": "succeeded"} for x in ("m1", "a1", "a2")])}
    assert rows["m1"]["day"] == "2026-12-13" and rows["m1"]["new_day"] == "2026-12-20" and rows["m1"]["op"] == "move"
    assert rows["a1"]["day"] == "2026-12-24" and rows["a1"]["start"] == "" and "new_day" not in rows["a1"]
    assert rows["a2"]["start"] == "2026-12-27T10:00" and rows["a2"]["op"] == "create"
    text = CD.own_changes_text(list(rows.values()), date(2026, 12, 15))      # original 12-13 is past, moved-to 12-20 is not
    assert "改时间: 12-13 → 12-20" in text and "全天" in text and "12-13" in text.split("Gideon 改了时间")[0]
    assert "改到" in text.split("Gideon 改了时间")[1][:20]                # name both the original and the new day (only the new -> the missing lesson on the old day is asked about again)
    assert CD.own_changes_text([rows["m1"]], date(2026, 12, 21)) == ""

    from gideon.msgentry import ledger as L
    seen = {}
    real_open = L.open_ledger

    def spy(*a, **kw):
        seen.update(kw)
        return real_open(*a, **kw)
    monkeypatch.setattr(L, "open_ledger", spy)
    assert CC.record_own(prop, [{"rid": "m1", "status": "succeeded"}]) == 1
    assert seen.get("timeout_s") == CC.OWN_LOCK_S < L.LOCK_TIMEOUT_S
    with real_open() as g:
        assert [o["new_day"] for o in g.own()] == ["2026-12-20"]
