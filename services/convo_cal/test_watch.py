# -*- coding: utf-8 -*-
"""convo-cal service layer: unchanged thread -> no model call; each change written once; pending not written; write
only after they confirm; unknown not retried; failed retried with a new id; dry-run neither writes nor pushes; failed
pushes resent next round; Gmail thread assembly (All Mail received + sent, quote stripping, side detection) and Klasso
spooling. Model / executor / calendar / push / IMAP are all fakes (network-sealed).
Model summaries and notification texts asserted here are Chinese family-facing output (by design)."""
from __future__ import annotations

import json
import sys
from datetime import date

import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from services.convo_cal import test_core as T
from services.convo_cal import watch as W

TODAY = T.TODAY
CONF = {"window_days": 400, "contact": [{**T.CONTACT, "emails": ["teacher.jamie@example.org"], "notify": "course"}],
        "klasso": {"self_names": ["Alex"], "self_ids": ["person.us-alex"], "notify": "school"}}
CANCEL = {"kind": "cancel", "status": "confirmed", "basis": "announced", "final_msg": 1, "date": "2026-12-05",
          "quote": "I will need to reschedule all afternoon lessons starting at 1:00 PM", "summary_zh": "12 月 5 日钢琴课取消"}
PENDING = {**T.MAKEUP, "status": "pending", "final_msg": None, "summary_zh": "11 月 27 日 13:45 补课,等 Jamie 回"}
CONFIRMED = {**T.MAKEUP, "status": "confirmed"}


class Env:
    def __init__(self, answer=None):
        self.st = {"threads": {}, "outbox": []}
        self.answer = answer or {"items": [CANCEL]}
        self.prompts, self.calls, self.pushes, self.mails = [], [], [], []
        self.exec_status = "succeeded"
        self.push_status = "succeeded"
        self.events = [T.PIANO_1205, T.PIANO_1128]

    def classify(self, prompt):
        self.prompts.append(prompt)
        return self.answer

    def execute(self, cap, params, rid):
        self.calls.append((cap, params, rid))
        if self.exec_status == "succeeded" and cap == "calendar.cancel_occurrence":
            self.events = [e for e in self.events if e["start"] != params["occurrence"]]
        return self.exec_status, {"uid": "gideon-new-1"} if cap == "calendar.create_event" else {}, "msg"

    def push(self, title, body, cat, rid, mail=None):
        self.pushes.append((title, body, cat, rid))
        self.mails.append(mail)
        return self.push_status

    def run(self, thread, write=True):
        return W.run(threads=[thread], st=self.st, conf=CONF, today=TODAY, classify=self.classify,
                     read_events=lambda d, days=15: list(self.events), execute=self.execute, push=self.push, save=lambda: None, write=write)


def thread(*extra):
    ms = T.msgs(*extra)
    for m in ms:
        m["id"] = f"<m{m['idx']}>"
    return {"key": "gmail:1000000000000000001", "contact": CONF["contact"][0], "msgs": ms, "source": "Gmail 线程「Makeup lesson」"}


def test_cancel_written_once_and_notified_to_course_group():
    # Fails if: a teacher-announced cancel is not written / written twice / notification misses the course group (gmail.course) / model called every round on an unchanged thread
    e = Env()
    assert e.run(thread()) == 0
    assert [c[0] for c in e.calls] == ["calendar.cancel_occurrence"] and e.calls[0][2].startswith("convo-cancel-")
    assert len(e.pushes) == 1 and e.pushes[0][2] == "gmail.course" and "取消" in e.pushes[0][1]
    assert e.run(thread()) == 0 and len(e.prompts) == 1 and len(e.calls) == 1 and len(e.pushes) == 1


def test_pending_not_written_then_written_after_teacher_confirms():
    # Full real-world flow. Fails if: a makeup lesson is created on our proposal alone; not created after the teacher confirms; an already-written cancel is written again
    e = Env({"items": [CANCEL, PENDING]})
    e.run(thread())
    assert [c[0] for c in e.calls] == ["calendar.cancel_occurrence"]
    assert "还在等对方确认" in e.pushes[0][1] and "补课" in e.pushes[0][1]
    e.answer = {"items": [CANCEL, CONFIRMED]}
    e.run(thread(("them", T.OK)))
    assert [c[0] for c in e.calls] == ["calendar.cancel_occurrence", "calendar.create_event"]
    p = e.calls[1][1]
    assert p["date"] == "2026-11-27" and p["start"] == "13:45" and p["duration_min"] == 30
    assert len(e.pushes) == 2 and "钢琴补课" in e.pushes[1][1] and "取消" not in e.pushes[1][1]


def test_pending_alone_does_not_notify():
    # Fails if: "we proposed, still waiting" alone is pushed to the group (spam)
    e = Env({"items": [PENDING]})
    e.run(thread())
    assert e.calls == [] and e.pushes == []


def test_unknown_never_rerun_and_asked_once():
    # Fails if: an unknown executor outcome is written again next round, or asked every round
    e = Env()
    e.exec_status = "unknown"
    e.run(thread())
    assert len(e.calls) == 1 and "没确认结果" in e.pushes[0][1]
    e.run(thread(("them", "Thanks all!")))                    # thread changed, re-evaluate
    assert len(e.calls) == 1 and len(e.pushes) == 1


