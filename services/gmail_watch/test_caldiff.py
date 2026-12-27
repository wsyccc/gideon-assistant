# -*- coding: utf-8 -*-
"""Tests of schedule-change mail: thinking on automatically, compared with the family calendar, confirm card.
Covers: replay of a teacher mail (12-12 only cancel 12-26 / 12-01 cancel 12-19+12-26 / already consistent, skipped), no noise for non-schedule mail,
single and recurring cancel / reschedule / add, extended calendar reading, hard gates on quote / date / time / ambiguity / school days, replay and no re-send on unknown,
watch.py integration retries. Confirm card buttons (decision thread: Alex only / double taps / readback / ignore / expiry / crash resume): test_caldiff_cards.py;
every graph edge: test_caldiff_flow.py."""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import contextlib

import pytest

from gideon.adapters import flowgraph as FG
from gideon.connectors.feishu import FeishuError
from gideon.core.executor import Outcome
from services.gmail_watch import caldiff as CD     # the same module as caldiff_flow / caldiff_cards (exception classes must be identical)

HERE = Path(__file__).parent

_spec_w = importlib.util.spec_from_file_location("gmail_watch_cd", HERE / "watch.py")
W = importlib.util.module_from_spec(_spec_w)
_spec_w.loader.exec_module(W)

JAMIE_HEADER = {
    "from_name": "Jamie Hart",
    "from_addr": "teacher.jamie@example.org",
    "subject": "Winter winter recital & winter break dates",
    "date": "Tue, 1 Dec 2026 23:15:32 -0700",
    "message_id": "<CAexampleexampleexampleexampleexampleexample1+C41Ngg@mail.gmail.com>",
}

JAMIE_BODY = {
    "text": (
        "Hi parents,\n"
        "Happy December! I hope everyone is staying warm. A few reminders before the end of the year -\n"
        "*For all students -*\n"
        "A reminder that winter break at the music school runs from Saturday, December 19th, to Friday, January 1st. "
        "Our lesson schedule is as follows:\n"
        "Last lesson First lesson\n"
        "Wednesday students Dec 16 Jan 6\n"
        "Friday students Dec 18 Jan 8\n"
        "Saturday students Dec 12 Jan 2\n"
        "Sunday students Dec 13 Jan 3\n"
        "*For students performing at the Winter Music Gala -*\n"
        "Our winter recital is this Sunday, December 6th, starting at 3:45 PM, at St. Mary's Church.\n"
        "16 Mia Jingle Bells, J. Marks (using music)\n"
        "Kind regards,\nJamie"
    ),
    "links": [],
    "attachments": [],
}

PIANO_UID = "00000000-0000-4000-8000-0000000000B1"


def _piano_ev(day: str, rid_utc: str) -> dict:
    return {
        "summary": "钢琴课",
        "start": f"{day}T17:15:00-07:00",
        "end": f"{day}T17:45:00-07:00",
        "all_day": False,
        "location": "100 Example Rd #1, Example City, BC",
        "uid": PIANO_UID,
        "recurrence_id": rid_utc,
    }


def _schoolday_ev(day: str) -> dict:
    return {
        "summary": "EXS",
        "start": f"{day}T08:25:00-07:00",
        "end": f"{day}T14:40:00-07:00",
        "all_day": False,
        "location": "EXS",
        "uid": "gideon-schoolday-exs-mth-2026",
        "recurrence_id": f"{day} 15:25:00+00:00",
    }


def _reader(events: list[dict]):
    calls = []

    def fn(start: date, days: int):
        calls.append((start, days))
        end_iso = date.fromordinal(start.toordinal() + days).isoformat()
        s_iso = start.isoformat()
        return [e for e in events if s_iso <= str(e.get("start") or "")[:10] < end_iso]
    return fn, calls


class FakeEx:
    def __init__(self, status="succeeded", msg="ok"):
        self.calls = []
        self.status = status
        self.msg = msg

    def execute(self, cap, params, *, principal_kind, principal_id, request_id):
        self.calls.append((cap, params, principal_kind, principal_id, request_id))
        if cap == "calendar.events":
            return Outcome("succeeded", cap, "ok")
        return Outcome(self.status, cap, self.msg)


@pytest.fixture(autouse=True)
def _mem_threads(monkeypatch):
    """Confirm card threads use in-process checkpoints (⛔ connecting to NAS PG)."""
    from services.gmail_watch import caldiff_cards as CC
    cp = FG.memory_checkpointer()
    monkeypatch.setattr(CC, "CHECKPOINTS", lambda flow: contextlib.nullcontext(cp))
    return cp


# ---------------------------------------------------------------- 1. prefilter: non-schedule mail is not disturbed

def test_non_schedule_emails_do_not_trigger(tmp_path):
    # Red if: loosening is_schedule_candidate makes bills / parcels / transactions / promos / no-change notices call the model or send a card
    non_sched = [
        ({"from_name": "Amazon.ca", "from_addr": "auto-confirm@amazon.ca", "subject": "Your piano book order has been cancelled"},
         {"text": "Your Amazon order #123 for Piano Adventures was cancelled on Dec 15."}),
        ({"from_name": "Examplebroker", "from_addr": "support@examplebroker.com", "subject": "Recurring trade schedule executed"},
         {"text": "Your scheduled buy order was filled."}),
        ({"from_name": "Gap", "from_addr": "promo@gap.com", "subject": "Holiday Break Sale - 40% off!"},
         {"text": "Shop our winter break collection before it closes."}),
        ({"from_name": "Cart Supply Shop", "from_addr": "news@cartstore.com", "subject": "Start saving this weekend"},
         {"text": "Private cart break deals for smart shoppers."}),  # art hits start/cart, vet hits private
        ({"from_name": "Jamie Hart", "from_addr": "teacher.jamie@example.org", "subject": "Great job Mia!"},
         {"text": "Mia played wonderfully today, keep practicing at home."}),
    ]
    called = []
    for h, b in non_sched:
        child = h["from_addr"] == "teacher.jamie@example.org"
        assert CD.is_schedule_candidate(h, b, child_sender=child) is False
        st, prop = CD.process(
            h, b, child_sender=child, today=date(2026, 12, 12),
            read_events=lambda s, d: called.append("cal") or [],
            extract=lambda p: called.append("llm") or {},
            send_card=lambda c, k: called.append("card") or "om_x",
        )
        assert st == "skip" and prop is None
    assert called == []


