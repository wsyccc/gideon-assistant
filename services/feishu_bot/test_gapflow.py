# -*- coding: utf-8 -*-
"""Capability gap flow as LangGraph graphs: per-round main graph `gapwatch.GapFlow` + decision thread `gapdecide` (generic decision node).
One FG.route per conditional edge, FG.trace per path + missing_edges == []; also: proposal as a button card,
approval bound to the replied proposal (not a confirm card in the same topic). Fake model / Feishu / backlog / in-memory checkpoint (conftest), no network."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from feishu_bot import gapdecide as GD
from feishu_bot import gaps as G
from feishu_bot import gapwatch as W
from feishu_bot.test_bot import FakeEx, FakeFs, FakeLlm, ev
from feishu_bot.test_gaps import PLAN, FakeBacklog, SendFs, rec, runner
from gideon.adapters import flowgraph as FG
from gideon.agents.base import AgentResult
from gideon.config import Principal, registry

ALEX, SAM = "ou_alex", "ou_sam"
NOW = 1_800_000_000.0
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def reg():
    r = registry()
    base = tuple(x for x in r.principals if x.kind != "feishu")
    return dataclasses.replace(r, principals=base + (Principal("feishu", ALEX, "alex"), Principal("feishu", SAM, "sam")))


def _flow(tmp, reg, **kw):
    kw.setdefault("now", NOW)
    return W.GapFlow(tmp, reg, kw.pop("fs", SendFs()), **kw)


def _proposed(tmp, reg, sysfs=None):
    gid = rec(tmp)["gap_id"]
    sysfs = sysfs or SendFs()
    assert W.propose(tmp, reg, SendFs(), run=runner(), now=NOW, sys_fs=sysfs) == [f"{gid}:proposed"]
    return gid, sysfs


def _buttons(card) -> list[dict]:
    return next(e for e in card["elements"] if e["tag"] == "action")["actions"]


def _click(tmp, card, choice="do", owner=True, bl=None, mid="om_plan", patched=None, event_id=""):
    v = next(b["value"] for b in _buttons(card) if b["value"]["choice"] == choice)
    return GD.handle_action(dict(v), is_owner=owner, message_id=mid, st=tmp, event_id=event_id,
                            bl_factory=lambda: bl if bl is not None else FakeBacklog(),
                            patch=(lambda m, c: patched.append((m, c))) if patched is not None else None, now=lambda: NOW)


def _reply(tmp, reg, text, bl, root="om_plan", mid="om_r1", **extra):
    fs = FakeFs()
    tag = B.handle_event({**ev(text, mid=mid, sender=ALEX), "root_id": root, **extra}, fs=fs, reg=reg, executor=FakeEx(reg),
                         llm_factory=lambda: FakeLlm({"content": "(走了正常对话)"}), state=tmp, backlog_factory=lambda: bl,
                         now=lambda: NOW)
    return tag, fs


# ---------------------------------------------------------------- the proposal is a button card, buttons = criteria

def test_proposal_is_button_card_and_click_do_schedules_once(reg, tmp_path):
    # Red if: the proposal is still plain text (no 「确认执行 / 取消」 buttons) / button payload lacks gap id / thread / round / version / confirm creates no item / double click creates two
    gid, sysfs = _proposed(tmp_path, reg)
    (card,) = sysfs.cards
    bts = _buttons(card)
    assert [(b["text"]["content"], b["value"]["choice"]) for b in bts] == [("确认执行", "do"), ("取消", "skip")]
    assert {"capgap", "thread", "wait", "ver"} <= set(bts[0]["value"]) and bts[0]["value"]["capgap"] == gid
    bl, patched = FakeBacklog(), []
    resp, job = _click(tmp_path, card, bl=bl, patched=patched)
    assert "建排期" in resp["toast"]["content"] and job is not None
    job()
    g = G.load(tmp_path)["gaps"][gid]
    assert len(bl.added) == 1 and g["status"] == "scheduled" and g["backlog_id"] == bl.added[0].id
    assert "已排期" in json.dumps(patched[-1][1], ensure_ascii=False)          # result card
    resp2, job2 = _click(tmp_path, card, bl=bl)                                # tap again: already handled, no second one
    assert job2 is None and "已经处理过" in resp2["toast"]["content"] and len(bl.added) == 1


def test_bot_card_callback_routes_capgap_to_decide_thread(reg, tmp_path):
    # Red if: the bot's card callback doesn't recognise capgap buttons (tap does nothing / falls into pending-card handling) / doesn't look for gaps.json in the shared directory
    from feishu_bot import sysbot
    gid, sysfs = _proposed(tmp_path, reg)
    reg2 = dataclasses.replace(reg, principals=reg.principals + (Principal(sysbot.SYSTEM_KIND, "on_alex", "alex"),))
    v = next(b["value"] for b in _buttons(sysfs.cards[0]) if b["value"]["choice"] == "do")
    bl = FakeBacklog()
    GD_bl = GD._backlog
    try:
        GD._backlog = lambda: bl
        resp, job = B.handle_card_action({"union_id": "on_alex", "value": dict(v), "message_id": "om_plan"}, fs=FakeFs(), reg=reg2,
                                         executor=FakeEx(reg2), state=tmp_path / "system", bot_id="system", now=lambda: NOW)
        assert job is not None and "建排期" in resp["toast"]["content"]
        job()
    finally:
        GD._backlog = GD_bl
    assert len(bl.added) == 1 and G.load(tmp_path)["gaps"][gid]["status"] == "scheduled"


def test_click_skip_drops_and_non_owner_refused(reg, tmp_path):
    # Red if: Sam can tap the button / tapping 「取消」 doesn't record dropped
    gid, sysfs = _proposed(tmp_path, reg)
    resp, job = _click(tmp_path, sysfs.cards[0], owner=False)
    assert job is None and "无权限" in resp["toast"]["content"] and G.load(tmp_path)["gaps"][gid]["status"] == "proposed"
    _resp, job = _click(tmp_path, sysfs.cards[0], choice="skip")
    job()
    g = G.load(tmp_path)["gaps"][gid]
    assert g["status"] == "dropped" and "取消" in g["drop_reply"]


def test_text_reply_and_button_share_one_interrupt(reg, tmp_path):
    # Red if: typed reply and button go separate paths — reply 「可以」 creates an item, then tapping 「确认执行」 creates another
    gid, sysfs = _proposed(tmp_path, reg)
    bl = FakeBacklog()
    tag, fs = _reply(tmp_path, reg, "可以", bl)
    assert tag == "gap-reply" and len(bl.added) == 1 and "已排期" in fs.replies[0][1]
    resp, job = _click(tmp_path, sysfs.cards[0], bl=bl)
    assert job is None and len(bl.added) == 1


def test_button_words_are_in_card_text_and_yes_table():
    # Red if: button label, card hint and typed criteria written separately — label changed but hint stale / replying 「确认执行」 not recognised
    text = W.compose({"id": "cg-1", "asker_name": "Sam", "original": "x", "missing": "y"}, dict(PLAN, source="model"))
    for c in GD.CHOICES:
        assert f"「{c.label}」" in text
    assert G.is_proposal_yes(GD.word("do"))


def test_backlog_failure_on_click_returns_to_pending_with_new_round(reg, tmp_path):
    # Red if: an exception while filing is treated as unknown (stuck) / no next-round button; after the fix, tapping the same gap again creates only one
    gid, sysfs = _proposed(tmp_path, reg)

    class Boom(FakeBacklog):
        def add(self, *a, **k):
            raise RuntimeError("db down")
    patched = []
    _resp, job = _click(tmp_path, sysfs.cards[0], bl=Boom(), patched=patched)
    job()
    assert G.load(tmp_path)["gaps"][gid]["status"] == "proposed"
    card2 = patched[-1][1]
    assert "没成" in json.dumps(card2, ensure_ascii=False) and _buttons(card2)[0]["value"]["wait"] == 2
    bl = FakeBacklog()
    _resp, job = _click(tmp_path, card2, bl=bl)
    job()
    assert len(bl.added) == 1 and G.load(tmp_path)["gaps"][gid]["status"] == "scheduled"


def test_crash_after_backlog_add_resumes_without_second_backlog(reg, tmp_path, monkeypatch):
    # Red if: the process dies between mark(pushing) and write-back, and tapping again creates a second item (re-entered execute must dedup by gap id)
    gid, sysfs = _proposed(tmp_path, reg)
    bl = FakeBacklog()

    class Crash(BaseException):
        """Simulate process death (BaseException: the node's broad catch doesn't get it, checkpoint stops before execute)."""
    real_txn, died = G.txn, []

    @contextlib.contextmanager
    def dying_txn(st):
        if bl.added and not died:
            died.append(1)
            raise Crash()
        with real_txn(st) as d:
            yield d
    monkeypatch.setattr(G, "txn", dying_txn)
    _resp, job = _click(tmp_path, sysfs.cards[0], bl=bl)
    with pytest.raises(Crash):
        job()
    assert len(bl.added) == 1 and G.load(tmp_path)["gaps"][gid]["status"] == "proposed"
    resp, job = _click(tmp_path, sysfs.cards[0], bl=bl)        # tap again: thread stopped before execute (running) -> continue
    assert "接着处理" in resp["toast"]["content"]
    job()
    assert len(bl.added) == 1 and G.load(tmp_path)["gaps"][gid]["status"] == "scheduled"


def test_send_without_message_id_marks_unknown_and_never_resends(reg, tmp_path):
    # Red if: proposal card sent without reading back message_id yet recorded proposed (empty topic id, typed replies never match) / resent next round
    gid = rec(tmp_path)["gap_id"]
    fs = SendFs(mid="")
    assert W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=fs) == [f"{gid}:send-unknown"]
    assert G.load(tmp_path)["gaps"][gid]["status"] == "unknown"
    assert W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=fs) == [] and len(fs.sent) == 1


def test_checkpoint_down_before_send_keeps_gap_new_and_tick_survives(reg, tmp_path, monkeypatch):
    # Red if: NAS PG unreachable crashes the whole cron round (later gaps / progress chasing don't run) / gap wrongly marked as sent
    from gideon.adapters import flowgraph as FG2

    def down(flow):
        raise FG2.FlowError("PG 连不上")
    monkeypatch.setattr(GD, "CHECKPOINTS", down)
    gid = rec(tmp_path)["gap_id"]
    fs = SendFs()
    assert W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=fs) == [f"{gid}:propose-error:FlowError"]
    assert fs.sent == [] and G.load(tmp_path)["gaps"][gid]["status"] == "new"


def test_review1_unknown_send_then_click_schedules_and_progress_replies_there(reg, tmp_path):
    # Red if: no message_id read back, recorded unknown without the proposal -> card did arrive, tapping 「确认执行」 says "proposal changed" forever;
    # item filed but proposal topic not recorded -> progress chasing replies to an empty message id and throws
    gid = rec(tmp_path)["gap_id"]
    sysfs = SendFs(mid="")
    assert W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=sysfs) == [f"{gid}:send-unknown"]
    bl = FakeBacklog()
    _r, job = _click(tmp_path, sysfs.cards[0], bl=bl, mid="om_arrived")
    job()
    g = G.load(tmp_path)["gaps"][gid]
    assert len(bl.added) == 1 and g["status"] == "scheduled" and g["proposal_mid"] == "om_arrived" and g["proposal_by"] == "system"
    bl.added[0].status, bl.added[0].evidence = "done", "ok"
    out = SendFs()
    assert W.progress(tmp_path, SimpleNamespace(capability=lambda c: SimpleNamespace(status="enabled")), SendFs(), bl, now=NOW,
                      sys_fs=out) == [f"{gid}:notified:done"]
    assert out.replies[0][0] == "om_arrived"


def test_review1_notify_without_topic_does_not_break_the_tick(reg, tmp_path):
    # Red if: a gap without a proposal topic id; progress chasing throws and takes down later gaps this round
    bl = _Bl(status="dropped")
    gids = []
    for i, mid in enumerate(("", "om_plan2")):
        gid = rec(tmp_path, missing=["甲甲甲甲", "乙乙乙乙"][i], mid=f"om_q{i}")["gap_id"]
        with G.txn(tmp_path) as x:
            x["gaps"][gid].update(status="scheduled", backlog_id="bl-00000001", proposal_mid=mid, proposal_by="system", scheduled_at=NOW)
        gids.append(gid)
    out = SendFs()
    assert W.progress(tmp_path, reg, SendFs(), bl, now=NOW, sys_fs=out) == [f"{g}:notified:dropped" for g in gids]
    assert [r[0] for r in out.replies] == ["om_plan2"]


def test_review1_one_gap_error_does_not_stop_the_rest(reg, tmp_path):
    # Red if: replying to one gap's topic throws (Feishu down) and later gaps this round are not chased
    gids = []
    for i in range(2):
        gid = rec(tmp_path, missing=["甲甲甲甲", "乙乙乙乙"][i], mid=f"om_q{i}")["gap_id"]
        with G.txn(tmp_path) as x:
            x["gaps"][gid].update(status="scheduled", backlog_id="bl-00000001", proposal_mid=f"om_p{i}", proposal_by="system",
                                  scheduled_at=NOW)
        gids.append(gid)

    class Half(SendFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            if mid == "om_p0":
                raise ConnectionError("down")
            return super().reply_text(mid, text, key=key)
    out = Half()
    assert W.progress(tmp_path, reg, SendFs(), _Bl(status="dropped"), now=NOW, sys_fs=out) == [
        f"{gids[0]}:error:ConnectionError", f"{gids[1]}:notified:dropped"]


def test_review1_send_error_keeps_gap_new_and_next_tick_resends(reg, tmp_path):
    # Red if: a send error (network / no token / API rejects) marks the gap unknown forever,
    # or leaves a "rejected" thread so the next start gets the old thread and never sends again
    gid = rec(tmp_path)["gap_id"]

    class Flaky(SendFs):
        def __init__(self):
            super().__init__()
            self.fail = True

        def send_card(self, *a, **k):
            if self.fail:
                self.fail = False
                raise ConnectionError("refused")
            return super().send_card(*a, **k)
    fs = Flaky()
    assert W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=fs) == [f"{gid}:send-error"]
    assert G.load(tmp_path)["gaps"][gid]["status"] == "new"
    assert W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=fs) == [f"{gid}:proposed"]
    assert G.load(tmp_path)["gaps"][gid]["status"] == "proposed" and len(fs.cards) == 1


def test_review1_text_reply_continues_thread_that_died_after_send(reg, tmp_path, monkeypatch):
    # Red if: the process dies after sending the card and before the send node checkpoint (gaps.json proposed, thread next=send),
    # typed replies are never picked up, only tapping the button can move it
    gid = rec(tmp_path)["gap_id"]

    class Crash(BaseException):
        pass

    class Dies(SendFs):
        def send_card(self, *a, **k):
            r = super().send_card(*a, **k)
            with G.txn(tmp_path) as d:      # process dies after the send hook wrote proposed (written early here, then the node crashes)
                d["gaps"][gid].update(status="proposed", proposal_mid="om_plan", proposal_by="system", plan=dict(PLAN, source="model"))
            raise Crash()
    hooks = GD.GapHooks(st=tmp_path, sys_fs=Dies(), target=("on_w", "union_id"), now=NOW)
    with pytest.raises(Crash):
        GD.start(hooks, gid, dict(PLAN, source="model"), "t")
    bl = FakeBacklog()
    tag, fs = _reply(tmp_path, reg, "可以", bl)
    assert tag == "gap-reply" and len(bl.added) == 1 and "已排期" in fs.replies[-1][1]


def test_review1_writeback_failure_after_backlog_is_retryable_not_unknown(reg, tmp_path, monkeypatch):
    # Red if: item filed, writing back gaps.json throws -> recorded as unknown, thread ends, nobody chases the item
    gid, sysfs = _proposed(tmp_path, reg)
    bl = FakeBacklog()
    real_txn, hit = G.txn, []

    @contextlib.contextmanager
    def flaky_txn(st):
        if bl.added and not hit:
            hit.append(1)
            raise OSError("disk full")
        with real_txn(st) as d:
            yield d
    monkeypatch.setattr(G, "txn", flaky_txn)
    patched = []
    _r, job = _click(tmp_path, sysfs.cards[0], bl=bl, patched=patched)
    job()
    assert G.load(tmp_path)["gaps"][gid]["status"] == "proposed" and "再点一次补记" in json.dumps(patched[-1][1], ensure_ascii=False)
    _r, job = _click(tmp_path, patched[-1][1], bl=bl)
    job()
    assert len(bl.added) == 1 and G.load(tmp_path)["gaps"][gid]["status"] == "scheduled"


def test_review2_send_error_resends_same_plan_so_old_card_still_works(reg, tmp_path):
    # Red if: the send response is lost (card did arrive), the next round drafts again -> version changes, Feishu dedups by send key and returns the old card,
    # the old card's version doesn't match the new thread, tapping only says "handled", gap stuck
    gid = rec(tmp_path)["gap_id"]

    class LostAck(SendFs):
        def __init__(self):
            super().__init__()
            self.lost = True

        def send_card(self, *a, **k):
            r = super().send_card(*a, **k)            # the card reached Alex…
            if self.lost:
                self.lost = False
                raise TimeoutError("回包丢了")         # …the response was lost
            return r
    fs = LostAck()
    assert W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=fs) == [f"{gid}:send-error"]
    calls = []
    other = runner(data=dict(PLAN, title="模型第二次写的不一样"), calls=calls)
    assert W.propose(tmp_path, reg, SendFs(), run=other, now=NOW, sys_fs=fs) == [f"{gid}:proposed"]
    assert calls == []                                  # resent as is, no new proposal
    bl = FakeBacklog()
    _r, job = _click(tmp_path, fs.cards[0], bl=bl)     # tapping the first one (the deduped old card)
    assert job is not None
    job()
    assert len(bl.added) == 1 and G.load(tmp_path)["gaps"][gid]["status"] == "scheduled"


def test_review2_text_reply_while_click_is_running_says_processing(reg, tmp_path, _gap_decide_memory):
    # Red if: the button side is processing (thread lock held) and a 「确认执行」 reply says "decision unreadable… not filed" (false)
    gid, sysfs = _proposed(tmp_path, reg)
    bl = FakeBacklog()

    class Crash(BaseException):
        pass

    class Dies(FakeBacklog):
        def add(self, *a, **k):
            raise Crash()
    _r, job = _click(tmp_path, sysfs.cards[0], bl=Dies())
    with pytest.raises(Crash):
        job()                                           # thread stopped before execute (running)
    tid = FG.thread_config(GD.FLOW, gid)["configurable"]["thread_id"]
    with _gap_decide_memory.thread_lock(tid):            # the button's resume job holds the lock
        tag, fs = _reply(tmp_path, reg, "确认执行", bl)
    assert tag == "gap-reply" and "正在处理" in fs.replies[-1][1] and "没建排期" not in fs.replies[-1][1] and bl.added == []


def test_review2_gaps_write_failure_after_send_is_reconciled_next_tick(reg, tmp_path, monkeypatch):
    # Red if: card sent, writing gaps.json failed -> gap stays new, redrafted every round, tapping says "closed"
    gid = rec(tmp_path)["gap_id"]
    real = GD.settle_sent
    hit = []

    def flaky(*a, **k):
        if not hit:
            hit.append(1)
            raise OSError("disk")
        return real(*a, **k)
    monkeypatch.setattr(GD, "settle_sent", flaky)
    fs = SendFs()
    W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=fs)
    assert G.load(tmp_path)["gaps"][gid]["status"] == "proposed"      # start records it from the thread on the spot
    assert G.load(tmp_path)["gaps"][gid]["proposal_mid"] == "om_plan" and len(fs.cards) == 1
    bl = FakeBacklog()
    _r, job = _click(tmp_path, fs.cards[0], bl=bl)
    job()
    assert len(bl.added) == 1


def test_review2_leftover_rejected_thread_is_restarted(reg, tmp_path, monkeypatch):
    # Red if: last round's send rejected and deleting the thread also failed; every later start gets the old "rejected" thread and never sends
    gid = rec(tmp_path)["gap_id"]

    class Rej(SendFs):
        def send_card(self, *a, **k):
            raise ConnectionError("x")
    monkeypatch.setattr(GD, "drop", lambda gid: (_ for _ in ()).throw(OSError("pg")))
    assert W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=Rej()) == [f"{gid}:send-error"]
    fs = SendFs()
    assert W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=fs) == [f"{gid}:proposed"] and len(fs.cards) == 1


def test_legacy_text_proposal_is_adopted_on_reply(reg, tmp_path):
    # Red if: a text-DM proposal from before the redesign (gaps.json proposed, no thread) can't file on 「可以」 / proposal resent
    gid = rec(tmp_path)["gap_id"]
    with G.txn(tmp_path) as d:
        d["gaps"][gid].update(status="proposed", proposal_mid="om_old", proposal_by="system", plan=dict(PLAN, source="model"))
    bl = FakeBacklog()
    tag, fs = _reply(tmp_path, reg, "做 标题改短一点", bl, root="om_old")
    assert tag == "gap-reply" and len(bl.added) == 1 and "标题改短一点" in bl.added[0].notes
    assert G.load(tmp_path)["gaps"][gid]["status"] == "scheduled"


def test_plan_changed_after_card_makes_old_card_stale(reg, tmp_path):
    # Red if: the proposal changed after the card was sent and the old card still files (approving a version Alex didn't see)
    gid, sysfs = _proposed(tmp_path, reg)
    with G.txn(tmp_path) as d:
        d["gaps"][gid]["plan"] = dict(d["gaps"][gid]["plan"], title="换了一个方案")
    bl, patched = FakeBacklog(), []
    _r, job = _click(tmp_path, sysfs.cards[0], bl=bl, patched=patched)
    job()
    assert bl.added == [] and "改过" in json.dumps(patched[-1][1], ensure_ascii=False)


# ---------------------------------------------------------------- approval bound to the replied proposal

def test_65914ba8_in_topic_do_with_pending_card_does_not_schedule_gap(reg, tmp_path, monkeypatch):
    # Red if: the same topic has both a gap proposal and a pending card, Alex types 「做」 (without replying to either),
    # the model wrongly picks gap_confirm -> the gap is filed and dispatched. Cause: "replied to the proposal" judged by parent (typing in a topic: parent = root = proposal)
    gid, _sysfs = _proposed(tmp_path, reg)
    pend = {"om_plan": {"ts": NOW, "src": "om_x", "items": [{"cap": "ha.climate_set", "args": {}}], "actor": "alex",
                        "card_mid": "om_card", "pid": "p1", "rid": "r1"}}
    B._save(tmp_path / "pending.json", pend)
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["gap_confirm"]}))
    bl = FakeBacklog()
    tag, fs = _reply(tmp_path, reg, "做", bl, parent_id="om_plan")
    assert bl.added == [] and G.load(tmp_path)["gaps"][gid]["status"] == "proposed"
    assert tag == "gap-reply" and "按钮" in fs.replies[-1][1]
    # replying to a card other than the proposal message -> not filed either
    tag, fs = _reply(tmp_path, reg, "做", bl, parent_id="om_card", mid="om_r2")
    assert bl.added == []


def test_65914ba8_reply_on_proposal_without_competing_card_still_schedules(reg, tmp_path, monkeypatch):
    # Red if: the fix also blocks the normal path (only a proposal in the topic, typing 「可以」 doesn't file)
    gid, _sysfs = _proposed(tmp_path, reg)
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["gap_confirm"]}))
    bl = FakeBacklog()
    tag, fs = _reply(tmp_path, reg, "可以", bl, parent_id="om_plan")
    assert tag == "gap-reply" and len(bl.added) == 1


# ---------------------------------------------------------------- main graph: each conditional edge + every path

def _app(tmp, reg, **kw):
    return _flow(tmp, reg, **kw).build()


def test_every_branch_label_routes(reg, tmp_path):
    # Red if: any conditional edge destination changes (retry sends the template directly, blocked doesn't reply in topic, dry-run writes to disk)
    app = _app(tmp_path, reg)
    R = FG.route
    assert R(app, "load", {"verdict": "new"}) == "quota" and R(app, "load", {"verdict": "scheduled"}) == "track"
    assert R(app, "load", {"verdict": "proposed"}) == FG.END and R(app, "load", {"verdict": "missing"}) == FG.END
    assert R(app, "quota", {"verdict": "full"}) == FG.END and R(app, "quota", {"verdict": "ok"}) == "catalog"
    assert R(app, "catalog", {"verdict": "covered"}) == "covered" and R(app, "catalog", {"verdict": "ok"}) == "plan"
    for v, dst in (("have", "have"), ("covered", "covered"), ("template", "template"), ("retry", "retry"), ("ok", "propose")):
        assert R(app, "plan", {"verdict": v}) == dst
    for v in ("done", "undeployed", "blocked", "dropped"):
        assert R(app, "track", {"verdict": v}) == "notify"
    assert R(app, "track", {"verdict": "waiting"}) == FG.END and R(app, "track", {"verdict": "unreadable"}) == FG.END
    assert R(app, "notify", {"verdict": "asker"}) == "asker" and R(app, "notify", {"verdict": "settle"}) == "settle"
    assert R(app, "notify", {"verdict": "dry"}) == FG.END


class _Bl(FakeBacklog):
    def __init__(self, status="open", **kw):
        super().__init__()
        self.it = SimpleNamespace(id="bl-00000001", status=status, evidence="实测:能看头像", log=[{"text": "要开权限"}],
                                  notes="", title="t", **kw)

    def get(self, i):
        return self.it


def test_whole_graph_paths_cover_every_edge(reg, tmp_path, monkeypatch):
    # Red if: a conditional edge is reached by no real scenario (missing_edges non-empty) / a path's result line changed
    paths = []

    def go(sub, gid, flow, want):
        out, walk = FG.trace(flow.build(), {"gid": gid, "out": []})
        paths.append(walk)
        assert out["out"] == want, (sub, out["out"], list(walk))

    def fresh(sub, missing="读头像并看图"):
        d = tmp_path / sub
        d.mkdir()
        return d, rec(d, missing=missing, mid=f"om_{sub}")["gap_id"]      # different gap ids per scenario (one shared checkpoint)

    d, gid = fresh("cap")
    with G.txn(d) as x:
        G.day_used(x, NOW)["proposals"] = W.MAX_PROPOSALS_PER_DAY
    go("cap", gid, _flow(d, reg), ["daily-cap"])
    d, gid = fresh("cat", "需要 EXS 门户登录密码")
    go("cat", gid, _flow(d, reg, run=runner()), [f"{gid}:covered"])
    d, gid = fresh("plan-cred")
    go("plan-cred", gid, _flow(d, reg, run=runner(data=dict(PLAN, capability_id="", auth_steps=["Alex 提供 EXS 门户账号密码"]))),
       [f"{gid}:covered"])
    d, gid = fresh("retry")
    go("retry", gid, _flow(d, reg, run=runner(ok=False)), [f"{gid}:plan-retry"])
    d, gid = fresh("tpl")
    with G.txn(d) as x:
        x["gaps"][gid]["plan_first_fail"] = NOW - W.PLAN_WAIT
    go("tpl", gid, _flow(d, reg, run=runner(ok=False), sys_fs=SendFs()), [f"{gid}:proposed"])
    d, gid = fresh("have")
    bl = FakeBacklog()
    it = bl.add("已补", kind="feature")
    it.status = "done"
    go("have", gid, _flow(d, reg, run=runner(data={"already_done": it.id}), bl=bl, sys_fs=SendFs()), [f"{gid}:covered"])
    d, gid = fresh("ok")
    go("ok", gid, _flow(d, reg, run=runner(), sys_fs=SendFs()), [f"{gid}:proposed"])
    go("proposed-skip", gid, _flow(d, reg), [])                         # already proposed: main graph leaves it (awaits the decision thread)

    def sched(sub, **bl_kw):
        d, gid = fresh(sub)
        with G.txn(d) as x:
            x["gaps"][gid].update(status="scheduled", backlog_id="bl-00000001", proposal_mid="om_plan", proposal_by="system",
                                  plan={"capability_id": ""}, scheduled_at=NOW)
        return d, gid, _Bl(**bl_kw)
    d, gid, bl = sched("wait")
    go("wait", gid, _flow(d, reg, bl=bl), [f"{gid}:waiting:open"])
    d, gid, bl = sched("done", status="done")
    go("done", gid, _flow(d, reg, bl=bl), [f"{gid}:notified:done"])
    d, gid, bl = sched("dry", status="done")
    go("dry", gid, _flow(d, reg, bl=bl, real=False), [f"{gid}:dry-run"])
    d, gid, bl = sched("noask", status="done")
    go("noask", gid, _flow(d, reg, bl=bl, tell_asker=False), [f"{gid}:notified:done"])

    class Bad:
        def get(self, i):
            raise OSError("db")
    d, gid, _bl = sched("bad")
    go("bad", gid, _flow(d, reg, bl=Bad()), [f"{gid}:backlog-unreadable:OSError"])
    app = _flow(tmp_path, reg).build()
    assert FG.missing_edges(app, paths) == []


def test_decide_graph_every_edge(reg, tmp_path):
    # Red if: a conditional edge of the decision thread not reached (send rejected / proposal changed / closed / unreadable / execution failed / unknown)
    paths = []
    cp = FG.memory_checkpointer()

    def thread(sub, *, fs=None, bl=None, plan_edit=None, status=None, bl_boom=False, choice="do", unreadable=False):
        d = tmp_path / sub
        d.mkdir()
        gid = rec(d, mid=f"om_{sub}")["gap_id"]
        hooks = GD.GapHooks(st=d, sys_fs=fs or SendFs(), target=("on_w", "union_id"), now=NOW, patcher=lambda m, c: True)
        app = GD.build(hooks, cp)
        cfg = FG.thread_config(GD.FLOW, gid)
        out, walk = FG.trace(app, {"ask": gid, "plan": dict(PLAN), "text": "t", "version": GD.version_of(dict(PLAN))}, cfg)
        paths.append(walk)
        if out.get("state") == "rejected":
            return
        with G.txn(d) as x:
            if plan_edit:
                x["gaps"][gid]["plan"] = dict(x["gaps"][gid]["plan"], title=plan_edit)
            if status:
                x["gaps"][gid]["status"] = status
        if unreadable:
            def unreadable_recheck(s):
                raise OSError("db")
            hooks.recheck = unreadable_recheck
        if bl_boom:
            hooks.bl_factory = lambda: (_ for _ in ()).throw(RuntimeError("db down"))
        else:
            hooks.bl_factory = lambda: bl or FakeBacklog()
        _out, walk = FG.trace(app, {}, cfg, resume={"choice": choice})
        paths.append(walk)

    class Rej(SendFs):
        def send_card(self, *a, **k):
            from gideon.connectors.feishu import FeishuError
            e = FeishuError("bad")
            e.api = True
            raise e
    thread("rej", fs=Rej())
    thread("go")
    thread("changed", plan_edit="新方案")
    thread("closed", status="dropped")
    thread("unread", unreadable=True)
    thread("retry", bl_boom=True)

    d = tmp_path / "unk"
    d.mkdir()
    gid = rec(d, mid="om_unk")["gap_id"]
    hooks = GD.GapHooks(st=d, sys_fs=SendFs(), target=("on_w", "union_id"), now=NOW, patcher=lambda m, c: True)
    hooks.execute = lambda s: (_ for _ in ()).throw(RuntimeError("?"))   # the hook itself throws = unknown
    app = GD.build(hooks, cp)
    cfg = FG.thread_config(GD.FLOW, gid)
    FG.trace(app, {"ask": gid, "plan": dict(PLAN), "text": "t", "version": GD.version_of(dict(PLAN))}, cfg)
    _o, walk = FG.trace(app, {}, cfg, resume={"choice": "do"})
    paths.append(walk)
    assert FG.missing_edges(GD.build(GD.GapHooks(st=tmp_path), cp), paths) == []


# ---------------------------------------------------------------- flow diagram check

def test_flow_diagrams_match_design_doc(reg, tmp_path):
    # Red if: graph changed without updating the mermaid in the design doc capability-gap-flow.md
    doc = ROOT / "docs/design/capability-gap-flow.md"
    assert FG.doc_problem(_app(tmp_path, reg), doc, "capability-gap-tick") is None
    assert FG.doc_problem(GD.build(GD.GapHooks(st=tmp_path), FG.memory_checkpointer()), doc, "capability-gap") is None


# ---------------------------------------------------------------- old/new replay: same gaps, same fake model, result lines identical to the old version

def test_replay_outputs_match_pre_graph_version(reg, tmp_path):
    # Red if: the graph migration changes propose / progress result lines (cron log differs from before)
    gids = [rec(tmp_path, missing=m, mid=f"om_{i}")["gap_id"] for i, m in enumerate(("甲甲甲甲", "乙乙乙乙", "丙丙丙丙", "丁丁丁丁"))]
    out = W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW)
    assert out == [f"{g}:proposed" for g in gids[:3]] + ["daily-cap"]
