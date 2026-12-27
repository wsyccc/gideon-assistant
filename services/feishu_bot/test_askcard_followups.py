# -*- coding: utf-8 -*-
"""Regressions left from dev-review of the decision button cards.

Fake Feishu / executor / model / in-memory checkpointer, ⛔ no network. Shared scaffolding: test_askcard.py.
"""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest

from feishu_bot import askcard as AC
from feishu_bot import bot as B
from feishu_bot import cardconfirm as CC
from feishu_bot import coordbot as CB
from feishu_bot import gapdecide as GD
from feishu_bot import gaps as G
from feishu_bot import sysagent as SA
from feishu_bot import sysbot as SB
from feishu_bot import test_bot as TB
from feishu_bot import test_askcard as TA
from feishu_bot.test_turn_binding import seed_plan
from gideon import askwords
from gideon.agents.high import HighResult
from gideon.dev import backlog as backlog_mod


ROOT, SHOWN, Fs = TA.ROOT, TA.SHOWN, TA.Fs
buttons, click, fix_env, pick, press = TA.buttons, TA.click, TA.fix_env, TA.pick, TA.press
say, sent, whole = TA.say, TA.sent, TA.whole
_no_real_models, bl, reg = TA._no_real_models, TA.bl, TA.reg      # pytest finds fixtures by their module-level names


def env_of(tmp_path, fs=None):
    return AC.Env(tmp_path, fs=fs or Fs(), clock=lambda: SHOWN)


def approved_plan(tmp_path, text="重启 feishu-bot 服务"):
    (tmp_path / SB.PLANS_FILE).write_text(json.dumps(
        {ROOT: {"status": "approved", "plan": text, "src_mid": "om_0", "title": "重启服务", "reply_mid": "om_p",
                "reply_mids": ["om_p"], "shown_ts": SHOWN}}, ensure_ascii=False))


# ---------------------------------------------------------------- fix cards: duplicate start / old card / can't see what changes

def test_fix_that_started_blocks_every_later_card_of_the_topic(tmp_path, monkeypatch):
    # Red if: the fix already started with no result recorded, and a new-version card (or an evicted record) can start it again
    monkeypatch.setattr(AC, "KEEP", 1)
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC._record(tmp_path, "ta-gone", root=ROOT, kind="fix", state="done", fix_started=True, ts=1.0)
    for i in range(3):
        AC._record(tmp_path, f"ta-other{i}", root="om_x", state="done", ts=2.0 + i)
    assert AC.fix_started(tmp_path, ROOT)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="新诊断", version="v2")
    press(env, fs.cards[0][1])
    assert runs == [] and "没执行" in whole(fs.updates[-1][1]) and buttons(fs.updates[-1][1]) == {}


def test_fix_card_says_what_will_be_changed(reg, tmp_path, bl, pick, monkeypatch):
    # Red if: the card only says "I'll fix it after you confirm" and they cannot see what change they authorize
    note = "把打卡脚本里关弹窗那一步挪到认页面之前"
    ans = SA.Answer("打卡脚本认错页面", "弹窗挡住了标题", action="fix", fix_note=note)
    monkeypatch.setattr(B, "SYS_AGENT", lambda *a, **k: ans)
    pick["action"] = "diagnose"
    fs = Fs()
    say(reg, tmp_path, fs, bl, "你帮我看看为啥", "om_1", answer="无法判断,请把告警原文发给我")
    [(_, card)] = fs.cards
    assert note in whole(card) and set(buttons(card)) == {"do", "skip"}


def test_new_plan_in_topic_voids_the_old_fix_card(reg, tmp_path, bl, pick):
    # Red if: they wanted another approach, a new plan was produced, yet the old fix card can still start a fix on the old diagnosis
    fs = Fs()
    AC.offer(env_of(tmp_path, fs), root=ROOT, reply_to="om_0", kind="fix", body="旧诊断", version="v1")
    pick["action"] = "propose"
    say(reg, tmp_path, fs, bl, "换个办法,怎么处理", "om_1", plan="把服务重启一下")
    assert [e["kind"] for _, e in AC.live(tmp_path, ROOT)] == ["plan"]
    assert any(m == "om_card1" and "作废" in whole(c) and buttons(c) == {} for m, c in fs.updates)


# ---------------------------------------------------------------- typed confirmation: unclear target / redelivery

def test_typed_yes_with_uncarded_plan_beside_a_card_runs_nothing(reg, tmp_path, bl, pick, monkeypatch):
    # Red if: the plan was delivered without a card while another fix card is in the thread, and one "好" executes the one with the card
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_0", kind="fix", body="诊断", version="v1")
    approved_plan(tmp_path)
    say(reg, tmp_path, fs, bl, "好", "om_2")
    assert runs == [] and bl.items() == [] and "没有执行" in sent(fs) and len(fs.cards) >= 2