def test_failed_retries_with_new_rid_then_asks():
    # Fails if: no retry after failure / retry reuses the request_id (executor replays the old failure) / retries forever without asking
    e = Env()
    e.exec_status = "failed"
    for _ in range(4):
        e.run(thread())
    rids = [c[2] for c in e.calls]
    assert len(rids) == 3 and len(set(rids)) == 3 and rids[1].endswith("-r2")
    assert len(e.pushes) == 1 and "失败 3 次" in e.pushes[0][1]


def test_model_failure_retries_next_run():
    # Fails if: the thread signature is recorded as processed while the model is down (thread never evaluated again)
    e = Env()
    e.answer = None
    assert e.run(thread()) == 1 and e.calls == []
    e.answer = {"items": [CANCEL]}
    assert e.run(thread()) == 0 and len(e.calls) == 1


def test_gate_failure_asks_once_and_never_writes():
    # Fails if: written although the model says confirmed but the gate fails (our side only); or the same question re-asked on every thread change
    e = Env({"items": [{**T.MAKEUP, "status": "confirmed", "basis": "agreed", "proposal_msg": 2, "final_msg": 2, "quote": "we prefer Nov. 27th"}]})
    e.run(thread())
    assert e.calls == [] and "没自动改" in e.pushes[0][1]
    e.run(thread(("us", "any update?")))
    assert e.calls == [] and len(e.pushes) == 1


def test_dry_run_writes_and_pushes_nothing():
    # Fails if: a dev / dispatch session (dry-run) really writes the calendar or pushes
    e = Env()
    e.run(thread(), write=False)
    assert e.calls == [] and e.pushes == []


def test_push_failure_kept_in_outbox_and_resent():
    # Fails if: an unsent notification is lost (calendar changed, family never told)
    e = Env()
    e.push_status = "failed"
    assert e.run(thread()) == 1 and len(e.st["outbox"]) == 1
    e.push_status = "succeeded"
    assert e.run(thread()) == 0 and e.st["outbox"] == [] and len(e.calls) == 1
    assert e.pushes[-1][3] == e.pushes[0][3]                  # resent with the same request_id


def test_klasso_spool_roundtrip_sides_and_unknown_teacher_only_asks(tmp_path):
    # Fails if: Klasso spooling drops fields / our side detected as theirs; an unregistered teacher's cancel edits the calendar, or each broadcast asks in the family group (spam)
    # unregistered teachers (not in contact.klasso_names) are unsure, not "them"
    W.spool_klasso("conv.X1", [{"id": "msg.1", "sender": "Ms. Lee", "sender_id": "person.lee", "created": "2026-11-10T20:00:00",
                                "when": "2026-11-10 12:00", "text": "No piano club on December 5th."},
                               {"id": "msg.2", "sender": "Alex Smith", "sender_id": "person.us-alex", "created": "2026-11-10T21:00:00",
                                "when": "2026-11-10 13:00", "text": "Got it"}],
                   d=tmp_path)
    ths = W.klasso_threads(CONF, d=tmp_path)
    assert len(ths) == 1 and [m["side"] for m in ths[0]["msgs"]] == ["?", "us"] and ths[0]["contact"]["keywords"] == []
    e = Env({"items": [{**CANCEL, "quote": "No piano club on December 5th"},
                       {**T.MAKEUP, "status": "confirmed", "basis": "announced", "proposal_msg": None, "final_msg": 1, "quote": "No piano club"}]})
    e.run(ths[0])
    assert e.calls == [] and e.pushes == []                   # unregistered teacher reschedule / their announced new activity: silent, no ask (broadcasts would flood the group)
    assert {v["status"] for v in e.st["threads"][ths[0]["key"]]["items"].values()} == {"skip"}


def test_spool_never_raises(tmp_path):
    # Fails if: a spool failure (unwritable dir) breaks the whole klasso-watch round
    bad = tmp_path / "f"
    bad.write_text("x")
    W.spool_klasso("conv.Y", [{"id": "m"}], d=bad / "sub")


class FakeImap:
    """Two mails in All Mail: teacher broadcast + Alex's reply (with an iPhone Chinese quote header)."""
    def __init__(self):
        self.mails = {101: ("Jamie Lee <teacher.jamie@example.org>", "Mon, 9 Nov 2026 14:41:13 -0700", T.SUBJ, T.MEL),
                      102: ("Alex Smith <alex@example.com>", "Tue, 10 Nov 2026 07:24:11 -0700", "Re: " + T.SUBJ,
                            T.ALEX + "\n> 在 2026年11月9日，下午2:41，Jamie Lee <m@x.com> 写道：\n> Hi parents")}
        self.selected = []

    def select(self, box, readonly=False):
        assert readonly
        self.selected.append(box)
        return "OK", [b""]

    def response(self, key):
        return "OK", [b"1"]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b"101 102"]
        uid = int(args[0])
        if args[1] == "(X-GM-THRID)":
            return "OK", [f"1 (X-GM-THRID 777 UID {uid})".encode()]
        frm, dt, subj, body = self.mails[uid]
        if "HEADER.FIELDS" in args[1]:
            raw = f"From: {frm}\r\nDate: {dt}\r\nSubject: {subj}\r\nMessage-ID: <{uid}@x>\r\n\r\n"
        else:
            raw = f"From: {frm}\r\nDate: {dt}\r\nSubject: {subj}\r\nMessage-ID: <{uid}@x>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{body}"
        return "OK", [(b"1 (BODY[] {1}", raw.encode())]


