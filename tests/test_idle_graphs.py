# -*- coding: utf-8 -*-
"""Graphs of consignment chat / keepalive / buyers / approval sheets: one case per conditional edge, the doc diagrams match the code, subgraphs do not inherit the parent checkpoint.
Whole-round behaviour is locked in test_idle_sell / keepalive / buyers / assistant / publish."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypedDict

import pytest

from gideon.adapters import flowgraph as FG
from gideon.idle import approvalflow as AF
from gideon.idle import buyers as B
from gideon.idle import buyersflow as BF
from gideon.idle import keepalive as K
from gideon.idle import keepaliveflow as KF
from gideon.idle import publish as P
from gideon.idle import sell as SL
from gideon.idle import sellflow as SF

DOCS = Path(__file__).resolve().parents[1] / "docs" / "design"
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=K.HOME_TZ)
NIGHT = NOW.replace(hour=3)


def at(**ago) -> str:
    return (NOW - timedelta(**ago)).isoformat()


def deps(now: datetime = NOW, **kw) -> Any:
    return SimpleNamespace(now=lambda: now, **kw)


def chat_item(**chat) -> dict:
    """An item being finalized: the v2 preview has been read back."""
    draft = {"title": "Lamp", "price_cad": 20, "description_en": "A lamp.", "category": "Other",
             "condition": "Used - Good", "images": [], "chat": {"version": 2, "photos": [], **chat}}
    draft["chat"]["shown"] = {"mid": "om2", "version": 2, "fp": SL.fingerprint(draft)}
    return {"id": "idle-1", "rev": 1, "status": "chatting", "name": "灯", "draft": draft}


ROWS = [{"id": "idle-1", "name": "灯座"}]
ITEM = chat_item()


def stuck(**fail) -> dict:
    return {"out": {"draft": {"chat": {"compose_fail": fail}}}, "ctx": SimpleNamespace(tell=len)}


def turn(**kw) -> dict:
    return {"target": ITEM, "snapshot": {"id": "idle-1", "rev": 1}, "actions": ("idle_edit",), "action": "edit",
            "said": "标题改短", "linked": 0, "ev": {}, "cancelled": lambda: False, **kw}


def said(text: str, **kw) -> dict:
    return turn(said=text, parts=[text], **kw)


def drop(**kw) -> dict:
    return {"target": ITEM, "linked": 0, "ev": {"message_id": "om9"}, **kw}


# graph → {source node: (router, [(label, state)])}
SELL = {
    SF.handle_graph: {
        "intake": (SF.intake_gate, [("photos", {"images": [1], "sell": False}), ("sell", {"images": [], "sell": True}),
                                    ("turn", {"images": [], "sell": False})]),
        "photo_target": (SF.photo_gate, [("add", {"target": ITEM}), ("keep", {"target": None})]),
        "register": (SF.after_register, [("no_photo", {"out": SL.NO_PHOTO}), ("dup", {"out": SL.DUP_MARK + "x"}),
                                         ("refused", {"out": "⛔ 价格不对"}), ("started", {"out": "收到"})]),
        "locate": (SF.locate_gate, [("unreadable", {"unreadable": True}), ("gone", {"linked": -1, "target": ITEM}),
                                    ("nothing", {"linked": 0, "rows": []}), ("found", {"linked": 0, "rows": ROWS})]),
        "dedupe": (SF.dedupe_gate, [("repeated", {"repeated": True}), ("address", {"linked": 0}), ("read", {"linked": 2})]),
        "address": (SF.address_gate, [("ignore", {"spoken": False, "skipped": []}),
                                      ("mixed", {"spoken": True, "skipped": [1]}),
                                      ("read", {"spoken": True, "skipped": []})]),
        "read_kind": (SF.kind_gate, [("comment", {"kind": "other", "linked": 2, "target": ITEM}),
                                     ("chitchat", {"kind": "other", "linked": 0, "target": ITEM}),
                                     ("which", {"kind": "edit", "target": None}),
                                     *((k, {"kind": k, "target": ITEM}) for k in ("cancel", "hold", "vague")),
                                     ("approve", {"kind": "approve", "target": ITEM}),
                                     ("edit", {"kind": "edit", "target": ITEM})]),
        "cancel": (SF.cancel_gate, [("unnamed", {"text": "车位不卖了", "rows": ROWS, "action": None, "linked": 0}),
                                    ("asked", {"text": "不卖了？", "rows": ROWS, "action": None, "linked": 0}),
                                    ("asked", {"text": "不卖了吗", "rows": ROWS, "action": None, "linked": 1}),
                                    ("withdraw", {"text": "不卖了", "rows": ROWS, "action": None, "linked": 0})]),
        "consent": (SF.consent_gate, [("replayed", {"ev": {"replayed": True}}),
                                      ("not_reply", {"ev": {"require_preview_reply": True}, "target": ITEM, "linked": 0}),
                                      ("approve", {"ev": {}, "target": ITEM, "linked": 0})]),
    },
    SF.turn_graph: {
        "turn_intake": (SF.turn_gate, [("no_photo", {"action": "inbox", "ev": {}, "said": "x"}),
                                       ("not_sell", {"action": "start", "ev": {}, "said": "你好"}),
                                       ("register", {"action": "start", "ev": {}, "said": "帮我卖这个灯"}),
                                       ("existing", {"action": "edit", "ev": {}, "said": "标题改短"})]),
        "turn_target": (SF.target_gate, [
            ("no_target", turn(target=None)), ("changed", turn(snapshot={"id": "idle-1", "rev": 2})),
            ("cancelled", turn(cancelled=lambda: True)), ("unread", turn(linked=-2)),
            ("new_photos", turn(ev={"images": [1]})), ("old_preview", turn(linked=1)),
            ("publish", turn(action="publish", actions=("idle_publish",))),
            ("cancel", turn(action="cancel", actions=("idle_cancel",))),
            ("add_unclear", turn(action="add", actions=("idle_add",), said="好")),
            ("add_from_inbox", turn(action="add", actions=("idle_add",), said="加上这几张照片")),
            ("drop", turn(action="drop", actions=("idle_drop",))), ("edit", turn()),
            ("passthrough", turn(action="hold", actions=("idle_hold",)))]),
        "publish_check": (SF.publish_gate, [
            ("replayed", said("发吧", ev={"replayed": True})), ("unclear", said("可以发吗")),
            ("not_reply", said("发吧", ev={})), ("seal", said("发吧", ev={"parent_id": "om2"}, linked=2))]),
        "seal": (SF.seal_gate, [("sealed", {"sealed": True}), ("lost", {"sealed": False})]),
        "cancel_check": (SF.turn_cancel_gate, [("confirmed", {"said": "不卖了"}), ("unclear", {"said": "他说“不卖了”"})]),
        "inbox_look": (SF.inbox_gate, [("seen", {"repeated": True}), ("add", {"pics": [1]}), ("empty", {"pics": []})]),
        "drop_prepare": (SF.drop_gate, [("split", {"out": "写在一条里"}), ("drop", {})]),
        "edit_prepare": (SF.edit_gate, [("vague", {"comment": ""}), ("edit", {"comment": "标题改短"})]),
    },
    SF.drop_graph: {
        "drop_look": (SF.drop_check, [("old", drop(linked=1)), ("unshown", drop(target=chat_item(previews=[
            {"v": 2, "verified": False}]))), ("seen", drop(target=chat_item(edit_mids=["om9"]))), ("parse", drop())]),
        "drop_parse": (SF.drop_parsed, [("apply", {"drop": [1]}), ("unclear", {"drop": []})]),
        "drop_apply": (SF.drop_applied, [("unconfirmed", {"saved": {"draft": {"chat": {}}}}),
                                         ("seal", {"saved": ITEM, "confirm_now": True, "unchanged": True}),
                                         ("report", {"saved": ITEM, "confirm_now": False, "unchanged": True})]),
        "drop_seal": (SF.drop_sealed, [("approve", {"sealed": True}), ("report", {"sealed": False})]),
    },
    SF.start_graph: {
        "price_read": (SF.price_gate, [("bad_price", {"why": "价格不对"}), ("ok", {"why": ""})]),
        "known": (SF.known_gate, [("registered", {"out": "登记过了"}), ("create", {"out": None, "images": [1]}),
                                  ("no_photo", {"out": None, "images": []})]),
        "fill": (SF.filled, [("writing", {"it": {"draft": {"chat": {"todo": ["compose"]}}}}),
                             ("pricing", {"it": {"draft": {"chat": {"todo": ["price"]}}}, "price": 5.0}),
                             ("no_price", {"it": {"draft": {"chat": {"todo": ["price"]}}}, "price": None}),
                             ("shown", {"it": chat_item(todo=[])}),
                             ("unsent", {"it": {"draft": {"chat": {"todo": []}}}})]),
    },
    SF.todo_graph: {
        "todo_look": (SF.needs_compose, [("compose", {"out": {"draft": {"chat": {"todo": ["compose"]}}}}),
                                         ("parked", {"out": {"draft": {"chat": {"todo": ["compose"],
                                                                                "compose_fail": {"parked": True}}}}}),
                                         ("priced", {"out": {"draft": {"chat": {"todo": []}}}})]),
        "write_copy": (SF.composed, [("failed", {"failed": True}), ("rewrite", {"rejected": True}), ("priced", {})]),
        "note_failure": (SF.stuck_check, [("tell", stuck(n=3)), ("quiet", stuck(n=2))]),
        "compose_parked": (SF.stuck_check, [("tell", stuck(n=3, parked=True, mid="om_s")),
                                            ("quiet", stuck(n=3, parked=True, mid="om_s", told_parked=True))]),
        "price_check": (SF.needs_price, [
            ("research", {"out": {"draft": {"chat": {"todo": ["price"]}}}, "ctx": SimpleNamespace(research=len)}),
            ("show", {"out": {"draft": {"chat": {"todo": ["price"]}}}, "ctx": SimpleNamespace(research=None)})]),
        "show_check": (SF.needs_show, [("send", {"out": {"draft": {"chat": {"todo": []}}}}),
                                       ("done", {"out": ITEM | {"draft": {**ITEM["draft"], "chat": {
                                           **ITEM["draft"]["chat"], "todo": []}}}})]),
    },
    SF.edit_graph: {
        "edit_look": (SF.has_pics, [("old_floor", {"floor_held": True, "text": "底价10块", "pics": []}),
                                    ("photos", {"floor_held": False, "pics": [1]}),
                                    ("words", {"floor_held": False, "pics": []})]),
        "edit_price": (SF.edit_price_gate, [("bad_price", {"why": "价格不对"}),
                                            ("revise", {"why": "", "it": ITEM, "text": "标题改短"}),
                                            ("recompose", {"why": "", "it": chat_item(todo=["compose"]), "text": "重写"})]),
        "revise_draft": (SF.revised, [("failed", {"error": "x"}),
                                      ("unchanged", {"what": [], "compare": False, "price_note": ""}),
                                      ("changed", {"what": ["标题"], "compare": False, "price_note": ""})]),
        "unchanged": (SF.why_unchanged, [
            ("already", {"text": "价格 20", "missed": [], "price": 20.0, "new": {"price_cad": 20}, "replied": False}),
            ("ignore", {"text": "嗯", "missed": [], "new": {}, "replied": False}),
            ("unapplied", {"text": "嗯", "missed": [], "new": {}, "replied": True})]),
        "write_edit": (SF.written, [("conflict", {"conflict": True}), ("send", {})]),
    },
}


def peeked(status: str, *, found=True, **pend) -> dict:
    return {"got": {"found": found, "status": status}, "st": {"pending": pend}}


def check(**kw) -> dict:
    return {"now": NOW, "st": {}, "todo": [1], **kw}


def sent(status: str, reply_status: str = "", reply: str = "", **kw) -> dict:
    return {"sent": (status, {"reply_status": reply_status, "reply": reply}, "msg"), **kw}


def renew(read=None, rn=None, ka=None, now=NOW) -> dict:
    read = {"at": at(hours=1), "state": "ACTIVE", "expires": "2026-12-21"} if read is None else read
    return {"now": now, "s": read, "rn": rn or {}, "ka": ka or {}}


def late(**read) -> dict:
    return {"now": NOW, "rn": {"reply_status": "timeout", "at": at(hours=1)}, "s": read}


def asst(read=None, pend=None, now=NOW) -> dict:
    return {"now": now, "p": {"state": "todo", "at": at(hours=2), **(pend or {})},
            "ka": {"status": {"at": at(hours=1), "state": "ACTIVE", "assistant": "PENDING", **(read or {})}}}


def peeks(path_key: str = "st") -> list:
    return [("skip", {"peek_error": "PhoneBusy"}), ("reply", peeked("done")),
            ("approval", peeked("approval")), ("waiting", peeked("streaming"))]


def asked(extra: str) -> list:
    return [("not_sent", sent("failed")), ("reply", sent("succeeded", "done")),
            ("approval", sent("succeeded", "approval")), (extra, sent("unknown"))]


KEEP = {
    KF.tick_graph: {
        "look_listed": (KF.any_listed, [("go", {"listed": True}), ("empty", {"listed": False})]),
        "renews": (KF.has_market, [("stale", {"market": len}), ("no_market", {"market": None})]),
    },
    KF.check_graph: {
        "check_look": (KF.check_gate, [
            ("gave_up", check(st={"pending": {"at": at(hours=7)}})), ("peek", check(st={"pending": {"at": at(hours=1)}})),
            ("quiet", check(now=NIGHT)), ("retry_later", check(st={"retry_at": at(hours=-1)})),
            ("recent", check(st={"last_try": at(minutes=5)})), ("nothing_due", check(todo=[])), ("ask", check())]),
        "peek": (KF.after_peek, peeks()),
        "hold_check": (KF.after_hold, [("held", {"held": True}), ("send", {"held": False})]),
        "ask_status": (KF.after_ask, asked("pending")),
    },
    KF.renew_graph: {
        "renew_look": (KF.renew_gate, [
            ("crashed", renew(rn={"state": "sent"})),
            ("answering", renew(read={"assistant": "PENDING"}, ka={"assistant": {"pending": {"state": "claimed"}}})),
            ("late", renew(rn={"state": "claimed"})), ("wait", renew(read={})),
            ("cancel", renew(read={"at": at(hours=1), "state": "SOLD"}, rn={"state": "todo"})),
            ("retry", renew(rn={"state": "todo"})), ("fresh", renew())]),
        "late_look": (KF.late_gate, [("wait", {"now": NOW, "rn": {"reply_status": "done"}}),
                                     ("gone", late(state="SOLD")), ("wait", late(state="ACTIVE", expires="2027-03-01")),
                                     ("click", late(state="ACTIVE", expires="2026-12-21")),
                                     ("lost", {"now": NOW, "rn": {"reply_status": "streaming", "late_clicking": "r-apl0"}})]),
        "late_click": (KF.after_late, [("none", {"decision": ("none", ""), "rn": {"late_tries": 1}}),
                                       ("denied", {"decision": ("deny", ""), "rn": {"late_tries": 1}}),
                                       ("allowed", {"decision": ("allow", ""), "rn": {"late_tries": 1}}),
                                       ("other", {"decision": ("skip", ""), "rn": {"late_tries": 1}}),
                                       ("ask", {"decision": ("unknown", ""), "rn": {"late_tries": 1}})]),
        "renew_hold": (KF.after_hold, [("held", {"held": True}), ("send", {})]),
        "call_renew": (KF.after_renew, [
            ("retry", sent("failed", rn={})), ("give_up", sent("failed", rn={"tries": K.RENEW_TRIES - 1})),
            ("unknown", sent("unknown", rn={})), ("cannot", sent("succeeded", "done", "CANNOT: not renewable", rn={})),
            ("approval", sent("succeeded", "approval", rn={})), ("claimed", sent("succeeded", "done", "OK", rn={}))]),
        "renew_sheet": (KF.after_renew_sheet, [("denied", {"decision": ("deny", "")}),
                                               ("passed", {"decision": ("allow", "")}), ("ask", {"decision": ("skip", "")})]),
    },
    KF.assistant_graph: {
        "asst_look": (KF.asst_gate, [
            ("crashed", asst(pend={"state": "sent"})),
            ("reask", asst(pend={"state": "claimed", "sent_at": at(hours=3)})), ("judge", asst())]),
        "reask": (KF.after_reask, [("give_up", {"p": {"tries": K.ASSISTANT_TRIES}}), ("again", {"p": {"tries": 1}})]),
        "judge": (KF.asst_judge, [
            ("none", asst(pend={"state": "claimed"})),
            ("no_reading", asst(read={"at": ""}, pend={"at": at(hours=25)})),
            ("unread", asst(read={"assistant": ""}, pend={"at": at(hours=25)})),
            ("clear", asst(read={"assistant": "NONE"})), ("not_active", asst(read={"state": "SOLD"})),
            ("answer", asst())]),
        "asst_hold": (KF.after_hold, [("held", {"held": True}), ("send", {})]),
        "call_answer": (KF.after_answer, [
            ("retry", sent("failed", p={})), ("give_up", sent("failed", p={"tries": K.ASSISTANT_TRIES - 1})),
            ("unknown", sent("unknown", p={})), ("cannot", sent("succeeded", "done", "CANNOT: no button", p={})),
            ("claimed", sent("succeeded", "done", "OK", p={}))]),
    },
    KF.stale_graph: {
        "stale_look": (KF.stale_gate, [
            ("skip", {"now": NIGHT, "ka": {}}),
            ("quiet_long_enough", {"now": NOW, "ka": {"status": {"state": "ACTIVE", "at": at(hours=1)}}})]),
        "activity": (KF.after_activity, [("skip", {}), ("research", {"days": 9, "cur": 20.0})]),
        "research": (KF.after_research, [("at_floor", {"to": None}), ("suggest", {"to": 18})]),
        "orphan_asks": (KF.after_orphans, [("adopt", {"orphans": [1]}), ("create", {"orphans": []})]),
    },
}


def ask(state: str | None = None, kind: str = "offer", status: str = "approved") -> dict:
    return {"a": {"kind": kind, "status": status}, "rel": {"state": state} if state else {}}


def follow(status: str, reply: str = "", *, found=True, kind="offer", allowed=0.0, approve=None) -> dict:
    return {"got": {"found": found, "status": status, "reply": reply}, "a": {"kind": kind},
            "rel": {"allowed_at": at(hours=allowed), "approve": approve or {}}, "deps": deps()}


COVERED = follow("approval", found=False)


def muse(status: str, reply_status: str = "", reply: str = "", *, kind="offer", tries=0) -> dict:
    return sent(status, reply_status, reply, rel={"tries": tries}, a={"kind": kind, "status": "approved", "amount_cad": 18})


ACK = next(w for w in ("OK", "好的", "收到") if B.acked(w))
LATE = B.AFTER_ALLOW_WAIT.total_seconds() / 3600 + 1


def rules(r=None, **st) -> dict:
    return {"st": st, "version": "v1", "r": r or {}, "deps": deps()}


BUY = {
    BF.tick_graph: {
        "reconcile": (BF.before_relay, [("has_listed", {"listed": [1]}), ("no_listed", {"listed": []})]),
        "sales": (BF.before_push, [("has_listed", {"listed": [1]}), ("no_listed", {})]),
    },
    BF.relay_graph: {
        "relay_look": (BF.relay_gate, [
            ("crashed", ask("sent")), ("click_lost", ask("approving")), ("approval", ask("approval")),
            ("allowed", ask("allowed")), ("skip", ask(kind="keepalive_price", status="declined")), ("todo", ask())]),
        "hold_check": (BF.after_hold, [("held", {"held": True}), ("send", {})]),
        "call_muse": (BF.after_muse, [
            ("retry", muse("failed")), ("give_up", muse("failed", tries=B.RELAY_TRIES - 1)), ("unknown", muse("unknown")),
            ("approval", muse("succeeded", "approval", kind="keepalive_price")),
            ("refused", muse("succeeded", "streaming")), ("done", muse("succeeded", "done", kind="mark_sold"))]),
    },
    BF.follow_graph: {
        "follow_peek": (BF.after_follow, [
            ("seen_again", follow("approval", approve={"decision": "none"})), ("reapprove", follow("approval")),
            ("covered", COVERED), ("timeout", follow("approval", found=False, allowed=LATE)),
            ("ok", follow("done", ACK)), ("no", follow("done", "I cannot do that")),
            ("wait", follow("streaming")), ("price_timeout", follow("streaming", kind="keepalive_price", allowed=LATE)),
            ("timeout", follow("streaming", allowed=LATE))]),
    },
    BF.inbox_graph: {
        "seed": (BF.inbox_gate, [
            ("gave_up", {"now": NOW, "st": {"pending": {"at": at(seconds=B.INBOX_WAIT.total_seconds() + 60)}}}),
            ("peek", {"now": NOW, "st": {"pending": {"at": at()}}}), ("quiet", {"now": NIGHT, "st": {}}),
            ("not_due", {"now": NOW, "st": {"last_try": at()}}), ("ask", {"now": NOW, "st": {}})]),
        "peek": (BF.after_peek, peeks()),
        "archive": (BF.after_archive, [("archive_failed", {"ref": "", "deps": SimpleNamespace(archive=len)}),
                                       ("process", {"ref": "r", "deps": SimpleNamespace(archive=len)})]),
        "hold_inbox": (BF.after_inbox_hold, [("held", {"held": True}), ("ask", {})]),
        "ask_muse": (BF.after_inbox_ask, asked("pending")),
    },
    BF.rules_graph: {
        "rules_look": (BF.rules_gate, [("current", rules(rules="v1")), ("cooling", rules({"at": at(minutes=1)})),
                                       ("due", rules())]),
        "rules_hold": (BF.after_rules_hold, [("held", {"held": True}), ("send", {})]),
        "send_rules": (BF.after_rules, [("not_sent", sent("failed")), ("acked", sent("succeeded", "done", ACK)),
                                        ("not_acked", sent("succeeded", "streaming"))]),
    },
}


def sheet_status(status: str, decision: str = "") -> dict:
    return {"status": status, "res": {"decision": decision}}


APPROVAL = {
    AF.graph: {
        "guard": (AF.after_guard, [("blocked", {"blocked": True}), ("go", {})]),
        "click": (AF.verdict, [("not_run", sheet_status(next(iter(P.NOT_RUN)))), ("unknown", sheet_status("unknown")),
                               ("allow", sheet_status("succeeded", "allow")), ("none", sheet_status("succeeded", "none")),
                               ("deny", sheet_status("succeeded", "deny")), ("skip", sheet_status("succeeded", "??"))]),
    },
}

TABLES = {**SELL, **KEEP, **BUY, **APPROVAL}
CASES = [pytest.param(graph, src, router, label, state, id=f"{graph.__name__}:{src}:{label}:{i}")
         for graph, table in TABLES.items() for src, (router, rows) in table.items()
         for i, (label, state) in enumerate(rows)]


@pytest.mark.parametrize("graph,src,router,label,state", CASES)
def test_edge(graph, src, router, label, state):
    app = graph()
    assert router(dict(state)) == label
    spec = next(iter(app.builder.branches[src].values()))
    assert spec.path.func.__wrapped__ is router      # the router listed in the table is the one wired into the graph
    assert FG.route(app, src, state) == spec.ends[label]


@pytest.mark.parametrize("graph", list(TABLES), ids=lambda g: f"{g.__module__.rsplit('.', 1)[-1]}.{g.__name__}")
def test_every_conditional_edge_has_a_case(graph):
    app = graph()
    want = {(src, label) for src, br in app.builder.branches.items() for spec in br.values() for label in spec.ends}
    got = {(src, label) for src, (_, rows) in TABLES[graph].items() for label, _ in rows}
    assert got == want


PAGES = {"idle-approval-graph.md": [AF.graph],
         "idle-sell-graph.md": [SF.handle_graph, SF.turn_graph],
         "idle-sell-write-graph.md": [SF.drop_graph, SF.start_graph, SF.todo_graph, SF.edit_graph],
         "idle-keepalive-graph.md": [KF.tick_graph, KF.check_graph, KF.renew_graph, KF.assistant_graph, KF.stale_graph],
         "idle-buyers-graph.md": [BF.tick_graph, BF.relay_graph, BF.follow_graph, BF.inbox_graph, BF.rules_graph]}


@pytest.mark.parametrize("page,graph", [(p, g) for p, graphs in PAGES.items() for g in graphs],
                         ids=lambda v: getattr(v, "__name__", v))
def test_diagram_matches_code(page, graph):
    app = graph()
    assert not FG.doc_problem(app, DOCS / page, app.name)


def test_every_graph_is_documented_and_tabled():
    assert {g for graphs in PAGES.values() for g in graphs} == set(TABLES)


# ---------- subgraphs do not inherit the parent graph's checkpoint ----------

class _Outer(TypedDict, total=False):
    out: str


def test_inner_graph_does_not_inherit_parent_checkpoint():
    """An approval subgraph run inside a publish-graph node: its state holds an object carrying os.environ, inheriting the parent checkpoint would get it rejected (or written to the DB)."""
    class Inner(TypedDict, total=False):
        deps: Any
        out: str

    def use(s):
        return {"out": "ran"}

    inner = FG.build(Inner, {"use": use}, entry="use", edges=[("use", FG.END)], name="t-inner")

    def call(_):
        return {"out": AF.isolated(inner, {"deps": SimpleNamespace(env={"API_TOKEN": "not-a-real-token-value"})})}

    saver = FG.memory_checkpointer()
    outer = FG.build(_Outer, {"call": call}, entry="call", edges=[("call", FG.END)], name="t-outer", checkpointer=saver)
    cfg = {"configurable": {"thread_id": "t1"}}
    assert outer.invoke({}, cfg)["out"] == "ran"
    assert not any("deps" in c.checkpoint["channel_values"] for c in saver.list(cfg))
