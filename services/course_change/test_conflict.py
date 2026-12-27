# -*- coding: utf-8 -*-
"""Conflict-check subgraph course-conflict before a new class enters the calendar + decision card course-clash (in-memory checkpoints; calendar / executor / Feishu / model are fakes).

Replays: a new weekly Monday class 15:45–16:30 while the family calendar already has After school (a school-day time-block series)
Mon/Tue/Wed/Fri 15:00–17:30 — it clashed yet was written. Now: code detects the clash → no write, decision card (both sides and dates); "stop the old one from a date"
→ After school is paused via calendar.school_day_pause; a free-text reply is only parsed into a date range by the model, then checked by code."""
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

from services.course_change import conflict as X

TODAY = date(2026, 12, 17)
CONF = {"course": [{"key": "edc-ballet", "keywords": ["芭蕾", "ballet"]}], "conflict": {"child_words": ["Mia"]}}


def after(day: str, rid: str = "") -> dict:
    return {"summary": "After school", "start": f"{day}T15:00:00-07:00", "end": f"{day}T17:30:00-07:00",
            "uid": "gideon-schoolday-after-2026", "recurrence_id": rid or f"{day} 22:00:00+00:00"}


def exs(day: str) -> dict:
    return {"summary": "EXS", "start": f"{day}T08:25:00-07:00", "end": f"{day}T14:40:00-07:00", "uid": "gideon-schoolday-exs-mth-2026"}


MONDAYS = ["2027-01-11", "2027-01-18", "2027-01-25"]
EVENTS = [after(d) for d in MONDAYS + ["2027-01-12", "2027-01-13"]] + [exs(d) for d in MONDAYS] + [
    {"summary": "Alex 牙医", "start": "2027-01-11T15:30:00-07:00", "end": "2027-01-11T16:30:00-07:00", "uid": "dentist"},
    {"summary": "Mia 学校家庭日(EXS)", "start": "2027-01-18", "end": "2027-01-19", "uid": "allday"}]
PHONICS = {"key": "myr:00000001:abcdef01", "title": "Mia Phonics", "source": "MyCity 报名",
           "slots": [{"start": f"{d}T15:45:00-07:00", "end": f"{d}T16:30:00-07:00"} for d in MONDAYS]}


@pytest.fixture(autouse=True)
def mem_cp(monkeypatch):
    cps = {}
    monkeypatch.setattr(X, "CHECKPOINTS", lambda flow=X.CLASH_FLOW: contextlib.nullcontext(cps.setdefault(flow, FG.memory_checkpointer())))
    return cps


class Lark:
    def __init__(self):
        self.sent, self.patched = [], []

    def send_card(self, to, card, key="", id_type=""):
        self.sent.append((to, card, key))
        return {"message_id": f"om_{len(self.sent)}"}

    def patch(self, mid, card):
        self.patched.append((mid, card))


