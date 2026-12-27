# -*- coding: utf-8 -*-
"""Decision / undo threads for course changes (decidegraph, in-memory checkpoint): stop after sending the card, run on button click (re-read the calendar, undo only what is still as written),
double clicks count once, one card per batch across sources, only Alex is accepted. Executor / calendar / Feishu are all fake."""
from __future__ import annotations

import contextlib
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT, ROOT / "src"):
    sys.path.insert(0, str(p))
from gideon.adapters import flowgraph as FG

from services.course_change import cards as CD, core as K
from services.course_change.test_core import BALLET, COURSES, EVENTS, EDC_THANKS, ch, notice
from services.course_change.test_flow import Fake


@pytest.fixture(autouse=True)
def mem_cp(monkeypatch):
    cps = {}
    monkeypatch.setattr(CD, "CHECKPOINTS", lambda flow: contextlib.nullcontext(cps.setdefault(flow, FG.memory_checkpointer())))
    return cps


class Lark:
    def __init__(self):
        self.sent, self.patched = [], []

    def send_card(self, to, card, key="", id_type=""):
        self.sent.append((to, card, key))
        return {"message_id": f"om_{len(self.sent)}"}

    def patch(self, mid, card):
        self.patched.append((mid, card))


def hooks(mode, fake, lark, today=date(2026, 10, 6)):
    return CD.CardHooks(mode=mode, read_events=fake.read_events, run_cap=fake.execute, push=fake.push, sys_fs=lark,
                        target=("alex", "union_id"), patcher=lark.patch, today=today)


def thanks_ops():
    c = K.parse_changes([{"course": "EDC", "kind": "cancel_range", "date_from": "2026-10-10", "date_to": "2026-10-12", "certain": True}])[0]
    return K.target(c, notice(EDC_THANKS, "2026-10-05"), COURSES, EVENTS, date(2026, 10, 5))["ops"]


def click(h, lark, v, choice, mid="om_1", event="e1", owner=True):
    value = {**v, "choice": choice}
    resp, job = CD.handle_action(value, is_owner=owner, message_id=mid, event_id=event, hooks=h)
    if job:
        job()
    return resp


def card_value(lark, i=-1):
    return next(a for el in lark.sent[i][1]["elements"] if el.get("tag") == "action" for a in el["actions"])["value"]


def test_undo_reverts_cancel_by_recreating_that_occurrence():
    # "撤销" after an automatic cancel: re-read the calendar to confirm the occurrence is still gone → re-create a single event at the same time, request_id = course-undo:<old rid>; update the card.
    # Red if: undo bypasses the executor / uses a new rid / does not update the card
    ops = thanks_ops()
    f = Fake(events=[e for e in EVENTS if not (e["uid"] == "BALLET-UID" and e["start"][:10] == "2026-10-10")])
    lark = Lark()
    h = hooks(CD.UNDO_FLOW, f, lark)
    st = CD.start(h, {"ops": ops, "source": "gmail「EDC」", "day": "2026-10-05"})
    assert st["state"] == "pending" and len(lark.sent) == 1 and "撤销" in str(lark.sent[0][1])
    v = card_value(lark)
    assert v[CD.UNDO_KEY] == st["ask"]
    click(h, lark, v, "undo")
    (cap, params, rid), = f.calls
    assert cap == "calendar.create_event" and params["date"] == "2026-10-10" and params["start"] == "10:00" and rid == f"course-undo:{ops[0]['rid']}"
    assert "已撤销" in str(lark.patched[-1][1]) and f.pushes and "已撤销" in f.pushes[-1][0]
    # double click / redelivery: only the first counts
    assert "已经处理过了" in str(click(h, lark, v, "undo", event="e2"))
    assert len(f.calls) == 1


