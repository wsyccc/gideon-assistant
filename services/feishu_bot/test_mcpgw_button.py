# -*- coding: utf-8 -*-
"""Public MCP one-click kill button: the button on the system-bot card only accepts the owner, goes through executor mcpgw.kill,
and replaces the card with the result; each click gets a new request_id. Chinese strings are user-facing card text (by design)."""
from __future__ import annotations

import dataclasses
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from feishu_bot.test_bot import FakeEx, ALEX, reg
from feishu_bot.test_cardconfirm import CardFs
from gideon.config import Principal
from gideon.core.executor import Outcome

ALEX_UNION = "on_alex_union"


@pytest.fixture(autouse=True)
def _fresh_card_ts():
    from gideon.mcpgw import killswitch as KS
    KS._CARD_TS.clear()               # process-level: each test acts as a fresh start
    yield
    KS._CARD_TS.clear()


def sysreg(reg):
    base = tuple(x for x in reg.principals if x.kind != "feishu_system")
    return dataclasses.replace(reg, principals=base + (Principal("feishu_system", ALEX_UNION, "alex"),
                                                       Principal("feishu_system", "on_sam", "sam")))


def pending(tmp):
    from gideon.mcpgw import killswitch as KS
    return json.loads((tmp / KS.INFLIGHT_FILE).read_text())["pending"]


def click(reg, ex, tmp, union, mid="om_kill", now=1000.0, bot_id="system", fresh=None):
    fs = CardFs()
    act = {"sender": "ou_x", "union_id": union, "message_id": mid, "value": {"mcpgw": "kill"}}
    resp, job = B.handle_card_action(act, fs=fs, reg=reg, executor=ex, state=tmp, bot_id=bot_id, now=lambda: now, fresh_executor=fresh)
    return fs, resp, job


def test_alex_click_runs_mcpgw_kill_via_executor_and_patches_result(reg, tmp_path):
    # red if: button bypasses executor mcpgw.kill / identity isn't the owner under the system bot / card not replaced with the result
    r = sysreg(reg)
    ex = FakeEx(r)
    fs, resp, job = click(r, ex, tmp_path, ALEX_UNION)
    assert job is not None and "关闭" in resp["toast"]["content"] and ex.calls == []      # ack within 3 seconds; real execution happens in the job
    assert "card" not in resp      # replacing the card in the ack would overwrite the result card the urgent thread PATCHed first
    job()
    (cid, args, kind, pid, rid), = ex.calls
    assert (cid, args, kind, pid) == ("mcpgw.kill", {"if_not_resumed_since": 1000 * 10**9}, "feishu_system", ALEX_UNION)
    assert rid.startswith("mcpgw-kill:om_kill:")     # button clicks also carry the click time (if resumed while queued, don't kill)
    (mid, card), = fs.updates
    assert mid == "om_kill" and "已关闭" in card["header"]["title"]["content"]


def test_sam_or_stranger_cannot_kill(reg, tmp_path):
    # red if: a non-owner (even the spouse, who can give commands) clicks and it executes
    r = sysreg(reg)
    for who in ("on_sam", "on_stranger"):
        ex = FakeEx(r)
        _, resp, job = click(r, ex, tmp_path, who)
        assert job is None and resp["toast"]["type"] == "error" and ex.calls == []


def test_each_click_gets_fresh_request_id(reg, tmp_path):
    # red if: request_id is fixed or ms-only (two callbacks in one ms / kill → CLI restore → click the same card again would be treated as a replay and not really kill)
    r = sysreg(reg)
    ex = FakeEx(r)
    for t in (1000.0, 1000.0, 1000.5):
        click(r, ex, tmp_path, ALEX_UNION, now=t)[2]()
    assert len({c[4] for c in ex.calls}) == 3


