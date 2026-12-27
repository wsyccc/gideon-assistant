# -*- coding: utf-8 -*-
"""Decision card notify.owner_decide as a LangGraph graph + generic decision nodes (manuals docs/design/decide-graph.md, owner-decide.md).

The decision card tests from test_ownerdm.py moved here (unchanged behaviour keeps its asserts; file state replaced by thread snapshots), plus:
every conditional edge route, whole-graph trace + missing_edges == [], flow chart reconciliation, and regression locks for leftovers fixed along the way
(re-checks on press, double tap / redelivery, button wording from the same source as the criterion). In-memory checkpoints + fake Feishu + fake executor throughout, no network."""
from __future__ import annotations

import contextlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace as N

import pytest

from gideon import decidegraph as DG
from gideon import ownerdecide as OD
from gideon.adapters import flowgraph as FG
from gideon.connectors.feishu import FeishuError
from gideon.core.executor import BeforeEffectError, Outcome
from gideon.core.store import Receipt

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs/design/decide-graph.md"
BID = "bl-1234abcd"
DEC = {"backlog": BID, "title": "node 跨主版本升级要你拍板", "body": "node 22 → 24\n```\nbrew upgrade node\n```", "source": "dev-harness"}


class FakeBl:
    def __init__(self, status="open", title="升级 node 22 → 24", err=None):
        self.item = N(id=BID, status=status, title=title, notes="", acceptance="")
        self.err = err

    def read_back(self, bid):
        if self.err:
            raise self.err
        return self.item if bid == BID else None


class Fs:
    """Fake system bot: takes cards, reads back by id."""

    def __init__(self, err=None, on_send=None):
        self.cards, self.err, self.on_send = [], err, on_send

    def send_card(self, rid, card, *, key, id_type="open_id"):
        if self.on_send:
            self.on_send(card)
        if self.err:
            raise self.err
        self.cards.append((rid, id_type, card, key))
        return {"message_id": "om_1"}

    def get_message_raw(self, mid, raw_card=False):
        return {"message_id": mid}


class RunEx:
    def __init__(self, status="succeeded", result=None, hook=None):
        self.calls, self.status, self.result, self.hook = [], status, result, hook

    def __call__(self, cap, params, rid):
        self.calls.append((cap, params, rid))
        if self.hook:
            self.hook()
        res = self.result if self.result is not None else ({"queued": [params.get("ids")], "skipped": {}} if cap == "queue.add" else {"id": params.get("id")})
        rec = Receipt(rid, cap, "write", params, "alex", "x", self.status, "", "", result=res)
        return Outcome(self.status, cap, "" if self.status == "succeeded" else "没成", receipt=rec)


class Crash(BaseException):
    """Simulates the process dying inside the executor (BaseException: the node's broad catch cannot take it, the checkpoint stops before execute)."""


def _ctx(fs=None, bl=None, rid="rid-dec-1", cp=None):
    cp = cp or FG.memory_checkpointer()
    return N(request_id=rid, store=None, cp=cp, owner_decide_checkpoints=lambda flow: contextlib.nullcontext(cp),
             owner_decide_target=(fs or Fs(), N(receive_id="on_w", id_type="union_id")), backlog=bl or FakeBl(), patched=[])


@pytest.fixture(autouse=True)
def _no_dev_session(monkeypatch):
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)


def _sent(on_do="queue", **kw):
    ctx = _ctx(**kw)
    out = OD.owner_decide({**DEC, "on_do": on_do}, ctx)
    return ctx, out["ask_id"]


def _latest_buttons(ctx) -> list[dict]:
    sent = ctx.owner_decide_target[0].cards
    for card in reversed(([sent[0][2]] if sent else []) + [c for _m, c in ctx.patched]):
        acts = [e for e in card["elements"] if e["tag"] == "action"]
        if acts:
            return acts[0]["actions"]
    raise AssertionError("no card with buttons")


def _value(ctx, choice="do") -> dict:
    return dict(next(b["value"] for b in _latest_buttons(ctx) if b["value"]["choice"] == choice))


def _click(ctx, ask, choice="do", owner=True, run=None, mid="om_1", bl=None, event_id="", value=None):
    v = value if value is not None else _value(ctx, choice)
    return OD.handle_action(v, is_owner=owner, message_id=mid, run=run or RunEx(), patch=lambda m, c: ctx.patched.append((m, c)),
                            event_id=event_id, backlog=bl or FakeBl(), checkpoints=ctx.owner_decide_checkpoints)


