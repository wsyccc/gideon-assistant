# -*- coding: utf-8 -*-
"""Burst merging + edit requests + writing effort tier. Replays a teacher-reply thread. Chat inputs are Chinese by design."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

B = importlib.import_module("feishu_bot.bot")
BU = importlib.import_module("feishu_bot.burst")
_tb = importlib.import_module("feishu_bot.test_bot")
FakeEx, FakeFs, FakeLlm, ev, reg = _tb.FakeEx, _tb.FakeFs, _tb.FakeLlm, _tb.ev, _tb.reg
thinking = importlib.import_module("gideon.gateway.thinking")


class FakeTimer:
    """Manually fired timer (does not really wait 6 s)."""
    all: list = []

    def __init__(self, s, fn, args=()):
        self.fn, self.args, self.cancelled, self.daemon = fn, args, False, False
        FakeTimer.all.append(self)

    def start(self): ...
    def cancel(self): self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.fn(*self.args)


def mk():
    FakeTimer.all = []
    got = []
    return BU.Burst(lambda k, m: got.append(m), timer=FakeTimer), got


def test_burst_merges_into_one_request():
    # Remove "reset quiet window / merge" -> red: two separate requests, two replies
    b, got = mk()
    b.add("t", ev("不要说今晚发烧…", mid="m1"))
    b.add("t", ev("今早不是今晚", mid="m2"))
    for t in FakeTimer.all:
        t.fire()
    assert len(got) == 1
    m = got[0]
    assert m["merged_ids"] == ["m1", "m2"] and m["message_id"] == "m2"
    assert "今早不是今晚" in m["text"] and "不要说今晚发烧" in m["text"]


def test_new_message_during_generation_cancels_and_merges():
    # Remove in-flight voiding -> red: the old draft is still sent and the owner gets two versions
    b, got = mk()
    b.add("t", ev("a", mid="m1"))
    FakeTimer.all[-1].fire()
    first = got[0]
    assert not first["cancelled"]()
    b.add("t", ev("b", mid="m2"))
    assert first["cancelled"]()
    FakeTimer.all[-1].fire()
    assert got[1]["merged_ids"] == ["m1", "m2"]


def test_new_preview_reply_blocks_automatic_publish():
    # If only the old preview topic were locked, a hold on the new preview would not prevent freezing.
    b, got = mk()
    b.add("old-preview", ev("去掉第 1 张然后发吧", mid="m1"))
    FakeTimer.all[-1].fire()
    b.add("new-preview", ev("先别发", mid="m2", sender="another_user"))
    assert not got[0]["seal_preview"]("new-preview")
    assert got[0]["seal_preview"]("unrelated-preview")


def test_solo_flush_tracks_new_private_message_before_preview_commit():
    # A confirm word flushed early must still carry the DM arrival order; a hold request in another topic must not be missed.
    b, got = mk()
    b.add("old-preview", ev("去掉第 1 张然后发吧", mid="m1"))
    b.add("old-preview", ev("好", mid="m2"), solo=True)
    b.add("other-topic", ev("先别发", mid="m3"))
    assert not got[0]["seal_preview"]("new-preview")


def test_superseded_reply_not_sent_and_not_seen(reg, tmp_path):
    # say does not check superseded -> red: old draft sent
    cancelled = {"v": False}
    e = {**ev("好", mid="m1"), "merged_ids": ["m1"], "cancelled": lambda: cancelled["v"]}

    class Llm(FakeLlm):
        def chat(self, msgs, tools, **kw):
            cancelled["v"] = True
            return super().chat(msgs, tools, **kw)
    fs = FakeFs()
    tag = B.handle_event(e, fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: Llm({"content": "旧稿"}), state=tmp_path)
    assert tag == "superseded" and fs.replies == []
    assert not (tmp_path / "seen.json").exists() or "m1" not in (tmp_path / "seen.json").read_text()


def test_replay_teacher_reply_one_version(reg, tmp_path):
    # merged_ids not filtered -> red: burst messages appear twice in the context
    thread = [{"id": "m1", "from_bot": False, "text": "不要说今晚发烧"},
              {"id": "m2", "from_bot": False, "text": "今早不是今晚"}]
    merged = BU.merge_events([ev("不要说今晚发烧", mid="m1"), ev("今早不是今晚", mid="m2")])
    llm, fs = FakeLlm({"content": "稿:今早发烧\n改动:今晚→今早"}), FakeFs(thread=thread)
    tag = B.handle_event(merged, fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm, state=tmp_path)
    assert tag == "replied" and len(fs.replies) == 1
    prompt = str(llm.seen[0])
    assert "今早不是今晚" in prompt and "改稿规则" in prompt
    assert prompt.count("今早不是今晚") == 1
    seen = (tmp_path / "seen.json").read_text()
    assert "m1" in seen and "m2" in seen


def test_edit_hint_keeps_other_content():
    # Edit rules lose "keep the rest / one change line" -> red
    h = BU.edit_hint("不要说今早发烧")
    assert "只改" in h and "其余" in h and "改动" in h
    assert BU.edit_hint("现在几点") == ""


@pytest.mark.parametrize("t", ["帮我回老师的信", "把这段翻译成英文", "不要说今早发烧", "改成明天"])
def test_writing_is_medium_even_when_repeat(t):
    # Remove the is_writing branch -> repeated follow-ups push edits to xhigh, red
    assert thinking.decide(t)[0] == "medium"
    assert thinking.decide(t, escalate_why="repeat")[0] == "medium"


def test_pushback_still_xhigh_and_instant_medium():
    assert thinking.decide("你搞错了,改成明天", escalate_why="pushback")[0] == "xhigh"
    assert thinking.decide("现在几点")[0] == "medium"      # instant queries keep thinking on too


# ---- Confirm / cancel words are not buffered ----
L = importlib.import_module("feishu_bot.listener")
F = importlib.import_module("gideon.connectors.feishu")


def test_solo_flushes_pending_then_goes_alone_and_is_never_cancelled():
    # Burst without the solo branch (confirm words buffered as usual) -> red: "做" ("do") merged with a follow-up / voided by it
    b, got = mk()
    b.add("t", ev("a", mid="m1"))
    b.add("t", ev("做", mid="m2"), solo=True)
    assert [g["merged_ids"] for g in got] == [["m1"], ["m2"]] and got[1]["text"] == "做"
    assert all(t.cancelled for t in FakeTimer.all)          # The earlier batch's quiet timer was cancelled and will not flush again
    b.done("t", got[0])
    b.add("t", ev("顺便问下明天天气", mid="m3"))
    assert not got[1]["cancelled"]()
    FakeTimer.all[-1].fire()
    assert [g["merged_ids"] for g in got][-1] == ["m3"]


def test_solo_word_judges_confirm_and_cancel_only():
    # solo_word always False / cancel words not recognized -> red
    assert L.solo_word(ev("做!")) and L.solo_word(ev("取消")) and L.solo_word(ev("做", chat_type="group"))
    assert not L.solo_word(ev("做个日历")) and not L.solo_word(ev(""))


def _confirm_then_supplement(reg, tmp_path, **g):
    """Hold a write -> "做" + a follow-up within 6 s, routed into Burst the way the listener does, each flushed batch through handle_event."""
    args = {"title": "x", **_tb.FP.NORM}
    llm = FakeLlm(_tb.call("calendar__create_event", args), {"content": "好"})
    _, fs, ex = _tb.run(ev("建", **g), reg, llm, tmp=tmp_path)
    b, got = mk()
    for e in (ev("做", mid="om_2", **g), ev("对了地点在学校", mid="om_3", **{**g, "mention_ids": []})):
        b.add("t", e, solo=L.solo_word(e))
    for t in FakeTimer.all:
        t.fire()
    tags = [_tb.run(m, reg, FakeLlm({"content": "收到"}), ex=ex, fs=fs, tmp=tmp_path)[0] for m in got]
    return tags, ex


def test_p2p_confirm_then_quick_supplement_still_executes(reg, tmp_path):
    # DM: listener not routing by solo_word (both merged) -> red: the merged draft fails is_confirm and nothing executes
    tags, ex = _confirm_then_supplement(reg, tmp_path)
    assert tags[0] == "confirmed" and [c[0] for c in ex.calls].count("calendar.create_event") == 1 and len(tags) == 2


def test_group_at_elsa_confirm_then_quick_supplement_still_executes(reg, tmp_path):
    # Group "@Elsa 做" plus a follow-up within 6 s (without @): same as above -> red
    tags, ex = _confirm_then_supplement(reg, tmp_path, chat_type="group", mention_ids=[F.ELSA_OPEN_ID])
    assert tags[0] == "confirmed" and [c[0] for c in ex.calls].count("calendar.create_event") == 1 and len(tags) == 2


def test_solo_is_barrier_earlier_batches_cannot_be_cancelled_by_later_messages():
    # "a" buffered -> "做" -> "b" arrives before a is processed;
    # _solo does not take a's batch out of in-flight -> red: a is voided, reordered after b, and "做" runs before a's result
    b, got = mk()
    b.add("t", ev("a", mid="m1"))
    b.add("t", ev("做", mid="m2"), solo=True)
    b.add("t", ev("b", mid="m3"))
    assert not got[0]["cancelled"]() and not got[1]["cancelled"]()
    FakeTimer.all[-1].fire()
    assert [g["merged_ids"] for g in got] == [["m1"], ["m2"], ["m3"]]

    b2, got2 = mk()                                           # Confirm word arriving while in flight (submitted, not finished): finalized the same way
    b2.add("t", ev("a", mid="m1"))
    FakeTimer.all[-1].fire()
    b2.add("t", ev("做", mid="m2"), solo=True)
    b2.add("t", ev("b", mid="m3"))
    FakeTimer.all[-1].fire()
    assert not got2[0]["cancelled"]() and [g["merged_ids"] for g in got2] == [["m1"], ["m2"], ["m3"]]


def test_submit_happens_under_lock_so_barrier_order_holds():
    # _fire submitting outside the lock -> after the timer thread registers in-flight but before enqueue, the confirm thread can enqueue first and "做" runs ahead of the request it confirms;
    # moving the submit in _fire / _solo back outside the lock -> red
    seen = []
    b = BU.Burst(lambda k, m: seen.append(b._lock.locked()), timer=FakeTimer)
    FakeTimer.all = []
    b.add("t", ev("a", mid="m1"))
    FakeTimer.all[-1].fire()
    b.add("t", ev("x", mid="m2"))
    b.add("t", ev("做", mid="m3"), solo=True)
    assert seen == [True, True, True]


def test_solo_flushes_other_speakers_pending_in_same_thread_first():
    # In a group, A just added "改成周五" ("change to Friday", still buffering) and B @Elsa "做"; flushing only the speaker's own key -> red: "做" enqueued first, old action executed
    b, got = mk()
    b.add("root|ou_a", ev("改成周五", mid="m1"))
    b.add("other|ou_a", ev("别的话题", mid="m9"))
    b.add("root|ou_b", ev("做", mid="m2"), solo=True)
    assert [g["merged_ids"] for g in got] == [["m1"], ["m2"]]
    assert BU.scope("root|ou_a") == "root" and BU.scope("om_x") == "om_x"


def test_solo_orders_flushed_batches_by_latest_arrival():
    # A 1 -> B edits -> A edits again -> "做"; ordering by key insertion / by each batch's last message -> red: the earlier edit takes effect last
    b, got = mk()
    b.add("root|ou_a", ev("a1", mid="m1"))
    b.add("root|ou_b", ev("b 改", mid="m2"))
    b.add("root|ou_a", ev("a 再改", mid="m3"))
    b.add("root|ou_c", ev("做", mid="m4"), solo=True)
    assert [g["merged_ids"] for g in got] == [["m1"], ["m2"], ["m3"], ["m4"]]
    b, got = mk()                                  # Consecutive messages from the same speaker still merge into one run
    b.add("root|ou_a", ev("a1", mid="m1"))
    b.add("root|ou_a", ev("a2", mid="m2"))
    b.add("root|ou_b", ev("b", mid="m3"))
    b.add("root|ou_c", ev("做", mid="m4"), solo=True)
    assert [g["merged_ids"] for g in got] == [["m1", "m2"], ["m3"], ["m4"]]


def test_busy_until_every_submitted_batch_done():
    # busy ignores buffered messages / done does not decrement -> red (card confirmation relies on it to process just-arrived messages first)
    b, got = mk()
    assert not b.busy()
    b.add("t", ev("a", mid="m1"))
    assert b.busy()
    FakeTimer.all[-1].fire()
    assert b.busy()
    b.add("t", ev("做", mid="m2"), solo=True)
    for g in got:
        b.done("t", g)
    assert not b.busy()


def test_card_waits_while_messages_pending_except_kill_and_idle():
    # claim_card not checking busy / not letting one-click kill and idle cards through / not judging per topic -> red
    b, got = mk()
    b.add("root|ou_a", ev("改成周五", mid="m1"))
    claimed = []

    def claim():
        claimed.append(1)
        return {"ok": 1}, "job"
    resp, job = L.claim_card({"value": {"pid": "p1", "key": "root"}}, b, claim)
    assert job is None and resp["toast"]["content"] == L.CARD_WAIT_TOAST and claimed == []
    assert L.claim_card({"value": {"mcpgw": "kill", "key": "root"}}, b, claim)[1] == "job"
    assert L.claim_card({"value": {"idle": "x", "key": "root"}}, b, claim)[1] == "job"
    assert L.claim_card({"value": {"pid": "p2", "key": "other"}}, b, claim)[1] == "job"     # Another busy topic does not block


def test_claim_happens_under_burst_lock():
    # Check and claim not atomic -> red (lock not held while claiming, concurrent messages can slip in)
    b, _ = mk()
    seen = []

    def claim():
        seen.append(b._lock.locked())
        return None, None
    L.claim_card({"value": {"pid": "p", "key": "root"}}, b, claim)
    assert seen == [True]


def test_listener_card_callback_and_replay_go_through_burst():
    # The callback closure cannot run alone: pin "cards claimed via claim_card", "replay via burst.add (never pool.submit(work) directly)", "done per batch in finally"; deleting any -> red
    import inspect
    src = inspect.getsource(L.run_bot)
    assert "claim_card(act, burst, lambda: B.handle_card_action(" in src and "lambda j: submit_job(j, lanes))" in src
    assert "mq.pool.submit_job(job, lanes, exclusive=exclusive)\n        else:\n            pool.submit(job)" in src   # both modes go into the pool
    assert "replay_orphans(bot_id, fs, lambda ev: enqueue(ev, replay=True))" in src and "enqueue(e)" in src
    assert "burst.add(burst_key(e), e, solo=replay or bool(e.get(\"judge_live\")) or solo_word(e), pre=mark)" in src
    assert "finally:\n                burst.done(key, merged)" in src


def test_busy_is_per_thread_and_card_uses_its_thread():
    # busy global -> red: this card cannot be clicked while another topic is generating
    b, got = mk()
    b.add("other|ou_a", ev("a", mid="m1"))
    assert b.busy() and b.busy("other") and not b.busy("root")
    FakeTimer.all[-1].fire()
    assert b.busy("other") and not b.busy("root")
    b.done("other|ou_a", got[0])
    assert not b.busy("other")


def test_stale_timer_callback_does_not_take_newer_messages():
    # An old timer cancelled while already waiting on the lock still runs -> without the token check it flushes new messages early (red)
    b, got = mk()
    b.add("t", ev("a", mid="m1"))
    stale = FakeTimer.all[-1]
    b.add("t", ev("b", mid="m2"))
    stale.fn(*stale.args)                     # Simulate an old callback that already started, bypassing cancel
    assert got == []
    FakeTimer.all[-1].fire()
    assert [g["merged_ids"] for g in got] == [["m1", "m2"]]


def test_pre_runs_under_lock_before_batching():
    # Persisting the marker outside the lock / after buffering -> red (a card claim can slip in between; same for the solo path)
    b, got = mk()
    seen = []
    b.add("t", ev("a", mid="m1"), pre=lambda: seen.append((b._lock.locked(), "t" in b._pending)))
    b.add("t", ev("做", mid="m2"), solo=True, pre=lambda: seen.append((b._lock.locked(), len(got))))
    assert seen == [(True, False), (True, 0)]


def test_group_unaddressed_skips_face_and_idle_shortcuts(reg, tmp_path, monkeypatch):
    # Group messages without @Elsa must never take the face-correction / resale-edit fast paths; removing the unaddressed check -> red
    from gideon.face import feedback as FF
    calls = []
    monkeypatch.setattr(FF, "handle_reply", lambda *a, **k: calls.append("face"))
    monkeypatch.setattr(B, "_idle_revise", lambda *a, **k: calls.append("idle"))
    _tb.run(ev("这不是 Mia", chat_type="group", mention_ids=[]), reg, FakeLlm({"content": "好"}), tmp=tmp_path)
    assert calls == []
    _tb.run(ev("这不是 Mia", mid="om_2", chat_type="group", mention_ids=[F.ELSA_OPEN_ID]), reg, FakeLlm({"content": "好"}), tmp=tmp_path)
    assert calls == ["face", "idle"]


def test_merged_batch_with_an_unaddressed_part_skips_shortcuts(reg, tmp_path, monkeypatch):
    # "不做" ("don't", no @) + "@Elsa ..." merged; checking only the last message's mention -> red: the earlier one borrows the @ for the plan / face fast paths
    from gideon.face import feedback as FF
    calls = []
    monkeypatch.setattr(FF, "handle_reply", lambda *a, **k: calls.append("face"))
    g = dict(chat_type="group")
    m = BU.merge_events([ev("不做", mid="m1", mention_ids=[], **g), ev("顺便问下", mid="m2", mention_ids=[F.ELSA_OPEN_ID], **g)])
    assert m["mention_ids"] == [F.ELSA_OPEN_ID] and m["part_mention_ids"] == [[], [F.ELSA_OPEN_ID]]
    tag, *_ = _tb.run(m, reg, FakeLlm({"content": "好"}), tmp=tmp_path)
    assert calls == [] and tag != "ignored-group"
    both = BU.merge_events([ev("这不是 Mia", mid="m3", mention_ids=[F.ELSA_OPEN_ID], **g),
                            ev("是 Mia", mid="m4", mention_ids=[F.ELSA_OPEN_ID], **g)])
    _tb.run(both, reg, FakeLlm({"content": "好"}), tmp=tmp_path)
    assert calls == ["face"]


def test_group_pure_image_batch_sums_every_parts_mentions(reg, tmp_path):
    # Image-only batch returns early and skips mention aggregation -> red: the group is judged only by the last image's @
    # (image 1 @Elsa, image 2 @someone else -> the whole batch dropped as "only @-ing others"; image 1 without @Elsa borrows the last image's @ for a fast path)
    g = dict(chat_type="group", msg_type="image", images=[{"mid": "m", "key": "k"}])
    m = BU.merge_events([ev("", mid="m1", mention_ids=[F.ELSA_OPEN_ID], **g), ev("", mid="m2", mention_ids=["ou_other"], **g)])
    assert m["mention_ids"] == [F.ELSA_OPEN_ID, "ou_other"] and m["part_mention_ids"] == [[F.ELSA_OPEN_ID], ["ou_other"]]
    assert m["text"] == "" and len(m["images"]) == 2
    tag, *_ = _tb.run(m, reg, FakeLlm({"content": "好"}), tmp=tmp_path)
    assert tag != "ignored-group"
    m2 = BU.merge_events([ev("", mid="m3", mention_ids=[], **g), ev("", mid="m4", mention_ids=[F.ELSA_OPEN_ID], **g)])
    assert m2["part_mention_ids"] == [[], [F.ELSA_OPEN_ID]]     # Image 1 without @: bot judges unaddressed per message


def test_group_speakers_share_thread_timer_and_keep_arrival_order():
    # Per-speaker timers -> red: B's fires and flushes first, A's earlier edit flushes later and overrides B's
    b, got = mk()
    b.add("root|ou_a", ev("改学校", mid="m1"))
    b.add("root|ou_b", ev("改医院", mid="m2"))
    b.add("root|ou_a", ev("时间不变", mid="m3"))
    live = [t for t in FakeTimer.all if not t.cancelled]
    assert len(live) == 1                                   # One quiet timer per topic
    live[0].fire()
    assert [(g["merged_ids"], g["sender"]) for g in got] == [(["m1"], "ou_alex"), (["m2"], "ou_alex"), (["m3"], "ou_alex")]
    assert [g["message_id"] for g in got] == ["m1", "m2", "m3"]


def test_new_message_cancels_whole_thread_inflight_and_requeues_in_order():
    # In-flight voiding only per key -> red: B's run is still sent, and A's new message queues after it
    b, got = mk()
    b.add("root|ou_a", ev("a", mid="m1"))
    b.add("root|ou_b", ev("b", mid="m2"))
    FakeTimer.all[-1].fire()
    b.add("root|ou_a", ev("a2", mid="m3"))
    assert got[0]["cancelled"]() and got[1]["cancelled"]()
    FakeTimer.all[-1].fire()
    assert [g["merged_ids"] for g in got[2:]] == [["m1"], ["m2"], ["m3"]]
    for g in got:
        b.done("root|ou_a", g)
    assert not b.busy("root")


def test_card_job_is_queued_under_the_same_lock():
    # Enqueued outside the lock after claiming -> red (a new same-topic message can be enqueued ahead of the claimed card)
    b, _ = mk()
    seen = []
    resp, job = L.claim_card({"value": {"pid": "p", "key": "root"}}, b, lambda: ({"ok": 1}, "job"),
                             lambda j: seen.append((j, b._lock.locked())))
    assert seen == [("job", True)] and job is None and resp == {"ok": 1}


def test_superseded_batch_skips_code_shortcuts(reg, tmp_path, monkeypatch):
    # A voided run still takes the face / plan fast paths -> red (side effects land, then rerun in the new batch)
    from gideon.face import feedback as FF
    calls = []
    monkeypatch.setattr(FF, "handle_reply", lambda *a, **k: calls.append("face"))
    e = {**ev("这不是 Mia", mid="m1"), "cancelled": lambda: True}
    tag, *_ = _tb.run(e, reg, FakeLlm({"content": "好"}), tmp=tmp_path)
    assert tag == "superseded" and calls == []