def test_redelivered_typed_word_after_card_closed_stays_handled(tmp_path, monkeypatch):
    # Red if: process died after executing and before recording seen; the redelivered "修" falls into the old entry because the card is closed
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    AC.typed(env, ROOT, "修", event="om_9")
    again = AC.typed(env, ROOT, "修", event="om_9")
    assert runs == [1] and again is not None and "处理过" in again[0]


# ---------------------------------------------------------------- credentials stay out of checkpoints / backlog notes

def test_pasted_credential_reaches_neither_checkpoint_nor_ticket(reg, tmp_path, bl):
    # Red if: a credential the user pasted goes verbatim into the NAS checkpoint and the backlog DB
    fs = Fs()
    say(reg, tmp_path, fs, bl, "这个帮我一直盯着,密码是 Hunter2Zebra9 和 sk-abcdefghij1234567890", "om_1",
        answer="现在我还没有这个能力。要不要加上?回「加」我就建排期派 gideon-dev 做。")
    [(ask, _)] = AC.live(tmp_path, ROOT)
    with AC.checkpoints() as cp:
        state = AC.DG.peek(AC.build(AC.AskHooks(env_of(tmp_path, fs)), cp), AC.FLOW, ask)[1]
    click(reg, tmp_path, fs, buttons(fs.cards[0][1])["do"][1], "om_card1")
    [it] = bl.items()
    stored = json.dumps(state, ensure_ascii=False, default=str) + it.notes + it.title + whole(fs.cards[0][1])
    assert "Hunter2Zebra9" not in stored and "sk-abcdefghij" not in stored


# ---------------------------------------------------------------- decision card state machine

def test_backlog_add_of_unknown_outcome_is_not_retried(tmp_path, bl):
    # Red if: after an unknown DB write result the mark is cleared, another click finds nothing in the offline view and creates a second item
    calls = []

    def add(*a, **k):
        calls.append(1)
        raise OSError("outbox 写不下")
    bl.add = add
    fs = Fs()
    env = env_of(tmp_path, fs)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="backlog", body="建吗", version="v1", title="t", data={"title": "t"})
    old = fs.cards[0][1]
    press(env, old)
    press(env, old, event="e2")
    assert calls == [1] and "不明" in whole(fs.updates[-1][1]) and buttons(fs.updates[-1][1]) == {}


def test_backlog_add_refused_before_writing_can_be_retried(tmp_path, bl):
    # Red if: an explicit DB rejection (nothing written) is also recorded as unknown and it can never be created
    real, calls = bl.add, []

    def add(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise backlog_mod.BacklogError("排期库拒绝了这次写")
        return real(*a, **k)
    bl.add = add
    fs = Fs()
    env = env_of(tmp_path, fs)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="backlog", body="建吗", version="v1", title="t", data={"title": "t"})
    press(env, fs.cards[0][1])
    press(env, fs.updates[-1][1], event="e2")
    assert len(calls) == 2 and len(bl.items()) == 1


def test_revived_old_version_cannot_be_typed_until_shown_again(tmp_path, monkeypatch):
    # Red if: A → B → A, A's resend fails yet restores the old message id / delivery time, and "好" typed at B executes A
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="a", version="a")
    AC.offer(env, root=ROOT, reply_to="om_2", kind="fix", body="b", version="b")
    real = fs.reply_card

    def boom(*a, **k):
        raise RuntimeError("timeout")
    fs.reply_card = boom
    assert AC.offer(env, root=ROOT, reply_to="om_3", kind="fix", body="a", version="a") == ""
    fs.reply_card = real
    said, again = AC.typed(env, ROOT, "好")          # not executed, resend the card (⛔ letting the old entry execute it)
    assert runs == [] and "没有执行" in said and again
    press(env, fs.cards[0][1], mid="om_card1")
    assert runs == [1]


class Died(BaseException):
    pass


def test_card_recorded_as_sending_is_sent_on_next_offer(tmp_path):
    # Red if: the process dies before sending the card and the same version returns an empty string forever, no clickable card ever goes out
    fs = Fs()
    env = env_of(tmp_path, fs)
    real = fs.reply_card

    def die(*a, **k):
        raise Died()
    fs.reply_card = die
    with pytest.raises(Died):
        AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    fs.reply_card = real
    assert AC.offer(env, root=ROOT, reply_to="om_2", kind="fix", body="诊断", version="v1") == "om_card1"
    assert set(buttons(fs.cards[0][1])) == {"do", "skip"} and len(AC.live(tmp_path, ROOT)) == 1


