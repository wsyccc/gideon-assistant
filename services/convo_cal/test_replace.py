# -*- coding: utf-8 -*-
"""A newly agreed lesson first checks whether it changes an existing event (subgraph convo-replace).

Scenario: a Gmail thread with a piano teacher (seven invented mails). An Elsa conversation had created 「Mia 补课(Jamie 老师)」
12-20 14:15–15:15 (not recorded as created by this service, title without 「钢琴」); later the teacher asks
"Does 2:30-3:30 PM work instead", Alex answers works perfectly → the model judges new/confirmed #6→#7 14:30–15:30.
Bug: run through the conflict check as a new lesson 「钢琴补课」, it clashed with the old one and sent a decision card. Now: replace → update_event (read back inside the capability), no clash card, no notice;
calendar already at 14:30 → "already so", nothing written. Model / executor / calendar / push are all injected fakes (no network)."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    sys.path.insert(0, str(_p))
from gideon.adapters import flowgraph as FG

from services.convo_cal import core as K
from services.convo_cal import replace as RP
from services.convo_cal import watch as W

TODAY = date(2026, 12, 17)
SUBJ = "Mia lesson on Jan 2"
MSGS = [
    ("us", "Alex Lee", "2026-12-14 15:24", "Hi Jamie,\nMia will miss the lesson on January 2nd.\nSee you the week after!\nAlex"),
    ("them", "Jamie Hart", "2026-12-14 21:20", "Hi Alex,\nNoted. I am teaching make-up lessons on Sunday, Dec 20th. Would a time that day work?\nJamie"),
    ("us", "Alex Lee", "2026-12-14 21:30", "Hi Jamie,\nYes, Sunday works, any time after 2pm. What time suits you?\nAlex"),
    ("them", "Jamie Hart", "2026-12-15 15:04", "Hi Alex,\nI will confirm the time soon. Would you like a 1-hour lesson instead of a short one?\nJamie"),
    ("us", "alex@example.com", "2026-12-15 15:45", "Hi Jamie,\nSunday, December 20th at 2:15 PM works for us, 1 hour is fine.\nAlex"),
    ("them", "Jamie Hart", "2026-12-17 07:39", "Hi Alex,\nDoes 2:30-3:30 PM work instead? Please confirm.\nJamie"),
    ("us", "alex@example.com", "2026-12-17 08:07", "Hi Jamie,\n2:30-3:30 PM on Sunday, December 20th works perfectly for us.\nAlex"),
]
CONTACT = {"key": "piano-jamie", "label": "钢琴 Jamie", "keywords": ["钢琴", "piano"], "names": ["Jamie"],
           "new_title": "钢琴补课", "duration_min": 30, "notify": "course"}
CONF = {"window_days": 400, "contact": [CONTACT], "klasso": {}}
UID = "gideon-fs-00000000000000000000000000000001"
OLD = {"summary": "Mia 补课(Jamie 老师)", "start": "2026-12-20T14:15:00-07:00", "end": "2026-12-20T15:15:00-07:00", "uid": UID,
       "recurrence_id": "", "location": "",
       "description": "Alex 12-16 确认:12月20日(周日)下午2:15,1小时补课;邮件已回 Jamie(结果待核)\n(由 Gideon 创建)"}
SKATE = {"summary": "Mia 滑冰课", "start": "2026-12-20T12:45:00-07:00", "end": "2026-12-20T13:15:00-07:00",
         "uid": "gideon-r-skate-fall-2026-12-20", "recurrence_id": "", "location": "Example City Oval"}
MOVED = {"kind": "new", "status": "confirmed", "basis": "agreed", "proposal_msg": 6, "final_msg": 7,
         "quote": "2:30-3:30 PM on Sunday, December 20th works perfectly for us", "date": "2026-12-20", "orig_start": "",
         "new_date": "2026-12-20", "new_start": "14:30", "new_end": "15:30", "replaces": "",
         "summary_zh": "12 月 20 日(周日)下午 2:30–3:30 加一节 1 小时钢琴补课,时间已双方敲定"}


def thread() -> dict:
    ms = [{"idx": i, "side": s, "who": w, "when": t, "subject": ("Re: " if i > 1 else "") + SUBJ, "text": x, "id": f"<m{i}>"}
          for i, (s, w, t, x) in enumerate(MSGS, 1)]
    return {"key": "gmail:1800000000000000001", "contact": CONTACT, "msgs": ms, "source": f"Gmail 线程「{SUBJ}」"}


def item(**kw) -> dict:
    return K.parse_items({"items": [{**MOVED, **kw}]})[0]


class Env:
    """Fake family calendar + fake executor (update_event really changes it, read-back = read again) + fake conflict check / push / judging model."""

    def __init__(self, events=None, verdict=None):
        self.events = [dict(e) for e in (events if events is not None else [OLD, SKATE])]
        self.st = {"threads": {}, "outbox": []}
        self.calls, self.clash, self.pushes, self.prompts, self.closed = [], [], [], [], []
        self.verdict = {"action": "replace", "pick": 1, "why": "老师问 2:30 行不行、我方确认"} if verdict is None else verdict
        self.items = [MOVED]

    def classify(self, _prompt):
        return {"items": self.items}

    def close(self, ask, why):
        self.closed.append((ask, why))
        return True

    def judge(self, prompt):
        self.prompts.append(prompt)
        return self.verdict

    def execute(self, cap, params, rid):
        self.calls.append((cap, params, rid))
        if cap == "calendar.update_event":
            for e in self.events:
                if e["uid"] == params["uid"]:
                    e["start"] = params["start"]
                    e["end"] = params.get("end") or e["end"]
        return "succeeded", {"uid": "gideon-new"} if cap == "calendar.create_event" else {}, "ok"

    def conflict(self, new, today):
        self.clash.append(new)
        return {"verdict": "held", "ask": "cx-1", "clashes": [{"old_title": OLD["summary"]}]}

    def push(self, title, body, cat, rid, mail=None):
        self.pushes.append((title, body, cat))
        return "succeeded"

    def run(self, write=True, judge="default"):
        return W.run(threads=[thread()], st=self.st, conf=CONF, today=TODAY, classify=self.classify,
                     read_events=lambda d, days=15: [dict(e) for e in self.events], execute=self.execute, push=self.push,
                     save=lambda: None, write=write, conflict=self.conflict, judge=self.judge if judge == "default" else judge,
                     close_clash=self.close)


def test_jamie_time_change_replaces_existing_lesson_no_card_no_notice():
    # Acceptance replay: judged a replacement → update_event changes that entry (require_single + a note left), no clash card, no notice; read back 14:30–15:30 and only one.
    # Red if: created as a new lesson 「钢琴补课」 / a card sent via the conflict check; or a push to the course group after replacing
    e = Env()
    assert e.run() == 0
    (cap, params, rid), = e.calls
    assert cap == "calendar.update_event" and params["uid"] == UID and params["require_single"] is True
    assert params["start"] == "2026-12-20T14:30:00-07:00" and params["end"] == "2026-12-20T15:30:00-07:00"
    assert "14:15–15:15 → 14:30–15:30" in params["notes_append"] and rid.startswith("convo-repl-")
    assert e.clash == [] and e.pushes == []
    mine = [x for x in e.events if x["start"][:10] == "2026-12-20" and "补课" in x["summary"]]
    assert [(x["start"][11:16], x["end"][11:16]) for x in mine] == [("14:30", "15:30")]
    assert "Does 2:30-3:30 PM work instead" in e.prompts[0] and "Alex 12-16 确认" in e.prompts[0]
    rec = e.st["threads"]["gmail:1800000000000000001"]["items"][K.item_key(item())]
    assert rec["status"] == "succeeded" and rec["op"] == "replace" and rec["uid"] == UID


def test_rejudge_after_calendar_fixed_is_already_no_write():
    # Acceptance: already changed by hand to 14:30–15:30 → the next re-judge reads "already so, no write", no judging model, no card, no push
    e = Env(events=[{**OLD, "start": "2026-12-20T14:30:00-07:00", "end": "2026-12-20T15:30:00-07:00"}, SKATE])
    e.st["threads"]["gmail:1800000000000000001"] = {"sig": "", "items": {K.item_key(item()): {"status": "ask", "asked": True,
                                                                                                "why": "conflict:cx-0000000001:held"}}}
    assert e.run() == 0
    assert e.calls == [] and e.clash == [] and e.pushes == [] and e.prompts == []
    assert e.st["threads"]["gmail:1800000000000000001"]["items"][K.item_key(item())]["status"] == "already"
    assert [a for a, _w in e.closed] == ["cx-0000000001"]                  # the clash card sent when it was treated as new is closed too


def test_replace_closes_card_left_by_earlier_new_lesson_judgement():
    # Red: after the replacement is written, the clash card sent earlier for this item as new still waits; "add anyway" creates another 「钢琴补课」
    e = Env()
    e.st["threads"]["gmail:1800000000000000001"] = {"sig": "", "items": {K.item_key(item()): {"status": "ask", "asked": True,
                                                                                                "why": "conflict:cx-0000000001:held"}}}
    e.run()
    assert [c[0] for c in e.calls] == ["calendar.update_event"] and [a for a, _w in e.closed] == ["cx-0000000001"]
    e2 = Env()
    e2.run(write=False)
    assert e2.closed == []                                                 # dry-run never closes cards


def test_failed_card_close_retried_next_round_without_model():
    # Red: closing the card is tried once and the succeeded item is not processed again → the card stays open, "add anyway" creates another; retrying the close must not call the model
    e = Env()
    e.st["threads"]["gmail:1800000000000000001"] = {"sig": "", "items": {K.item_key(item()): {"status": "ask", "asked": True,
                                                                                                "why": "conflict:cx-0000000001:held"}}}
    answers = iter([False, True])
    e.close = lambda ask, why: e.closed.append(ask) or next(answers)
    classified = []
    e.classify = lambda p: classified.append(p) or {"items": e.items}
    e.run()
    e.run()
    rec = e.st["threads"]["gmail:1800000000000000001"]["items"][K.item_key(item())]
    assert e.closed == ["cx-0000000001", "cx-0000000001"] and rec["clash_closed"] is True and len(classified) == 1
    e.run()
    assert len(e.closed) == 2                                                # once closed, no more retries


def test_card_number_survives_why_being_overwritten():
    # Red: the card id lived only in why; a later round asked something else (why rewritten) then judged "already so" → id lost, card never closed
    e = Env(events=[{**OLD, "start": "2026-12-20T14:30:00-07:00", "end": "2026-12-20T15:30:00-07:00"}])
    e.st["threads"]["gmail:1800000000000000001"] = {"sig": "", "items": {K.item_key(item()): {
        "status": "ask", "asked": True, "why": "引的原话在那封里找不到", "clash_ask": "cx-0000000001"}}}
    e.run()
    assert [a for a, _w in e.closed] == ["cx-0000000001"]


def test_unsure_reworded_by_model_not_asked_again():
    # Red: dedup included the model's reason, so a thread change with reworded reason asks again
    e = Env(verdict={"action": "unsure", "why": "说法一"})
    e.run()
    e.verdict = {"action": "unsure", "why": "换个说法"}
    e.st["threads"]["gmail:1800000000000000001"]["sig"] = ""               # thread changed / --rejudge
    e.run()
    assert len(e.pushes) == 1 and "说法一" in e.pushes[0][1]


def test_generic_subject_is_not_a_thread_identity():
    # Red: a generic subject like "Lesson time" used as thread identity pulls events noted with it from another teacher that day into the candidates
    th = thread()
    for m in th["msgs"]:
        m["subject"] = "Re: Lesson time"
    other = {"summary": "Mia 游泳", "start": "2026-12-20T16:00:00-07:00", "end": "2026-12-20T17:00:00-07:00", "uid": "sw",
             "description": "Lesson time changed"}
    assert RP.candidates(item(), CONTACT, th, [other]) == []


def test_other_live_lesson_same_day_not_a_candidate():
    # Red: two lessons agreed for one day in one thread, the just-created first one is a "move" candidate for the second; one model error moves the first
    first = {**MOVED, "new_start": "13:30", "new_end": "14:00", "quote": "x"}
    e = Env(events=[{**OLD, "uid": "gideon-convo-first", "summary": "钢琴补课", "start": "2026-12-20T13:30:00-07:00",
                     "end": "2026-12-20T14:00:00-07:00", "description": ""}])
    e.items = [first, MOVED]
    e.st["threads"]["gmail:1800000000000000001"] = {"sig": "", "items": {K.item_key(item(**first)): {
        "status": "succeeded", "op": "create", "uid": "gideon-convo-first", "slot": "2026-12-20 13:30"}}}
    e.run()
    assert e.prompts == [] and e.calls == [] and len(e.clash) == 1         # second lesson has no candidate → new → conflict check


def test_rid_carries_end_so_length_only_change_is_not_replayed():
    # Red: only the duration changes (14:30–15:15 → 14:30–15:30) with the same request_id as last time: the executor replays the old result, nothing changes
    a = RP.replace_plan(item(new_end="15:15"), CONTACT, OLD, [OLD])["rid"]
    b = RP.replace_plan(item(), CONTACT, OLD, [OLD])["rid"]
    assert a != b


def test_model_down_three_times_then_asks():
    # Red: the judging model never answers → re-judged forever each round, a human is never asked
    e = Env()
    exs = [e.run(judge=lambda p: None) for _ in range(3)]
    assert exs[:2] == [1, 1] and e.calls == [] and e.clash == []
    assert len(e.pushes) == 1 and "连续 3 次没答" in e.pushes[0][1]


def test_judge_tries_reset_after_model_answers():
    # Red: the no-answer count accumulates across rounds without reset, later one miss asks right away
    e = Env()
    e.run(judge=lambda p: None)
    e.run()
    rec = e.st["threads"]["gmail:1800000000000000001"]["items"][K.item_key(item())]
    assert rec["status"] == "succeeded" and "judge_tries" not in rec


def test_model_says_really_new_goes_to_conflict_check_with_source():
    # Red if: the model says "another lesson" but no conflict check / the clash card has an empty source (source once swallowed by a comment)
    e = Env(verdict={"action": "new", "pick": None, "why": "原来那节照上"})
    e.run()
    assert e.calls == [] and len(e.clash) == 1
    assert e.clash[0]["source"] == "对话「钢琴 Jamie」 · Gmail 线程「Mia lesson on Jan 2」"


def test_unsure_or_bad_answer_asks_once_without_card():
    # Red if: unsure but created as new / clash card / not asked; or the model says replace without a valid number and it changes anyway
    for bad in ({"action": "unsure"}, {"action": "replace", "pick": 5}, {"action": "maybe"}):
        e = Env(verdict=bad)
        e.run()
        assert e.calls == [] and e.clash == [] and len(e.pushes) == 1
        assert "判不准是它改了时间还是另加一节" in e.pushes[0][1] and "Mia 补课(Jamie 老师)" in e.pushes[0][1]


def test_model_down_retries_next_round_silently():
    # Red if: no judging tier answers and it is created as new / a card / a question; or the thread signature is recorded as handled (never judged again)
    e = Env(verdict=None)
    e.verdict = None
    assert e.run(judge=lambda p: None) == 1
    assert e.calls == [] and e.clash == [] and e.pushes == []
    assert not e.st["threads"]["gmail:1800000000000000001"].get("sig")


def test_dry_run_replace_writes_and_notifies_nothing():
    # Red if: a dev-session dry-run really writes the calendar / pushes "changed" to the group
    e = Env()
    e.run(write=False)
    assert e.calls == [] and e.clash == [] and e.pushes == []


# ---------------------------------------------------------------- pure criteria

def test_candidates_same_day_same_party_any_entry_point():
    # Red if: only events created by this service / only title keywords count (the 「Mia 补课(Jamie 老师)」 made by Elsa is missed); school-day time blocks,
    # another teacher's lessons, other days or all-day placeholders are candidates; an event whose note names this thread's subject is missed
    th = thread()
    school = {"summary": "After school", "start": "2026-12-20T15:00:00-07:00", "end": "2026-12-20T17:30:00-07:00",
              "uid": "gideon-schoolday-after-2026", "description": "Jamie"}
    other_day = {**OLD, "start": "2026-12-21T14:15:00-07:00", "end": "2026-12-21T15:15:00-07:00", "uid": "x2"}
    allday = {"summary": "Jamie 生日", "start": "2026-12-20", "end": "2026-12-21", "uid": "x3"}
    by_subject = {"summary": "补课", "start": "2026-12-20T16:00:00-07:00", "end": "2026-12-20T17:00:00-07:00", "uid": "x4",
                  "description": f"见邮件「{SUBJ}」"}
    got = RP.candidates(item(), CONTACT, th, [OLD, SKATE, school, other_day, allday, by_subject])
    assert [x["uid"] for x in got] == [UID, "x4"]


def test_english_names_match_whole_words_only():
    # Red: English names matched as substrings, "Mel" hits 「Melody 生日会」 and someone else's event becomes a candidate
    th = thread()
    melody = {"summary": "Melody 生日会", "start": "2026-12-20T16:00:00-07:00", "end": "2026-12-20T18:00:00-07:00", "uid": "m1"}
    assert RP.candidates(item(), {**CONTACT, "names": ["Mel"], "keywords": []}, th, [melody]) == []
    assert RP.candidates(item(), {**CONTACT, "names": ["Melody"], "keywords": []}, th, [melody]) == [melody]


def test_recurring_occurrence_moved_not_whole_series():
    # Red if: the candidate is one occurrence of a series but update_event uses scope=series (moving the whole series)
    occ = {**OLD, "summary": "钢琴课", "uid": "PIANO-SERIES", "recurrence_id": "2026-12-20 21:15:00+00:00"}
    p = RP.replace_plan(item(), CONTACT, occ, [occ])
    assert p["cap"] == "calendar.move_occurrence" and p["params"]["occurrence"] == "2026-12-20T14:15:00-07:00"
    assert p["params"]["new_start"] == "2026-12-20T14:30:00-07:00"


def test_no_end_in_source_leaves_duration_to_capability():
    # Red if: the text gives no end time and a guessed one is written (the capability keeps the duration at write time)
    p = RP.replace_plan(item(new_end=""), CONTACT, OLD, [OLD])
    assert "end" not in p["params"] and p["params"]["start"] == "2026-12-20T14:30:00-07:00"


def test_every_conditional_edge_covered_and_doc_matches():
    # Red if: a new / changed conditional edge is untested; the graph changed but docs/design/convo-replace.md did not
    walks = []
    th = thread()
    fixed = {**OLD, "start": "2026-12-20T14:30:00-07:00", "end": "2026-12-20T15:30:00-07:00"}
    for events, judge in (([OLD], lambda p: {"action": "replace", "pick": 1}),       # replace
                          ([fixed], None),                                          # already so
                          ([SKATE], None),                                          # no candidate
                          ([OLD], lambda p: {"action": "new"}),                      # judged new
                          ([OLD], lambda p: None)):                                 # model did not answer
        _o, w = FG.trace(RP.ReplaceFlow(judge).build(), {"item": item(), "contact": CONTACT, "thread": th, "events": events})
        walks.append(w)
    app = RP.ReplaceFlow(None).build()
    assert FG.missing_edges(app, walks) == []
    assert FG.doc_problem(app, ROOT / "docs/design/convo-replace.md", RP.FLOW) is None