def test_unknown_readback_shows_unknown_card(reg, tmp_path):
    # red if: shows 'closed' although read-back is unconfirmed
    r = sysreg(reg)

    class Ex(FakeEx):
        def execute(self, cid, args, **kw):
            self.calls.append(cid)
            return Outcome("unknown", cid, "executed but read-back unconfirmed; do not re-run")
    fs, _, job = click(r, Ex(r), tmp_path, ALEX_UNION)
    job()
    assert "不明" in fs.updates[0][1]["header"]["title"]["content"]
    assert pending(tmp_path) == {}           # card honestly says 'unknown' + button remains; marker has done its job


def test_kill_job_is_urgent_and_uses_fresh_executor(reg, tmp_path):
    # red if: kill job queued on the shared single-thread pool (not urgent), or uses the worker pool's executor (Store is thread-bound)
    r = sysreg(reg)
    pool_ex, fresh_ex = FakeEx(r), FakeEx(r)
    _, _, job = click(r, pool_ex, tmp_path, ALEX_UNION, fresh=lambda: fresh_ex)
    assert getattr(job, "urgent", False)
    job()
    assert pool_ex.calls == [] and [c[0] for c in fresh_ex.calls] == ["mcpgw.kill"]


def test_listener_runs_urgent_job_off_the_pool():
    # red if: listener ignores job.urgent (still pool.submit) or doesn't pass fresh_executor
    src = (Path(__file__).parent / "listener.py").read_text()
    assert 'getattr(job, "urgent", False)' in src and "fresh_executor=lambda: _fresh_executor(reg)" in src


def test_inflight_marker_written_before_job_and_cleared_after(reg, tmp_path):
    # red if: 'in progress' not persisted before the ack (process dies after ack, nobody tells the owner after restart), or the card is changed but the marker kept
    r = sysreg(reg)
    ex = FakeEx(r)
    _, _, job = click(r, ex, tmp_path, ALEX_UNION)
    (entry,) = pending(tmp_path).values()
    assert entry["message_id"] == "om_kill" and ex.calls == []
    job()
    assert pending(tmp_path) == {}


def test_listener_recovers_in_background_thread():
    # red if: listener startup doesn't run recovery, or runs it synchronously (slow Feishu would stall the long connection and miss new urgent clicks)
    src = (Path(__file__).parent / "listener.py").read_text()
    assert "B.recover_mcpgw_kills(" in src and "target=recover_kills" in src


def test_executor_crash_card_says_unknown(reg, tmp_path):
    # red if: executor can't be built / raises and the card stays unchanged or reports success
    r = sysreg(reg)

    def boom():
        raise RuntimeError("db down")
    fs, _, job = click(r, None, tmp_path, ALEX_UNION, fresh=boom)
    job()
    assert "不明" in fs.updates[0][1]["header"]["title"]["content"] and pending(tmp_path) == {}


def test_corrupt_marker_file_is_not_overwritten(reg, tmp_path):
    # red if: a corrupt state file is treated as empty and a new task overwrites other clicks without results
    from gideon.mcpgw import killswitch as KS
    r = sysreg(reg)
    (tmp_path / KS.INFLIGHT_FILE).write_text("{broken")
    ex = FakeEx(r)
    fs, resp, job = click(r, ex, tmp_path, ALEX_UNION)
    assert (tmp_path / KS.INFLIGHT_FILE).read_text() == "{broken"     # not overwritten
    # red if: in-progress not recorded yet still acks first and runs async (click lost if the process dies): must kill synchronously, then ack
    assert job is None and [c[0] for c in ex.calls] == ["mcpgw.kill"] and fs.updates and "已执行" in resp["toast"]["content"]


def test_card_update_failure_keeps_marker(reg, tmp_path):
    # red if: marker deleted although the result card wasn't updated (Feishu API failed); owner never sees the result and restart doesn't fix it
    r = sysreg(reg)

    class BadFs(CardFs):
        def update_card(self, mid, card):
            raise RuntimeError("lark 500")
    act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_kill", "value": {"mcpgw": "kill"}}
    _, job = B.handle_card_action(act, fs=BadFs(), reg=r, executor=FakeEx(r), state=tmp_path, bot_id="system")
    job()
    assert len(pending(tmp_path)) == 1