def test_revived_card_result_reaches_every_copy(tmp_path, monkeypatch):
    # Red if: after reviving the old version and confirming, only the voided original becomes the result while the resent one keeps its buttons
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    for v, m in (("a", "om_1"), ("b", "om_2"), ("a", "om_3")):
        AC.offer(env, root=ROOT, reply_to=m, kind="fix", body=v, version=v)
    press(env, fs.cards[2][1], mid="om_card3")
    last = {m: c for m, c in fs.updates}
    assert runs == [1] and buttons(last["om_card3"]) == {} and "修好了" in whole(last["om_card3"])


def test_click_on_card_whose_send_was_interrupted_still_executes_once(tmp_path, monkeypatch):
    # Red if: the card arrived, the process died before recording; a click only reaches the waiting point and is lost (the callback already answered "收到")
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    real, seen = fs.reply_card, []

    def die_after_send(mid, card, *, key, in_thread=True):
        seen.append(card)
        real(mid, card, key=key, in_thread=in_thread)
        raise Died()
    fs.reply_card = die_after_send
    with pytest.raises(Died):
        AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    fs.reply_card = lambda mid, card, *, key, in_thread=True: {"message_id": "om_card1"}      # same send key, Feishu returns the original message id
    press(env, seen[0])
    assert runs == [1]


def test_promise_about_another_action_does_not_resend_the_live_card(tmp_path):
    # Red if: "reply 好 and I change the calendar" resends an unrelated restart plan card in the same thread
    env = env_of(tmp_path)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="plan", title="重启服务", body="重启 feishu-bot 服务", version="v1")
    assert AC.promise_card(env, ROOT, ["回「好」我就执行日历修改。"], owner=True) == ""
    assert AC.promise_card(env, ROOT, ["回「做」我就执行。"], owner=True) == "resend"
    assert AC.promise_card(env, ROOT, ["要是同意,回「做」我就按这个方案动手。"], owner=True) == "resend"
    assert AC.promise_card(env, ROOT, ["回「做」我就重启服务。"], owner=True) == "resend"


def test_gap_copies_keep_old_buttons_when_original_card_cannot_be_updated(tmp_path):
    # Red if: the original card cannot be updated while the copy gets next-round buttons → the thread stays on the old round and clicks on the copy do not match
    with G.txn(tmp_path) as d:
        d["gaps"]["cg-1"] = {"id": "cg-1", "status": "proposed", "proposal_mid": "om_a", "resent_mids": ["om_b"]}
    patched = []

    def patch(mid, card):
        patched.append(mid)
        return mid != "om_a"
    hooks = GD.GapHooks(st=tmp_path, patcher=patch)
    retry = GD.proposal_card({"ask": "cg-1", "text": "方案"}, [{"tag": "button", "value": {}}])
    with pytest.raises(RuntimeError):
        hooks.patch("om_a", retry)
    assert patched == ["om_a"]
    patched.clear()
    with pytest.raises(RuntimeError):       # result card (no buttons): original cannot be updated, the copy still is
        hooks.patch("om_a", GD.result_card({"ask": "cg-1", "status": "succeeded", "choice": "do"}))
    assert sorted(patched) == ["om_a", "om_b"]


def test_adopted_text_only_gap_gets_a_retry_card(tmp_path):
    # Red if: an old-style text plan failed to create the item and asks them to click the card button to retry, but such threads have no card at all
    with G.txn(tmp_path) as d:
        d["gaps"]["cg-2"] = {"id": "cg-2", "status": "proposed", "proposal_mid": "om_t", "missing": "看不了快递",
                             "original": "快递到哪了", "asker_name": "Alex", "plan": {}}

    class Broken:
        def items(self):
            raise RuntimeError("库不通")
    said = GD.reply(tmp_path, G.load(tmp_path)["gaps"]["cg-2"], "do", Broken, now=SHOWN)
    assert "点" in said
    fs = Fs()
    assert GD.resend(tmp_path, "cg-2", fs, "om_t")
    [(_, card)] = fs.cards
    assert "看不了快递" in whole(card) and set(buttons(card)) == {"do", "skip"}


def test_failed_typed_coordinator_confirm_gets_a_retry_card(reg, tmp_path, bl, pick):
    # Red if: an old-style text coordination plan fails its first creation and says "click again on the card" with no card
    seed_plan(tmp_path, replies=("om_old",))
    pick["action"] = "coord_confirm"
    fs, ex = Fs(), TB.FakeEx(reg)

    def refuse(cap, params, **kw):
        from gideon.core.executor import Outcome
        return Outcome(status="failed", capability=cap, message="库不通")
    ex.execute = refuse
    say(reg, tmp_path, fs, bl, "就这样派吧", "om_2", ex=ex)
    assert "再点一次" in sent(fs)
    [(_, card)] = fs.cards
    assert set(buttons(card)) == {"do", "skip"} and CB._read(tmp_path)[ROOT].get("plan")