def test_gmail_threads_whole_thread_sides_and_quotes():
    # Fails if: All Mail not read (our sent reply missed) / sides swapped / quoted mail not stripped / thread not assembled
    c = FakeImap()
    ths = W.gmail_threads(c, CONF)
    assert c.selected == ['"[Gmail]/All Mail"']
    assert len(ths) == 1 and ths[0]["key"] == "gmail:777"
    ms = ths[0]["msgs"]
    assert [m["side"] for m in ms] == ["them", "us"] and [m["idx"] for m in ms] == [1, 2]
    assert "Hi parents" not in ms[1]["text"] and "Nov. 27th 1:45-2:15" in ms[1]["text"]
    assert ms[0]["when"] == "2026-11-09 14:41"


def test_state_roundtrip(tmp_path):
    # Fails if: state is corrupted / not readable back (same change rewritten after restart)
    p = tmp_path / "s.json"
    st = W.load_state(p)
    st["threads"]["k"] = {"sig": "x", "items": {"a": {"status": "succeeded"}}, "occ": {}}
    W.save_state(p, st)
    assert W.load_state(p)["threads"]["k"]["items"]["a"]["status"] == "succeeded"
    assert json.loads(p.read_text())["outbox"] == []
    assert date.fromisoformat("2026-11-10") == TODAY


def test_past_items_from_old_threads_are_silent():
    # The first round reads old threads within 45 days. Fails if: past dates are pushed as "unsure" to the course group / written to the calendar
    e = Env({"items": [{**T.MAKEUP, "status": "confirmed", "date": "2026-10-17", "new_date": "2026-10-17", "new_start": "17:30", "new_end": "18:15"},
                       {**PENDING, "date": "2026-10-20", "new_date": "2026-10-20"}]})
    assert e.run(thread()) == 0
    assert e.calls == [] and e.pushes == [] and e.st["outbox"] == []


def test_read_failure_after_a_write_still_notifies_the_write():
    # Fails if: one item written, a later calendar read fails -> thread fails without queuing a notification; next round skips the written item and nobody ever hears of the change
    e = Env({"items": [CANCEL, {**CONFIRMED}]})
    # after one write the calendar becomes unreadable (wide reads included)

    def read(d, days=15):
        return None if e.calls else list(e.events)
    rc = W.run(threads=[thread(("them", T.OK))], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=read,
               execute=e.execute, push=e.push, save=lambda: None, write=True)
    assert rc == 1 and [c[0] for c in e.calls] == ["calendar.cancel_occurrence"]
    assert len(e.pushes) == 1 and "取消" in e.pushes[0][1]
    assert e.run(thread(("them", T.OK))) == 0                  # next round (signature not saved) re-evaluates: makeup written, cancel not repeated
    assert [c[0] for c in e.calls] == ["calendar.cancel_occurrence", "calendar.create_event"] and "取消" not in e.pushes[-1][1]


def test_asked_item_rejudged_when_thread_grows():
    # Fails if: an item asked once is never written even after the thread later completes the confirmation
    e = Env({"items": [{**CONFIRMED, "final_msg": 2, "basis": "agreed", "proposal_msg": 2, "quote": "we prefer Nov. 27th"}]})
    e.run(thread())
    assert e.calls == [] and len(e.pushes) == 1
    e.answer = {"items": [CONFIRMED]}
    e.run(thread(("them", T.OK)))
    assert [c[0] for c in e.calls] == ["calendar.create_event"]


def test_failed_max_tries_not_rerun_on_new_messages():
    # Fails if: after 3 failures and asking a human, a new message triggers another write
    e = Env()
    e.exec_status = "failed"
    for _ in range(3):
        e.run(thread())
    e.run(thread(("them", "Thanks!")))
    assert len(e.calls) == 3


def test_klasso_when_from_created_utc():
    # Fails if: Klasso send time is kept as "Nov 7, 2026 9:00 AM", breaking datecheck's expansion of "tomorrow"
    assert W._klasso_when("2026-11-08T01:30:00.100") == "2026-11-07 18:30"
    assert W._klasso_when("bad") == ""