@pytest.mark.parametrize("readback_ok", [True, False])
def test_elsa_clash_group_send_and_readback(monkeypatch, readback_ok):
    # Red: after the group wiring is ready it still DMs, uses the wrong bot or target, claims sent when read-back disagrees, or resends on replay.
    from gideon import notifycat, notifyfeishu
    from services.course_change import cards, flow

    course = notifycat.load().categories["gmail.course"]
    cal = Cal()
    calls, reads = [], []

    class Group(Lark):
        def send_card(self, to, card, key="", id_type=""):
            calls.append((to, id_type, key))
            return super().send_card(to, card, key, id_type)

        def get_message_raw(self, mid):
            reads.append(mid)
            return {"chat_id": course.chat_id if readback_ok else "oc_other"}

        update_card = Lark.patch

    group = Group()
    system_calls = []
    monkeypatch.setattr(cards, "system_fs", lambda: system_calls.append("system") or Lark())
    monkeypatch.setattr(cards, "alex_target", lambda: ("alex", "union_id"))
    monkeypatch.setitem(X.DG.WIRED_BUTTONS, X.CLASH_KEY, "any")
    monkeypatch.setattr(notifyfeishu, "default_fs_for", lambda bot: group if bot.id == "elsa" else pytest.fail(bot.id))
    monkeypatch.setattr(flow, "read_events_real", cal.read_events)

    deps = X.real_deps(write=True, conf=CONF)
    first = X.gate(PHONICS, deps, today=TODAY)
    second = X.gate(PHONICS, deps, today=TODAY)
    assert first["verdict"] == second["verdict"] == "held"
    assert first["card"]["message_id"] == "om_1"
    assert first["card"]["sent"] == ("ok" if readback_ok else "unknown")
    assert bool(first.get("unsent")) == bool(second.get("unsent")) == (not readback_ok)
    assert not system_calls and calls == [(course.chat_id, "chat_id", f"course-clash:{first['ask']}")]
    assert course.chat_id == "oc_example_course_group"
    assert reads == ["om_1"]
    if readback_ok:
        # Red: the reply opens a new thread, the card is patched with the wrong identity, or the old button still runs after a reply.
        hooks = X.real_hooks(sender=False, run_cap=cal.run_cap)
        ok, msg = X.reply(first["ask"], "两个都留", hooks=hooks, today=TODAY, parse=lambda *_: {"choice": "keep"})
        assert ok and "已按你说的办" in msg
        assert [mid for mid, _ in group.patched] == ["om_1"] and not system_calls
        assert "处理过" in click(hooks, group, "stop")["toast"]["content"]
        assert not cal.calls


def test_existing_dm_clash_stays_on_original_thread_when_group_is_wired(monkeypatch):
    # Red: enabling the group wiring resends the old DM card, or the old card cannot be patched by its original app.
    from gideon import notifyfeishu
    from services.course_change import cards, flow

    class System(Lark):
        update_card = Lark.patch

    cal, system = Cal(), System()
    monkeypatch.setattr(cards, "system_fs", lambda: system)
    monkeypatch.setattr(cards, "alex_target", lambda: ("alex", "union_id"))
    monkeypatch.setattr(flow, "read_events_real", cal.read_events)
    monkeypatch.setattr(notifyfeishu, "default_fs_for", lambda *_: pytest.fail("旧卡不接 Elsa"))
    monkeypatch.setitem(X.DG.WIRED_BUTTONS, X.CLASH_KEY, "system")
    first = X.gate(PHONICS, X.real_deps(write=True, conf=CONF), today=TODAY)
    monkeypatch.setitem(X.DG.WIRED_BUTTONS, X.CLASH_KEY, "any")
    again = X.gate(PHONICS, X.real_deps(write=True, conf=CONF), today=TODAY)
    assert again["ask"] == first["ask"] and len(system.sent) == 1
    assert "正在" in click(X.real_hooks(sender=False, run_cap=cal.run_cap), system, "skip")["toast"]["content"]
    assert [mid for mid, _ in system.patched] == ["om_1"]


class Cal:
    def __init__(self, events=EVENTS, readable=True):
        self.events, self.readable, self.reads, self.calls = list(events), readable, [], []

    def read_events(self, start, days):
        self.reads.append((start, days))
        if not self.readable:
            return None
        return [e for e in self.events if start.isoformat() <= e["start"][:10] < date.fromordinal(start.toordinal() + days).isoformat()]

    def run_cap(self, cap, params, rid):
        self.calls.append((cap, params, rid))
        return {"status": "succeeded", "message": "", "replayed": False}


def wire(cal, lark, write=True):
    h = X.ClashHooks(run_cap=cal.run_cap, sys_fs=lark, target=("alex", "union_id"), patcher=lark.patch, today=TODAY)
    deps = X.Deps(read_events=cal.read_events, peek=lambda ask: X.peek_card(h, ask), start_card=lambda b: X.start_card(h, b),
                  conf=CONF, write=write)
    return h, deps


def value(lark, choice, i=-1):
    v = next(a for el in lark.sent[i][1]["elements"] if el.get("tag") == "action" for a in el["actions"])["value"]
    return {**v, "choice": choice}