def test_duplicate_delivery_of_same_event_runs_once(reg, tmp_path):
    # red if: Feishu redelivers the same event_id and it kills again (may have been restored meanwhile); different event_ids kill as usual
    r = sysreg(reg)
    ex = FakeEx(r)

    def go(eid):
        act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_kill", "value": {"mcpgw": "kill"}, "event_id": eid}
        return B.handle_card_action(act, fs=CardFs(), reg=r, executor=ex, state=tmp_path, bot_id="system")
    assert go("ev1")[1] is not None
    resp, job = go("ev1")
    assert job is None and "处理过" in resp["toast"]["content"]
    assert go("ev2")[1] is not None


def test_dedup_and_pending_written_in_one_atomic_file(reg, tmp_path):
    # red if: dedup table and in-progress live in two files / two writes (crash in between: redelivery seen as handled, restart finds nothing)
    from gideon.mcpgw import killswitch as KS
    r = sysreg(reg)
    act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_kill", "value": {"mcpgw": "kill"}, "event_id": "ev9"}
    B.handle_card_action(act, fs=CardFs(), reg=r, executor=FakeEx(r), state=tmp_path, bot_id="system")
    d = json.loads((tmp_path / KS.INFLIGHT_FILE).read_text())
    assert "ev9" in d["seen"] and len(d["pending"]) == 1
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith("mcpgw")] == [KS.INFLIGHT_FILE]


def test_duplicate_event_does_not_rewrite_state_file(reg, tmp_path, monkeypatch):
    # red if: duplicate deliveries also write to disk, and a write failure treats it as a new click and kills again
    from gideon.mcpgw import killswitch as KS
    r = sysreg(reg)
    act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_kill", "value": {"mcpgw": "kill"}, "event_id": "ev1"}
    B.handle_card_action(act, fs=CardFs(), reg=r, executor=FakeEx(r), state=tmp_path, bot_id="system")
    monkeypatch.setattr(KS, "write_private", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    resp, job = B.handle_card_action(act, fs=CardFs(), reg=r, executor=FakeEx(r), state=tmp_path, bot_id="system")
    assert job is None and "处理过" in resp["toast"]["content"]


def test_listener_falls_back_to_pool_if_thread_cannot_start():
    # red if: urgent thread fails to start and this kill is lost
    src = (Path(__file__).parent / "listener.py").read_text()
    i = src.index('name="mcpgw-kill").start()')
    assert "except RuntimeError" in src[i:i + 200] and "submit_job(job)" in src[i:i + 300]      # same entry for single-thread / queue modes


class FailEx(FakeEx):
    def __init__(self, reg, msg):
        super().__init__(reg)
        self.msg = msg

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, args, principal_kind, principal_id, request_id))
        return Outcome("failed", cid, self.msg)


def test_restart_rekills_with_click_time_guard_and_new_request_id(reg, tmp_path):
    # red if: restart doesn't recover / reuses the old request_id / no click time (would override a later resume) / wrong identity / card unchanged, marker kept
    r = sysreg(reg)
    click(r, FakeEx(r), tmp_path, ALEX_UNION, now=1000.0)               # acked, job never ran (process died)
    old_rid = next(iter(pending(tmp_path)))
    ex, fs = FakeEx(r), CardFs()
    assert B.recover_mcpgw_kills(tmp_path, fs=fs, reg=r, executor=lambda: ex) == 1
    ((cid, args, kind, pid, rid),) = ex.calls
    assert (cid, args, kind, pid) == ("mcpgw.kill", {"if_not_resumed_since": 1000 * 10**9}, "feishu_system", ALEX_UNION)
    assert rid != old_rid and rid.endswith(":recover") and "已关闭" in fs.updates[0][1]["header"]["title"]["content"]
    assert pending(tmp_path) == {} and B.recover_mcpgw_kills(tmp_path, fs=fs, reg=r, executor=lambda: ex) == 0