def test_schedule_candidates_hit_for_teacher_and_clinic():
    # Red if: a course teacher's holiday mail or a clinic reschedule mail is wrongly rejected by the prefilter
    assert CD.is_schedule_candidate(JAMIE_HEADER, JAMIE_BODY, child_sender=True) is True
    clinic_h = {"from_name": "Example Dental Clinic", "from_addr": "info@dental.example",
                "subject": "Appointment rescheduled to Jan 15"}
    clinic_b = {"text": "Hi Alex, your dental appointment has been moved to Jan 15 at 2:30 PM."}
    assert CD.is_schedule_candidate(clinic_h, clinic_b, child_sender=False) is True


# ---------------------------------------------------------------- 2. teacher mail replay

def test_jamie_replay_dec12_cancels_dec26_and_sends_card(tmp_path):
    # Red if: replaying the 12-01 mail on the 12-12 calendar snapshot (12-19 cancelled, 12-26 still there, 01-02 there) yields no "cancel 12-26" or sends no confirm card
    events = [
        _schoolday_ev("2026-12-14"),
        _piano_ev("2026-12-12", "2026-12-13 00:15:00+00:00"),
        _piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00"),
        _piano_ev("2027-01-02", "2027-01-03 00:15:00+00:00"),
    ]
    read_ev, _ = _reader(events)
    prompts, cards = [], []

    def fake_extract(prompt: str):
        prompts.append(prompt)
        return {
            "has_schedule_change": True,
            "topic": "钢琴课(Jamie)",
            "summary": "寒假 12-19 至 01-01 停课，01-02 复课；家庭日历里 12-26 钢琴课仍未取消。",
            "changes": [
                {
                    "kind": "cancel_range",
                    "series_id": "S1",
                    "target_summary": "钢琴课",
                    "date_from": "2026-12-19",
                    "date_to": "2027-01-01",
                    "quote": "winter break at the music school runs from Saturday, December 19th, to Friday, January 1st",
                    "confidence": "high",
                    "summary_zh": "寒假停课取消区间内的钢琴课",
                }
            ],
            "questions": [],
        }

    st, prop = CD.process(
        JAMIE_HEADER, JAMIE_BODY, child_sender=True, today=date(2026, 12, 12),
        read_events=read_ev, extract=fake_extract,
        send_card=lambda c, k: (cards.append((c, k)) or "om_jamie_card"),
    )
    assert st == "sent" and prop is not None
    assert "钢琴课" in prompts[0] and "2026-12-26" in prompts[0]
    assert "gideon-schoolday" not in prompts[0]
    assert len(prop["actions"]) == 1
    act = prop["actions"][0]
    assert act["cap"] == "calendar.cancel_occurrence"
    assert act["params"] == {"uid": PIANO_UID, "occurrence": "2026-12-26T17:15:00-07:00"}
    assert "2026-12-26" in act["label"] and "钢琴课" in act["label"]
    assert len(cards) == 1
    card, key = cards[0]
    assert key == f"caldiff:{prop['id']}"
    assert "schema" not in card and card["config"]["update_multi"] is True
    btns = [a for e in card["elements"] if e["tag"] == "action" for a in e["actions"]]
    assert {b["value"]["choice"] for b in btns} == {"confirm", "cancel"}
    assert all(b["value"]["caldiff"] == prop["id"] for b in btns)


def test_jamie_replay_single_cancel_dec26_passes_quote_range_grounding(tmp_path):
    # Red if: the model directly outputs a single cancel 2026-12-26 (the mail never writes Dec 26, but the quote covers Dec 19~Jan 1) and the date gate wrongly blocks it
    events = [
        _piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00"),
        _piano_ev("2027-01-02", "2027-01-03 00:15:00+00:00"),
    ]
    read_ev, _ = _reader(events)
    cards = []

    def fake_extract(_):
        return {
            "has_schedule_change": True,
            "topic": "钢琴课",
            "summary": "寒假取消 12-26 钢琴课",
            "changes": [{
                "kind": "cancel",
                "series_id": "S1",
                "target_summary": "钢琴课",
                "date": "2026-12-26",
                "quote": "winter break at the music school runs from Saturday, December 19th, to Friday, January 1st",
                "confidence": "high",
                "summary_zh": "取消 12-26 钢琴课",
            }],
            "questions": [],
        }

    st, prop = CD.process(
        JAMIE_HEADER, JAMIE_BODY, child_sender=True, today=date(2026, 12, 12),
        read_events=read_ev, extract=fake_extract,
        send_card=lambda c, k: (cards.append(c) or "om_c2"),
    )
    assert st == "sent" and len(prop["actions"]) == 1
    assert prop["actions"][0]["params"]["occurrence"] == "2026-12-26T17:15:00-07:00"