def click(h, lark, choice, event="e1", owner=True):
    mid = "om_%d" % len(lark.sent)                                   # newest card
    resp, job = X.handle_action(value(lark, choice), is_owner=owner, message_id=mid, event_id=event, hooks=h)
    if job:
        job()
    return resp


# ---------------------------------------------------------------- pure criteria

def test_clashes_only_same_child_timed_overlaps_with_recurring_expanded():
    # Red: After school (every occurrence of the series) missed / Alex's own dentist, the all-day family day or a non-overlapping EXS counted as clashes / the new class clashing with itself
    cl = X.clashes(PHONICS, EVENTS + [{**after("2027-01-11"), "summary": PHONICS["title"], "uid": "gideon-myr-00100001-x"}], CONF)
    assert [(c["day"], c["old_title"], c["segment"]) for c in cl] == [(d, "After school", "after") for d in MONDAYS]
    assert cl[0]["old_occ"].startswith("2027-01-11T15:00")
    touching = {**PHONICS, "slots": [{"start": "2027-01-11T17:30:00-07:00", "end": "2027-01-11T18:00:00-07:00"}]}
    assert X.clashes(touching, EVENTS, CONF) == []                       # touching end to start is not a clash
    ballet = [{"summary": "芭蕾", "start": "2027-01-11T16:00:00-07:00", "end": "2027-01-11T17:00:00-07:00", "uid": "b"}]
    assert [c["old_title"] for c in X.clashes(PHONICS, ballet, CONF)] == ["芭蕾"]   # registered-class keywords count as Mia's too


def test_ask_id_stable_per_new_course_and_old_series():
    # Red: the ticket id carries dates / exceptions → another card on every calendar change; different new classes share one card
    cl = X.clashes(PHONICS, EVENTS, CONF)
    assert X.ask_id(PHONICS) == X.ask_id({**PHONICS, "slots": PHONICS["slots"][:1]})
    assert X.ask_id(PHONICS) != X.ask_id({**PHONICS, "key": "other"})
    assert X.ask_id(PHONICS, cl) == X.ask_id(PHONICS, cl[:1]) != X.ask_id(PHONICS)


def test_own_generations_by_prefix_are_not_clashes():
    # Red: when MyCity changes generation, the class's own previous generation (title may differ) is taken as a clash
    prev = {"summary": "Phonics(旧名)", "start": "2027-01-11T15:45:00-07:00", "end": "2027-01-11T16:30:00-07:00",
            "uid": "gideon-myr-00000001-aaaaaaaa-v1"}
    assert [c["old_uid"] for c in X.clashes(PHONICS, [prev], CONF)] == [prev["uid"]]
    assert X.clashes({**PHONICS, "own_prefixes": ["gideon-myr-00000001-"]}, [prev], CONF) == []


# ---------------------------------------------------------------- check subgraph

def test_phonics_replay_clash_holds_and_sends_one_card():
    # Red: written despite clashing with After school; card lacks both sides and dates; a new card on every rerun
    cal, lark = Cal(), Lark()
    _h, deps = wire(cal, lark)
    out = X.gate(PHONICS, deps, today=TODAY)
    assert out["verdict"] == "held" and len(lark.sent) == 1
    text = str(lark.sent[0][1])
    assert "After school" in text and "15:00–17:30" in text and "15:45–16:30" in text and "1-11(周一)" in text
    assert [b["text"]["content"] for el in lark.sent[0][1]["elements"] if el.get("tag") == "action" for b in el["actions"]] == \
        [c.label for c in X.CHOICES]
    again = X.gate(PHONICS, deps, today=TODAY)
    assert again["verdict"] == "held" and len(lark.sent) == 1


def test_no_clash_is_clear_and_unreadable_is_not_clear():
    # Red: asking without a clash / an unreadable calendar treated as no clash and written
    cal, lark = Cal(events=[exs(d) for d in MONDAYS]), Lark()
    assert X.gate(PHONICS, wire(cal, lark)[1], today=TODAY)["verdict"] == "clear" and not lark.sent
    assert X.gate(PHONICS, wire(Cal(readable=False), lark)[1], today=TODAY)["verdict"] == "unreadable"