def _st(ctx, ask):
    return OD.status(ask, ctx.owner_decide_checkpoints)


def _txt(card) -> str:
    return json.dumps(card, ensure_ascii=False)


# ---------------------------------------------------------------- sending the card (original tests)

def test_owner_decide_sends_card_with_buttons_and_verifies():
    # Red if: the card has no 做 / 不做 buttons, the button payload lacks item id / thread_id / round / version; sent before the order is recorded; verify does not read the message back
    ctx = _ctx()
    out = OD.owner_decide(dict(DEC), ctx)
    (to, idt, card, key), = ctx.owner_decide_target[0].cards
    acts = next(e for e in card["elements"] if e["tag"] == "action")["actions"]
    ask = out["ask_id"]
    assert [(b["text"]["content"], b["value"]["choice"]) for b in acts] == [("做", "do"), ("不做", "skip")]
    assert all(b["value"]["ownerdecide"] == ask and b["value"]["thread"] == f"owner-decide:{ask}" and b["value"]["wait"] == 1
               and b["value"]["ver"] == OD.version_of(FakeBl().item) for b in acts)
    assert card["config"]["update_multi"] and "brew upgrade node" in _txt(card) and key == f"owner-decide:{ask}"
    rec = _st(ctx, ask)
    assert rec["state"] == "pending" and rec["message_id"] == out["message_id"] == "om_1"
    ok, ev = OD.verify_decide(DEC, out, ctx)
    assert ok and ev["readback"] == "ok"
    assert OD.owner_decide(dict(DEC), ctx)["existing"] and len(ctx.owner_decide_target[0].cards) == 1   # same request_id is not sent again


@pytest.mark.parametrize("bl,why", [(FakeBl(status="done"), "done"), (FakeBl(title="开放公网端口给 Grok"), "公网"),
                                    (FakeBl(err=RuntimeError("db")), "backlog DB")])
def test_owner_decide_refuses_before_sending(bl, why):
    # Red if: the card is still sent for a done / risky (queue.add will not queue) / unreadable item; the refused thread is kept (the same request cannot start after a fix)
    ctx = _ctx(bl=bl)
    with pytest.raises(BeforeEffectError, match=why):
        OD.owner_decide(dict(DEC), ctx)
    assert ctx.owner_decide_target[0].cards == [] and _st(ctx, OD.ask_id_for("rid-dec-1")) is None
    with pytest.raises(BeforeEffectError, match="not in the backlog"):
        OD.owner_decide({**DEC, "backlog": "bl-00000000"}, _ctx())


def test_refused_then_fixed_same_request_sends():
    # Red if: the refused thread is not deleted and the same request_id keeps getting the old "refused" after the item is reopened
    cp = FG.memory_checkpointer()
    with pytest.raises(BeforeEffectError):
        OD.owner_decide(dict(DEC), _ctx(bl=FakeBl(status="done"), cp=cp))
    ctx = _ctx(cp=cp)
    assert OD.owner_decide(dict(DEC), ctx)["message_id"] == "om_1" and len(ctx.owner_decide_target[0].cards) == 1


def test_owner_decide_api_reject_is_failed_network_is_unknown():
    # Red if: a clear rejection by Feishu is recorded unknown (caller dares not retry) / a network error recorded failed (retry sends two)
    from gideon.connectors._remote import RemoteOutcomeUnknown
    rej = FeishuError("bad card")
    rej.api = True
    ctx = _ctx(fs=Fs(err=rej))
    with pytest.raises(BeforeEffectError, match="rejected"):
        OD.owner_decide(dict(DEC), ctx)
    assert _st(ctx, OD.ask_id_for("rid-dec-1")) is None
    net = _ctx(fs=Fs(err=FeishuError("timeout")), rid="rid-net")
    with pytest.raises(RemoteOutcomeUnknown):
        OD.owner_decide(dict(DEC), net)
    assert _st(net, OD.ask_id_for("rid-net"))["state"] == "pending"      # the card may have arrived: keep waiting, a button press is accepted


def test_owner_decide_dev_session_is_dry_run(monkeypatch):
    # Red if: a dev session really sends a decision card without real
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "sess-1")
    ctx = _ctx()
    with pytest.raises(BeforeEffectError, match="dry-run"):
        OD.owner_decide(dict(DEC), ctx)
    assert ctx.owner_decide_target[0].cards == []
    marks = []
    ctx.store = N(count_attempts=lambda cap, sid, since_iso: len(marks), mark_attempt=lambda cap, sid: marks.append(sid))
    OD.owner_decide({**DEC, "real": True}, ctx)
    with pytest.raises(BeforeEffectError, match="limit"):
        OD.owner_decide({**DEC, "real": True}, N(**{**vars(ctx), "request_id": "rid-2"}))