def test_undo_skips_when_someone_already_changed_it_or_expired(mem_cp):
    # Red if: someone already added it back by hand yet it is re-created (two classes) / undone though past
    ops = thanks_ops()
    f = Fake(events=EVENTS)                                    # the occurrence is still there = no longer as we wrote it
    lark = Lark()
    h = hooks(CD.UNDO_FLOW, f, lark)
    st = CD.start(h, {"ops": ops, "source": "x", "day": "2026-10-05"})
    click(h, lark, card_value(lark), "undo")
    assert f.calls == [] and "有人改过" in str(lark.patched[-1][1])
    mem_cp.clear()                                             # same batch = same id: another checkpointer simulates another thread
    g, lark2 = Fake(events=[]), Lark()
    h2 = hooks(CD.UNDO_FLOW, g, lark2, today=date(2026, 11, 30))
    CD.start(h2, {"ops": ops, "source": "y", "day": "2026-10-05", "_": 1})
    click(h2, lark2, card_value(lark2), "undo")
    assert g.calls == [] and "已过" in str(lark2.patched[-1][1])
    assert st["ask"].startswith("cu-")


def test_ask_apply_skip_and_same_batch_one_card(mem_cp):
    # Decision card for a vague notice: one per batch (several sources each saying it); "按卡上改日历" writes as shown (rid + :ok); "不改" writes nothing.
    # Red if: several cards for several sources / "不改" still writes / writes though already as on the card
    ops = thanks_ops()
    f, lark = Fake(events=EVENTS), Lark()
    h = hooks(CD.ASK_FLOW, f, lark)
    batch = {"items": [{"verdict": "ask", "reason": "原话里有「may」,还没定", "ops": ops}], "source": "gmail"}
    a = CD.start(h, batch)
    b = CD.start(h, {**batch, "source": "convo"})
    assert a["ask"] == b["ask"] and len(lark.sent) == 1 and not b["new"]
    click(h, lark, card_value(lark), "apply")
    assert [(c, r) for c, _, r in f.calls] == [("calendar.cancel_occurrence", CD.ok_rid(ops[0]))]
    assert "已按卡上改好" in str(lark.patched[-1][1])
    mem_cp.clear()
    g, lark2 = Fake(events=EVENTS), Lark()
    h2 = hooks(CD.ASK_FLOW, g, lark2)
    CD.start(h2, {"items": [{"reason": "r", "ops": ops[:1]}], "source": "s", "x": 2})
    click(h2, lark2, card_value(lark2), "skip")
    assert g.calls == [] and "不改" in str(lark2.patched[-1][1])


def test_ask_failed_before_effect_retries_with_new_round():
    # failure before any side effect → back to pending with next-round buttons; a second click uses a new rid (:ok:2). Red if: replaying the same rid fails forever / old buttons still fire
    ops = thanks_ops()
    f, lark = Fake(events=EVENTS, status={"calendar.cancel_occurrence": "failed"}), Lark()
    h = hooks(CD.ASK_FLOW, f, lark)
    CD.start(h, {"items": [{"reason": "r", "ops": ops}], "source": "s"})
    v1 = card_value(lark)
    click(h, lark, v1, "apply")
    assert "没成" in str(lark.patched[-1][1])
    v2 = next(a for el in lark.patched[-1][1]["elements"] if el.get("tag") == "action" for a in el["actions"])["value"]
    assert v2["wait"] == v1["wait"] + 1
    f.status = {}
    click(h, lark, v2, "apply", event="e2")
    assert [r for _, _, r in f.calls] == [CD.ok_rid(ops[0]), CD.ok_rid(ops[0]) + ":2"]


def test_handle_action_only_alex_and_known_buttons():
    # Red if: Sam / others can click; an unknown button still executes
    f, lark = Fake(events=EVENTS), Lark()
    h = hooks(CD.ASK_FLOW, f, lark)
    CD.start(h, {"items": [{"reason": "r", "ops": thanks_ops()}], "source": "s"})
    v = card_value(lark)
    assert "无权限" in str(click(h, lark, v, "apply", owner=False))
    assert "不认识" in str(CD.handle_action({"foo": 1}, is_owner=True, message_id="om_1")[0])
    assert "不认识" in str(click(h, lark, v, "undo"))
    assert f.calls == []