def test_dry_run_judges_without_card():
    # Red: a dev session / dry-run sends a card
    cal, lark = Cal(), Lark()
    out = X.gate(PHONICS, wire(cal, lark, write=False)[1], today=TODAY)
    assert out["verdict"] == "held" and out["clashes"] and not lark.sent


def test_long_course_reads_calendar_in_62_day_chunks():
    # Red: one read over the calendar.events limit (62 days) is refused by the executor → unreadable forever
    long = {**PHONICS, "slots": [{"start": "2027-01-11T15:45:00-07:00", "end": "2027-01-11T16:30:00-07:00"},
                                 {"start": "2027-05-31T15:45:00-07:00", "end": "2027-05-31T16:30:00-07:00"}]}
    cal = Cal()
    X.gate(long, wire(cal, Lark())[1], today=TODAY)
    assert all(d <= 62 for _s, d in cal.reads) and len(cal.reads) == 3


# ---------------------------------------------------------------- decision

def test_stop_button_pauses_after_school_from_first_clash_then_gate_clears():
    # Red: "stop the old one" skips calendar.school_day_pause / the stop date is not the first clashing day / the source stays blocked after deciding
    cal, lark = Cal(), Lark()
    h, deps = wire(cal, lark)
    X.gate(PHONICS, deps, today=TODAY)
    click(h, lark, "stop")
    (cap, params, rid), = cal.calls
    assert cap == "calendar.school_day_pause" and params == {"segment": "after", "from": "2027-01-11"} and "pause:after" in rid
    assert "已按你说的办" in str(lark.patched[-1][1])
    assert X.gate(PHONICS, deps, today=TODAY)["verdict"] == "clear"


def test_decision_holds_when_remaining_clashes_shrink_but_new_series_asks_again():
    # Red: after "stop the old one" fewer clashes remain → the ticket id changes, another card / the source blocked again;
    # or after deciding, a clash with an old series not on the card passes straight through (never an unasked clash)
    ballet = [{"summary": "芭蕾", "start": f"{d}T16:00:00-07:00", "end": f"{d}T17:00:00-07:00", "uid": "BAL",
               "recurrence_id": f"{d}T16:00:00-07:00"} for d in MONDAYS]
    cal, lark = Cal(events=EVENTS + ballet), Lark()
    h, deps = wire(cal, lark)
    X.gate(PHONICS, deps, today=TODAY)
    click(h, lark, "stop")
    cal.events = [e for e in cal.events if e["uid"] != "BAL"]                       # those ballet sessions were cancelled, only After school left
    assert X.gate(PHONICS, deps, today=TODAY)["verdict"] == "clear" and len(lark.sent) == 1
    cal.events = EVENTS + [{"summary": "Mia 游泳", "start": "2027-01-18T16:00:00-07:00", "end": "2027-01-18T16:45:00-07:00",
                            "uid": "SWIM"}]
    out = X.gate(PHONICS, deps, today=TODAY)
    assert out["verdict"] == "held" and len(lark.sent) == 2 and out["ask"] != X.ask_id(PHONICS)
    assert X.gate(PHONICS, deps, today=TODAY)["verdict"] == "held" and len(lark.sent) == 2