# ---------------------------------------------------------------- callbacks and wording

def test_click_callback_answers_without_touching_the_checkpoint_db(tmp_path, monkeypatch):
    # Red if: the callback opens a PG pool synchronously and exceeds Feishu's 3 s reply deadline
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    value = buttons(fs.cards[0][1])["do"][1]
    real, opened = AC.CHECKPOINTS, []

    def spy(flow):
        opened.append(flow)
        return real(flow) if real else AC.DG.default_checkpoints(flow)
    monkeypatch.setattr(AC, "CHECKPOINTS", spy)
    resp, job = AC.handle_action(value, env=env, is_owner=True, message_id="om_card1", event_id="e1")
    assert opened == [] and "收到" in resp["toast"]["content"]
    job()
    assert runs == [1]


def test_unreadable_checkpoint_after_click_is_told_in_the_topic(tmp_path, monkeypatch):
    # Red if: the callback answered "收到" and the background cannot read the DB but says nothing
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    value = buttons(fs.cards[0][1])["do"][1]

    def down(flow):
        raise OSError("连不上")
    monkeypatch.setattr(AC, "CHECKPOINTS", down)
    _, job = AC.handle_action(value, env=env, is_owner=True, message_id="om_card1", event_id="e1")
    job()
    assert runs == [] and "没有执行" in sent(fs)


@pytest.mark.parametrize("verdict", ["raise", "unconverged", "reviewer_unavailable", "drafter_unavailable"])
def test_unreviewed_plan_carries_no_promise_and_drops_previous_approval(tmp_path, verdict):
    # Red if: review failed / errored but the draft's "reply 修 and I create the item" remains (would become an item card), or the previous version still executes on "好"
    approved_plan(tmp_path, "旧方案")
    draft = "先看日志。回「修」我就建单。"

    def refine(task, d):
        if verdict == "raise":
            raise RuntimeError("审稿挂了")
        return HighResult(verdict, plan=draft, review="", reviewer="codex")
    out = SB.review_reply(tmp_path, ROOT, "om_2", {}, "改一下方案", draft, refine, wants_plan=True)
    assert "回「" not in out and "点「确认」" not in out
    assert SB.load_plans(tmp_path)[ROOT]["status"] == "unapproved"


def test_quoted_third_party_words_are_not_rewritten():
    # Red if: "老师说『好』" gets rewritten to "老师点『确认』"
    out, _ = askwords.strip_asks("老师说『好』,请回『做』我就登记。", buttons=True)
    assert "老师说『好』" in out and "回『做』" not in out and "点「确认」" in out


@pytest.mark.parametrize("text", ["加，标题改短", "修,先备份", "加吧：标题改短"])
def test_new_yes_words_also_take_a_note(text):
    # Red if: "加" is recognized on the card but not with a change request attached
    assert G.yes_with_note(text) and G.classify_reply(text, False)[0] == "confirm"


@pytest.mark.parametrize("text", ["加班吗", "修了没有", "加上日志是什么意思"])
def test_new_yes_words_need_a_separator_before_a_note(text):
    # Red if: a long unseparated sentence is taken as confirm + change request and creates the item directly
    assert G.classify_reply(text, False)[0] == "unclear"


# ---------------------------------------------------------------- second batch: resume / registration order / unclear target / honest receipts

def test_interrupted_fix_of_a_superseded_card_does_not_run(tmp_path, monkeypatch):
    # Red if: an old card stuck in pushing, later voided by a new version; resume skips the void check and changes devices on the old diagnosis
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC._record(tmp_path, "ta-old", root=ROOT, kind="fix", state="superseded", ts=1.0)
    status, _ = AC._fix_run(env, {"root": ROOT, "ask": "ta-old", "reply_to": "om_1"})
    assert status == "stale" and runs == []


def test_fix_result_is_replayed_not_rerun(tmp_path, monkeypatch):
    # Red if: the fixer finished (only asks them to do something, no fixes.json), the graph crashed before saving, and resume starts it again
    env, fs, runs = fix_env(tmp_path, monkeypatch, "要你按一下重启键。")
    s = {"root": ROOT, "ask": "ta-x", "reply_to": "om_1"}
    assert AC._fix_run(env, s) == AC._fix_run(env, s) and runs == [1]