def test_jamie_replay_dec01_cancels_both_and_adds_recital(tmp_path):
    # Red if: on 12-01, with 12-19 and 12-26 in the calendar and the 12-06 gala not, a cancel or add is missed or duplicate removal fails
    events = [
        _piano_ev("2026-12-12", "2026-12-13 00:15:00+00:00"),
        _piano_ev("2026-12-19", "2026-12-20 00:15:00+00:00"),
        _piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00"),
        _piano_ev("2027-01-02", "2027-01-03 00:15:00+00:00"),
    ]
    read_ev, _ = _reader(events)
    cards = []

    def fake_extract(_):
        return {
            "has_schedule_change": True,
            "topic": "钢琴课与冬季音乐会",
            "summary": "新增 12-06 音乐会，寒假取消 12-19 与 12-26 钢琴课。",
            "changes": [
                {
                    "kind": "cancel_range", "series_id": "S1", "date_from": "2026-12-19", "date_to": "2027-01-01",
                    "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "high",
                },
                {
                    "kind": "cancel", "series_id": "S1", "date": "2026-12-26",
                    "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "high",
                },  # duplicates cancel_range; code should dedupe it
                {
                    "kind": "add", "title": "Winter Music Gala 冬季音乐会", "date": "2026-12-06", "new_start": "15:45",
                    "location": "St. Mary's Church",
                    "quote": "Our winter recital is this Sunday, December 6th, starting at 3:45 PM",
                    "confidence": "high",
                },
            ],
            "questions": [],
        }

    st, prop = CD.process(
        JAMIE_HEADER, JAMIE_BODY, child_sender=True, today=date(2026, 12, 1),
        read_events=read_ev, extract=fake_extract,
        send_card=lambda c, k: (cards.append(c) or "om_c3"),
    )
    assert st == "sent" and len(prop["actions"]) == 3
    assert [(a["op"], a["cap"]) for a in prop["actions"]] == [
        ("add", "calendar.create_event"),
        ("cancel", "calendar.cancel_occurrence"),
        ("cancel", "calendar.cancel_occurrence"),
    ]
    assert prop["actions"][1]["params"]["occurrence"] == "2026-12-19T17:15:00-07:00"
    assert prop["actions"][2]["params"]["occurrence"] == "2026-12-26T17:15:00-07:00"


def test_already_in_sync_calendar_sends_no_card(tmp_path):
    # Red if: with 12-19 and 12-26 already cancelled and the calendar consistent, a confirm card still disturbs Alex
    events = [_piano_ev("2027-01-02", "2027-01-03 00:15:00+00:00")]
    read_ev, _ = _reader(events)
    cards = []

    def fake_extract(_):
        return {
            "has_schedule_change": True,
            "topic": "钢琴课",
            "summary": "寒假停课",
            "changes": [{
                "kind": "cancel_range", "series_id": "S1", "date_from": "2026-12-19", "date_to": "2027-01-01",
                "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "high",
            }],
            "questions": [],
        }

    st, prop = CD.process(
        JAMIE_HEADER, JAMIE_BODY, child_sender=True, today=date(2026, 12, 13),
        read_events=read_ev, extract=fake_extract,
        send_card=lambda c, k: (cards.append(c) or "om_bad"),
    )
    assert st == "skip" and prop is None and cards == []


# ---------------------------------------------------------------- 3. reschedule / single delete / extended reading / existing dedupe

def test_move_single_and_recurring_and_delete_single(tmp_path):
    # Red if: a single reschedule lacks require_single / a recurring one does not use move_occurrence / a single cancel does not use delete_event
    h = {
        "from_name": "Example Dental Clinic",
        "from_addr": "info@dental.example",
        "subject": "Dental appointment updates",
        "date": "Mon, 4 Jan 2027 09:00:00 -0700",
        "message_id": "<dental-1@x>",
    }
    b = {"text": (
        "Your dental checkup on Jan 15 is moved to Jan 16 at 2:30 PM - 3:15 PM.\n"
        "Your cleaning on Jan 20 is cancelled.\n"
        "Mia piano lesson on Jan 23 is moved to 4:00 PM."
    )}
    events = [
        {"summary": "Dental Checkup", "start": "2027-01-15T10:00:00-07:00", "end": "2027-01-15T10:45:00-07:00",
         "uid": "uid-dental-1", "recurrence_id": ""},
        {"summary": "Dental Cleaning", "start": "2027-01-20T11:00:00-07:00", "end": "2027-01-20T11:45:00-07:00",
         "uid": "uid-dental-2", "recurrence_id": ""},
        _piano_ev("2027-01-23", "2027-01-24 00:15:00+00:00"),
    ]
    read_ev, _ = _reader(events)

    def fake_extract(_):
        return {
            "has_schedule_change": True, "topic": "牙医与钢琴课", "summary": "三处日程变动",
            "changes": [
                {"kind": "move", "target_summary": "Dental Checkup", "date": "2027-01-15", "new_date": "2027-01-16",
                 "new_start": "14:30", "new_end": "15:15", "quote": "moved to Jan 16 at 2:30 PM - 3:15 PM", "confidence": "high"},
                {"kind": "cancel", "target_summary": "Dental Cleaning", "date": "2027-01-20",
                 "quote": "cleaning on Jan 20 is cancelled", "confidence": "high"},
                {"kind": "move", "target_summary": "钢琴课", "date": "2027-01-23", "new_date": "2027-01-23",
                 "new_start": "16:00", "quote": "piano lesson on Jan 23 is moved to 4:00 PM", "confidence": "high"},
            ],
            "questions": [],
        }

    st, prop = CD.process(
        h, b, today=date(2027, 1, 4), read_events=read_ev, extract=fake_extract,
        send_card=lambda c, k: "om_d1",
    )
    assert st == "sent" and len(prop["actions"]) == 3
    by_cap = {(a["cap"], a["params"].get("scope", "")): a for a in prop["actions"]}
    assert by_cap[("calendar.update_event", "series")]["params"]["require_single"] is True
    assert by_cap[("calendar.update_event", "series")]["params"]["start"] == "2027-01-16T14:30:00-07:00"
    assert by_cap[("calendar.update_event", "series")]["params"]["end"] == "2027-01-16T15:15:00-07:00"
    assert by_cap[("calendar.delete_event", "")]["params"]["uid"] == "uid-dental-2"
    assert by_cap[("calendar.update_event", "occurrence")]["params"]["start"] == "2027-01-23T16:00:00-07:00"