def test_card_not_sent_or_board_unreadable_is_marked_unsent():
    # Red: card not sent / ticket unreadable but only "held" reported, the source marked handled → nobody is ever asked
    cal = Cal()

    def boom(_b):
        raise RuntimeError("飞书挂了")
    deps = X.Deps(read_events=cal.read_events, peek=lambda ask: None, start_card=boom, conf=CONF)
    out = X.gate(PHONICS, deps, today=TODAY)
    assert out["verdict"] == "held" and out["unsent"] is True
    deps = X.Deps(read_events=cal.read_events, peek=lambda ask: None, start_card=lambda b: {"ask": "x", "state": "rejected"}, conf=CONF)
    assert X.gate(PHONICS, deps, today=TODAY)["unsent"] is True

    def bad_peek(_a):
        raise OSError("PG")
    deps = X.Deps(read_events=cal.read_events, peek=bad_peek, start_card=lambda b: {}, conf=CONF)
    assert X.gate(PHONICS, deps, today=TODAY)["unsent"] is True
    lark = Lark()
    assert "unsent" not in X.gate(PHONICS, wire(cal, lark)[1], today=TODAY) and len(lark.sent) == 1


def test_keep_and_skip_decisions():
    # Red: "keep both" still blocks the source / writes when it should not / owner-only check broken
    cal, lark = Cal(), Lark()
    h, deps = wire(cal, lark)
    X.gate(PHONICS, deps, today=TODAY)
    assert "无权限" in str(click(h, lark, "keep", owner=False))
    click(h, lark, "keep")
    assert X.gate(PHONICS, deps, today=TODAY)["verdict"] == "clear" and cal.calls == []
    hip = {**PHONICS, "key": "myr:00100002", "title": "Mia Hip Hop"}
    X.gate(hip, deps, today=TODAY)
    click(h, lark, "skip", event="e2")
    assert X.gate(hip, deps, today=TODAY)["verdict"] == "skip"


def test_batch_ops_written_with_original_request_id_on_keep():
    # Red: the write plan carried by a course change / conversation source is not written after the decision, or gets a new request_id (a source rerun writes a second one)
    cal, lark = Cal(), Lark()
    h, deps = wire(cal, lark)
    op = {"cap": "calendar.create_event", "params": {"title": "芭蕾补课", "date": "2027-01-11", "start": "15:45"},
          "rid": "course-chg:add:edc-ballet:20270111T1545", "what": "1-11 芭蕾补课"}
    X.gate({**PHONICS, "key": "course-chg:add:x", "slots": PHONICS["slots"][:1], "ops": [op]}, deps, today=TODAY)
    click(h, lark, "keep")
    assert cal.calls == [("calendar.create_event", op["params"], op["rid"])]


def test_reply_text_parsed_to_range_checked_and_resumes():
    # Red: reply "Friday 12-18 is the last day, none after that for now" → not paused from 12-19; the model's date used unchecked; a handled card still accepting
    cal, lark = Cal(), Lark()
    h, deps = wire(cal, lark)
    ask = X.gate(PHONICS, deps, today=TODAY)["ask"]
    bad = lambda text, batch, today: {"choice": "stop", "from": "2026-12-19", "resume": "2026-12-01"}
    ok, msg = X.reply(ask, "乱说", hooks=h, today=TODAY, parse=bad)
    assert not ok and "不晚于" in msg and cal.calls == []
    assert X.reply(ask, "嗯", hooks=h, today=TODAY, parse=lambda *a: None)[0] is False
    good = lambda text, batch, today: {"choice": "stop", "from": "2026-12-19", "resume": ""}
    ok, msg = X.reply(ask, "这周五(12-18)是 After school 最后一天,之后暂时不上", hooks=h, today=TODAY, parse=good)
    assert ok, msg
    assert cal.calls[0][:2] == ("calendar.school_day_pause", {"segment": "after", "from": "2026-12-19"})
    ok2, msg2 = X.reply(ask, "再说一次", hooks=h, today=TODAY, parse=good)
    assert not ok2 and "处理过" in msg2 and len(cal.calls) == 1