def test_new_reason_asks_again_and_klasso_thread_uses_created_time(tmp_path):
    # Fails if: a changed refusal reason (after new messages) is not reported; Klasso send time not converted from createDate to local
    e = Env({"items": [{**CONFIRMED, "final_msg": 2, "basis": "agreed", "proposal_msg": 2, "quote": "we prefer Nov. 27th"}]})
    e.run(thread())
    e.answer = {"items": [{**CONFIRMED, "quote": "totally made up words"}]}
    e.run(thread(("them", T.OK)))
    assert len(e.pushes) == 2 and "原话" in e.pushes[1][1]
    W.spool_klasso("conv.Z", [{"id": "m1", "sender": "Ms. Lee", "created": "2026-11-08T01:30:00.100", "when": "Nov 7, 2026 6:30 PM", "text": "hi"}], d=tmp_path)
    assert W.klasso_threads(CONF, d=tmp_path)[0]["msgs"][0]["when"] == "2026-11-07 18:30"


def test_failure_limit_notifies_even_if_asked_before():
    # Fails if: an item asked earlier for another reason later fails up to the limit silently and is skipped forever
    e = Env({"items": [{**CANCEL, "quote": "made up"}]})
    e.run(thread())
    assert len(e.pushes) == 1
    e.answer = {"items": [CANCEL]}
    e.exec_status = "failed"
    e.run(thread(("them", "x1")))
    e.run(thread(("them", "x1")))
    e.run(thread(("them", "x1")))
    assert len(e.calls) == 3 and "失败 3 次" in e.pushes[-1][1]


def test_crash_after_write_still_notifies_next_run():
    # Fails if: the process crashes after a write but before queuing the notification, and the change is never reported
    e = Env({"items": [CANCEL, CONFIRMED]})
    real = e.execute

    def boom(cap, params, rid):
        if cap == "calendar.create_event":
            raise RuntimeError("process killed")
        return real(cap, params, rid)
    import pytest
    with pytest.raises(RuntimeError):
        W.run(threads=[thread(("them", T.OK))], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=lambda d, days=15: list(e.events),
              execute=boom, push=e.push, save=lambda: None, write=True)
    assert e.pushes == []
    e.answer = {"items": [CANCEL]}
    e.run(thread(("them", T.OK)))
    assert any("取消" in p[1] for p in e.pushes)


def test_calendar_reread_after_write_in_same_thread():
    # Fails if: a thread cancels the 12-05 lesson then agrees a makeup at the same time, and the second item uses the pre-write calendar, judges it "exists" and never creates it
    extra = (("us", "Could we still do Saturday, December 5th at 5:15 PM as a makeup?"), ("them", "Yes, see you Saturday, December 5th at 5:15 PM."))
    mk = {**T.MAKEUP, "status": "confirmed", "proposal_msg": 3, "final_msg": 4, "quote": "see you Saturday, December 5th at 5:15 PM",
          "date": "2026-12-05", "new_date": "2026-12-05", "new_start": "17:15", "new_end": ""}
    e = Env({"items": [CANCEL, mk]})
    e.run(thread(*extra))
    assert [c[0] for c in e.calls] == ["calendar.cancel_occurrence", "calendar.create_event"]


def test_spool_unchanged_not_rewritten(tmp_path):
    # (klasso-watch spools every round.) Fails if: unchanged content is rewritten (mtime always fresh, 60-day cleanup never fires)
    ms = [{"id": "m1", "sender": "Ms. Lee", "created": "2026-11-08T01:30:00", "text": "hi"}]
    W.spool_klasso("conv.Q", ms, d=tmp_path)
    p = tmp_path / "conv.Q.json"
    import os
    os.utime(p, (1, 1))
    W.spool_klasso("conv.Q", ms, d=tmp_path)
    assert p.stat().st_mtime == 1
    W.spool_klasso("conv.Q", ms + [{"id": "m2", "text": "new"}], d=tmp_path)
    assert p.stat().st_mtime > 1


# ---------------------------------------------------------------- hardened side detection

def _spool_renamed(tmp_path):
    """We renamed ourselves on Klasso ("Mia's Dad", not in self_names) and proposed skipping 12-05; the teacher only replied politely."""
    W.spool_klasso("conv.R1", [{"id": "msg.1", "sender": "Ms. Lee", "sender_id": "person.lee", "created": "2026-11-10T20:00:00",
                                "text": "Hi! Let me know about December."},
                               {"id": "msg.2", "sender": "Mia's Dad", "sender_id": "person.us-alex", "created": "2026-11-10T21:00:00",
                                "text": "We can't make it on December 5th, please cancel that lesson."}], d=tmp_path)
    return W.klasso_threads({**CONF, "contact": [{**CONF["contact"][0], "klasso_ids": ["person.lee"]}]}, d=tmp_path)[0]


def test_klasso_side_by_person_id_not_display_name(tmp_path):
    # Fails if: Klasso identifies us by display name only -- after a rename our own cancel proposal counts as their announcement and the lesson is deleted
    th = _spool_renamed(tmp_path)
    assert [m["side"] for m in th["msgs"]] == ["them", "us"]
    e = Env({"items": [{**CANCEL, "final_msg": 2, "quote": "We can't make it on December 5th"}]})
    e.run(th)
    assert e.calls == []                                      # a message from us is not their announcement
    assert "说是对方宣布的,可那封是我方发的" in e.pushes[0][1]


