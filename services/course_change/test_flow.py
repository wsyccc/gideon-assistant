# -*- coding: utf-8 -*-
"""Course-change subgraph `course-change`: every conditional edge + replays (EDC Thanksgiving / EDC fall break / EMS winter-break mail / vague notice -> card)
+ one write for the same change from several sources + graph vs. spec check. Executor / calendar / model / push are all fake (no network).
Notice texts are invented from the recorded facts."""
from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT, ROOT / "src"):
    sys.path.insert(0, str(p))
from gideon.adapters import flowgraph as FG

from services.course_change import core as K, flow as F
from services.course_change.test_core import BALLET, COURSES, EVENTS, EDC_THANKS, VAGUE

CONF = {"window_days": 400, "range_max_days": 120, "read_pad_days": 7, "course": COURSES, "notify": {"default": "gmail.course"}}
EDC = "The Example Dance Centre <noreply@classportal.example>"
EMS = "Example Music School <info@examplemusic.example>"
EDC_FALL = ("Dear EDC Families,\nThis is a friendly reminder that The Example Dance Centre will be closed for Fall Break from Tuesday, "
            "November 10 to Friday, November 13. There will be no classes during this time. Classes resume as normal on Saturday, November 14.")
EMS_WINTER = ("Dear Parents,\nExample Music School will be closed for Winter Break from December 21, 2026 to January 3, 2027. "
              "No lessons will take place during this period. Lessons resume on Monday, January 4, 2027.\nHappy holidays!")


def item(**kw) -> dict:
    return {"course": "", "kind": "cancel", "certain": True, "quote": "", "summary_zh": "", **kw}


M_THANKS = {"items": [item(course="The Example Dance Centre", kind="cancel_range", date_from="2026-10-10", date_to="2026-10-12",
                           quote="the studio will be closed for the Thanksgiving long weekend, Saturday October 10 – Monday October 12")]}
M_FALL = {"items": [item(course="The Example Dance Centre", kind="cancel_range", date_from="2026-11-10", date_to="2026-11-13",
                         quote="will be closed for Fall Break from Tuesday, November 10 to Friday, November 13")]}
M_EMS = {"items": [item(course="Example Music School", kind="cancel_range", date_from="2026-12-21", date_to="2027-01-03",
                        quote="Example Music School will be closed for Winter Break from December 21, 2026 to January 3, 2027")]}
M_VAGUE = {"items": [item(course="EDC", date="2026-12-12", certain=True, quote="Saturday classes on December 12")]}


class Fake:
    """The fake outside world: calendar (writes change it), executor (same request_id replays / different params rejected), push, threads."""

    def __init__(self, events=EVENTS, model=None, read_ok=True, status=None, mutate=True):
        self.events, self.model, self.read_ok, self.status, self.mutate = list(events), model, read_ok, status or {}, mutate
        self.receipts, self.calls, self.pushes, self.undos, self.asks = {}, [], [], [], []

    def extract(self, notice, today, courses):
        return self.model(notice) if callable(self.model) else self.model

    def read_events(self, start, days):
        if not self.read_ok:
            return None
        return [e for e in self.events if 0 <= (date.fromisoformat(e["start"][:10]) - start).days < days]

    def execute(self, cap, params, rid):
        if rid in self.receipts:
            if self.receipts[rid][0] != params:
                return {"status": "rejected", "message": f"request_id {rid} 已用于另一个请求,⛔ 不复用", "replayed": False}
            return {**self.receipts[rid][1], "replayed": True}
        out = {"status": self.status.get(cap, "succeeded"), "message": "读回 ok", "replayed": False}
        self.receipts[rid] = (params, out)
        self.calls.append((cap, params, rid))
        if self.mutate and out["status"] == "succeeded" and cap == "calendar.cancel_occurrence":
            self.events = [e for e in self.events if not (e["uid"] == params["uid"] and K.occurrence_of(e) == params["occurrence"])]
        return out

    def push(self, title, body, cat, rid):
        self.pushes.append((title, body, cat, rid))
        return "succeeded"

    def start_undo(self, batch):
        self.undos.append(batch)
        return {"ask": "cu-x", "state": "pending"}

    def start_ask(self, batch):
        self.asks.append(batch)
        return {"ask": "ca-x", "state": "pending"}

    def deps(self, write=True) -> F.Deps:
        return F.Deps(extract=self.extract, read_events=self.read_events, execute=self.execute, push=self.push,
                      start_undo=self.start_undo, start_ask=self.start_ask, conf=CONF, write=write)