def test_card_is_registered_before_it_is_sent(tmp_path):
    # Red if: the process dies between sending the card and registering it, leaving a clickable fix card that cannot be voided
    fs = Fs()
    env = env_of(tmp_path, fs)
    seen = []

    def die(*a, **k):
        seen.extend(AC.live(tmp_path, ROOT))
        raise Died()
    fs.reply_card = die
    with pytest.raises(Died):
        AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    assert [e["kind"] for _, e in seen] == ["fix"]
    AC.void(env_of(tmp_path), ROOT, ("fix",))
    assert AC.live(tmp_path, ROOT) == []


def test_bare_yes_with_an_undelivered_newer_card_runs_nothing(tmp_path, monkeypatch):
    # Red if: sending the new item card times out and one "好" executes the still-visible old card
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    real = fs.reply_card

    def boom(*a, **k):
        raise RuntimeError("timeout")
    fs.reply_card = boom
    AC.offer(env, root=ROOT, reply_to="om_2", kind="backlog", body="建吗", version="v2", title="t")
    fs.reply_card = real
    said, again = AC.typed(env, ROOT, "好")
    assert runs == [] and len(again) == 2 and "不止一张" in said


def test_bare_cancel_with_something_else_waiting_cancels_nothing(tmp_path, monkeypatch):
    # Red if: with two things waiting, "取消" withdraws the one they did not mean
    env, fs, runs = fix_env(tmp_path, monkeypatch)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    said, again = AC.typed(env, ROOT, "取消", competing=True)
    assert "没有取消" in said and again and len(AC.live(tmp_path, ROOT)) == 1


def test_bare_keys_never_reach_the_card(tmp_path):
    # Red if: an unlabeled key goes verbatim into the card and checkpoint
    fs = Fs()
    AC.offer(env_of(tmp_path, fs), root=ROOT, reply_to="om_1", kind="plan",
             body="用 sk-abcdefghij1234567890 和 Bearer abcdefgh12345678 重试", version="v1")
    shown = whole(fs.cards[0][1])
    assert "sk-abcdefghij" not in shown and "abcdefgh12345678" not in shown


def test_typed_word_redelivered_after_interruption_shows_the_card_again(tmp_path, monkeypatch):
    # Red if: the event id is recorded, then a crash before execution; redelivery says "处理过了" and nobody ever handles it
    env, fs, runs = fix_env(tmp_path, monkeypatch)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    [(ask, _)] = AC.live(tmp_path, ROOT)
    AC._record(tmp_path, ask, typed=["om_9"])
    said, again = AC.typed(env, ROOT, "修", event="om_9")
    assert runs == [] and again == [ask] and "没办完" in said


def test_click_again_repairs_a_card_whose_result_patch_failed(tmp_path, monkeypatch):
    # Red if: the card update fails after execution, another click only says "处理过了" and the buttons stay forever
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    card = fs.cards[0][1]
    real = fs.update_card

    def boom(*a, **k):
        raise RuntimeError("502")
    fs.update_card = boom
    press(env, card)
    fs.update_card = real
    press(env, card, event="e2")
    assert runs == [1] and fs.updates and buttons(fs.updates[-1][1]) == {} and "修好了" in whole(fs.updates[-1][1])


@pytest.mark.parametrize("landed,word", [(None, "只记在本机"), (RuntimeError("超时"), "读回失败")])
def test_plan_ticket_that_is_not_read_back_is_not_called_scheduled(tmp_path, bl, landed, word):
    # Red if: the item only reached the local outbox / read-back timed out yet the receipt says scheduled for auto dispatch; or the plan's second half is cut in the backlog
    def read_back(i):
        if isinstance(landed, Exception):
            raise landed
        return landed
    bl.read_back = read_back
    approved_plan(tmp_path, "重启服务。" + "细节" * 900 + "最后:失败就回滚。")
    ok, msg = SB.do_plan(tmp_path, ROOT, "om_2", "确认", lambda: bl, delivered=True)
    assert ok and word in msg and "自动派给" not in msg
    assert "失败就回滚" in bl.items()[0].notes


def test_new_plan_version_in_the_same_topic_goes_into_the_waiting_ticket(tmp_path):
    # Red if: confirming a revised version in the same thread creates another item; or merging into the old item drops the new plan
    bl = backlog_mod.Backlog(tmp_path / "repo")
    approved_plan(tmp_path, "旧方案")
    SB.do_plan(tmp_path, ROOT, "om_2", "确认", lambda: bl, delivered=True)
    approved_plan(tmp_path, "新方案")
    ok, msg = SB.do_plan(tmp_path, ROOT, "om_3", "确认", lambda: bl, delivered=True)
    [it] = bl.items()
    assert ok and it.id in msg and "没有另建" in msg and "新方案" in it.log[-1]["text"]