def test_klasso_side_unregistered_or_lookalike_is_unsure():
    # Red if: an unregistered account counts as them (a renamed us / a parent posing as a teacher becomes them); a name like ours with an unregistered id counts as them / us
    ids, tch = {"person.us-alex"}, {"person.lee"}
    assert W.klasso_side("person.other", ids, tch) == "?"                    # unregistered account (whatever its name)
    assert W.klasso_side("", ids, tch) == "?"                                # no id
    assert W.klasso_side("person.lee", ids, set()) == "?"                    # no teacher id registered: nobody can be identified
    assert W.klasso_side("person.us-alex", ids, tch) == "us"
    assert W.klasso_side("person.us-alex", ids, ids) == "us"                # filled in on both sides: counts as us (⛔ our own proposal as an announcement)
    assert W.klasso_side("person.lee", set(), tch) == "them"


def test_cancel_finds_occurrence_moved_far_away():
    # Fails if: only one week around the original day is read -- 12-05 was earlier moved to 12-20, cancelling 12-05 records already and the lesson stays
    moved = {**T.PIANO_1205, "start": "2026-12-20T17:15:00-07:00", "end": "2026-12-20T17:45:00-07:00"}   # recurrence_id is still 12-05
    e = Env()
    e.events = [T.PIANO_1128, moved]
    reads = []

    def read(d, days=15):
        reads.append((d, days))
        return [x for x in e.events if d <= date.fromisoformat(x["start"][:10]) < d + W.timedelta(days=days)]
    W.run(threads=[thread()], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=read, execute=e.execute,
          push=e.push, save=lambda: None, write=True)
    assert [(c[0], c[1]["occurrence"]) for c in e.calls] == [("calendar.cancel_occurrence", "2026-12-05T17:15:00-07:00")]
    assert max(days for _, days in reads) <= 62                # calendar.events days limit


def test_cancel_wide_read_failure_retries_next_round():
    # Fails if: a failed wide read still records already (never re-evaluated; the moved instance stays forever)
    e = Env()
    e.events = [T.PIANO_1128]

    def read(d, days=15):
        return None if days > 15 else list(e.events)
    rc = W.run(threads=[thread()], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=read, execute=e.execute,
               push=e.push, save=lambda: None, write=True)
    assert rc == 1 and e.calls == [] and not e.st["threads"]["gmail:1000000000000000001"].get("sig")
    assert all(v["status"] != "already" for v in e.st["threads"]["gmail:1000000000000000001"]["items"].values())


def test_two_occurrences_moved_to_same_time_both_kept():
    # Fails if: merging dedupes by uid + start only, dropping one recurrence_id when two instances moved to the same time, so the cancel is wrongly recorded already
    a = {**T.PIANO_1128, "start": "2026-12-20T17:15:00-07:00", "end": "2026-12-20T17:45:00-07:00"}
    b = {**T.PIANO_1205, "start": "2026-12-20T17:15:00-07:00", "end": "2026-12-20T17:45:00-07:00"}
    assert len(W._merge([a], [b])) == 2


def test_far_moved_target_with_other_same_day_lesson_asks():
    # Fails if: with another same-keyword lesson on the original day, the wide range is not read and that other lesson is cancelled as the only target
    moved = {**T.PIANO_1205, "start": "2026-12-20T17:15:00-07:00", "end": "2026-12-20T17:45:00-07:00"}
    other = {**T.PIANO_1205, "uid": "OTHER", "start": "2026-12-05T10:00:00-07:00", "end": "2026-12-05T10:30:00-07:00",
             "recurrence_id": "2026-12-05 17:00:00+00:00"}
    e = Env()
    e.events = [T.PIANO_1128, moved, other]

    def read(d, days=15):
        return [x for x in e.events if d <= date.fromisoformat(x["start"][:10]) < d + W.timedelta(days=days)]
    W.run(threads=[thread()], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=read, execute=e.execute,
          push=e.push, save=lambda: None, write=True)
    assert e.calls == [] and "不止一个" in e.pushes[0][1]


def test_thread_resigned_when_sides_change():
    # Fails if: registering self_ids does not change the thread signature, so previously unsure conversations are never re-evaluated
    th = thread()
    sig = W.thread_sig(th)
    th["msgs"][1]["side"] = "?"
    assert W.thread_sig(th) != sig


def test_gmail_note_carries_latest_inbound_mail():
    # Fails if: the course-group notification lacks their latest address / Message-ID, so "reply for me" cannot find the original mail
    th = thread()
    th["msgs"][0]["from_addr"] = "jamie@x.com"
    th["msgs"][1]["from_addr"] = "alex@example.com"
    e = Env()
    e.run(th)
    assert e.mails == [{"from_addr": "jamie@x.com", "from_name": "Jamie Lee", "subject": T.SUBJ, "message_id": "<m1>"}]
    assert W.mail_meta({**th, "key": "klasso:1"}) == {}                 # Klasso conversations have no mail to reply to