def notice(text, sent, sender=EDC, subject="", source="gmail", ref="1"):
    return {"source": source, "ref": ref, "sent": sent, "subject": subject, "text": text, "sender": sender}


def walk(fake: Fake, n: dict, today: date, write=True):
    app = F.CourseFlow(fake.deps(write)).build()
    return FG.trace(app, {"notice": n, "today": today.isoformat()})


WALKS: list = []


def traced(fake, n, today, write=True):
    out, w = walk(fake, n, today, write)
    WALKS.append(w)
    return out, w


# ---------------------------------------------------------------- replays

def test_replay_edc_thanksgiving_cancels_saturday_ballet_and_notifies_with_undo():
    # Replay: EDC Thanksgiving 10-10..12 -> the 10-10 Saturday ballet class is cancelled, after-the-fact notice + undo thread. Red if: a sure cancellation still shows a confirm card / no notice / no undo
    f = Fake(model=M_THANKS)
    out, w = traced(f, notice(EDC_THANKS, "2026-10-05", subject="EDC | Thanksgiving Weekend Closure"), date(2026, 10, 5))
    assert w == ["extract", "match", "decide", "conflict", "act", "readback", "notify"]
    assert [(c, p["uid"], p["occurrence"][:16]) for c, p, _ in f.calls] == [("calendar.cancel_occurrence", "BALLET-UID", "2026-10-10T10:00")]
    assert len(f.pushes) == 1 and "10-10(周六)" in f.pushes[0][1] and f.pushes[0][2] == "gmail.course" and "撤销" in f.pushes[0][1]
    assert len(f.undos) == 1 and [op["rid"] for op in f.undos[0]["ops"]] == [f.calls[0][2]] and f.asks == []


def test_replay_edc_fall_break_leaves_saturday_class_alone():
    # Replay: EDC fall break 11-10..13 (Tue to Fri) -> Saturday ballet unaffected, no write, push or question. Red if: treated as a change / asked as a mismatch
    f = Fake(model=M_FALL)
    out, w = traced(f, notice(EDC_FALL, "2026-11-08", subject="EDC | Fall Break Reminder"), date(2026, 11, 8))
    assert w == ["extract", "match", "decide"] and w.labels[-1] == ("decide", "nothing")
    assert out["plans"][0]["verdict"] == "noop" and f.calls == f.pushes == f.asks == []


def test_replay_ems_winter_break_29244_and_reminder_writes_once():
    # Replay: EMS winter-break mail (12-21..1-03) -> piano on 12-26 and 1-02 cancelled; the reminder mail of the same change -> calendar no longer has them -> nothing written or pushed.
    # Red if: only one of the two cancelled / the second mail notifies again
    f = Fake(model=M_EMS)
    out, _ = traced(f, notice(EMS_WINTER, "2026-12-10", sender=EMS, ref="29244"), date(2026, 12, 16))
    assert sorted(p["occurrence"][:10] for _, p, _ in f.calls) == ["2026-12-26", "2027-01-02"]
    assert len(f.pushes) == 1 and len(f.undos) == 1
    out2, w2 = traced(f, notice(EMS_WINTER, "2026-12-18", sender=EMS, ref="29301"), date(2026, 12, 18))
    assert w2[-1] == "decide" and len(f.calls) == 2 and len(f.pushes) == 1