def test_check_reply_rules():
    # Red: an unclear option is executed / an absurd date is used
    assert X.check_reply({"choice": "", "from": "", "resume": ""}, TODAY)[0] is None
    assert X.check_reply({"choice": "stop", "from": "2030-01-01", "resume": ""}, TODAY)[0] is None
    assert X.check_reply({"choice": "stop", "from": "2026-12-01", "resume": ""}, TODAY)[0] is None   # a past stop date (would erase attended sessions)
    assert X.check_reply({"choice": "keep", "from": "", "resume": ""}, TODAY)[0] == {"choice": "keep"}
    assert X.check_reply({"choice": "stop", "from": "2026-12-19", "resume": "2027-01-05"}, TODAY)[0] == \
        {"choice": "stop", "range": {"from": "2026-12-19", "resume": "2027-01-05"}}
    # only the resume date given: it is kept, the first stopped day defaults to the first clashing day (never drop the resume date into "undecided")
    val = X.check_reply({"choice": "stop", "from": "", "resume": "2027-02-01"}, TODAY)[0]
    assert val == {"choice": "stop", "range": {"from": "", "resume": "2027-02-01"}}
    cl = X.clashes(PHONICS, EVENTS, CONF)
    assert X.stop_range({"batch": {"clashes": cl}, "range": val["range"]})[0] == {"from": "2027-01-11", "resume": "2027-02-01"}
    assert X.stop_range({"batch": {"clashes": cl}, "range": {"from": "", "resume": "2027-01-11"}})[0] is None


def test_stop_non_segment_cancels_only_clashing_occurrences_in_range():
    # Red: "stop the old one" on another series deletes it entirely / cancels outside the range
    ballet = [{"summary": "芭蕾", "start": f"{d}T16:00:00-07:00", "end": f"{d}T17:00:00-07:00", "uid": "BAL",
               "recurrence_id": f"{d}T16:00:00-07:00"} for d in MONDAYS]
    cl = X.clashes(PHONICS, ballet, CONF)
    ops = X.stop_ops("cx-1", cl, {"from": "2027-01-18", "resume": "2027-01-25"})
    assert [(c, p["occurrence"][:10]) for c, p, _r, _w in ops] == [("calendar.cancel_occurrence", "2027-01-18")]


# ---------------------------------------------------------------- graph: every conditional edge + doc reconciliation

def test_every_conditional_edge_covered_and_doc_matches():
    # Red if: a new / changed conditional edge is untested; the graph changed but docs/design/course-conflict.md did not
    walks = []
    cal, lark = Cal(), Lark()
    _h, deps = wire(cal, lark)
    for new, d in ((PHONICS, deps), (PHONICS, deps),                                   # send card → come again and read the thread state
                   ({**PHONICS, "slots": []}, deps),                                    # no times: read ends directly
                   (PHONICS, wire(Cal(events=[exs(x) for x in MONDAYS]), lark)[1])):    # no clash
        _out, w = FG.trace(X.ConflictFlow(d).build(), {"new": new, "today": TODAY.isoformat()})
        walks.append(w)
    app = X.ConflictFlow(deps).build()
    assert FG.missing_edges(app, walks) == []
    assert FG.doc_problem(app, ROOT / "docs/design/course-conflict.md", X.FLOW) is None


# ---------------------------------------------------------------- thread lifecycle

def test_pruned_decision_is_not_reasked_and_not_reported_as_sent(mem_cp):
    # Red: a decided card pruned by graph prune two weeks later → treated as never asked; run_thread in ask sends no card yet reports 「已私信 Alex」
    cal, lark = Cal(), Lark()
    h, deps = wire(cal, lark)
    X.gate(PHONICS, deps, today=TODAY)
    click(h, lark, "skip")
    cp = mem_cp[X.CLASH_FLOW]
    for t in cp.threads.values():
        t["done_at"] -= 30 * 86400
    assert FG.prune_done(cp, 14, execute=True)["deleted"]
    out = X.gate(PHONICS, deps, today=TODAY)
    assert out["verdict"] == "held" and out["unsent"] is True and out.get("pruned") and len(lark.sent) == 1