class SelfTestImap(FakeImap):
    """Real case: a self-test mail hanging in the teacher's thread (From = To = alex@example.com, In-Reply-To points at hers)."""
    def __init__(self, to="alex@example.com", cc=""):
        super().__init__()
        self.mails[103] = ("Gideon self-test <alex@example.com>", "Wed, 11 Nov 2026 09:00:00 -0800", "Re: " + T.SUBJ,
                           "[Gideon self-test bl-17ab109c] Confirmed, see you Dec 6 at 2:15.")
        self.rcpt = {103: (to, cc)}

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b"101 102 103"]
        typ, data = super().uid(cmd, *args)
        uid = int(args[0])
        if cmd == "FETCH" and uid in self.rcpt and "X-GM-THRID" not in args[1]:
            to, cc = self.rcpt[uid]
            raw = data[0][1].decode().replace("Subject:", f"To: {to}\r\n" + (f"Cc: {cc}\r\n" if cc else "") + "Subject:", 1)
            data = [(data[0][0], raw.encode())]
        return typ, data


def test_self_to_self_mail_in_contact_thread_is_not_conversation_evidence():
    # Fails if: a self-test mail (never received by them) counts as our message -> model / gate treat it as "we confirmed"
    ms = W.gmail_threads(SelfTestImap(), CONF)[0]["msgs"]
    assert [m["id"] for m in ms] == ["<101@x>", "<102@x>"]
    assert all("self-test" not in m["text"] for m in ms)


def test_self_mail_that_also_went_to_contact_is_kept():
    # Fails if: our mail Cc'ing the teacher (really received) is dropped as a self-test -> our real confirmation missed
    ms = W.gmail_threads(SelfTestImap(cc="teacher.jamie@example.org"), CONF)[0]["msgs"]
    assert [m["id"] for m in ms] == ["<101@x>", "<102@x>", "<103@x>"] and ms[-1]["side"] == "us"
    assert W.to_self_only({"from_addr": "alex@example.com", "to": []}) is False     # unreadable recipients = not a self-test


def test_self_test_mails_do_not_eat_message_cap():
    # Fails if: truncating to max_messages before dropping self-tests lets self-tests fill the quota and drop real messages
    c = SelfTestImap()
    ms = W.gmail_threads(c, {**CONF, "max_messages": 2})[0]["msgs"]
    assert [m["id"] for m in ms] == ["<101@x>", "<102@x>"]
    assert [m["id"] for m in W.gmail_threads(SelfTestImap(), {**CONF, "max_messages": 1})[0]["msgs"]] == ["<102@x>"]   # quota still capped


def test_bcc_to_contact_is_real_conversation():
    # Fails if: a real reply To ourselves with Bcc to the teacher is dropped as a self-test (Bcc only exists in our sent copy)
    h = W.IM.parse_headers(b"From: W <alex@example.com>\r\nTo: alex@example.com\r\nBcc: teacher.jamie@example.org\r\n\r\n")
    assert W.to_self_only(h) is False
    assert W.to_self_only({**h, "cc": []}) is True


# ---------------------------------------------------------------- unified entry for family messages

class FakeImapById(FakeImap):
    """Search by Message-ID: only HEADER Message-ID "<101@x>" is accepted."""
    def uid(self, cmd, *args):
        if cmd == "SEARCH" and args[1:3] == ("HEADER", "Message-ID"):
            self.searched = args[3]
            return "OK", [b"101" if args[3] == '"<101@x>"' else b""]
        return super().uid(cmd, *args)


def test_thread_for_message_by_message_id_only_for_contacts():
    # Red if: the Gmail mail's thread is not found (the entry graph's conversation-calendar branch cannot run); non-teacher mail is threaded too; a Message-ID with quotes / spaces goes into the IMAP command as is
    c = FakeImapById()
    th = W.thread_for_message(c, "<101@x>", "teacher.jamie@example.org", CONF)
    assert th["key"] == "gmail:777" and [m["side"] for m in th["msgs"]] == ["them", "us"] and c.searched == '"<101@x>"'
    assert W.thread_for_message(FakeImapById(), "<101@x>", "stranger@x.com", CONF) is None
    assert W.thread_for_message(FakeImapById(), '<a" OR ALL "b>', "teacher.jamie@example.org", CONF) is None


def test_waits_for_gmail_on_fresh_teacher_mail_then_gives_up():
    # Red if: a new teacher mail is judged and pushed before Gmail has seen it (the Gmail round pushes its summary again = two); or waits forever when Gmail is down (the calendar change goes untold)
    from gideon.msgentry import ledger as L
    from datetime import datetime as _dt
    e = Env()
    th = thread()
    sent = _dt.strptime(th["msgs"][0]["when"], "%Y-%m-%d %H:%M").replace(tzinfo=T.K.TZ).timestamp()
    lg = L.memory_ledger()
    run = lambda now: W.run(threads=[th], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=lambda d, days=15: list(e.events),
                            execute=e.execute, push=e.push, save=lambda: None, write=True, ledger=lg, now_ts=now)
    assert run(sent + 600) == 0 and e.prompts == [] and e.pushes == []
    with lg() as led:
        led.mark("gmail.msg:<m1>", "seen", by="gmail-watch")             # Gmail saw it (muted / ad): no need to wait
    assert run(sent + 700) == 0 and len(e.pushes) == 1
    e2, lg2 = Env(), L.memory_ledger()
    assert W.run(threads=[thread()], st=e2.st, conf=CONF, today=TODAY, classify=e2.classify, read_events=lambda d, days=15: list(e2.events),
                 execute=e2.execute, push=e2.push, save=lambda: None, write=True, ledger=lg2,
                 now_ts=sent + W.GMAIL_WAIT_MIN * 60 + 1) == 0 and len(e2.pushes) == 1