def test_restart_superseded_by_resume_says_so(reg, tmp_path):
    # red if: after a post-click resume, a rejected recovery reports 'failed' or 'closed' on the card (should say overridden by restore)
    from gideon.mcpgw import killswitch as KS
    r = sysreg(reg)
    click(r, FakeEx(r), tmp_path, ALEX_UNION, now=1000.0)
    fs = CardFs()
    B.recover_mcpgw_kills(tmp_path, fs=fs, reg=r, executor=lambda: FailEx(r, KS.SUPERSEDED_MARK + ":x"))
    assert "恢复覆盖" in fs.updates[0][1]["header"]["title"]["content"] and pending(tmp_path) == {}


def test_older_click_result_never_overwrites_newer_on_same_card(reg, tmp_path):
    # red if: on the same card, an earlier click's task (incl. restart recovery) finishing later overwrites a later click's newer result
    r = sysreg(reg)
    fs = CardFs()

    def go(t, ex):
        act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_same", "value": {"mcpgw": "kill"}}
        return B.handle_card_action(act, fs=fs, reg=r, executor=ex, state=tmp_path, bot_id="system", now=lambda: t)[1]
    old, new = go(1000.0, FailEx(r, "boom")), go(1001.0, FakeEx(r))
    new()
    old()                                                                # the earlier one finishes later
    assert len(fs.updates) == 1 and "已关闭" in fs.updates[0][1]["header"]["title"]["content"] and pending(tmp_path) == {}


def test_card_lock_serializes_card_updates():
    # red if: card update doesn't take _CARD_LOCK (window between 'is there a newer result' check and the update)
    import threading as th
    from gideon.mcpgw import killswitch as KS
    order = []
    KS._CARD_LOCK.acquire()
    t = th.Thread(target=lambda: KS._clear_if_patched(None, "k", "om_x", {"n": 1}, lambda m, c: order.append("live") or True, click_ts=5.0))
    t.start()
    t.join(0.2)
    order.append("other-done")
    KS._CARD_LOCK.release()
    t.join(2)
    assert order == ["other-done", "live"]


def test_click_time_taken_once_for_record_and_guard(reg, tmp_path):
    # red if: in-progress record and execution args each read the clock separately (a resume in between would be treated as before the click)
    r = sysreg(reg)
    ticks = iter([1000.0, 1000.5, 1001.0, 1001.5])
    ex = FakeEx(r)
    act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_t", "value": {"mcpgw": "kill"}}
    _, job = B.handle_card_action(act, fs=CardFs(), reg=r, executor=ex, state=tmp_path, bot_id="system", now=lambda: next(ticks))
    (e,) = pending(tmp_path).values()
    job()
    assert ex.calls[0][1]["if_not_resumed_since"] == e["ts_ns"] == 1000 * 10**9


def test_card_order_survives_restart(reg, tmp_path):
    # red if: card ordering is in memory only: early click's card update fails and stays pending, later click succeeds, restart recovery overwrites the newer result
    from gideon.mcpgw import killswitch as KS
    r = sysreg(reg)

    class BadFs(CardFs):
        def update_card(self, mid, card):
            raise RuntimeError("lark 500")

    def go(t, fs):
        act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_same", "value": {"mcpgw": "kill"}}
        return B.handle_card_action(act, fs=fs, reg=r, executor=FakeEx(r), state=tmp_path, bot_id="system", now=lambda: t)[1]
    go(1000.0, BadFs())()                    # early click: killed but card not updated → stays pending
    go(1001.0, CardFs())()                   # late click: updated
    KS._CARD_TS.clear()                      # restart: memory gone
    fs = CardFs()
    B.recover_mcpgw_kills(tmp_path, fs=fs, reg=r, executor=lambda: FakeEx(r))
    assert fs.updates == [] and pending(tmp_path) == {}