def test_dynamic_calendar_expansion_beyond_initial_days(tmp_path):
    # Red if: a spring-break date beyond initial_days (90 days) is mentioned without extending the calendar read, missing the distant cancellation
    h = {
        "from_name": "Jamie Hart", "from_addr": "teacher.jamie@example.org",
        "subject": "Spring break schedule", "date": "Mon, 4 Jan 2027 09:00:00 -0700", "message_id": "<spring-1@x>",
    }
    b = {"text": "Spring break runs from May 1 to May 15. No piano lessons during spring break."}
    events = [
        _piano_ev("2027-01-09", "2027-01-10 00:15:00+00:00"),
        _piano_ev("2027-05-08", "2027-05-09 00:15:00+00:00"),
    ]
    read_ev, read_calls = _reader(events)

    def fake_extract(_):
        return {
            "has_schedule_change": True, "topic": "钢琴春假", "summary": "5 月停课",
            "changes": [{
                "kind": "cancel_range", "series_id": "S1", "date_from": "2027-05-01", "date_to": "2027-05-15",
                "quote": "Spring break runs from May 1 to May 15", "confidence": "high",
            }],
            "questions": [],
        }

    st, prop = CD.process(
        h, b, child_sender=True, today=date(2027, 1, 4),
        read_events=read_ev, extract=fake_extract, send_card=lambda c, k: "om_sp",
    )
    assert st == "sent" and len(prop["actions"]) == 1
    assert prop["actions"][0]["params"]["occurrence"] == "2027-05-08T17:15:00-07:00"
    assert len(read_calls) >= 3  # 2 initial segments (62+28) + extended segment


def test_already_created_in_same_run_is_not_duplicated(tmp_path):
    # Red if: an event gmail-watch just auto-created is proposed again by caldiff
    h = {
        "from_name": "Jamie Hart", "from_addr": "teacher.jamie@example.org",
        "subject": "Recital Dec 6", "date": "Tue, 1 Dec 2026 09:00:00 -0700", "message_id": "<rec-1@x>",
    }
    b = {"text": "Recital is Dec 6 at 3:45 PM."}
    read_ev, _ = _reader([])

    def fake_extract(_):
        return {
            "has_schedule_change": True, "topic": "音乐会", "summary": "12-06 音乐会",
            "changes": [{
                "kind": "add", "title": "冬季音乐会 Recital", "date": "2026-12-06", "new_start": "15:45",
                "quote": "Recital is Dec 6 at 3:45 PM", "confidence": "high",
            }],
            "questions": [],
        }

    st, prop = CD.process(
        h, b, child_sender=True, today=date(2026, 12, 1),
        read_events=read_ev, extract=fake_extract, send_card=lambda c, k: "om_dup",
        already_created=[("冬季音乐会", "2026-12-06", "15:45")],
    )
    assert st == "skip" and prop is None


# ---------------------------------------------------------------- 4. anti-fabrication hard gates / ask when unsure / never touch school days