def test_own_calendar_write_recorded_and_thread_marked_said():
    # Red if: a change written by the conversation calendar is not in the shared ledger (caldiff treats it as external); convo-said not recorded after telling (Gmail pushes the summary again)
    from gideon.msgentry import ledger as L
    e, lg = Env(), L.memory_ledger()
    W.run(threads=[thread()], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=lambda d, days=15: list(e.events),
          execute=e.execute, push=e.push, save=lambda: None, write=True, ledger=lg)
    with lg() as led:
        (own,) = led.own()
        assert own["op"] == "cancel" and own["day"] == "2026-12-05" and own["rid"].startswith("convo-cancel-") and "Makeup lesson" in own["source"]
        assert led.status("gmail.msg:<m1>") == "convo-said" and led.find(["gmail.thread:1000000000000000001"])


def test_thread_for_message_needs_exact_message_id_in_thread():
    # Red if: IMAP HEADER search matches substrings, and the thread holding "<101@x>" found for "<10@x>" is taken as it (judging / editing the calendar with another thread)
    class Loose(FakeImapById):
        def uid(self, cmd, *args):
            if cmd == "SEARCH" and args[1:3] == ("HEADER", "Message-ID"):
                return "OK", [b"101"]
            return super().uid(cmd, *args)
    assert W.thread_for_message(Loose(), "<10@x>", "teacher.jamie@example.org", CONF) is None
    assert W.thread_for_message(Loose(), "<101@x>", "teacher.jamie@example.org", CONF)["key"] == "gmail:777"


def test_future_dated_mail_does_not_make_cron_wait():
    # Red if: a teacher mail with a future Date header (wrong clock / zone) keeps the scheduled round waiting for Gmail (now - ts negative, forever < cap)
    from gideon.msgentry import ledger as L
    from datetime import datetime as _dt
    e, th = Env(), thread()
    sent = _dt.strptime(th["msgs"][0]["when"], "%Y-%m-%d %H:%M").replace(tzinfo=T.K.TZ).timestamp()
    assert W.run(threads=[th], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=lambda d, days=15: list(e.events),
                 execute=e.execute, push=e.push, save=lambda: None, write=True, ledger=L.memory_ledger(), now_ts=sent - 7200) == 0
    assert len(e.pushes) == 1


def test_note_days_only_items_actually_handled():
    # Red if: dates of past / not-ours / withdrawn-never-written items are also given to caldiff as "handled by conversation calendar" → other changes that day are dropped unasked
    past = {**CANCEL, "date": "2026-11-01", "summary_zh": "11 月 1 日的早过去了"}
    gone = {**CANCEL, "status": "withdrawn", "date": "2026-12-19", "summary_zh": "撤了的 12-19"}
    other = {**CANCEL, "kind": "new", "date": "2026-12-12", "new_date": "2026-12-12", "new_start": "10:00", "summary_zh": "对方宣布的新活动"}
    e = Env({"items": [gone, CANCEL, past, other]})                              # withdrawn item first: nothing has been written yet then
    th = thread()
    assert W.process(th, e.st, CONF, TODAY, classify=e.classify, read_events=lambda d, days=15: list(e.events),
                     execute=e.execute, write=True)
    assert e.st["threads"][th["key"]]["note"]["days"] == ["2026-12-05"]


def test_on_write_failure_keeps_note_and_create_date_falls_back():
    # Red if: own_cal raises after a successful calendar write (ledger lock busy) → note not saved, calendar changed and nobody told; a make-up with only date, no new_date, leaves own_cal without a date
    from gideon.msgentry import ledger as L
    e, th = Env(), thread()
    saved = []

    def boom(*a):
        raise L.LedgerBusy("锁忙")
    assert W.process(th, e.st, CONF, TODAY, classify=e.classify, read_events=lambda d, days=15: list(e.events),
                     execute=e.execute, write=True, save=lambda: saved.append(list(e.st["threads"][th["key"]]["note"]["done"])),
                     on_write=boom)
    assert e.st["threads"][th["key"]]["note"]["done"] and saved and saved[-1]
    lg = L.memory_ledger()
    W.own_writer(lg)({"op": "create", "line": "补课", "params": {}}, "rid-1", th, {"date": date(2026, 12, 20), "new_date": None})
    with lg() as led:
        assert led.own()[0]["day"] == "2026-12-20"


