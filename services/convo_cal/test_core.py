# -*- coding: utf-8 -*-
"""Schedule changes in conversations → family calendar, pure logic (code gate / target lookup / plan).
Replays a Gmail thread "Makeup lesson for Saturday, December 5th" (piano teacher broadcast + Alex's reply, body
excerpts verbatim) and the shapes of two counter-cases ("This week's lesson", "Earlier lesson tomorrow?"). Model
outputs are hand-written (no model call). Chinese fixtures are family-facing summaries / calendar titles by design."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from services.convo_cal import core as K

TODAY = date(2026, 11, 10)
MEL = "Hi parents,\nMorgan, our school director, has once again asked me to help MC all the\nWinter Music Gala performances on Saturday, December 5th. Because of this,\nI will need to reschedule all afternoon lessons starting at 1:00 PM that\nday.\nOptions for makeup lessons:\n   4. Any time *between 1:45 PM - 3:00 PM on Friday, November 27th*. Some\n   students in the Example City school district have a Pro-D Day.\nKind regards,\nJamie"
ALEX = "Hi Jamie \nThanks for the message and makeup class. And yes, mia is in EXS, so we prefer Nov. 27th 1:45-2:15 for the makeup class.\nThank you \nAlex Smith"
OK = "Sounds good! See you on Friday, November 27th at 1:45 PM."
SUBJ = "Makeup lesson for Saturday, December 5th"


def msgs(*extra):
    base = [{"idx": 1, "side": "them", "who": "Jamie Lee", "when": "2026-11-09 13:41", "subject": SUBJ, "text": MEL},
            {"idx": 2, "side": "us", "who": "Alex Smith", "when": "2026-11-10 06:24", "subject": "Re: " + SUBJ, "text": ALEX}]
    for i, (side, text) in enumerate(extra, 3):
        base.append({"idx": i, "side": side, "who": "x", "when": "2026-11-11 09:00", "subject": "Re: " + SUBJ, "text": text})
    return base


CONTACT = {"key": "piano-jamie", "label": "钢琴 Jamie", "keywords": ["钢琴", "piano"], "new_title": "钢琴补课", "duration_min": 30}
LOC = "6160 Willow Lane #120, Example City, BC V0X 1A1, Canada"
PIANO_1205 = {"summary": "钢琴课", "start": "2026-12-05T17:15:00-07:00", "end": "2026-12-05T17:45:00-07:00", "uid": "1C5BC1E3-6E67-44A0-85C1-5000DCCB8246",
              "recurrence_id": "2026-12-06 00:15:00+00:00", "location": LOC}
PIANO_1128 = {**PIANO_1205, "start": "2026-11-28T17:15:00-07:00", "end": "2026-11-28T17:45:00-07:00", "recurrence_id": "2026-11-29 00:15:00+00:00"}
SCHOOL_1127 = {"summary": "EXS 钢琴展演", "start": "2026-11-27T08:25:00-07:00", "end": "2026-11-27T14:40:00-07:00", "uid": "gideon-schoolday-exs-mth-2026",
               "recurrence_id": "2026-11-27 15:25:00+00:00", "location": ""}


def item(**kw):
    base = {"kind": "cancel", "status": "confirmed", "basis": "announced", "proposal_msg": None, "final_msg": 1,
            "quote": "I will need to reschedule all afternoon lessons starting at 1:00 PM", "date": "2026-12-05", "orig_start": "",
            "new_date": "", "new_start": "", "new_end": "", "replaces": "", "summary_zh": "12 月 5 日钢琴课取消"}
    base.update(kw)
    return K.parse_items({"items": [base]})[0]


MAKEUP = dict(kind="new", basis="agreed", proposal_msg=2, final_msg=3, quote="See you on Friday, November 27th at 1:45 PM",
              date="2026-11-27", new_date="2026-11-27", new_start="13:45", new_end="14:15", summary_zh="11 月 27 日补课")


# ---------------------------------------------------------------- source cleanup

def test_strip_quoted_cuts_iphone_chinese_and_english_headers():
    # Red if: the whole quoted old mail in a reply is not stripped → the model / code gate takes the teacher's words as ours
    raw = ALEX + "\n> 在 2026年11月9日，下午2:41，Jamie Lee <m@x.com> 写道：\n> \n> Hi parents,\n> all lessons cancelled"
    assert K.strip_quoted(raw) == ALEX.strip()
    assert K.strip_quoted("Yes 5:30 works.\n\nOn Wed, Oct 14, 2026 at 3:40 PM Jamie Lee <m@x.com> wrote:\n> old") == "Yes 5:30 works."


def test_source_times_forms():
    # Red if: "1:45-2:15" without am/pm is not read as afternoon, "1 PM" is missed, or a lone number is taken as a time (false pass)
    t = K.source_times(ALEX)
    assert (13, 45) in t and (14, 15) in t and (1, 45) in t
    assert (13, 0) in K.source_times("starting at 1:00 PM") and (13, 0) in K.source_times("at 1 pm")
    assert (17, 30) in K.source_times("下午5点半") and K.source_times("lesson 27 students 3") == set()


# ---------------------------------------------------------------- code gate: is it settled

def test_teacher_announcement_cancel_passes_gate():
    # Red if: a teacher's broadcast "all lessons from 1 pm on 12-05 are cancelled" is blocked (should be written)
    assert K.gate(item(), msgs(), TODAY, 400) == ""


def test_our_proposal_alone_is_not_confirmed():
    # Red if: the model treats Alex's "we prefer Nov. 27th 1:45-2:15" as settled (our unilateral proposal / agreeing with ourselves) and it passes
    m = msgs()
    mine = dict(MAKEUP, proposal_msg=None, final_msg=2, basis="announced", quote="we prefer Nov. 27th 1:45-2:15")
    assert K.gate(item(**mine), m, TODAY, 400) != ""
    assert K.gate(item(**dict(MAKEUP, proposal_msg=2, final_msg=2, quote="we prefer Nov. 27th 1:45-2:15")), m, TODAY, 400) != ""   # proposal and settlement are the same mail
    assert K.gate(item(**dict(MAKEUP, proposal_msg=1, final_msg=2, quote="we prefer Nov. 27th 1:45-2:15")), m, TODAY, 400) == ""    # control: teacher proposes first, we accept later = settled
    assert "我方" in K.gate(item(final_msg=2, quote="we prefer Nov. 27th"), m, TODAY, 400)       # our own mail cannot count as "announced by the other side"


def test_teacher_confirming_our_proposal_passes_gate():
    # Red if: our proposal + the teacher's "See you … 1:45" (a real agreement) is blocked
    assert K.gate(item(**MAKEUP), msgs(("them", OK)), TODAY, 400) == ""


def test_teacher_cannot_announce_a_new_session_alone():
    # Red if: options / notices from the teacher alone are treated as "book a new lesson" (new lessons need mutual agreement; announced events belong to the watchers)
    assert "新约" in K.gate(item(**dict(MAKEUP, basis="announced", proposal_msg=None, final_msg=1, quote="Any time *between 1:45 PM - 3:00 PM on Friday")),
                             msgs(), TODAY, 400)


def test_we_accept_their_proposal_counts_as_agreed():
    # Counter-case "Earlier lesson tomorrow?": teacher proposes, Alex agrees = agreed. Red if: our acceptance of their proposal is treated as unsettled
    m = [{"idx": 1, "side": "them", "who": "Jamie", "when": "2026-11-13 13:00", "subject": "Earlier lesson tomorrow?",
          "text": "Would Mia be able to come earlier tomorrow, 2:15-2:45 instead of 5:15?"},
         {"idx": 2, "side": "us", "who": "Alex", "when": "2026-11-13 16:49", "subject": "Re: Earlier lesson tomorrow?", "text": "Yes, 2:15 works for us. Thanks!"}]
    it = item(kind="move", basis="agreed", proposal_msg=1, final_msg=2, quote="Yes, 2:15 works for us", date="2026-11-14",
              orig_start="17:15", new_date="2026-11-14", new_start="14:15", new_end="14:45")
    assert K.gate(it, m, date(2026, 11, 13), 400) == ""


def test_gate_rejects_fabricated_quote_date_and_time():
    # Red if: the quote / date / new time cannot be found in the settling mails and still passes (invented values written)
    m = msgs(("them", OK))
    assert "原话" in K.gate(item(**dict(MAKEUP, quote="Confirmed for the 27th")), m, TODAY, 400)
    assert "找不到" in K.gate(item(**dict(MAKEUP, date="2026-11-26", new_date="2026-11-26")), m, TODAY, 400)
    assert "13:30" in K.gate(item(**dict(MAKEUP, new_start="13:30")), m, TODAY, 400)
    assert "不在" in K.gate(item(date="2026-11-01"), msgs(), TODAY, 400)                     # past events are not changed
    assert K.gate(item(final_msg=9), msgs(), TODAY, 400) != ""                               # nonexistent message number
    assert K.gate(item(basis=""), msgs(), TODAY, 400) != ""


def test_unknown_side_never_confirms():
    # Red if: an unidentified sender (our side not recognized in Klasso) is treated as an announcement and written
    m = msgs()
    m[0]["side"] = "?"
    assert K.gate(item(), m, TODAY, 400) != ""


def test_parse_items_garbage_becomes_unsure():
    # Red if: an unreadable status from the model is treated as confirmed and written
    its = K.parse_items({"items": [{"kind": "cancel", "status": "definitely"}, "x"]})
    assert len(its) == 1 and its[0]["status"] == "unsure"
    assert K.parse_items({"nope": 1}) == [] and K.parse_items(None) == []


# ---------------------------------------------------------------- find target / plan

def test_plan_cancel_targets_the_piano_occurrence_with_stable_rid():
    # Red if: a cancellation hits another event / occurrence is not calendar.events' start / request_id includes the source (two paths would write twice)
    p = K.plan(item(), CONTACT, [PIANO_1205, SCHOOL_1127], {})
    assert p["op"] == "cancel" and p["cap"] == "calendar.cancel_occurrence"
    assert p["params"] == {"uid": PIANO_1205["uid"], "occurrence": PIANO_1205["start"]}
    assert p["rid"] == K.plan(item(orig_start="17:15"), CONTACT, [PIANO_1205], {})["rid"] and "gmail" not in p["rid"]
    assert "12-05(周六)" in p["line"] and "取消" in p["line"]


def test_plan_never_touches_schoolday_and_needs_keywords():
    # Red if: school-day blocks (managed by school_day_sync) become targets; contacts without registered keywords modify existing events
    ev = {**SCHOOL_1127, "summary": "钢琴课"}                 # untouched even if the title hits a keyword
    assert K.plan(item(date="2026-11-27"), CONTACT, [ev], {})["op"] == "already"
    assert K.plan(item(), {**CONTACT, "keywords": []}, [PIANO_1205], {})["op"] == "ask"


def test_plan_ambiguous_target_asks():
    # Red if: with two same-keyword lessons on one day, one is picked at random
    other = {**PIANO_1205, "uid": "OTHER", "start": "2026-12-05T10:00:00-07:00", "recurrence_id": "2026-12-05 17:00:00+00:00"}
    assert K.plan(item(), CONTACT, [PIANO_1205, other], {})["op"] == "ask"
    assert K.plan(item(orig_start="17:15"), CONTACT, [PIANO_1205, other], {})["op"] == "cancel"     # with the original time given, it is decidable


def test_plan_cancel_missing_occurrence_is_already():
    # Red if: that occurrence is no longer in the calendar (cancelled earlier / by another path) and it is written anyway
    assert K.plan(item(), CONTACT, [PIANO_1128], {})["op"] == "already"


def test_plan_new_makeup_creates_with_series_location_and_dedupes():
    # Red if: the makeup lesson is not created / wrong duration / piano location not reused; or created again when an overlapping piano event exists that day (manual or gmail-watch)
    p = K.plan(item(**MAKEUP), CONTACT, [PIANO_1128], {})
    assert p["op"] == "create" and p["cap"] == "calendar.create_event"
    assert p["params"]["title"] == "钢琴补课" and p["params"]["date"] == "2026-11-27" and p["params"]["start"] == "13:45"
    assert p["params"]["duration_min"] == 30 and p["params"]["location"] == LOC and p["slot"] == "2026-11-27 13:45"
    have = {"summary": "Mia piano makeup", "start": "2026-11-27T13:45:00-07:00", "end": "2026-11-27T14:15:00-07:00", "uid": "U", "recurrence_id": ""}
    assert K.plan(item(**MAKEUP), CONTACT, [have], {})["op"] == "already"


def test_plan_replaces_updates_our_created_event():
    # Red if: rescheduling a makeup lesson again creates a second one instead of moving the one we created
    applied = {"k": {"op": "create", "slot": "2026-11-27 13:45", "uid": "gideon-made-1", "status": "succeeded"}}
    it = item(**dict(MAKEUP, date="2026-12-03", new_date="2026-12-03", new_start="15:30", new_end="16:00", replaces="2026-11-27 13:45",
                     quote="Let's do Thursday, December 3rd at 3:30 PM instead"))
    p = K.plan(it, CONTACT, [], applied)
    assert p["op"] == "update" and p["params"]["uid"] == "gideon-made-1" and p["params"]["start"].startswith("2026-12-03T15:30")
    assert K.plan(it, CONTACT, [], {})["op"] == "ask"


def test_plan_move_reuses_original_occurrence_and_detects_done():
    # Red if: a second change to the same lesson uses the already-moved time as the occurrence (the capability rejects it) / rewrites when already at the new time
    it = item(kind="move", basis="agreed", proposal_msg=1, final_msg=2, date="2026-12-05", new_date="2026-12-05", new_start="14:15", new_end="14:45")
    moved = {**PIANO_1205, "start": "2026-12-05T15:00:00-07:00", "end": "2026-12-05T15:30:00-07:00"}
    occ = {}
    p = K.plan(it, CONTACT, [moved], occ)
    assert p["op"] == "move" and p["params"]["occurrence"] == PIANO_1205["start"] and p["params"]["new_start"].startswith("2026-12-05T14:15")
    done = {**PIANO_1205, "start": "2026-12-05T14:15:00-07:00", "end": "2026-12-05T14:45:00-07:00"}
    assert K.plan(it, CONTACT, [done], occ)["op"] == "already"


def test_render_conclusion_first():
    # Red if: the notification does not lead with what changed, or treats pending items as changed
    t, b = K.render("钢琴 Jamie", ["12-05(周六)「钢琴课」17:15–17:45 取消 —— 已从家庭日历去掉这一次"], [], ["11 月 27 日补课"], "Gmail 线程")
    assert "已改家庭日历" in t and b.index("已改") < b.index("还在等对方确认") and "没进日历" in b


def test_message_index_tolerates_hash_form():
    # Replay: the model answered "#3" as the prompt asked and it was treated as no message reference. Red if: "#3" / "[#3]" not recognized; booleans / junk taken as numbers
    its = K.parse_items({"items": [{"kind": "cancel", "status": "confirmed", "final_msg": "#3", "proposal_msg": "[#2]"}]})
    assert its[0]["final_msg"] == 3 and its[0]["proposal_msg"] == 2
    assert K.parse_items({"items": [{"final_msg": True, "proposal_msg": "3 or 4"}]})[0]["final_msg"] is None
    assert K.parse_items({"items": [{"proposal_msg": "3 or 4"}]})[0]["proposal_msg"] is None


def test_move_already_at_new_time_is_done_even_with_duplicates():
    # Replay: a lesson already moved by hand, with two duplicate entries in the calendar. Red if: one already at the new time is changed again / asked about as ambiguous
    it = item(kind="move", basis="agreed", proposal_msg=1, final_msg=2, date="2026-10-31", new_date="2026-10-31", new_start="14:15", new_end="14:45")
    moved = {**PIANO_1205, "start": "2026-10-31T14:15:00-07:00", "end": "2026-10-31T14:45:00-07:00", "recurrence_id": "2026-11-01 00:15:00+00:00"}
    dup = {**moved, "uid": "gideon-fs-x", "recurrence_id": ""}
    assert K.plan(it, CONTACT, [moved, dup], {})["op"] == "already"


def test_new_overlapping_existing_at_other_time_asks():
    # Replay "This week's lesson": agreed 17:30–18:15, the calendar has the regular 17:15–17:45.
    # Red if: an overlap with a different time is swallowed as "already there" (nobody learns of the change), or a duplicate lesson is created
    it = item(**dict(MAKEUP, date="2026-11-28", new_date="2026-11-28", new_start="17:30", new_end="18:15"))
    p = K.plan(it, CONTACT, [PIANO_1128], {})
    assert p["op"] == "ask" and "重叠" in p["reason"]


def test_agreed_needs_other_side_and_order():
    # Red if: two of our own mails (proposal + "just confirming") count as agreed; or an "agree" mail before the proposal counts
    m = msgs(("us", "Just to confirm, see you on Friday, November 27th at 1:45 PM."))
    assert "同一方" in K.gate(item(**dict(MAKEUP, quote="see you on Friday, November 27th at 1:45 PM")), m, TODAY, 400)
    m2 = msgs(("them", T_OK_ALIAS))
    assert "提议" in K.gate(item(**dict(MAKEUP, proposal_msg=3, final_msg=2, quote="we prefer Nov. 27th 1:45-2:15")), m2, TODAY, 400)


T_OK_ALIAS = OK


def test_moved_occurrence_cancel_uses_recurrence_id():
    # Red if: cancelling a rescheduled occurrence uses the current start as occurrence (the capability checks the original time and rejects)
    moved = {**PIANO_1205, "start": "2026-12-05T14:00:00-07:00", "end": "2026-12-05T14:30:00-07:00"}
    p = K.plan(item(), CONTACT, [moved], {})
    assert p["op"] == "cancel" and p["params"]["occurrence"] == "2026-12-05T17:15:00-07:00"


def test_move_without_recurrence_id_only_for_our_own_events():
    # Red if: an event without recurrence_id (possibly an unexpanded series) is moved wholesale with scope=series
    it = item(kind="move", basis="agreed", proposal_msg=1, final_msg=2, date="2026-12-05", new_date="2026-12-05", new_start="14:15", new_end="14:45")
    single = {**PIANO_1205, "uid": "SOMEONE-ELSE", "recurrence_id": ""}
    assert K.plan(it, CONTACT, [single], {})["op"] == "ask"
    mine = {"k": {"op": "create", "uid": "SOMEONE-ELSE", "status": "succeeded"}}
    assert K.plan(it, CONTACT, [single], mine)["op"] == "update"


def test_occurrence_never_taken_from_another_moved_occurrence():
    # Red if: two occurrences of a series moved to the same day share old values keyed by "uid + date"
    a = {**PIANO_1205, "start": "2026-12-05T10:00:00-07:00", "recurrence_id": "2026-11-29 00:15:00+00:00"}
    assert K.occurrence_of(a) == "2026-11-28T17:15:00-07:00"
    assert K.occurrence_of({**PIANO_1205, "recurrence_id": ""}) == PIANO_1205["start"]


def test_year_must_be_nearest_to_sent_day():
    # Red if: source "December 5th" has no year and a model date of 2027-12-05 passes the gate (would change the lesson a year later)
    assert "找不到" in K.gate(item(date="2027-12-04"), msgs(), TODAY, 400)
    assert "找不到" in K.gate(item(date="2027-12-05"), msgs(), TODAY, 400)


def test_recurring_without_recurrence_id_recognised_by_same_uid_other_day():
    # Red if: an expanded instance occasionally lacking recurrence_id makes a normal weekly lesson look single → cannot cancel
    a = {**PIANO_1205, "recurrence_id": ""}
    b = {**PIANO_1128, "recurrence_id": ""}
    p = K.plan(item(), CONTACT, [a, b], {})
    assert p["op"] == "cancel" and p["params"]["occurrence"] == PIANO_1205["start"]
    assert K.plan(item(), CONTACT, [a], {})["op"] == "ask"


def test_english_pm_time_does_not_also_count_as_morning():
    # Red if: the Chinese regex eats the ASCII colon of "1:45 PM", adding 01:45, so a wrong 01:45 am from the model passes the gate
    assert K.source_times("at 1:45 PM") == {(13, 45)}
    assert K.source_times("上午10:30") == {(10, 30)} and K.source_times("下午1:45") == {(13, 45)}
    bad = item(kind="new", basis="agreed", proposal_msg=2, final_msg=3, quote="See you on Friday, November 27th at 1:45 PM",
               date="2026-11-27", new_date="2026-11-27", new_start="01:45", new_end="")
    assert "01:45" in K.gate(bad, [*msgs(("them", OK))[:1], {**msgs()[1], "text": "we prefer Nov. 27th please"}, msgs(("them", OK))[2]],
                              TODAY, 400)