def test_unreadable_at_execute_does_not_write(mem_cp):
    # dev-review round 1 medium: a failed calendar re-read at execution time used to undo / write everything anyway. Red if: executes when unreadable
    ops = thanks_ops()
    f, lark = Fake(events=[]), Lark()
    reads = iter([True, False])
    real = f.read_events
    f.read_events = lambda s, d: real(s, d) if next(reads, False) else None
    h = hooks(CD.UNDO_FLOW, f, lark)
    CD.start(h, {"ops": ops, "source": "s", "day": "2026-10-05"})
    click(h, lark, card_value(lark), "undo")
    assert f.calls == [] and "读不了" in str(lark.patched[-1][1])


def test_undo_move_to_another_week_reads_new_date(mem_cp):
    # dev-review round 1 medium: for an occurrence moved days away, the undo re-check read only the original date ±1 → judged "someone changed it", not undone. Red if: the new day is not read
    c = K.parse_changes([{"course": "EDC", "kind": "move", "date": "2026-10-17", "new_date": "2026-10-21", "new_start": "16:00",
                          "certain": True}])[0]
    op = K.target(c, notice("", ""), COURSES, EVENTS, date(2026, 10, 1))["ops"][0]
    moved = [e if not (e["uid"] == "BALLET-UID" and e["start"][:10] == "2026-10-17") else
             {**e, "start": "2026-10-21T16:00:00-07:00", "end": "2026-10-21T17:00:00-07:00"} for e in EVENTS]
    f, lark = Fake(events=moved), Lark()
    h = hooks(CD.UNDO_FLOW, f, lark, today=date(2026, 10, 2))
    CD.start(h, {"ops": [op], "source": "s", "day": "2026-10-01"})
    click(h, lark, card_value(lark), "undo")
    (cap, params, _), = f.calls
    assert cap == "calendar.move_occurrence" and params["new_start"].startswith("2026-10-17T10:00")


def test_ask_id_changes_when_details_change():
    # dev-review round 1 low: the same class later said to move to another time; the id keyed only on the dedup key → the old thread swallowed the new statement. Red if: different arguments, same id
    a = {"ops": [{"key": "k", "params": {"new_start": "15:00"}, "rid": "r"}]}
    b = {"ops": [{"key": "k", "params": {"new_start": "16:00"}, "rid": "r"}]}
    assert CD.ask_id(a) != CD.ask_id(b) and CD.ask_id(a) == CD.ask_id({**a, "source": "other"})


def test_mermaid_matches_design_doc():
    # Red if: the decision / undo thread graph changed and the manual did not follow
    h = CD.CardHooks(mode=CD.UNDO_FLOW, read_events=None, run_cap=None)
    assert FG.doc_problem(CD.build(h, FG.memory_checkpointer()), ROOT / "docs/design/course-change-cards.md", CD.UNDO_FLOW) is None


def test_send_without_bot_is_rejected_and_thread_dropped():
    # no system bot / recipient: card not sent → thread deleted so the same id can restart next round. Red if: a permanently "rejected" thread remains and nothing is ever sent again
    f, lark = Fake(events=EVENTS), Lark()
    h = CD.CardHooks(mode=CD.UNDO_FLOW, read_events=f.read_events, run_cap=f.execute)
    batch = {"ops": thanks_ops(), "source": "s"}
    assert CD.start(h, batch)["state"] == "rejected"
    h2 = hooks(CD.UNDO_FLOW, f, lark)
    assert CD.start(h2, batch)["state"] == "pending" and len(lark.sent) == 1


# ---------------------------------------------------------------- dev-review round 2