def test_new_plan_version_gets_its_own_ticket_when_the_old_one_is_running(tmp_path):
    # Red if: the new plan is merged into an item being worked on, which that session cannot see = an approved plan nobody does
    bl = backlog_mod.Backlog(tmp_path / "repo")
    approved_plan(tmp_path, "旧方案")
    SB.do_plan(tmp_path, ROOT, "om_2", "确认", lambda: bl, delivered=True)
    [old] = bl.items()
    bl.transition(old.id, "start")
    approved_plan(tmp_path, "新方案")
    SB.do_plan(tmp_path, ROOT, "om_3", "确认", lambda: bl, delivered=True)
    new = next(x for x in bl.items() if x.id != old.id)
    assert "新方案" in new.notes and new.depends_on == [old.id]


def test_asking_about_the_queue_is_not_a_ticket_promise(tmp_path):
    # Red if: "reply 好 and I check the backlog status" yields a card that auto-dispatches on confirm
    assert AC.promise_card(env_of(tmp_path), ROOT, ["回「好」我就查排期状态。"], owner=True) == ""
    assert AC.promise_card(env_of(tmp_path), ROOT, ["回「好」我就建个排期。"], owner=True) == "backlog"


def test_steps_addressed_to_third_parties_are_left_alone():
    # Red if: "send 『确认』 to the on-call in the ops group" in a plan is rewritten into clicking a button
    text = "请在运维群发『确认』给值班员。"
    assert askwords.strip_asks(text, buttons=True)[0] == text and askwords.strip_asks(text)[0] == text


def test_facts_before_the_promise_survive_and_ok_counts():
    # Red if: a quote first gets the whole sentence deleted; "reply OK" not recognized
    out, _ = askwords.strip_asks("老师说「好」,时间改到四点,请回「做」我就登记。")
    assert "时间改到四点" in out and "回「做」" not in out
    assert askwords.strip_asks("回复「OK」我就建排期。")[1]


def test_text_only_gap_without_thread_can_be_sent_as_a_card(tmp_path):
    # Red if: an old plain-text plan nobody answered yet, unrecognized reply asks them to click a card that was never sent
    with G.txn(tmp_path) as d:
        d["gaps"]["cg-3"] = {"id": "cg-3", "status": "proposed", "proposal_mid": "om_t", "missing": "看不了快递",
                             "plan": {}}
    fs = Fs()
    assert GD.resend(tmp_path, "cg-3", fs, "om_t")
    assert set(buttons(fs.cards[0][1])) == {"do", "skip"}


def test_typed_result_reaches_every_copy_of_a_pending_card(reg):
    # Red if: for a resent confirm card, after text confirmation the copy still shows as executable
    fs = Fs()
    entry = {"card_mid": "om_a", "card_copies": ["om_b"], "items": [], "pid": "p1", "ts": SHOWN, "actor": "alex"}
    B.update_pending_cards(fs, reg, entry, "cancelled")
    assert [m for m, _ in fs.updates] == ["om_a", "om_b"]


def test_no_button_words_when_the_plan_card_was_not_sent():
    # Red if: it says both "the button card was not sent" and "click confirm"
    out = B.no_button_words(f"步骤一。点「确认」我就重启。\n{SB.PLAN_CONFIRM}")
    assert "点「确认」" not in out and "点卡上的" not in out


def test_pruned_thread_of_a_cancelled_card_gets_a_new_id(tmp_path, monkeypatch):
    # Red if: after checkpoint cleanup only the tombstone remains, stuck on the old id: cannot send the card and voided other cards
    env, fs, runs = fix_env(tmp_path, monkeypatch)
    first = AC.ask_id("fix", ROOT, "v1")
    real = AC.CHECKPOINTS

    @contextlib.contextmanager
    def pruned(flow):
        with real(flow) as cp:
            status = cp.status
            cp.status = lambda tid: "pruned" if tid.endswith(first) else status(tid)
            try:
                yield cp
            finally:
                cp.status = status
    monkeypatch.setattr(AC, "CHECKPOINTS", pruned)
    assert AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1") == "om_card1"
    assert [a for a, _ in AC.live(tmp_path, ROOT)] != [first]


# ---------------------------------------------------------------- third batch: unseen cards / dedup / credentials / unreviewed / copies