def test_click_time_uses_lark_event_create_time(reg, tmp_path):
    # red if: click time = local callback receipt time (a delayed old click from Feishu would be treated as newer than a later resume)
    r = sysreg(reg)
    ex = FakeEx(r)
    act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_e", "value": {"mcpgw": "kill"}, "event_ms": 990_000}
    _, job = B.handle_card_action(act, fs=CardFs(), reg=r, executor=ex, state=tmp_path, bot_id="system", now=lambda: 1000.0)
    job()
    assert ex.calls[0][1]["if_not_resumed_since"] == 990 * 10**9 + 10**6 - 1      # a millisecond is taken as its last nanosecond
    src = (Path(__file__).parent / "listener.py").read_text()
    assert '"create_time"' in src and '"event_ms"' in src


def test_resume_in_same_ms_as_click_does_not_veto_kill(reg, tmp_path):
    # red if: Feishu ms click time taken as the start of the ms — a click after a resume within the same ms is treated as earlier and not killed, leaving the endpoint open
    from gideon.mcpgw.state import State
    r = sysreg(reg)
    ex = FakeEx(r)
    act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_ms", "value": {"mcpgw": "kill"}, "event_ms": 990_000}
    _, job = B.handle_card_action(act, fs=CardFs(), reg=r, executor=ex, state=tmp_path, bot_id="system", now=lambda: 1000.0)
    job()
    since = ex.calls[0][1]["if_not_resumed_since"]
    st = State(tmp_path / "gw", now=lambda: 990.0005)          # resume falls in the middle of the click's millisecond
    st.set_kill(False)
    assert st.resumed_at_ns() == 990_000_500_000
    assert st.set_kill(True, unless_resumed_after=since) and st.killed()
    st.set_kill(False)                                         # resume in the next ms: the click really is earlier, don't kill
    st2 = State(tmp_path / "gw2", now=lambda: 990.001)
    st2.set_kill(False)
    assert not st2.set_kill(True, unless_resumed_after=since)


def test_two_clicks_same_ms_older_never_overwrites_newer(reg, tmp_path):
    # red if: two clicks on one card in the same ms with same-kind results → equal order; the earlier task finishing later overwrites the later result card (tie-break by receipt order)
    r = sysreg(reg)
    fs = CardFs()

    def go(ex):
        act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_tie", "value": {"mcpgw": "kill"}, "event_ms": 1_000_000}
        return B.handle_card_action(act, fs=fs, reg=r, executor=ex, state=tmp_path, bot_id="system", now=lambda: 1000.5)[1]
    old, new = go(FailEx(r, "boom-old")), go(FailEx(r, "boom-new"))
    new()
    old()
    assert len(fs.updates) == 1 and "boom-new" in json.dumps(fs.updates[0][1], ensure_ascii=False) and pending(tmp_path) == {}
    from gideon.mcpgw import killswitch as KS                  # after restart (memory gone), recovering the earlier same-ms click doesn't overwrite either
    KS._CARD_TS.clear()
    assert json.loads((tmp_path / KS.INFLIGHT_FILE).read_text())["card_ts"]["om_tie"]["seq"] > 0


def test_same_ms_success_never_masks_failure_regardless_of_arrival(reg, tmp_path):
    # red if: same-ms clicks ordered only by local receipt — with out-of-order Feishu delivery, the truly earlier 'closed' overwrites the later failure, falsely reporting closed
    r = sysreg(reg)
    for order in ("fail_first", "ok_first"):
        fs, st = CardFs(), tmp_path / order
        st.mkdir()

        def go(ex):
            act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_mix", "value": {"mcpgw": "kill"}, "event_ms": 1_000_000}
            return B.handle_card_action(act, fs=fs, reg=r, executor=ex, state=st, bot_id="system", now=lambda: 1000.5)[1]
        a, b = (go(FailEx(r, "boom")), go(FakeEx(r))) if order == "fail_first" else (go(FakeEx(r)), go(FailEx(r, "boom")))
        a()
        b()
        assert "已关闭" not in fs.updates[-1][1]["header"]["title"]["content"], order