def test_cron_outbox_saved_before_entry_records_said():
    # Red if: the scheduled round tells the entry graph "pushed" after only putting the notice in the in-memory outbox → crash after recording convo-said, outbox not saved, Gmail thinks it was said → notice lost
    from contextlib import contextmanager
    from gideon.msgentry import ledger as L
    e, inner, saved = Env(), L.memory_ledger(), []

    @contextmanager
    def lg():
        with inner() as led:
            def mark(*a, **k):
                raise RuntimeError("crashed while recording")
            led.mark = mark
            yield led
    with pytest.raises(RuntimeError):
        W.run(threads=[thread()], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=lambda d, days=15: list(e.events),
              execute=e.execute, push=e.push, save=lambda: saved.append(len(e.st["outbox"])), write=True, ledger=lg)
    assert saved and saved[-1] == 1


def test_failed_write_still_retrying_not_counted_as_handled_day():
    # Red if: a failed calendar write (will retry, nobody told) counts as "handled by conversation calendar" → caldiff drops that day's confirm item although the calendar was not changed
    e = Env()
    e.exec_status = "failed"
    th = thread()
    W.process(th, e.st, CONF, TODAY, classify=e.classify, read_events=lambda d, days=15: list(e.events), execute=e.execute, write=True)
    assert e.st["threads"][th["key"]]["note"]["days"] == []


def test_confirmed_makeup_clashing_mia_schedule_is_held_not_written():
    # A make-up both sides agreed goes through the clash-check subgraph first; clashes with Mia's existing plans → not written, ask once (decided on the card), the same reason asked only once;
    # the card carries this write (same request_id; when Alex picks "add anyway" the card writes it, later re-judging is a replay).
    # Red if: written despite the clash / asked every round / the card's request_id differs from this service's (two events)
    e = Env({"items": [CONFIRMED]})
    seen = []

    def gate(new, today):
        seen.append(new)
        return {"verdict": "held", "ask": "cx-1", "clashes": [{"old_title": "After school"}]}
    W.run(threads=[thread(("them", T.OK))], st=e.st, conf=CONF, today=TODAY, classify=e.classify,
          read_events=lambda d, days=15: list(e.events), execute=e.execute, push=e.push, save=lambda: None, write=True, conflict=gate)
    assert e.calls == [] and "After school" in e.pushes[0][1] and "冲突卡" in e.pushes[0][1] and "私信" not in e.pushes[0][1]
    assert seen[0]["slots"] == [{"start": "2026-11-27T13:45:00", "end": "2026-11-27T14:15:00"}]
    assert seen[0]["ops"][0]["rid"].startswith("convo-new-") and seen[0]["ops"][0]["cap"] == "calendar.create_event"
    W.run(threads=[thread(("them", T.OK), ("them", "see you"))], st=e.st, conf=CONF, today=TODAY, classify=e.classify,
          read_events=lambda d, days=15: list(e.events), execute=e.execute, push=e.push, save=lambda: None, write=True, conflict=gate)
    assert e.calls == [] and len(e.pushes) == 1


def test_confirmed_makeup_cleared_by_conflict_check_is_written_with_same_rid():
    # Red if: no clash (or Alex chose add anyway) yet not written / request_id changed
    e = Env({"items": [CONFIRMED]})
    seen = []

    def gate(new, today):
        seen.append(new)
        return {"verdict": "clear"}
    W.run(threads=[thread(("them", T.OK))], st=e.st, conf=CONF, today=TODAY, classify=e.classify,
          read_events=lambda d, days=15: list(e.events), execute=e.execute, push=e.push, save=lambda: None, write=True, conflict=gate)
    assert [c[0] for c in e.calls] == ["calendar.create_event"] and e.calls[0][2] == seen[0]["ops"][0]["rid"]


def test_conflict_card_not_sent_is_retried_not_marked_asked():
    # Red if (dev-review round 1): clash found but the card was not sent (unsent) yet recorded as "asked" with its signature → nobody is ever asked about this item and it is never written
    e = Env({"items": [CONFIRMED]})
    th = thread(("them", T.OK))
    gate = lambda new, today: {"verdict": "held", "unsent": True, "clashes": [{"old_title": "After school"}]}
    complete = W.process(th, e.st, CONF, TODAY, classify=e.classify, read_events=lambda d, days=15: list(e.events),
                         execute=e.execute, write=True, conflict=gate)
    assert complete is False and e.calls == []
    items = (e.st["threads"].get(th["key"]) or {}).get("items") or {}
    assert not any(v.get("status") == "ask" for v in items.values())


def test_conflict_identity_has_no_retry_suffix():
    # Red (dev-review round 3): clash identity uses the write rid with -r<n> → after a failed write and retry the same class gets another clash card
    seen = []
    p = {"cap": "calendar.create_event", "rid": "convo-new-abc", "line": "x",
         "params": {"title": "补课", "date": "2026-11-27", "start": "13:45", "duration_min": 30}}
    W._clash(p, "convo-new-abc-r2", {"contact": {"label": "老师"}}, lambda new, today: seen.append(new) or {"verdict": "clear"}, TODAY)
    assert seen[0]["key"] == "convo-new-abc" and seen[0]["ops"][0]["rid"] == "convo-new-abc-r2"