def test_aimed_yes_at_an_unseen_card_runs_nothing_even_if_another_shows(tmp_path, monkeypatch):
    # Red if: with other visible cards in the thread, replying "好" to an old card whose revival failed executes it
    env, fs, runs = fix_env(tmp_path, monkeypatch, "修好了。")
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="a", version="a")
    AC.offer(env, root=ROOT, reply_to="om_2", kind="fix", body="b", version="b")
    real = fs.reply_card

    def boom(*a, **k):
        raise RuntimeError("timeout")
    fs.reply_card = boom
    AC.offer(env, root=ROOT, reply_to="om_3", kind="fix", body="a", version="a")
    fs.reply_card = real
    AC.offer(env, root=ROOT, reply_to="om_4", kind="backlog", body="建吗", version="v", title="t")
    said, again = AC.typed(env, ROOT, "好", aimed="om_card1")
    assert runs == [] and "没有执行" in said and len(again) == 1


def test_rebuilt_card_of_the_same_version_finds_the_old_ticket(tmp_path, bl):
    # Red if: after checkpoint cleanup the id changed, dedup misses and the same thing is created again
    s = {"kind": "backlog", "root": ROOT, "version": "v", "title": "加个能力", "data": {"title": "加个能力"}}
    env = AC.Env(tmp_path, bl_factory=lambda: bl)
    AC._backlog_run(env, {**s, "ask": AC.ask_id("backlog", ROOT, "v")})
    AC._backlog_run(env, {**s, "ask": AC.ask_id("backlog", ROOT, "v#1")})
    assert len(bl.items()) == 1


class Flaky:
    def __init__(self, error):
        self.error, self.added = error, 0

    def items(self):
        return []                  # DB offline: the cache does not have the row just written

    def add(self, *a, **k):
        self.added += 1
        raise self.error


def test_plan_add_that_broke_midway_is_never_added_again(tmp_path):
    # Red if: retry after a mid-write error puts a second one into the outbox, dispatched twice after reconnecting
    approved_plan(tmp_path)
    bl = Flaky(OSError("断了"))
    for _ in range(2):
        assert SB.do_plan(tmp_path, ROOT, "om_2", "确认", lambda: bl, delivered=True) == (False, SB.PLAN_UNSURE)
    assert bl.added == 1
    assert AC._plan_run(AC.Env(tmp_path, bl_factory=lambda: bl),
                        {"root": ROOT, "reply_to": "om_2", "version": AC.version_of("重启 feishu-bot 服务")})[0] == "unknown"


def test_plan_add_refused_by_the_backlog_can_be_retried(tmp_path):
    # Red if: an explicit rejection by the backlog layer is also recorded as unknown and can never be clicked again
    from gideon.dev.backlog import BacklogError
    approved_plan(tmp_path)
    bl = Flaky(BacklogError("字段不对"))
    for _ in range(2):
        assert "建排期失败" in SB.do_plan(tmp_path, ROOT, "om_2", "确认", lambda: bl, delivered=True)[1]
    assert bl.added == 2


def test_ticket_built_before_the_version_tag_is_recognised(tmp_path, bl):
    # Red if: the item was created before the upgrade and plans.json did not record it; a retry after upgrading dispatches another
    approved_plan(tmp_path, "旧正文")
    old = bl.add("旧单", notes=f"方案话题 {ROOT}(Gideon)。\n方案:旧正文")
    ok, msg = SB.do_plan(tmp_path, ROOT, "om_2", "确认", lambda: bl, delivered=True)
    assert ok and old.id in msg and len(bl.items()) == 1


def test_need_alex_card_can_be_offered_again_and_leaks_no_password(tmp_path):
    # Red if: they logged in and want to fix again, the same diagnosis yields no card; or a URL password from device text reaches the card
    from feishu_bot import fixsession as FX
    fs = Fs()
    env = env_of(tmp_path, fs)
    env.fixer = lambda *a, **k: FX.Fix("need_alex", "要你先登录",
                                       what_happened="http://admin:hunter2pass@10.0.1.1 掉线", todo="登录一下")
    args = dict(root=ROOT, kind="fix", body="诊断", version="v1", data={"thread": "路由器掉线了"})
    AC.offer(env, reply_to="om_1", **args)
    press(env, fs.cards[0][1])
    assert "要你先登录" in whole(fs.updates[-1][1]) and "hunter2pass" not in whole(fs.updates[-1][1])
    assert AC.offer(env, reply_to="om_2", **args) == "om_card2"


def _review(tmp_path, monkeypatch, verdict, plan, rewrite=None):
    if rewrite:
        monkeypatch.setattr(SB, "default_plain_rewrite", lambda: rewrite)
    res = SimpleNamespace(verdict=verdict, plan=plan)
    return SB.review_reply(tmp_path, ROOT, "om_1", None, "怎么处理", "草稿", refine=lambda t, d: res, wants_plan=True)