def test_stuck_rejected_thread_is_restarted_by_next_round(monkeypatch):
    # Red: after a rejected card send the thread is not dropped (drop failed) → every later round reads rejected as "waiting for Alex", never sent and the source thinks it asked
    cal = Cal()

    class Down(Lark):
        def send_card(self, *a, **k):
            raise X.DG.SendRejected("飞书拒了")
    down, lark = Down(), Lark()
    h, deps = wire(cal, down)
    real_drop = X.DG.drop_thread
    monkeypatch.setattr(X.DG, "drop_thread", lambda *a, **k: None)
    assert X.gate(PHONICS, deps, today=TODAY)["unsent"] is True
    monkeypatch.setattr(X.DG, "drop_thread", real_drop)
    h.sys_fs = lark
    out = X.gate(PHONICS, deps, today=TODAY)
    assert out["verdict"] == "held" and not out.get("unsent") and len(lark.sent) == 1


def test_stop_clicked_after_first_clash_day_starts_today(mem_cp):
    # Red: "stop the old one" clicked days after the card, the default stop date (first clashing day) is past → a pause with undecided resume pulls the series into the past
    cal, lark = Cal(), Lark()
    h, deps = wire(cal, lark)
    X.gate(PHONICS, deps, today=TODAY)
    h.today = date(2027, 1, 13)
    click(h, lark, "stop")
    (cap, params, _rid), = cal.calls
    assert cap == "calendar.school_day_pause" and params["from"] == "2027-01-13"


# ---------------------------------------------------------------- card wording / closing cards

JAMIE = {"summary": "Mia 补课(Jamie 老师)", "start": "2026-12-20T14:15:00-07:00", "end": "2026-12-20T15:15:00-07:00",
           "uid": "gideon-fs-e0c77be18131df70c07b8264a49e214a"}
PIANO = {"key": "convo-new-piano-jamie-20261220T1430", "title": "钢琴补课", "source": "对话「钢琴 Jamie」 · Gmail 线程「Mia lesson on Jan 2」",
         "slots": [{"start": "2026-12-20T14:30:00-07:00", "end": "2026-12-20T15:30:00-07:00"}]}


def test_missing_source_refused_before_any_card():
    # Red: the conversation calendar's source swallowed by a comment, the card went out with an empty 「来源:」; source is now required, without it nothing is written and no card sent
    cal, lark = Cal(events=[JAMIE]), Lark()
    _h, deps = wire(cal, lark)
    out = X.gate({**PIANO, "source": ""}, deps, today=TODAY)
    assert out["verdict"] == "unreadable" and "source" in out["reason"] and lark.sent == [] and cal.reads == []


def test_card_names_source_and_example_from_this_clash_not_after_school():
    # Red: the reply example hardcodes 「After school 12-18 是最后一天」 (the piano make-up clashes with Jamie's session); empty source
    cal, lark = Cal(events=[JAMIE]), Lark()
    _h, deps = wire(cal, lark)
    assert X.gate(PIANO, deps, today=TODAY)["verdict"] == "held"
    text = lark.sent[0][1]["elements"][0]["content"]
    assert "来源:对话「钢琴 Jamie」" in text and "Mia lesson on Jan 2" in text
    assert "After school" not in text and "「Mia 补课(Jamie 老师) 从 12-20 起停" in text


def test_close_waiting_card_executes_nothing_and_source_then_skips():
    # Red: closing executes (creates the new class / stops the old), the card is not changed to a note, the source re-check sends another card; closing without a reason
    cal, lark = Cal(events=[JAMIE]), Lark()
    h, deps = wire(cal, lark)
    ask = X.gate({**PIANO, "ops": [{"cap": "calendar.create_event", "params": {}, "rid": "convo-new-x"}]}, deps, today=TODAY)["ask"]
    assert X.close(ask, "", hooks=h)[0] is False
    ok, msg = X.close(ask, "往来判出是改时间,日历已是 14:30-15:30", hooks=h)
    assert ok and "已收掉" in msg and cal.calls == []
    assert "已收掉" in lark.patched[-1][1]["elements"][-1]["content"]
    out = X.gate(PIANO, deps, today=TODAY)
    assert out["verdict"] == "skip" and "closed" in out["reason"] and len(lark.sent) == 1
    assert X.close(ask, "再收一次", hooks=h)[0] is False