def test_approve_after_conflicting_rid_is_not_rejected_forever(mem_cp):
    # round 2 medium: the same class was written at 15:00 (rid used), the card says 16:00 → the confirmed-write rid only added :ok, independent of arguments, so a card with another time hit the same rid and was always refused.
    # Red if: the confirmed-write rid carries no argument fingerprint
    mv = K.target(ch(kind="move", date="2026-10-17", new_start="16:00"), notice("", ""), COURSES, EVENTS, date(2026, 10, 1))["ops"][0]
    other = {**mv, "params": {**mv["params"], "new_start": mv["params"]["new_start"].replace("T16:", "T15:")}}
    assert CD.ok_rid(mv) != CD.ok_rid(other)
    f, lark = Fake(events=EVENTS, mutate=False), Lark()
    f.receipts[CD.ok_rid(other)] = (other["params"], {"status": "succeeded", "message": "", "replayed": False})
    h = hooks(CD.ASK_FLOW, f, lark)
    CD.start(h, {"items": [{"reason": "r", "ops": [mv]}], "source": "s"})
    click(h, lark, card_value(lark), "apply")
    assert [r for _, _, r in f.calls] == [CD.ok_rid(mv)] and "已按卡上改好" in str(lark.patched[-1][1])


def test_ask_id_ignores_per_source_notes_and_past_ops_not_written(mem_cp):
    # round 2 low: notes / location of a make-up class differ per source → one card per source before; a late click (day passed) still wrote. Red if: notes enter the id / past entries are written
    a = {"ops": [{"key": "k", "params": {"date": "2026-11-27", "start": "13:45", "notes": "gmail:…"}, "rid": "r"}]}
    b = {"ops": [{"key": "k", "params": {"date": "2026-11-27", "start": "13:45", "notes": "convo:…"}, "rid": "r"}]}
    assert CD.ask_id(a) == CD.ask_id(b)
    ops = thanks_ops()
    f, lark = Fake(events=EVENTS), Lark()
    h = hooks(CD.ASK_FLOW, f, lark, today=date(2026, 10, 11))
    CD.start(h, {"items": [{"reason": "r", "ops": ops}], "source": "s"})
    click(h, lark, card_value(lark), "apply")
    assert f.calls == [] and "过去" in str(lark.patched[-1][1])


def test_long_single_line_is_chunked():
    # round 2 low: Red if: one over-long line is stuffed whole into a markdown element
    parts = CD._chunks("x" * (CD.MD_CHUNK * 2 + 5))
    assert len(parts) == 3 and all(len(p) <= CD.MD_CHUNK for p in parts)


# ---------------------------------------------------------------- dev-review round 3

def test_same_key_two_ways_card_goes_out(mem_cp):
    # round 3 high: two different changes of one class (same key, two argument sets) → sorting [key, dict] pairs for ask_id raised TypeError, no card and no notice. Red if: the sort compares dicts
    mv = K.target(ch(kind="move", date="2026-10-17", new_start="16:00"), notice("", ""), COURSES, EVENTS, date(2026, 10, 1))["ops"][0]
    other = {**mv, "params": {**mv["params"], "new_start": mv["params"]["new_start"].replace("T16:", "T15:")}}
    f, lark = Fake(events=EVENTS), Lark()
    r = CD.start(hooks(CD.ASK_FLOW, f, lark), {"items": [{"reason": "两种改法", "ops": [mv, other]}], "source": "s"})
    assert r["state"] == "pending" and len(lark.sent) == 1


def test_handle_action_bad_config_gives_toast(monkeypatch):
    # round 3 low: unreadable config → the exception reached the bot callback layer and Alex got no toast. Red if: real_hooks is not inside the try
    def boom(*a, **k):
        raise ValueError("bad toml")
    monkeypatch.setattr(CD, "real_hooks", boom)
    resp, job = CD.handle_action({"coursechg": "ca-x", "choice": "apply"}, is_owner=True, message_id="om")
    assert job is None and "配置读不了" in str(resp)


def test_events_dedup_across_chunks():
    # round 3 low: the same event spanning two segments when the calendar is read in segments. Red if: not deduplicated
    h = CD.CardHooks(mode=CD.UNDO_FLOW, read_events=lambda s, n: list(BALLET[:2]), run_cap=None)
    got = h._events([{"day": "2026-10-10"}, {"day": "2027-01-30"}])
    assert len(got) == 2