def test_multi_source_same_change_executor_replay_is_silent():
    # Dedup key = course series + date + change kind: calendar read is still stale (another path just wrote) -> same request_id replayed by the executor -> no notice / no undo.
    # Red if: request_id carries the source (second path writes again) / a replay is notified as a new write
    f = Fake(model=M_EMS, mutate=False)
    traced(f, notice(EMS_WINTER, "2026-12-10", sender=EMS, ref="29244"), date(2026, 12, 16))
    out, w = traced(f, notice("Reminder: " + EMS_WINTER, "2026-12-18", sender=EMS, source="convo", ref="t-9"), date(2026, 12, 18))
    assert w[-1] == "readback" and w.labels[-1] == ("readback", "dup")
    assert len(f.calls) == 2 and len(f.pushes) == 1 and len(f.undos) == 1 and len(out["dups"]) == 2


def test_replay_vague_notice_goes_to_card_not_calendar():
    # Replay: vague notice ("may be cancelled") -> no calendar write, decision thread, card carries the writable plan. Red if: trusting the model's certain and auto writing
    f = Fake(model=M_VAGUE)
    out, w = traced(f, notice(VAGUE, "2026-12-01"), date(2026, 12, 1))
    assert w == ["extract", "match", "decide", "ask"] and f.calls == [] and f.pushes == []
    (b,) = f.asks
    assert b["items"][0]["ops"][0]["day"] == "2026-12-12" and "may" in b["items"][0]["reason"]


# ---------------------------------------------------------------- other conditional edges

def test_mixed_auto_then_ask():
    # One sure and one vague item in a message: write and notify the sure one first, then card the vague. Red if: an auto one drops the ask / the reverse
    text = EDC_THANKS + "\n" + VAGUE
    f = Fake(model={"items": M_THANKS["items"] + M_VAGUE["items"]})
    out, w = traced(f, notice(text, "2026-10-05"), date(2026, 10, 5))
    assert w == ["extract", "match", "decide", "conflict", "act", "readback", "notify", "ask"] and len(f.calls) == 1 and len(f.asks) == 1


def test_write_failed_goes_to_card_and_unknown_is_told_not_undone():
    # Auto write failed (before side effects) -> decision card (tappable retry); unknown outcome -> say "⛔ don't resend", no undo. Red if: failure silently dropped / unknown offered undo
    f = Fake(model=M_THANKS, status={"calendar.cancel_occurrence": "failed"})
    out, w = traced(f, notice(EDC_THANKS, "2026-10-05"), date(2026, 10, 5))
    assert w[-2:] == ["readback", "ask"] and "自动改没成" in f.asks[0]["items"][0]["reason"] and f.pushes == []
    g = Fake(model=M_THANKS, status={"calendar.cancel_occurrence": "unknown"})
    out, w = traced(g, notice(EDC_THANKS, "2026-10-05"), date(2026, 10, 5))
    assert w[-1] == "notify" and "别重发" in g.pushes[0][1] and g.undos == []


def test_conflicting_second_source_is_asked():
    # Two paths disagree (same class moved to different times): executor rejects "request_id 已用于另一个请求" -> card, no overwrite. Red if: the later one silently overwrites / is dropped
    f = Fake(mutate=False)
    mv = lambda hm: {"items": [item(course="EDC", kind="move", date="2026-10-17", new_start=hm, quote=f"class on October 17 moves to {hm}")]}
    f.model = mv("15:00")
    traced(f, notice("Saturday class on October 17 moves to 15:00.", "2026-10-05"), date(2026, 10, 5))
    f.model = mv("16:00")
    out, w = traced(f, notice("Saturday class on October 17 moves to 16:00.", "2026-10-06", ref="2"), date(2026, 10, 6))
    assert w[-1] == "ask" and "不一样" in f.asks[0]["items"][0]["reason"] and len(f.calls) == 1


def test_same_class_two_ways_in_one_notice_is_asked():
    # dev-review round 2 medium: two versions for one class in a message (15:00 / 16:00) had the same dedup key and the first was silently kept. Red if: one is picked and written
    text = "Saturday class on October 17 moves to 15:00. Correction: Saturday class on October 17 moves to 16:00."
    f = Fake(model={"items": [item(course="EDC", kind="move", date="2026-10-17", new_start=hm, quote=f"class on October 17 moves to {hm}")
                              for hm in ("15:00", "16:00")]})
    out, w = traced(f, notice(text, "2026-10-05"), date(2026, 10, 5))
    assert f.calls == [] and w[-1] == "ask"
    (it,) = f.asks[0]["items"]
    assert "2 种改法" in it["reason"] and len(it["ops"]) == 2