def test_long_body_rejected_not_truncated():
    # Red if: an over-long body is silently truncated and Alex decides on a card missing later conditions / commands
    ctx = _ctx()
    with pytest.raises(BeforeEffectError, match="truncated"):
        OD.owner_decide({**DEC, "body": "x" * (OD.BODY_MAX + 1)}, ctx)
    assert ctx.owner_decide_target[0].cards == []
    ok_body = ("y" * 99 + "\n") * (OD.BODY_MAX // 100)
    out = OD.owner_decide({**DEC, "body": ok_body}, ctx)
    assert _st(ctx, out["ask_id"])["body"] == ok_body
    with pytest.raises(BeforeEffectError, match="body line"):
        OD.owner_decide({**DEC, "body": "z" * (OD.LINE_MAX + 1)}, N(**{**vars(ctx), "request_id": "rid-line"}))


def test_blocked_backlog_only_for_note():
    # Red if: a blocked item also gets a "做 = queue" card (dispatcher only picks open, the queued item is never picked and the card's promise fails)
    with pytest.raises(BeforeEffectError, match="blocked"):
        OD.owner_decide(dict(DEC), _ctx(bl=FakeBl(status="blocked")))
    assert OD.owner_decide({**DEC, "on_do": "note"}, _ctx(bl=FakeBl(status="blocked"), rid="rid-note"))["on_do"] == "note"


def test_capability_registered_server_only_with_verify():
    # Red if: the capability has no verify / is not on server (button callbacks only reach the long connection on server)
    from gideon.config import registry
    c = registry().capability("notify.owner_decide")
    assert c.kind == "write" and list(c.runs_on) == ["server"] and c.verify == "gideon.ownerdecide:verify_decide"


# ---------------------------------------------------------------- pressing buttons (original tests)

def test_click_do_queues_backlog_via_executor_and_patches_card():
    # Red if: pressing 做 skips the executor queue.add(only_open) / request_id not fixed / card not replaced with the result / a second press executes again
    ctx, ask = _sent()
    run = RunEx()
    resp, job = _click(ctx, ask, run=run)
    assert job is not None and run.calls == [] and "入队" in resp["toast"]["content"]     # reply within 3s first, real execution in the job
    job()
    assert run.calls == [("queue.add", {"ids": BID, "only_open": True}, f"owner-decide:{ask}:do:1")]
    (mid, card), = ctx.patched
    assert mid == "om_1" and "已入队" in _txt(card) and not any(e["tag"] == "action" for e in card["elements"])
    assert _st(ctx, ask)["state"] == "done"
    resp2, job2 = _click(ctx, ask, run=run, value=_value_of_first(ctx))
    assert job2 is None and "已经处理过" in resp2["toast"]["content"]
    assert _click(ctx, ask, choice="skip", run=run, value=_value_of_first(ctx, "skip"))[1] is None and len(run.calls) == 1


def _value_of_first(ctx, choice="do") -> dict:
    card = ctx.owner_decide_target[0].cards[0][2]
    return dict(next(b["value"] for e in card["elements"] if e["tag"] == "action" for b in e["actions"] if b["value"]["choice"] == choice))


def test_click_skip_only_notes():
    # Red if: pressing 不做 still queues / records nothing
    ctx, ask = _sent()
    run = RunEx()
    _click(ctx, ask, choice="skip", run=run)[1]()
    (cap, params, rid), = run.calls
    assert cap == "backlog.note" and params["id"] == BID and "「不做」" in params["text"] and ask in params["text"]


def test_non_owner_and_unknown_ask_rejected():
    # Red if: Sam / a stranger can decide; it executes when the item is not found / the card id does not match
    ctx, ask = _sent()
    for kw in ({"owner": False}, {"mid": "om_other"}):
        assert _click(ctx, ask, **kw)[1] is None
    resp, job = _click(ctx, ask, value={**_value(ctx), "ownerdecide": "od-nope", "thread": "owner-decide:od-nope"})
    assert job is None and "找不到" in resp["toast"]["content"]


def test_failed_run_goes_back_to_pending_with_new_request_id():
    # Red if: after a failure before the side effect the item is stuck / the next press reuses the request_id (executor replays the old failure) / the card does not switch to next-round buttons
    ctx, ask = _sent()
    _click(ctx, ask, run=RunEx(status="failed"))[1]()
    assert _st(ctx, ask)["state"] == "pending" and "没成" in _txt(ctx.patched[0][1])
    assert _value(ctx)["wait"] == 2
    run = RunEx()
    _click(ctx, ask, run=run)[1]()
    assert run.calls[0][2] == f"owner-decide:{ask}:do:2"


def test_unknown_run_is_not_released_again():
    # Red if: an unknown outcome still allows pressing again (may queue / record twice)
    ctx, ask = _sent()
    _click(ctx, ask, run=RunEx(status="unknown"))[1]()
    assert _st(ctx, ask)["state"] == "unknown" and "别再点" in _txt(ctx.patched[0][1])
    assert _click(ctx, ask, value=_value_of_first(ctx))[1] is None


def test_queue_skipped_shows_reason():
    # Red if: queue.add succeeds but skips this item (done / risky / not open) and the card still says "已入队"
    ctx, ask = _sent()
    _click(ctx, ask, run=RunEx(result={"queued": [], "skipped": {BID: "已经是 done"}}))[1]()
    assert "没入队" in _txt(ctx.patched[0][1]) and "已经是 done" in _txt(ctx.patched[0][1])


def test_sending_unknown_is_claimable_and_takes_message_id():
    # Red if: the send reply was lost (unknown) and pressing only gets "handled / not found", never executable; card id not filled in
    from gideon.connectors._remote import RemoteOutcomeUnknown
    seen = {}
    fs = Fs(err=FeishuError("timeout"), on_send=lambda card: seen.setdefault("card", card))
    ctx = _ctx(fs=fs)
    with pytest.raises(RemoteOutcomeUnknown):
        OD.owner_decide(dict(DEC), ctx)
    ask = OD.ask_id_for("rid-dec-1")
    v = next(b["value"] for e in seen["card"]["elements"] if e["tag"] == "action" for b in e["actions"] if b["value"]["choice"] == "do")
    run = RunEx()
    _, job = _click(ctx, ask, run=run, mid="om_late", value=dict(v))
    job()
    assert run.calls[0][0] == "queue.add" and _st(ctx, ask)["message_id"] == "om_late" and ctx.patched[0][0] == "om_late"


def test_redelivered_event_after_failure_does_not_rerun():
    # Red if: after a failed execution returns to pending, Feishu redelivering the same press counts as a new one and executes again with a new request_id
    ctx, ask = _sent()
    first = _value(ctx)
    run = RunEx(status="failed")
    _click(ctx, ask, run=run, event_id="ev-1", value=first)[1]()
    resp2, job2 = _click(ctx, ask, run=run, event_id="ev-1", value=first)
    assert job2 is None and "处理过" in resp2["toast"]["content"] and len(run.calls) == 1
    assert _click(ctx, ask, run=RunEx(), event_id="ev-2")[1] is not None


def test_click_during_send_does_not_execute_then_works_once():
    # Red if: Alex pressing 做 before the send reply returns executes, then the send thread sets the item back to pending (one card executes twice)
    run, box = RunEx(), {}

    def early(card):
        v = next(b["value"] for e in card["elements"] if e["tag"] == "action" for b in e["actions"] if b["value"]["choice"] == "do")
        resp, job = _click(box["ctx"], v["ownerdecide"], run=run, mid="", value=dict(v))
        box["resp"] = resp
        if job:
            job()
    ctx = box["ctx"] = _ctx(fs=Fs(on_send=early))
    out = OD.owner_decide(dict(DEC), ctx)
    assert run.calls == [] and _st(ctx, out["ask_id"])["state"] == "pending"
    _click(ctx, out["ask_id"], run=run)[1]()
    assert len(run.calls) == 1 and _click(ctx, out["ask_id"], run=run, value=_value_of_first(ctx))[1] is None


def test_click_time_backlog_not_open_is_not_queued():
    # Red if: the item is blocked / done after the card went out and 做 still runs queue.add, promising auto dispatch the dispatcher will not do
    ctx, ask = _sent()
    run = RunEx()
    _click(ctx, ask, run=run, bl=FakeBl(status="blocked"))[1]()
    assert run.calls == [] and "没入队" in _txt(ctx.patched[0][1]) and _st(ctx, ask)["state"] == "done"


def test_chunks_reopen_with_same_fence():
    # Red if: a ~~~ fence across blocks gets closed with ``` and the following command blocks break
    body = "~~~bash\n" + "\n".join(f"echo {i} " + "x" * 80 for i in range(40)) + "\n~~~\n结尾"
    cs = OD._chunks(body)
    assert len(cs) > 1 and all("```" not in c for c in cs) and cs[1].startswith("~~~bash")


# ---------------------------------------------------------------- leftovers fixed along the way (red -> green regression locks)

def test_e3cf3902_1_crash_after_effect_reads_receipt_not_backlog():
    # Red if: the process died inside queue.add (queued, dispatcher already doing it) and pressing again re-checks the item first
    # and wrongly reports "not open, not queued"; or uses a new request_id (executor idempotency lost, may queue twice)
    ctx, ask = _sent()
    crashing = RunEx(hook=lambda: (_ for _ in ()).throw(Crash()))
    _, job = _click(ctx, ask, run=crashing)
    with pytest.raises(Crash):
        job()
    assert _st(ctx, ask)["state"] == "pushing"
    run = RunEx()
    resp, job2 = _click(ctx, ask, run=run, bl=FakeBl(status="doing"), value=_value_of_first(ctx))
    assert "接着处理" in resp["toast"]["content"]
    job2()
    assert run.calls == [("queue.add", {"ids": BID, "only_open": True}, f"owner-decide:{ask}:do:1")]
    assert "已入队" in _txt(ctx.patched[-1][1]) and _st(ctx, ask)["state"] == "done"


def test_e3cf3902_1_unreadable_backlog_goes_back_before_effect():
    # Red if: an unreadable backlog on 做 still executes / leaves the item stuck; after returning to pending the next press keeps the request_id
    ctx, ask = _sent()
    run = RunEx()
    _click(ctx, ask, run=run, bl=FakeBl(err=RuntimeError("db")))[1]()
    assert run.calls == [] and _st(ctx, ask)["state"] == "pending" and "读不了" in _txt(ctx.patched[0][1])
    _click(ctx, ask, run=run)[1]()
    assert run.calls[0][2] == f"owner-decide:{ask}:do:2"


def test_e3cf3902_2_queue_add_asks_only_open():
    # Red if: the item turns blocked between the open check and the queue.add write and is still queued -- 做 must make queue.add re-check open inside the lock
    assert OD.plan({"backlog": BID}, "od-x", "do") == ("queue.add", {"ids": BID, "only_open": True})


def test_e3cf3902_3_changed_backlog_voids_old_card():
    # Red if: title / scope changed after the card went out and pressing the old card approves the new version
    ctx, ask = _sent()
    run = RunEx()
    _click(ctx, ask, run=run, bl=FakeBl(title="升级 node 22 → 26(改了范围)"))[1]()
    assert run.calls == [] and "作废" in _txt(ctx.patched[0][1]) and _st(ctx, ask)["state"] == "done"
    assert OD.version_of(FakeBl(status="doing").item) == OD.version_of(FakeBl().item)   # a status change (queueing does it) is not a version change


def test_e3cf3902_3_forged_version_not_accepted():
    # Red if: a payload version that differs from the item's (old / forged card) can consume the wait
    ctx, ask = _sent()
    resp, job = _click(ctx, ask, value={**_value(ctx), "ver": "000000000000"})
    assert job is None and _st(ctx, ask)["state"] == "pending"


def test_e6c70fc0_double_click_runs_once():
    # Red if: a double tap executes again while the first is still running / raises "is running elsewhere"
    ctx, ask = _sent()
    gate, started = threading.Event(), threading.Event()
    run = RunEx(hook=lambda: (started.set(), gate.wait(5)))
    v = _value(ctx)
    _, job1 = _click(ctx, ask, run=run, value=v)
    t = threading.Thread(target=job1)
    t.start()
    assert started.wait(5)
    _, job2 = _click(ctx, ask, run=run, value=v)
    if job2:
        job2()
    gate.set()
    t.join(5)
    assert len(run.calls) == 1 and len(ctx.patched) == 1


def test_legacy_card_without_wait_is_refused():
    # Red if: an old-format card (no round in the button value) executes, or says "not found" and leaves people puzzled
    ctx, ask = _sent()
    resp, job = _click(ctx, ask, value={"ownerdecide": ask, "choice": "do"})
    assert job is None and "旧拍板卡" in resp["toast"]["content"]


def test_c0268f85_button_words_single_source():
    # Red if: card wording and buttons / criterion are written separately -- change a button word and hint, result card and backlog note keep the old one
    ctx, ask = _sent()
    card = ctx.owner_decide_target[0].cards[0][2]
    labels = {c.key: c.label for c in OD.CHOICES}
    btn = {b["value"]["choice"]: b["text"]["content"] for e in card["elements"] if e["tag"] == "action" for b in e["actions"]}
    assert btn == labels and all(f"按「{w}」" in _txt(card) for w in labels.values())
    alt = (DG.Choice("do", "批准", "primary"), DG.Choice("skip", "驳回"))
    old = OD.CHOICES
    try:
        OD.CHOICES = alt
        OD._SPEC.choices = alt
        assert "按「批准」" in OD._what({"backlog": BID}) and "「驳回」" in OD.plan({"backlog": BID}, "od-x", "skip")[1]["text"]
    finally:
        OD.CHOICES = old
        OD._SPEC.choices = old


# ---------------------------------------------------------------- graph: every conditional edge, whole graph, flow chart

def _app(cp=None, **hk):
    return OD.build(OD.OwnerHooks(**hk), cp or FG.memory_checkpointer())


@pytest.mark.parametrize("src,state,dst", [
    ("check", {"state": "refused"}, FG.END), ("check", {"version": "v"}, "record"),
    ("send", {"sent": "ok"}, "wait"), ("send", {"sent": "unknown"}, "wait"), ("send", {"sent": "rejected"}, FG.END),
    ("recheck", {"verdict": "ok"}, "mark"), ("recheck", {"verdict": "changed"}, "finish"),
    ("recheck", {"verdict": "closed"}, "finish"), ("recheck", {"verdict": "unreadable"}, "again"),
    ("execute", {"status": "succeeded"}, "finish"), ("execute", {"status": "skipped"}, "finish"),
    ("execute", {"status": "failed"}, "again"), ("execute", {"status": "rejected"}, "again"),
    ("execute", {"status": "unknown"}, "finish"), ("execute", {"status": "running"}, "finish"),
])
def test_each_branch(src, state, dst):
    # Red if: any conditional edge changes target (card sent after refusal, executed after version change, not back to pending on failure, unknown taken as success...)
    assert FG.route(_app(), src, state) == dst


def _trace_all() -> list:
    paths = []
    rej = FeishuError("bad")
    rej.api = True
    cases = [  # (send hook, item, item at press time, executor result)
        ("refused", FakeBl(status="done"), None, None),
        ("rejected", FakeBl(), None, None),
        ("ok", FakeBl(), FakeBl(), "succeeded"),
        ("unknown", FakeBl(), FakeBl(title="改了"), None),
        ("ok", FakeBl(), FakeBl(status="blocked"), None),
        ("ok", FakeBl(), FakeBl(err=RuntimeError("db")), None),
        ("ok", FakeBl(), FakeBl(), "failed"),
        ("ok", FakeBl(), FakeBl(), "skipped-q"),
        ("ok", FakeBl(), FakeBl(), "unknown"),
    ]
    for i, (send, bl, click_bl, res) in enumerate(cases):
        cp = FG.memory_checkpointer()
        fs = Fs(err=rej if send == "rejected" else FeishuError("t") if send == "unknown" else None)
        hooks = OD.OwnerHooks(target=(fs, N(receive_id="w", id_type="union_id")), backlog=bl)
        cfg = FG.thread_config(OD.FLOW, f"od-t{i}")
        init = {"ask": f"od-t{i}", "backlog": BID, "title": "t", "body": "b", "on_do": "queue", "source": "x"}
        _, p1 = FG.trace(OD.build(hooks, cp), init, cfg)
        paths.append(p1)
        if click_bl is None:
            continue
        run = RunEx(status="succeeded" if res == "skipped-q" else res or "succeeded",
                    result={"queued": [], "skipped": {BID: "x"}} if res == "skipped-q" else None)
        h2 = OD.OwnerHooks(backlog=click_bl, run=run, patcher=lambda m, c: None)
        app = OD.build(h2, cp)
        final, p2 = FG.trace(app, {}, cfg, resume={"choice": "do"})
        paths.append(_join(p1, p2))
    return paths


def _join(p1, p2):
    """Decide first half + resume second half = one path (the parked wait node appears again on resume; deduped)."""
    head = [n for n in p1 if n != "__interrupt__"]
    tail = list(p2)[1:] if list(p2)[:1] == head[-1:] else list(p2)
    w = FG.Walk(head + tail)
    w.labels = list(getattr(p1, "labels", [])) + list(getattr(p2, "labels", []))
    return w


def test_whole_graph_paths_cover_every_edge():
    # Red if: some conditional edge is walked by no real path (graph changed, tests not following), or the main path's nodes change
    paths = _trace_all()
    assert FG.missing_edges(_app(), paths) == []
    assert list(paths[0]) == ["check"]
    assert list(paths[2]) == ["check", "record", "send", "wait", "__interrupt__"]
    assert list(paths[3]) == ["check", "record", "send", "wait", "recheck", "mark", "execute", "finish"]


def test_mermaid_in_design_doc():
    # Red if: the graph changed and the flow chart in the manual did not
    assert FG.doc_problem(_app(), DOC, "owner-decide") is None


def test_nodes_are_small_named_functions():
    # Red if: a node is a lambda / over 150 lines (build refuses)
    app = _app()
    assert set(app.builder.nodes) == {"check", "record", "send", "wait", "recheck", "mark", "execute", "finish", "again"}


def test_cli_status_reads_thread_snapshot(monkeypatch, capsys):
    # Red if: gideon-owner-dm status still reads the old owner_decide.json (forever "no decision" after the change), or the result cannot be read after pressing
    from gideon import ownerdm as DM
    ctx, ask = _sent()
    monkeypatch.setattr(DG, "default_checkpoints", ctx.owner_decide_checkpoints)
    _click(ctx, ask)[1]()
    assert DM.cmd_status(N(ask=ask)) == DM.RC_OK
    j = json.loads(capsys.readouterr().out)
    assert (j["state"], j["choice"], j["result"]["status"], j["backlog"]) == ("done", "do", "succeeded", BID)
    assert DM.cmd_status(N(ask="od-0000000000")) == DM.RC_USAGE


def test_redelivered_event_when_patch_failed_does_not_rerun():
    # Red if: the card patch also fails after a failure (round stays, old button usable) and a Feishu redelivery of the same press is not stopped by the round and executes again
    ctx, ask = _sent()
    v = _value(ctx)
    run = RunEx(status="failed")

    def broken_patch(m, c):
        raise OSError("patch down")
    OD.handle_action(v, is_owner=True, message_id="om_1", run=run, patch=broken_patch, event_id="ev-1",
                     backlog=FakeBl(), checkpoints=ctx.owner_decide_checkpoints)[1]()
    assert _st(ctx, ask)["state"] == "pending" and _st(ctx, ask)["wait"] == 1
    resp, job = _click(ctx, ask, run=run, event_id="ev-1", value=v)
    assert job is None and "处理过" in resp["toast"]["content"] and len(run.calls) == 1
    assert _click(ctx, ask, run=run, event_id="ev-2", value=v)[1] is not None     # a new press can still retry


# ---------------------------------------------------------------- dev-review round 1

def test_target_unavailable_is_before_effect_and_retryable():
    # Red if: no system bot recipient / secret (nothing sent) is recorded unknown, the thread stuck at wait, the same request never sendable after the config fix
    cp = FG.memory_checkpointer()
    bad = _ctx(cp=cp)
    bad.owner_decide_target = None

    def broken():
        raise KeyError("shared.upgrade")
    import gideon.ownerdecide as M
    old = M.alex_target
    M.alex_target = broken
    try:
        with pytest.raises(BeforeEffectError, match="cannot send"):
            OD.owner_decide(dict(DEC), bad)
    finally:
        M.alex_target = old
    assert _st(bad, OD.ask_id_for("rid-dec-1")) is None
    ok = _ctx(cp=cp)
    assert OD.owner_decide(dict(DEC), ok)["message_id"] == "om_1"


def test_same_request_running_elsewhere_is_unknown_not_failed():
    # Red if: another request with the same request_id holds the lock while sending and this one is told "no card sent" (caller treats it as sure failure and retries)
    from gideon.connectors._remote import RemoteOutcomeUnknown
    ctx = _ctx()
    with ctx.cp.thread_lock(f"owner-decide:{OD.ask_id_for('rid-dec-1')}"):
        with pytest.raises(RemoteOutcomeUnknown, match="elsewhere"):
            OD.owner_decide(dict(DEC), ctx)


def test_click_while_send_unfinished_finishes_send_but_does_not_execute():
    # Red if: the sending process died and Alex's press is treated as "continuing last choice" (empty) or even executed
    seen, boom = {}, {"on": True}

    def on_send(card):
        seen.setdefault("card", card)
        if boom["on"]:
            raise Crash()
    ctx = _ctx(fs=Fs(on_send=on_send))
    with pytest.raises(Crash):
        OD.owner_decide(dict(DEC), ctx)
    boom["on"] = False
    ask = OD.ask_id_for("rid-dec-1")
    v = next(b["value"] for e in seen["card"]["elements"] if e["tag"] == "action" for b in e["actions"] if b["value"]["choice"] == "do")
    run = RunEx()
    resp, job = _click(ctx, ask, run=run, value=dict(v))
    assert "再点一次" in resp["toast"]["content"]
    job()
    assert run.calls == [] and _st(ctx, ask)["state"] == "pending"
    assert ctx.owner_decide_target[0].cards == [] and _st(ctx, ask)["message_id"] == "om_1"   # pressable = card arrived: record the id, ⛔ send another
    _click(ctx, ask, run=run, value=dict(v))[1]()
    assert len(run.calls) == 1


# ---------------------------------------------------------------- dev-review round 2

def test_patch_returning_false_keeps_current_round():
    # Red if: the real patcher (patch in bot.handle_card_action) swallows exceptions and returns False, treated as patched -> round +1,
    # old buttons on the card always say "already handled", the item stuck in pending forever
    ctx, ask = _sent()
    v = _value(ctx)
    OD.handle_action(v, is_owner=True, message_id="om_1", run=RunEx(status="failed"), patch=lambda m, c: False,
                     backlog=FakeBl(), checkpoints=ctx.owner_decide_checkpoints)[1]()
    assert _st(ctx, ask)["wait"] == 1
    run = RunEx()
    _click(ctx, ask, run=run, value=v)[1]()
    assert run.calls and run.calls[0][2] == f"owner-decide:{ask}:do:2"
    ctx2, ask2 = _sent()
    OD.handle_action(_value(ctx2), is_owner=True, message_id="om_1", run=RunEx(status="failed"), patch=None,
                     backlog=FakeBl(), checkpoints=ctx2.owner_decide_checkpoints)[1]()
    assert _st(ctx2, ask2)["wait"] == 1                          # no patch function also does not count as patched


def test_same_request_while_click_holds_lock_returns_existing():
    # Red if: the caller re-enters with the same request_id while the press job holds the thread lock and a card clearly sent is recorded unknown
    ctx, ask = _sent()
    with ctx.cp.thread_lock(f"owner-decide:{ask}"):
        out = OD.owner_decide(dict(DEC), ctx)
    assert out["existing"] and out["message_id"] == "om_1"


def test_5456_replay_on_renamed_graph_is_unknown_not_before_effect(monkeypatch):
    # Red if: replaying the same request_id while the old thread is parked at a renamed wait node raises BeforeEffectError
    # "no card sent" (it was sent; the executor then resends with a new request_id -> duplicate card) instead of outcome unknown
    from gideon.connectors._remote import RemoteOutcomeUnknown
    ctx, _ask = _sent()
    rn = {"wait": "wait_v2"}

    def build_v2(hooks, cp):
        d = DG.Decide(hooks)
        nodes = {"check": hooks.check, **{rn.get(k, k): v for k, v in d.nodes().items()}}
        edges = [(rn.get(a, a), rn.get(z, z)) for a, z in d.edges(FG.END)]
        br = {rn.get(src, src): (fn, {lab: rn.get(dst, dst) for lab, dst in ends.items()})
              for src, (fn, ends) in d.branches(FG.END).items()}
        return FG.build(OD.State, nodes, entry="check", edges=edges,
                        branches={"check": (OD.check_route, {"ok": "record", "refused": FG.END}), **br},
                        checkpointer=cp, name=OD.FLOW)
    monkeypatch.setattr(OD, "build", build_v2)
    with pytest.raises(RemoteOutcomeUnknown, match="already has a thread"):
        OD.owner_decide({**DEC, "on_do": "queue"}, ctx)
    assert len(ctx.owner_decide_target[0].cards) == 1


def test_5456_replay_existing_thread_db_error_is_unknown(monkeypatch):
    # Red if: the request_id already has a thread (card sent) and a run_thread error from a lost lock / failed write is still reported as BeforeEffectError "not sent"
    from gideon.connectors._remote import RemoteOutcomeUnknown
    ctx, _ask = _sent()
    for err in (FG.FlowError("thread lock lost midway"), RuntimeError("DB down")):
        def boom(*a, _e=err, **k):
            raise _e
        monkeypatch.setattr(FG, "run_thread", boom)
        with pytest.raises(RemoteOutcomeUnknown):
            OD.owner_decide({**DEC, "on_do": "queue"}, ctx)
    fresh = _ctx(rid="rid-new")                                    # new request_id has no thread: still a failure before sending
    with pytest.raises(BeforeEffectError):
        OD.owner_decide({**DEC, "on_do": "queue"}, fresh)