def test_plan_longer_than_the_reviewer_reads_is_not_approved(tmp_path, monkeypatch):
    # Red if: review reads only the first 12000 chars and the unreviewed tail goes into the auto-dispatched item
    _review(tmp_path, monkeypatch, "approved", "重启服务。\n" + "长" * 13000, rewrite=lambda *a, **k: "方案太长。")
    assert SB.load_plans(tmp_path)[ROOT]["status"] == "unapproved"


def test_rewriter_cannot_reintroduce_an_ask_on_an_unapproved_plan(tmp_path, monkeypatch):
    # Red if: the rewrite again says "reply 做 and I create the item" and it becomes an item card that bypasses review
    monkeypatch.setattr(SB, "plainify", lambda body, **k: "结论:要改代码。回「做」我就建排期。")
    out = _review(tmp_path, monkeypatch, "unconverged", "改代码")
    assert "回「做」" not in out


def test_saying_it_will_not_build_is_not_a_promise(tmp_path):
    # Red if: "reply 取消 and I won't create it" yields a card that auto-dispatches
    env = env_of(tmp_path)
    assert AC.promise_card(env, ROOT, ["你回「取消」,我就不建单。"], owner=True) != "backlog"
    assert AC.promise_card(env, ROOT, ["回「做」我就建单,不做就算了。"], owner=True) == "backlog"


def test_draft_after_the_promise_survives_and_checked_then_is_not_a_recipient():
    # Red if: a pending draft in the same sentence is deleted with the promise; "check then reply 做" taken as sending to someone else
    out, _ = askwords.strip_asks("请回「做」我就发,正文是「草稿原文」。", keep=("草稿原文",))
    assert "草稿原文" in out and "回「做」" not in out
    for text in ("核对后回「做」我就建单。", "对的话回「做」我就建单。"):
        assert askwords.strip_asks(text)[1], text


def test_page_steps_keep_their_own_confirm_button():
    # Red if: with no card sent, a web page's "确认" button in the plan steps is rewritten too
    assert B.no_button_words("在路由器页面点「确认」保存。") == "在路由器页面点「确认」保存。"


def test_bare_cancel_does_not_drop_an_old_pending_when_a_card_is_open(tmp_path, monkeypatch):
    # Red if: with a new decision card in the thread, one "取消" first removes the timed-out old pending
    env, fs, _ = fix_env(tmp_path, monkeypatch)
    ev = {"text": "取消", "root_id": ROOT, "message_id": "om_9"}
    assert B._stale_cancel_aimed(ev, {"card_mid": "om_old"}, tmp_path, ROOT, False)
    AC.offer(env, root=ROOT, reply_to="om_1", kind="fix", body="诊断", version="v1")
    assert not B._stale_cancel_aimed(ev, {"card_mid": "om_old"}, tmp_path, ROOT, False)


def test_cancel_from_a_resent_copy_updates_every_copy(tmp_path, reg):
    # Red if: cancel clicked on the copy while the original still shows as executable
    entry = {"pid": "p1", "ts": SHOWN, "items": [], "actor": CC.OWNER_ACTOR, "card_mid": "om_a", "card_copies": ["om_b"]}
    (tmp_path / "pending.json").write_text(json.dumps({ROOT: entry}))
    patched = []
    _resp, job = CC.handle_action({"sender": "s", "value": {"act": "cancel", "pid": "p1", "key": ROOT}, "message_id": "om_b"},
                                  st=tmp_path, reg=reg, actor_of=lambda s: SimpleNamespace(id=CC.OWNER_ACTOR, can_invoke=True),
                                  run_items=lambda e: ("", "done"), now=SHOWN, ttl=3600,
                                  patch=lambda m, c: patched.append(m))
    job()
    assert patched == ["om_a"]


def test_old_text_gap_keeps_its_body_and_does_not_advance_when_no_copy_updates(tmp_path):
    # Red if: a new round redraws a blank yet approvable card; a new round even when no copy can be updated, voiding all buttons on screen
    with G.txn(tmp_path) as d:
        d["gaps"]["cg-3"] = {"id": "cg-3", "status": "proposed", "proposal_mid": "om_t", "missing": "看不了快递",
                             "resent_mids": ["om_c"], "plan": {}}
    hooks = GD.GapHooks(st=tmp_path, textonly="om_t", patcher=lambda m, c: False)
    card = hooks.card({"ask": "cg-3", "legacy": True, "version": "v"}, [{"tag": "button"}], "")
    assert "看不了快递" in whole(card)
    with pytest.raises(RuntimeError):
        hooks.patch("om_t", card)