def test_extract_failed_none_unreadable_and_dry():
    # Red if: model down treated as no change (silently dropped) / judged though calendar unreadable / dry-run writes
    f = Fake(model=None)
    out, w = traced(f, notice(EDC_THANKS, "2026-10-05"), date(2026, 10, 5))
    assert w == ["extract"] and out["status"] == "extract_failed"
    out, w = traced(Fake(model={"items": []}), notice("hello", "2026-10-05"), date(2026, 10, 5))
    assert w == ["extract"] and w.labels == [("extract", "none")]
    out, w = traced(Fake(model=M_THANKS, read_ok=False), notice(EDC_THANKS, "2026-10-05"), date(2026, 10, 5))
    assert w == ["extract", "match"] and out["status"] == "unreadable"
    d = Fake(model=M_THANKS)
    out, w = traced(d, notice(EDC_THANKS, "2026-10-05"), date(2026, 10, 5), write=False)
    assert w.labels[-1] == ("decide", "dry") and d.calls == d.pushes == [] and out["plans"][0]["verdict"] == "auto"


def test_structured_source_skips_model():
    # Structured sources (school calendar / MyCity) give changes directly, no model. Red if: the model is still called / trusted not passed down
    f = Fake(model=lambda n: (_ for _ in ()).throw(AssertionError("the model must not be called")))
    n = {"source": "mycity", "ref": "x", "sent": "2026-10-01", "text": "", "course": "edc-ballet", "trusted": True,
         "changes": [{"kind": "cancel", "date": "2026-10-17", "certain": True}]}
    out, w = traced(f, n, date(2026, 10, 1))
    assert out["changes"][0]["trusted"] and [p["occurrence"][:10] for _, p, _ in f.calls] == ["2026-10-17"]


MAKEUP = {"source": "convo", "ref": "m1", "sent": "2026-11-10", "text": "", "course": "ems-piano", "trusted": True,
          "changes": [{"kind": "add", "date": "2026-11-27", "new_start": "13:45", "new_end": "14:15", "certain": True}]}


def with_gate(fake: Fake, verdict: str, **extra):
    seen = []

    def gate(new, today):
        seen.append(new)
        return {"verdict": verdict, "reason": f"fake{verdict}", **extra}
    d = fake.deps()
    d.gate = gate
    return d, seen


def test_conflict_node_holds_clashing_add_and_never_writes_it():
    # A make-up class clashes with Mia's existing event -> the conflict node hands it to the conflict subgraph (card carries this write plan); no write and no notice here.
    # Red if: written despite the clash / the period handed over isn't that class / no write plan on the card
    f = Fake()
    d, seen = with_gate(f, "held")
    out, w = FG.trace(F.CourseFlow(d).build(), {"notice": MAKEUP, "today": "2026-11-10"})
    WALKS.append(w)
    assert w.labels[-1] == ("conflict", "nothing") and f.calls == [] and f.pushes == []
    assert seen[0]["slots"] == [{"start": "2026-11-27T13:45:00-07:00", "end": "2026-11-27T14:15:00-07:00"}]
    assert seen[0]["ops"][0]["rid"] == "course-chg:add:ems-piano:20261127T1345" and out["held"][0]["conflict"] == "held"


def test_conflict_node_clear_writes_and_unreadable_or_unsent_retries():
    # Red if: not written without a clash / written when the calendar was unreadable or the conflict card not sent (⛔ as if no clash), turned into an ordinary card (tap no longer checks clashes)
    # or recorded as handled (the source never comes again -> the write is lost, dev-review round 1 high)
    f = Fake()
    d, _ = with_gate(f, "clear")
    F.CourseFlow(d).build().invoke({"notice": MAKEUP, "today": "2026-11-10"})
    assert [c for c, _p, _r in f.calls] == ["calendar.create_event"]
    for verdict, extra in (("unreadable", {}), ("held", {"unsent": True})):
        g = Fake()
        d, _ = with_gate(g, verdict, **extra)
        out, w = FG.trace(F.CourseFlow(d).build(), {"notice": MAKEUP, "today": "2026-11-10"})
        WALKS.append(w)
        assert w.labels[-1] == ("conflict", "retry") and g.calls == [] and g.asks == [] and g.pushes == []
        assert out["status"] == "unreadable" and "冲突检查没做完" in out["detail"]