def test_hallucinations_ambiguity_and_schoolday_blocked_to_questions(tmp_path):
    # Red if: an invented quote / invented date / unsure / same-name ambiguity / school-day series passes as an executable action
    events = [
        _schoolday_ev("2026-12-21"),
        {"summary": "芭蕾课", "start": "2026-12-19T11:40:00-07:00", "end": "2026-12-19T12:30:00-07:00",
         "uid": "uid-ballet", "recurrence_id": "2026-12-19 18:40:00+00:00"},
        {"summary": "钢琴课", "start": "2026-12-26T17:15:00-07:00", "end": "2026-12-26T17:45:00-07:00",
         "uid": "uid-p1", "recurrence_id": "2026-12-27 00:15:00+00:00"},
        {"summary": "钢琴课", "start": "2026-12-26T18:00:00-07:00", "end": "2026-12-26T18:30:00-07:00",
         "uid": "uid-p2", "recurrence_id": "2026-12-27 01:00:00+00:00"},
    ]
    read_ev, _ = _reader(events)
    cards = []

    def fake_extract(_):
        return {
            "has_schedule_change": True, "topic": "多处拿不准", "summary": "有疑问 [S2]",
            "changes": [
                {"kind": "cancel", "target_summary": "芭蕾课", "date": "2026-12-19",
                 "quote": "this quote does not exist in email", "confidence": "high", "summary_zh": "假引语"},
                {"kind": "add", "title": "假活动", "date": "2027-02-14", "new_start": "10:00",
                 "quote": "winter break at the music school", "confidence": "high", "summary_zh": "假日期"},
                {"kind": "cancel", "target_summary": "芭蕾课", "date": "2026-12-19",
                 "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "unsure", "summary_zh": "不确定取消"},
                {"kind": "cancel", "target_summary": "钢琴课", "date": "2026-12-26",
                 "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "high", "summary_zh": "重名歧义"},
                {"kind": "cancel", "target_summary": "EXS", "date": "2026-12-21",
                 "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "high", "summary_zh": "上学日"},
            ],
            "questions": [],
        }

    st, prop = CD.process(
        JAMIE_HEADER, JAMIE_BODY, child_sender=True, today=date(2026, 12, 12),
        read_events=read_ev, extract=fake_extract,
        send_card=lambda c, k: (cards.append(c) or "om_q"),
    )
    assert st == "sent" and prop["actions"] == []
    assert "[S2]" not in prop["summary"]
    assert len(prop["questions"]) == 5
    btns = [a for e in cards[0]["elements"] if e["tag"] == "action" for a in e["actions"]]
    assert [b["value"]["choice"] for b in btns] == ["ack"]  # only "got it", no "confirm write" button


# ---------------------------------------------------------------- 5. retry on failure, no re-send on unknown + watch.py integration

def test_watch_handle_one_retries_only_caldiff_without_repushing_summary(tmp_path):
    # Red if: caldiff returns retry and watch.handle_one does not return partial, or the course-group digest is re-pushed on retry
    conf = {"child": {"keywords": ["piano"], "school": {"domains": []},
                      "course": {"domains": [], "addresses": ["teacher.jamie@example.org"]}},
            "known_orgs": {"domains": []}, "limits": {"max_per_run": 6, "max_images": 4}}
    state = {"seen": [], "sent": {}, "known": {"teacher.jamie@example.org": True}, "cal": {}, "seen_dom": {},
             "defer": {}, "notes": {}, "ss_claimed": []}
    h = {**JAMIE_HEADER, "bulk": False, "to": ["alex@example.com"], "to_named": []}
    pushes = []

    def fake_push(title, body, rid, images=(), skip=(), actors=("alex",), mail=None):
        pushes.append((list(actors), list(skip)))
        return {a: "succeeded" for a in actors if a not in skip}

    def fake_classify(prompt, images=()):
        return {"kind": "info", "need_search": False, "child_related": True, "child_group": "course",
                "title": "钢琴寒假通知", "org": "Jamie", "summary": "寒假 12-19 至 01-01 停课",
                "key": [], "todo": [], "deadline": "", "links": [], "calendar": {"action": "none"}}

    cd_results = iter(["retry", "sent"])
    r1, _ = W.handle_one(h, JAMIE_BODY, conf, state, date(2026, 12, 12), c=None, classify=fake_classify,
                         web=lambda q: "", push=fake_push, cal_write=lambda p, r: ("succeeded", ""),
                         cal_diff=lambda *a, **k: next(cd_results))
    assert r1 == "partial" and state["sent"][h["message_id"]] == ["course", W.CALDIFF_FAIL]

    # The second round hits cd_meta: no re-run of digest classification and no re-push to the course group
    r2, _ = W.handle_one(h, JAMIE_BODY, conf, state, date(2026, 12, 12), c=None, classify=lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应重跑分类")),
                         web=lambda q: "", push=fake_push, cal_write=lambda p, r: ("succeeded", ""),
                         cal_diff=lambda *a, **k: next(cd_results))
    assert r2 == "pushed" and h["message_id"] not in state["sent"]
    assert len(pushes) == 1


# ---------------------------------------------------------------- 6. button confirm / permission / idempotence / expiry / crash recovery

# ---------------------------------------------------------------- 7. regression locks from review round 1

def test_round1_fixes_dry_run_card_cap_and_stale_preflight(tmp_path):
    # Red if: dry_run starts a confirm card thread / more than MAX_ACTIONS truncated silently and still executed (pre-write recheck of a calendar manually changed before confirm: test_caldiff_cards)
    evs = [_piano_ev(f"2027-01-{d:02d}", f"2027-01-{d + 1:02d} 00:15:00+00:00") for d in range(2, 27)]
    read_ev, _ = _reader(evs)
    h = {**JAMIE_HEADER, "subject": "Long break", "date": "Fri, 1 Jan 2027 09:00:00 -0700", "message_id": "<long@x>"}
    b = {"text": "Break from Jan 2 to Jan 26, no piano lessons."}
    st_dry, prop_dry = CD.process(
        h, b, child_sender=True, today=date(2027, 1, 1), read_events=read_ev,
        extract=lambda _: {"has_schedule_change": True, "topic": "长假", "summary": "停课",
                           "changes": [{"kind": "cancel_range", "series_id": "S1", "date_from": "2027-01-02",
                                        "date_to": "2027-01-26", "quote": "Break from Jan 2 to Jan 26", "confidence": "high"}],
                           "questions": []},
        send_card=lambda c, k: (_ for _ in ()).throw(AssertionError("dry_run 不应发卡")), dry_run=True,
    )
    from services.gmail_watch import caldiff_cards as CC
    assert st_dry == "dry_run" and CC.existing(prop_dry["id"]) == "none"  # dry_run never starts a confirm card thread
    assert len(prop_dry["actions"]) == CD.MAX_ACTIONS
    assert any("超出单卡上限" in q for q in prop_dry["questions"])
    card = CD.confirm_card(prop_dry)
    card_text = "\n".join(e.get("text", {}).get("content", "") for e in card["elements"] if e.get("tag") == "div")
    assert all(a["label"] in card_text for a in prop_dry["actions"])  # what the card shows = what executes



def test_round1_fixes_grounding_times_overlap_duration_and_presend(tmp_path):
    # Red if: "instead of" missed by the prefilter / 09:00 passing as 21:00 / series_id contradicting target_summary still passes / piano lesson blocks the piano recital / an extended end skipped / PreSendError marked unknown
    assert CD.is_schedule_candidate(
        {"from_name": "Teacher", "from_addr": "t@x.com", "subject": "Piano class"},
        {"text": "Class will start at 4 PM instead of 5 PM."},
    ) is True
    assert (21, 0) not in CD.source_times("Starts at 09:00 sharp")
    assert (9, 0) in CD.source_times("Starts at 09:00 sharp")

    events = [
        _piano_ev("2027-01-09", "2027-01-10 00:15:00+00:00"),
        {"summary": "芭蕾课", "start": "2027-01-09T11:40:00-07:00", "end": "2027-01-09T12:30:00-07:00",
         "uid": "uid-ballet", "recurrence_id": "2027-01-09 18:40:00+00:00"},
    ]
    _, alias = CD.format_calendar_for_prompt(events, date(2027, 1, 4))
    ballet_sid = next(k for k, v in alias.items() if v == "uid-ballet")
    h = {**JAMIE_HEADER, "date": "Mon, 4 Jan 2027 09:00:00 -0700", "subject": "Jan 9 updates"}
    b = {"text": (
        "Piano lesson on Jan 9 will run 17:15 to 18:15 (extended by 30 min).\n"
        "Also there is a Piano Recital on Jan 9 at 17:15.\n"
        "Ballet is normal on Jan 9."
    )}
    extracted = CD.parse_extraction({
        "has_schedule_change": True, "topic": "1-09 变动", "summary": "延长与新增",
        "changes": [
            # series_id points to ballet but target_summary says piano → contradiction goes to questions
            {"kind": "cancel", "series_id": ballet_sid, "target_summary": "钢琴课", "date": "2027-01-09",
             "quote": "Ballet is normal on Jan 9", "confidence": "high", "summary_zh": "矛盾系列"},
            # same start but end extended 17:45 → 18:15 → must produce a reschedule action
            {"kind": "move", "target_summary": "钢琴课", "date": "2027-01-09", "new_date": "2027-01-09",
             "new_start": "17:15", "new_end": "18:15", "quote": "Piano lesson on Jan 9 will run 17:15 to 18:15", "confidence": "high"},
            # the piano recital must not be skipped as the same thing as 「钢琴课」
            {"kind": "add", "title": "钢琴汇演 Recital", "date": "2027-01-09", "new_start": "17:15",
             "quote": "Piano Recital on Jan 9 at 17:15", "confidence": "high"},
        ],
        "questions": [],
    })
    diff = CD.diff_calendar(extracted, h, b, events, alias, date(2027, 1, 4))
    assert len(diff["actions"]) == 2
    assert any(a["op"] == "move" and a["params"]["end"] == "2027-01-09T18:15:00-07:00" for a in diff["actions"])
    assert any(a["op"] == "add" and "汇演" in a["params"]["title"] for a in diff["actions"])
    assert any("不一致" in q for q in diff["questions"])

    # PreSendError must return retry, and the thread is deleted (next round restarts with the same proposal id, ⛔ left as "sending" and counted as sent)
    st_pre, prop_pre = CD.process(
        JAMIE_HEADER, JAMIE_BODY, child_sender=True, today=date(2026, 12, 12),
        read_events=_reader([_piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00")])[0],
        extract=lambda _: {"has_schedule_change": True, "topic": "钢琴课", "summary": "取消",
                           "changes": [{"kind": "cancel_range", "series_id": "S1", "date_from": "2026-12-19",
                                        "date_to": "2027-01-01",
                                        "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "high"}],
                           "questions": []},
        send_card=lambda c, k: (_ for _ in ()).throw(CD.PreSendError("token failed")),
    )
    from services.gmail_watch import caldiff_cards as CC
    assert st_pre == "retry" and CC.existing(prop_pre["id"]) == "none"


def test_round1_fixes_watch_retry_cap_and_recovery_order(tmp_path):
    # Red if: persistent caldiff failure jams watch.py beyond CALDIFF_TRIES (recovery / executor init failure: test_caldiff_cards)
    conf = {"child": {"keywords": ["piano"], "school": {"domains": []},
                      "course": {"domains": [], "addresses": ["teacher.jamie@example.org"]}},
            "known_orgs": {"domains": []}, "limits": {"max_per_run": 6, "max_images": 4}}
    state = {"seen": [], "sent": {}, "known": {"teacher.jamie@example.org": True}, "cal": {}, "seen_dom": {},
             "defer": {}, "notes": {}, "ss_claimed": [], "cd_meta": {}}
    h = {**JAMIE_HEADER, "bulk": False, "to": ["alex@example.com"], "to_named": []}
    for i in range(3):
        r, _ = W.handle_one(
            h, JAMIE_BODY, conf, state, date(2026, 12, 12), c=None,
            classify=lambda p, imgs=(): {"kind": "info", "need_search": False, "child_related": True, "child_group": "course",
                                         "title": "寒假", "org": "M", "summary": "停课", "key": [], "todo": [],
                                         "deadline": "", "links": [], "calendar": {"action": "none"}},
            web=lambda q: "", push=lambda t, b, rid, imgs=(), skip=(), actors=("alex",), mail=None: {a: "succeeded" for a in actors if a not in skip},
            cal_write=lambda p, r: ("succeeded", ""), cal_diff=lambda *a, **k: "retry",
        )
        assert r == ("pushed" if i == 2 else "partial")



def test_round2_fixes_preflight_prompt_mask_range_and_watch_exc(tmp_path):
    # Red if: private links in subject or location leak / Last-First cancels normal lessons / all_day="false" misjudged / a cal_diff exception crashes the whole round (pre-write recheck: test_caldiff_cards)
    # 1. the prompt masks private payment links in the subject and calendar locations
    p = CD.build_prompt(
        {"from_name": "X", "from_addr": "x@school.ca", "subject": "Pay https://pay.school.ca/invoice?token=SECRET123", "date": ""},
        {"text": "See link"}, date(2026, 12, 12), "- [S1] 钢琴课 | 地点: https://pay.school.ca/pay?sig=SECRET456",
    )
    assert "SECRET123" not in p and "SECRET456" not in p

    # 2. the string all_day="false" is not taken as True
    ex_p = CD.parse_extraction({"has_schedule_change": True, "changes": [{"kind": "add", "all_day": "false", "title": "x"}]})
    assert ex_p["changes"][0]["all_day"] is False

    # 3. writing only Last lesson Dec 12 / First lesson Jan 2 does not count 12-12 and 01-02 themselves as cancelled
    evs = [
        _piano_ev("2026-12-12", "2026-12-13 00:15:00+00:00"),
        _piano_ev("2026-12-19", "2026-12-20 00:15:00+00:00"),
        _piano_ev("2027-01-02", "2027-01-03 00:15:00+00:00"),
    ]
    _, alias = CD.format_calendar_for_prompt(evs, date(2026, 12, 12))
    h_lf = {**JAMIE_HEADER, "subject": "Lessons"}
    b_lf = {"text": "Saturday students: Last lesson Dec 12, First lesson Jan 2."}
    diff_lf = CD.diff_calendar(
        CD.parse_extraction({"has_schedule_change": True, "changes": [{
            "kind": "cancel_range", "series_id": "S1", "date_from": "2026-12-12", "date_to": "2027-01-02",
            "quote": "Saturday students: Last lesson Dec 12, First lesson Jan 2", "confidence": "high",
        }]}),
        h_lf, b_lf, evs, alias, date(2026, 12, 12),
    )
    assert len(diff_lf["actions"]) == 1 and "2026-12-19" in diff_lf["actions"][0]["label"]

    # 5. watch._run_caldiff catches cal_diff exceptions and counts them toward the retry cap (no whole-round crash)
    done = []
    for _ in range(3):
        W._run_caldiff(lambda *a, **k: (_ for _ in ()).throw(OSError("disk bad")), JAMIE_HEADER, JAMIE_BODY,
                       child_sender=True, child_model=True, conf={}, today=date(2026, 12, 12), already_created=[], done=done)
    assert W.CALDIFF_MARK in done and done.count(W.CALDIFF_FAIL) == 3


# ---------------------------------------------------------------- 8. regression locks from review round 3 (card binding / semantic check / recovery receipts / Klasso deferral)

def test_round3_grounding_weekday_strip_cancel_cue_and_move_pairing():
    # Red if: Saturday Dec 19 expands 12-12 into the cancel range / "Ballet is normal" passes a cancel / a reschedule with old and new times swapped passes the check
    evs = [
        _piano_ev("2026-12-12", "2026-12-13 00:15:00+00:00"),
        _piano_ev("2026-12-19", "2026-12-20 00:15:00+00:00"),
        _piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00"),
        {"summary": "芭蕾课", "start": "2027-01-09T11:40:00-07:00", "end": "2027-01-09T12:30:00-07:00",
         "uid": "uid-ballet", "recurrence_id": "2027-01-09 18:40:00+00:00"},
    ]
    _, alias = CD.format_calendar_for_prompt(evs, date(2026, 12, 1))
    # 1. "Saturday, December 19th to Friday, January 1st" (sent 12-01) must never let 12-12 pass the cancellation check
    h1 = {**JAMIE_HEADER, "subject": "Winter break"}
    b1 = {"text": "Winter break runs from Saturday, December 19th, to Friday, January 1st."}
    d1 = CD.diff_calendar(
        CD.parse_extraction({"has_schedule_change": True, "changes": [
            {"kind": "cancel", "target_summary": "钢琴课", "date": "2026-12-12",
             "quote": "Saturday, December 19th, to Friday, January 1st", "confidence": "high", "summary_zh": "误取消 12-12"},
        ]}),
        h1, b1, evs, alias, date(2026, 12, 1),
    )
    assert d1["actions"] == [] and len(d1["questions"]) == 1

    # 2. the text says "Ballet is normal on Jan 9"; a model-reported cancel must be rejected
    h2 = {**JAMIE_HEADER, "date": "Mon, 4 Jan 2027 09:00:00 -0700", "subject": "Jan 9 schedule"}
    b2 = {"text": "Winter break is over. Ballet is normal on Jan 9."}
    d2 = CD.diff_calendar(
        CD.parse_extraction({"has_schedule_change": True, "changes": [
            {"kind": "cancel", "target_summary": "芭蕾课", "date": "2027-01-09",
             "quote": "Ballet is normal on Jan 9", "confidence": "high", "summary_zh": "误取消芭蕾"},
        ]}),
        h2, b2, evs, alias, date(2027, 1, 4),
    )
    assert d2["actions"] == [] and any("停课 / 取消" in q for q in d2["questions"])

    # 3. reschedule "from Dec 19 5 pm to Dec 20 3 pm": the model filling the new time with the old 17:00 must be blocked, 15:00 passes
    h3 = {**JAMIE_HEADER, "subject": "调课通知"}
    b3 = {"text": "钢琴课从 12 月 19 日下午 5 点改到 12 月 20 日下午 3 点。"}
    d3_bad = CD.diff_calendar(
        CD.parse_extraction({"has_schedule_change": True, "changes": [
            {"kind": "move", "target_summary": "钢琴课", "date": "2026-12-19", "new_date": "2026-12-20",
             "new_start": "17:00", "quote": "钢琴课从 12 月 19 日下午 5 点改到 12 月 20 日下午 3 点",
             "confidence": "high", "summary_zh": "填错新钟点"},
        ]}),
        h3, b3, evs, alias, date(2026, 12, 1),
    )
    assert d3_bad["actions"] == [] and any("改后时间不符" in q for q in d3_bad["questions"])

    d3_ok = CD.diff_calendar(
        CD.parse_extraction({"has_schedule_change": True, "changes": [
            {"kind": "move", "target_summary": "钢琴课", "date": "2026-12-19", "new_date": "2026-12-20",
             "new_start": "15:00", "quote": "钢琴课从 12 月 19 日下午 5 点改到 12 月 20 日下午 3 点",
             "confidence": "high", "summary_zh": "正确新钟点"},
        ]}),
        h3, b3, evs, alias, date(2026, 12, 1),
    )
    assert len(d3_ok["actions"]) == 1 and d3_ok["actions"][0]["params"]["start"] == "2026-12-20T15:00:00-07:00"


def test_round3_watch_klasso_defer_cd_created_and_dry_run(tmp_path):
    # Red if: running caldiff first during the Klasso grace period loses the deferral fallback or duplicates pend_cal / a retry loses already_created / dry_run persists CALDIFF_MARK
    # 1. dry_run never writes CALDIFF_MARK or CALDIFF_FAIL
    done_dry = []
    W._run_caldiff(lambda *a, **k: "dry_run", JAMIE_HEADER, JAMIE_BODY,
                   child_sender=True, child_model=True, conf={}, today=date(2026, 12, 12),
                   already_created=[], done=done_dry)
    assert done_dry == []

    # 2. Klasso grace period (pending): defer is persisted first, cal_diff not run early; after it, resolve_deferred writes pend_cal first then passes the real already_created to cal_diff
    conf = {"child": {"keywords": ["school"], "school": {"domains": ["klasso.example"]}, "course": {"domains": [], "addresses": []}},
            "known_orgs": {"domains": []}, "klasso": {"domains": ["klasso.example"]}, "limits": {"max_per_run": 6, "max_images": 4}}
    state = {"seen": [], "sent": {}, "known": {"no-reply@klasso.example": True}, "cal": {}, "seen_dom": {},
             "defer": {}, "notes": {}, "ss_claimed": [], "cd_meta": {}, "cd_created": {}}
    h_ss = {"from_name": "Klasso", "from_addr": "no-reply@klasso.example", "subject": "Class update",
            "date": "Mon, 14 Dec 2026 09:00:00 -0700", "message_id": "<ss-1@klasso.example>", "bulk": False,
            "to": ["alex@example.com"], "to_named": []}
    b_ss = {"text": "Party moved to Dec 20 at 10:00 AM. https://app.klasso.example/pages/shared_item?item_id=item.abc",
            "links": [], "attachments": [], "actions": []}
    cd_calls = []

    def fake_cal_diff(h, body, *, already_created, **kw):
        cd_calls.append(list(already_created))
        return "sent"

    r_def, _ = W.handle_one(
        h_ss, b_ss, conf, state, date(2026, 12, 14), c=None,
        classify=lambda p, imgs=(): {
            "kind": "info", "need_search": False, "child_related": True, "child_group": "school",
            "title": "班级派对", "org": "EXS", "summary": "派对改到 12-20", "key": [], "todo": [],
            "deadline": "", "links": [],
            "calendar": {"action": "create", "confidence": "high", "title": "班级派对", "date": "2026-12-20", "start": "10:00", "end": ""},
        },
        web=lambda q: "", push=lambda *a, **k: {"group": "succeeded"},
        cal_write=lambda p, r: ("succeeded", "ok"),
        klasso=lambda ts, ids=(): "pending", now_ts=1000.0, cal_diff=fake_cal_diff,
    )
    assert r_def == "deferred" and h_ss["message_id"] in state["defer"]
    assert cd_calls == []  # cal_diff not run early within the grace period

    left = W.resolve_deferred(
        state, lambda ts, ids=(): "down",
        lambda title, body, rid, imgs, skip, actors, **k: {a: "succeeded" for a in actors if a not in skip},
        cal_write=lambda p, r: ("succeeded", "ok"),
        today=date(2026, 12, 14), cal_diff=fake_cal_diff, conf=conf,
    )
    assert left == 0 and h_ss["message_id"] not in state["defer"]
    assert len(cd_calls) == 1 and cd_calls[0] == [("班级派对", "2026-12-20", "10:00", False)]

    # 3. first automatic calendar creation succeeds but push and caldiff both fail → next round cal_apply hits CAL_SEEN and still passes the created record to caldiff
    state2 = {"seen": [], "sent": {}, "known": {"teacher.jamie@example.org": True}, "cal": {}, "seen_dom": {},
              "defer": {}, "notes": {}, "ss_claimed": [], "cd_meta": {}, "cd_created": {}}
    conf2 = {"child": {"keywords": ["piano"], "school": {"domains": []},
                       "course": {"domains": [], "addresses": ["teacher.jamie@example.org"]}},
             "known_orgs": {"domains": []}, "limits": {"max_per_run": 6, "max_images": 4}}
    h_m = {**JAMIE_HEADER, "bulk": False, "to": ["alex@example.com"], "to_named": []}
    seen_ac = []
    push_st = iter(["failed", "succeeded"])
    cd_st = iter(["retry", "sent"])
    cls_ev = lambda p, imgs=(): {
        "kind": "info", "need_search": False, "child_related": True, "child_group": "course",
        "title": "冬季音乐会", "org": "Jamie", "summary": "12-06 音乐会", "key": [], "todo": [],
        "deadline": "", "links": [],
        "calendar": {"action": "create", "confidence": "high", "title": "冬季音乐会", "date": "2026-12-06", "start": "15:45", "end": ""},
    }
    r_a, _ = W.handle_one(
        h_m, JAMIE_BODY, conf2, state2, date(2026, 12, 1), c=None, classify=cls_ev, web=lambda q: "",
        push=lambda t, b, rid, imgs=(), skip=(), actors=("alex",), mail=None: {a: next(push_st) for a in actors},
        cal_write=lambda p, r: ("succeeded", "ok"),
        cal_diff=lambda h, b, *, already_created, **k: (seen_ac.append(list(already_created)) or next(cd_st)),
    )
    assert r_a == "partial"
    r_b, _ = W.handle_one(
        h_m, JAMIE_BODY, conf2, state2, date(2026, 12, 1), c=None, classify=cls_ev, web=lambda q: "",
        push=lambda t, b, rid, imgs=(), skip=(), actors=("alex",), mail=None: {a: next(push_st) for a in actors},
        cal_write=lambda p, r: (_ for _ in ()).throw(AssertionError("不应重复建日历")),
        cal_diff=lambda h, b, *, already_created, **k: (seen_ac.append(list(already_created)) or next(cd_st)),
    )
    assert r_b == "pushed" and seen_ac[1] == [("冬季音乐会", "2026-12-06", "15:45", False)]