def test_same_ms_failure_first_even_when_local_receipt_clips_click_time(reg, tmp_path):
    # red if: card ordering uses click times clamped by local receipt time — two same-ms clicks (local clock within that ms) get different times,
    # bypassing same-ms non-success priority; the earlier click's 'closed' overwrites the failure
    r = sysreg(reg)
    fs = CardFs()

    def go(ex, local):
        act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_clip", "value": {"mcpgw": "kill"}, "event_ms": 1_000_000}
        return B.handle_card_action(act, fs=fs, reg=r, executor=ex, state=tmp_path, bot_id="system", now=lambda: local)[1]
    fail = go(FailEx(r, "boom"), 1000.0002)
    ok = go(FakeEx(r), 1000.0007)                               # local receipt times all within the click's ms, but clamping makes them differ
    fail()
    ok()
    assert "已关闭" not in fs.updates[-1][1]["header"]["title"]["content"]


def test_lark_clock_ahead_leaves_no_future_card_order(reg, tmp_path):
    # red if: card ordering uses Feishu create_time without local clamping — with Feishu's clock 5s fast a success leaves a 'future' order,
    # and a later real click that fails is skipped as stale; the card still falsely says closed
    r = sysreg(reg)
    fs = CardFs()

    def go(ex, local, ev):
        act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_fut", "value": {"mcpgw": "kill"}, "event_ms": ev}
        return B.handle_card_action(act, fs=fs, reg=r, executor=ex, state=tmp_path, bot_id="system", now=lambda: local)[1]
    go(FakeEx(r), 1000.0, 1_005_000)()                          # Feishu clock 5 seconds fast
    go(FailEx(r, "boom"), 1002.0, 1_002_000)()                  # a real click two seconds later, failed
    assert "已关闭" not in fs.updates[-1][1]["header"]["title"]["content"]


def test_legacy_fractional_card_ts_same_ms_does_not_mask_failure(reg, tmp_path):
    # red if: card_ts persisted before the upgrade (float seconds with sub-ms fraction) isn't rounded to the ms bucket — a new same-ms failure sorts before the old success and is skipped
    from gideon.mcpgw import killswitch as KS
    r = sysreg(reg)
    (tmp_path / KS.INFLIGHT_FILE).write_text(json.dumps({"pending": {}, "seen": {}, "card_ts": {"om_old": 1000.0007}}))
    fs = CardFs()
    act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_old", "value": {"mcpgw": "kill"}, "event_ms": 1_000_000}
    B.handle_card_action(act, fs=fs, reg=r, executor=FailEx(r, "boom"), state=tmp_path, bot_id="system", now=lambda: 1000.5)[1]()
    assert fs.updates and "已关闭" not in fs.updates[-1][1]["header"]["title"]["content"]


def test_confirm_card_button_routes_to_mcp_confirm_with_owner_flag(reg, tmp_path, monkeypatch):
    # Red if: the confirm card button is not wired (click says expired) / non-Alex counts as owner / Elsa's side accepts it too (the card goes only to the system bot)
    from gideon.mcpgw import confirm as CF
    r = sysreg(reg)
    got = []
    monkeypatch.setattr(CF, "handle_action", lambda v, **kw: got.append((v["choice"], kw["is_owner"], kw["message_id"])) or ({"toast": {}}, None))
    act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_c", "value": {"mcpconfirm": "mc-0123456789ab", "choice": "do"}}
    for union in (ALEX_UNION, "on_sam"):
        B.handle_card_action({**act, "union_id": union}, fs=CardFs(), reg=r, executor=FakeEx(r), state=tmp_path, bot_id="system")
    assert got == [("do", True, "om_c"), ("do", False, "om_c")]
    B.handle_card_action(act, fs=CardFs(), reg=r, executor=FakeEx(r), state=tmp_path, bot_id="elsa")
    assert len(got) == 2