def test_conflict_held_with_other_vague_item_still_asks_the_vague_one():
    # Red if: when a new class is held for a clash, the vague item of the same notice is lost too (conflict -> ask edge)
    f = Fake()
    d, _ = with_gate(f, "held")
    n = {**MAKEUP, "changes": MAKEUP["changes"] + [{"kind": "add", "date": "2026-11-28", "new_start": "13:45", "new_end": "14:15",
                                                    "certain": False}]}
    out, w = FG.trace(F.CourseFlow(d).build(), {"notice": n, "today": "2026-11-10"})
    WALKS.append(w)
    assert w.labels[-1] == ("conflict", "ask") and f.calls == [] and len(f.asks) == 1 and len(out["held"]) == 1


def test_cancel_does_not_go_through_conflict_check():
    # Red if: cancelling one (takes no new time) still checks clashes / is blocked
    f = Fake(model=M_THANKS)
    d, seen = with_gate(f, "held")
    F.CourseFlow(d).build().invoke({"notice": notice(EDC_THANKS, "2026-10-05"), "today": "2026-10-05"})
    assert seen == [] and [c for c, _p, _r in f.calls] == ["calendar.cancel_occurrence"]


SCENARIOS = (test_conflict_node_holds_clashing_add_and_never_writes_it, test_conflict_node_clear_writes_and_unreadable_or_unsent_retries,
             test_conflict_held_with_other_vague_item_still_asks_the_vague_one,
             test_replay_edc_thanksgiving_cancels_saturday_ballet_and_notifies_with_undo, test_replay_edc_fall_break_leaves_saturday_class_alone,
             test_replay_ems_winter_break_29244_and_reminder_writes_once, test_multi_source_same_change_executor_replay_is_silent,
             test_replay_vague_notice_goes_to_card_not_calendar, test_mixed_auto_then_ask, test_write_failed_goes_to_card_and_unknown_is_told_not_undone,
             test_conflicting_second_source_is_asked, test_same_class_two_ways_in_one_notice_is_asked,
             test_extract_failed_none_unreadable_and_dry, test_structured_source_skips_model)


def test_every_conditional_edge_covered():
    # Red if: a conditional edge added / changed without tests. Rerun the scenarios to collect traces (in parallel runs other tests may be in another process)
    WALKS.clear()
    for sc in SCENARIOS:
        sc()
    app = F.CourseFlow(Fake().deps()).build()
    assert FG.missing_edges(app, WALKS) == []


def test_mermaid_matches_design_doc():
    # Red if: the graph changed but the spec didn't
    app = F.CourseFlow(Fake().deps()).build()
    assert FG.doc_problem(app, ROOT / "docs/design/course-change.md", F.FLOW) is None


def test_ballet_fixture_is_saturday():
    assert all(datetime.fromisoformat(e["start"]).weekday() == 5 for e in BALLET)


def test_new_of_move_identity_includes_new_time_and_has_a_title():
    # Red (dev-review round 2): what Alex decided for a move to A (especially "don't add") carried over to a later move to B; the new class name on a time-change card is ""
    op = {"kind": "move", "key": "move:abc:20261127T1345", "new_start": "2026-11-27T15:00:00-08:00", "cap": "calendar.move_occurrence",
          "params": {"new_end": "2026-11-27T15:30:00-08:00"}, "rid": "r1", "uid": "U", "what": "11-27 钢琴改到 15:00"}
    a = F.new_of(op, "邮件")
    b = F.new_of({**op, "new_start": "2026-11-27T16:00:00-08:00", "params": {"new_end": "2026-11-27T16:30:00-08:00"}}, "邮件")
    assert a["key"] != b["key"] and a["key"].startswith(op["key"]) and a["title"] == op["what"]
