# -*- coding: utf-8 -*-
"""Every conditional edge of the two conversation-calendar graphs (convo-cal / convo-thread), plus regression locks for four leftover items fixed during the migration
(notification responsibility in one place, three fixes, the moved original occurrence, Klasso recognising the other party by id).
Model / executor / calendar / push / IMAP are all injected fakes (network sealed)."""
from __future__ import annotations

import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from gideon.adapters import flowgraph as FG
from gideon.msgentry import flow as MF
from gideon.msgentry import ledger as L
from services.convo_cal import flow as F
from services.convo_cal import test_core as T
from services.convo_cal import test_watch as TW
from services.convo_cal import watch as W

TODAY = T.TODAY
CONF = TW.CONF
CANCEL, PENDING, CONFIRMED = TW.CANCEL, TW.PENDING, TW.CONFIRMED
DOC = ROOT / "docs" / "design" / "convo-cal-flow.md"


def reader(events):
    """Given by date range like calendar.events."""
    return lambda d, days=15: [e for e in events if d <= date.fromisoformat(e["start"][:10]) < d + timedelta(days=days)]


# ---------------------------------------------------------------- graph convo-cal: conditional edges

def walk(items, *, events=None, read=None, status="succeeded", write=True, judge=None, conflict=None, items_st=None,
         extra=(("them", T.OK),), classify=None):
    """Run the convo-cal graph once → (graph object, nodes walked, this thread's state)."""
    events = [T.PIANO_1205, T.PIANO_1128] if events is None else events
    th = TW.thread(*extra)
    st = {"threads": {}, "outbox": []}
    if items_st:
        st["threads"][th["key"]] = {"sig": "", "items": dict(items_st)}
    deps = F.Deps(classify=classify or (lambda _p: {"items": items}), read_events=read or reader(events),
                  execute=lambda cap, params, rid: (status, {"uid": "gideon-new-1"}, "msg"), write=write, judge=judge,
                  conflict=conflict)
    app = F.ItemFlow(th, st, CONF, TODAY, deps).build()
    _final, path = FG.trace(app, {"go": ""})
    return app, path, st["threads"][th["key"]]


def key_of(raw):
    return W.K.item_key(W.K.parse_items({"items": [raw]})[0])


def test_every_conditional_edge_of_convo_cal():
    # Red if: any branch never walked (drop a scenario) / routing changes its destination
    paths = []

    def go(items, **kw):
        app, path, rec = walk(items, **kw)
        paths.append(path)
        return path, rec

    go(None, classify=lambda _p: None)                                                       # classification failed
    past = {**CANCEL, "date": "2026-11-01"}
    gone = {**CANCEL, "status": "withdrawn", "date": "2026-12-19"}
    path, _ = go([past, PENDING, gone, CANCEL], items_st={key_of(CANCEL): {"status": "succeeded"}})
    assert [n for n in path if n in ("past", "hold", "doubt", "gate")] == ["past", "hold", "doubt"]
    assert "gate" not in go([CANCEL], items_st={key_of(CANCEL): {"status": "unknown"}})[0]
    skipped = {**CANCEL, "kind": "new", "date": "2026-12-12", "new_date": "2026-12-12", "new_start": "10:00"}
    assert go([skipped])[0][-3:] == ["gate", "pick", "record"]                               # not this service's
    assert "ask" in go([{**CANCEL, "quote": "made up words"}])[0]                            # fails the code gate
    assert "read_far" not in go([CANCEL], read=lambda d, days=15: None)[0]                   # narrow read failed
    assert "make_plan" not in go([CANCEL], read=lambda d, days=15: None if days > 15 else [T.PIANO_1205])[0]   # wide read failed
    assert "done_ok" in go([CANCEL])[0]
    assert "unknown" in go([CANCEL], status="unknown")[0]
    assert "give_up" not in go([CANCEL], status="failed")[0]
    two = {key_of(CANCEL): {"status": "failed", "tries": 2}}
    assert "give_up" in go([CANCEL], status="failed", items_st=two)[0]
    assert "done_ok" not in go([CANCEL], write=False)[0]                                     # dry-run
    other = {**T.PIANO_1205, "uid": "OTHER", "start": "2026-12-05T10:00:00-07:00", "recurrence_id": "2026-12-05 17:00:00+00:00"}
    assert "ask" in go([CANCEL], events=[T.PIANO_1205, other])[0]                            # plan says ask
    mine = {"k": {"status": "succeeded", "op": "cancel", "who": "piano-jamie"}}
    ours = {"cancel|2026-12-05|17:15|earlier||": mine["k"]}                                  # the same cancellation recorded under another key
    assert "already" in go([{**CANCEL, "orig_start": "17:15"}], events=[T.PIANO_1128], items_st=ours)[0]

    # Newly agreed lesson: replacement judging → create / already / ask / replace / model silent
    assert "clash" in go([CONFIRMED], conflict=lambda new, today: {"verdict": "clear"})[0]
    for verdict in ({"verdict": "held", "ask": "cx-1"}, {"verdict": "unreadable"}):
        assert "write" not in go([CONFIRMED], conflict=lambda new, today, v=verdict: v)[0]
    at_new = {"summary": "Mia 钢琴课(Jamie)", "start": "2026-11-27T13:45:00-07:00", "end": "2026-11-27T14:15:00-07:00", "uid": "M"}
    earlier = {**at_new, "start": "2026-11-27T12:00:00-07:00", "end": "2026-11-27T12:30:00-07:00"}
    assert "already" in go([CONFIRMED], events=[at_new])[0]
    assert "ask" in go([CONFIRMED], events=[earlier])[0]                                     # no judging model connected
    assert "done_ok" in go([CONFIRMED], events=[earlier], judge=lambda _p: {"action": "replace", "pick": 1})[0]
    assert "make_plan" not in go([CONFIRMED], events=[earlier], judge=lambda _p: None)[0]    # judge again next round
    assert "match_old" not in go([{**CONFIRMED, "replaces": "2026-11-20 13:45"}], events=[earlier])[0]

    assert FG.missing_edges(app_of_items(), paths) == []


def app_of_items():
    return walk([])[0]


# ---------------------------------------------------------------- graph convo-thread: conditional edges

def job(tmp_st, **kw):
    th = TW.thread()
    base = dict(th=th, st=tmp_st, sig="v2:x", stale=lambda rec: True,
                judge_items=lambda: tmp_st["threads"].setdefault(th["key"], {"items": {}, "note": {}}) is not None,
                note_part=lambda th, note: {"done": list(note.get("done") or []), "asks": [], "category": "gmail.course"},
                ledger=L.memory_ledger())
    return F.ThreadJob(**{**base, **kw})


def test_every_conditional_edge_of_convo_thread():
    # Red if: any branch never walked / signature recorded although unfinished / judged while the round should wait for the monitor
    paths = []

    def go(**kw):
        st = {"threads": {"gmail:1000000000000000001": {"sig": "", "items": {}, "note": kw.pop("note", {})}}}
        j = job(st, **kw)
        app = F.ThreadFlow(j).build()
        final, path = FG.trace(app, {"go": ""})
        paths.append(path)
        return app, path, st["threads"]["gmail:1000000000000000001"], j, final

    assert go(wait=lambda: "Gmail 监看")[1] == ["admit"]
    app, path, rec, _j, _ = go()
    assert path == ["admit", "judge", "sign", "collect", "notify"] and rec["sig"] == "v2:x"
    assert go(stale=lambda rec: False)[1] == ["admit", "collect"]                             # unchanged, nothing to say: end quietly
    _, path, rec, j, _ = go(judge_items=lambda: False)
    assert path == ["admit", "judge", "collect", "notify"] and rec["sig"] == "" and j.incomplete
    _, path, rec, j, final = go(judge_items=lambda: False, entry_by="gmail-watch")
    assert path == ["admit", "judge", "give_back"] and final.get("out") is None and rec["sig"] == ""
    _, path, _rec, _j, final = go(entry_by="gmail-watch", part_name="convo@gmail-watch", note={"done": ["x"]})
    assert path[-1] == "hand" and final["out"]["handoffs"]
    assert FG.missing_edges(app, paths) == []


def test_flowgraph_blocks_match_docs():
    # Red if: graph changed but manual not
    assert FG.doc_problem(app_of_items(), DOC, F.FLOW) is None
    assert FG.doc_problem(F.ThreadFlow(job({"threads": {}})).build(), DOC, F.THREAD_FLOW) is None


# ---------------------------------------------------------------- notification responsibility for branch results lives in one place

class Mail(TW.FakeImapById):
    def logout(self):
        return "BYE", [b""]


class Home:
    """Gmail monitor (through the real entry graph) + convo-cal scheduled round, sharing the processing record and state file."""

    def __init__(self, tmp_path):
        self.path = tmp_path / "state.json"
        self.lg = L.memory_ledger()
        self.gmail, self.cron_pushes, self.calls = [], [], []
        self.gmail_ok = True

    def gmail_round(self, mid="101", rid="g1"):
        def branch(_item):
            return W.mail_branch({"message_id": "<101@x>", "from_addr": "teacher.jamie@example.org"}, conf=CONF, today=TODAY,
                                 write=True, connect=Mail, classify=lambda _p: {"items": [CANCEL]},
                                 read_events=reader([T.PIANO_1205, T.PIANO_1128]), ledger=self.lg, path=self.path,
                                 execute=lambda cap, params, rid: self.calls.append(cap) or ("succeeded", {}, ""))

        def push(title, body):
            if self.gmail_ok:
                self.gmail.append(body)
            return self.gmail_ok
        item = {"source": "gmail-watch", "keys": [f"gmail.msg:<{mid}@x>"], "msg_keys": [f"gmail.msg:<{mid}@x>"], "rid": rid}
        return MF.run(item, base={"title": "老师来信", "text": "摘要"}, convo_fn=branch, push=push, ledger=self.lg)

    def cron(self, after_s, threads=()):
        st = W.load_state(self.path)

        def push(title, body, cat, rid, mail=None):
            self.cron_pushes.append(body)
            return "succeeded"
        W.run(threads=list(threads), st=st, conf=CONF, today=TODAY, classify=lambda _p: None, read_events=reader([]),
              execute=None, push=push, save=lambda: W.save_state(self.path, st), write=True, ledger=self.lg,
              now_ts=time.time() + after_s)
        return st


def test_undelivered_branch_result_is_said_by_cron_after_the_mail_is_gone(tmp_path):
    # Window one. Red if: the branch cleared the note, the merged notice never got pushed and the original mail was deleted → the calendar changed with nobody told
    h = Home(tmp_path)
    h.gmail_ok = False
    assert h.gmail_round()["result"] == "partial" and h.calls == ["calendar.cancel_occurrence"]
    h.cron(600)
    assert h.cron_pushes == []                                # still waiting for the Gmail path to retry
    st = h.cron(W.GMAIL_WAIT_MIN * 60 + 60)
    assert len(h.cron_pushes) == 1 and "取消" in h.cron_pushes[0]
    assert st["threads"]["gmail:777"]["handed"] == []
    h.cron(W.GMAIL_WAIT_MIN * 60 + 700)
    h.gmail_ok = True
    h.gmail_round()                                           # the mail is actually still there: the composed message is re-pushed as is (may repeat once), digest ⛔ lost
    assert len(h.cron_pushes) == 1 and len(h.gmail) == 1 and "摘要" in h.gmail[0]


def test_crash_between_ledger_and_note_says_it_once(tmp_path, monkeypatch):
    # Window two. Red if: crash after the result entered the processing record but before the note cleared → the scheduled round says the leftover note again (two messages)
    h = Home(tmp_path)
    real = L.Ledger.put_part
    boom = [True]

    def put_part(self, mid, name, part):
        real(self, mid, name, part)
        if name.startswith("convo@") and boom and boom.pop():
            raise RuntimeError("crashed after entering the ledger")
    monkeypatch.setattr(L.Ledger, "put_part", put_part)
    with pytest.raises(RuntimeError):
        h.gmail_round()
    h.cron(600)
    assert h.cron_pushes == []
    assert h.gmail_round()["result"] == "pushed" and len(h.gmail) == 1 and "取消" in h.gmail[0]
    st = h.cron(W.GMAIL_WAIT_MIN * 60 + 60)
    assert h.cron_pushes == [] and st["threads"]["gmail:777"]["handed"] == []


def test_crash_after_ledger_then_cron_takes_over_says_it_once(tmp_path, monkeypatch):
    # Window two. Red if: crash before the note cleared / handed persisted while entering the record → scheduled round and Gmail path each say it
    h = Home(tmp_path)
    real = L.Ledger.put_part
    boom = [True]

    def put_part(self, mid, name, part):
        real(self, mid, name, part)
        if name.startswith("convo@") and boom and boom.pop():
            raise RuntimeError("crashed after entering the ledger")
    monkeypatch.setattr(L.Ledger, "put_part", put_part)
    with pytest.raises(RuntimeError):
        h.gmail_round()
    th = W.thread_for_message(Mail(), "<101@x>", "teacher.jamie@example.org", CONF)
    st = h.cron(W.GMAIL_WAIT_MIN * 60 + 60, [th])
    st = h.cron(W.GMAIL_WAIT_MIN * 60 + 700, [th])
    assert len(h.cron_pushes) == 1 and "取消" in h.cron_pushes[0] and st["threads"]["gmail:777"]["handed"] == []
    h.gmail_round()
    assert "取消" not in "".join(h.gmail)


def test_delivered_result_is_not_said_again_by_the_next_branch_call(tmp_path):
    # Red if: the last one was pushed, the scheduled round has not settled it, and the next message of the same thread entering the branch merges it in again
    h = Home(tmp_path)
    assert h.gmail_round()["result"] == "pushed" and "取消" in h.gmail[0]
    h.gmail_round("102", "g2")                                # another mail right after in the same thread (signature unchanged, nothing new)
    assert len(h.gmail) == 2 and "取消" not in h.gmail[1]
    st = h.cron(600)
    assert h.cron_pushes == [] and st["threads"]["gmail:777"]["handed"] == []


def test_undelivered_result_is_merged_into_next_hand_off():
    # Red if: an undelivered one is overwritten by the next branch result (first change lost)
    th, rec = TW.thread(), {}
    F.hand_off(rec, th, {"done": ["第一处"], "asks": [], "days": ["2026-12-05"], "pend": []}, by="gmail-watch", now_ts=100.0)
    part = F.hand_off(rec, th, {"done": ["第二处"], "asks": [], "days": [], "pend": []}, by="gmail-watch", now_ts=900.0)
    assert part["done"] == ["第一处", "第二处"] and part["days"] == []          # re-judged: days follow this round (withdrawn ones ⛔ still held)
    assert len(rec["handed"]) == 1 and rec["handed"][0]["at"] == 100.0 and part["handoffs"] == [rec["handed"][0]["id"]]


# ---------------------------------------------------------------- bl-befc098d

def test_move_with_another_candidate_not_at_new_time_asks():
    # ① Red if: another lesson that day matches original date and keywords, and it is silently recorded "already" only because one is at the new time (nobody says it is unclear which to change)
    it = T.item(kind="move", basis="agreed", proposal_msg=1, final_msg=2, date="2026-12-05", new_date="2026-12-05",
                new_start="14:15", new_end="14:45")
    there = {**T.PIANO_1205, "start": "2026-12-05T14:15:00-07:00", "end": "2026-12-05T14:45:00-07:00"}
    other = {**T.PIANO_1205, "uid": "OTHER", "recurrence_id": "2026-12-05 17:00:00+00:00"}
    p = W.K.plan(it, T.CONTACT, [there, other], {})
    assert p["op"] == "ask" and "不止一个" in p["reason"]


def test_same_length_edit_rejudges_and_old_signatures_are_not_replayed():
    # ② Red if: a Klasso equal-length edit leaves the signature unchanged (missed withdrawal / reschedule); or after the signature change all old pre-deploy threads are re-judged
    th = TW.thread()
    e = TW.Env()
    e.run(th)
    e.st["threads"][th["key"]]["sig"] = W._sig_v1(th)         # old-style signature left from before the deploy
    assert e.run(th) == 0 and len(e.prompts) == 1
    assert e.st["threads"][th["key"]]["sig"] == W.thread_sig(th)
    th["msgs"][1]["text"] = th["msgs"][1]["text"].replace("1:45-2:15", "2:45-3:15")
    e.run(th)
    assert len(e.prompts) == 2


@pytest.mark.parametrize("bad", [{"items": {"kind": "cancel"}}, {"items": "none"}, {"items": ["cancel"]}, {"changes": []}])
def test_items_not_a_list_is_a_failed_judgement(bad):
    # ③ Red if: model items that are not an entry array are taken as "no change", the thread recorded done, the schedule change silently missed
    e = TW.Env(bad)
    assert e.run(TW.thread()) == 1 and e.calls == [] and e.pushes == []
    assert not e.st["threads"][TW.thread()["key"]].get("sig")
    e.answer = {"items": [CANCEL]}
    assert e.run(TW.thread()) == 0 and len(e.calls) == 1


# ---------------------------------------------------------------- the original occurrence moved before today / out of readable range

MOVED_PAST = {**T.PIANO_1205, "start": "2026-11-03T17:15:00-07:00", "end": "2026-11-03T17:45:00-07:00"}   # recurrence_id is still 12-05
SAME_DAY = {**T.PIANO_1205, "uid": "OTHER", "start": "2026-12-05T10:00:00-07:00", "end": "2026-12-05T10:30:00-07:00",
            "recurrence_id": "2026-12-05 17:00:00+00:00"}


def cancel_round(events, st=None, thread=None):
    e = TW.Env()
    if st is not None:
        e.st = st
    W.run(threads=[thread or TW.thread()], st=e.st, conf=CONF, today=TODAY, classify=e.classify, read_events=reader(events),
          execute=e.execute, push=e.push, save=lambda: None, write=True)
    return e


def test_moved_to_the_past_does_not_cancel_the_other_lesson_that_day():
    # Red if: no backward read → only another lesson that day is seen and deleted as the only target
    e = cancel_round([MOVED_PAST, SAME_DAY])
    assert e.calls == [] and "不止一个" in e.pushes[0][1]


def test_moved_to_the_past_alone_is_asked_not_already():
    # Red if: wrongly recorded already (nobody knows); or the record of the lesson already held is deleted
    e = cancel_round([MOVED_PAST, T.PIANO_1128])
    assert e.calls == [] and "早先挪到了" in e.pushes[0][1]
    assert [v["status"] for v in e.st["threads"]["gmail:1000000000000000001"]["items"].values()] == ["ask"]


def test_occurrence_not_found_anywhere_is_asked_unless_we_cancelled_it():
    # Red if: moved out of readable range is recorded "already"; or Gmail cancelled and Klasso repeating it asks once more
    e = cancel_round([T.PIANO_1128])
    assert e.calls == [] and "没找到" in e.pushes[0][1]
    done = cancel_round([T.PIANO_1205, T.PIANO_1128])
    assert [c[0] for c in done.calls] == ["calendar.cancel_occurrence"]
    second = {**TW.thread(), "key": "klasso:conv.A"}
    again = cancel_round([T.PIANO_1128], st=done.st, thread=second)
    assert again.calls == [] and again.pushes == []


# ---------------------------------------------------------------- the other party is recognised by stable identity only

def test_renamed_account_with_teacher_name_cannot_change_calendar(tmp_path):
    # Red if: an unregistered account renamed to include the teacher's name is taken as the other party announcing → lesson deleted from the family calendar
    contact = {**CONF["contact"][0], "klasso_names": ["Ms. Lee"], "klasso_ids": ["person.lee"]}
    conf = {**CONF, "contact": [contact]}
    W.spool_klasso("conv.F", [{"id": "msg.1", "sender": "Ms. Lee", "sender_id": "person.impostor", "created": "2026-11-10T20:00:00",
                               "text": T.MEL}], d=tmp_path)
    th = W.klasso_threads(conf, d=tmp_path)[0]
    assert th["msgs"][0]["side"] == "?"
    e = TW.Env({"items": [CANCEL]})
    e.run(th)
    assert e.calls == []
    W.spool_klasso("conv.T", [{"id": "msg.2", "sender": "Teacher L.", "sender_id": "person.lee", "created": "2026-11-10T20:00:00",
                               "text": T.MEL}], d=tmp_path)
    real = next(t for t in W.klasso_threads(conf, d=tmp_path) if t["key"] == "klasso:conv.T")
    assert real["msgs"][0]["side"] == "them" and real["contact"]["key"] == "piano-jamie"   # a teacher who changed display name is still recognised


# ---------------------------------------------------------------- migration review: write safety and handoff ids

def test_running_receipt_is_never_rewritten_with_a_new_request_id():
    # Red if: the executor still reading back (running) is treated as a failed write and -rN creates another lesson next round
    e = TW.Env()
    e.exec_status = "running"
    e.run(TW.thread())
    e.run(TW.thread(("them", T.OK)))
    assert len(e.calls) == 1 and "没确认结果" in e.pushes[0][1]


@pytest.mark.parametrize("before", [{"status": "unknown", "asked": True}, {"status": "failed", "tries": F.MAX_TRIES, "asked": True}])
def test_pending_does_not_reopen_unknown_or_given_up_items(before):
    # Red if: items with unknown outcome / at the retry cap are overwritten by "still waiting", then judged confirmed again and written once more
    st = {"threads": {}, "outbox": []}
    key = TW.thread()["key"]
    st["threads"][key] = {"sig": "", "items": {key_of(CANCEL): dict(before)}}
    e = TW.Env({"items": [{**CANCEL, "status": "pending"}]})
    e.st = st
    e.run(TW.thread())
    e.answer = {"items": [CANCEL]}
    e.run(TW.thread(("them", T.OK)))
    assert e.calls == []


def test_move_of_a_lesson_already_moved_to_the_past_is_asked():
    # Red if: after reading backwards, the lesson already held is moved again (history lost)
    it = T.item(kind="move", basis="agreed", proposal_msg=1, final_msg=2, date="2026-12-05", new_date="2026-12-12",
                new_start="14:15", new_end="14:45")
    p = W.K.plan(it, T.CONTACT, [MOVED_PAST], {})
    assert p["op"] == "move"
    assert F.checked_plan(p, it, T.CONTACT, [MOVED_PAST], {"threads": {}}, TODAY)["op"] == "ask"


def test_cancelling_another_slot_that_day_does_not_explain_a_missing_one():
    # Red if: a lesson cancelled at another time the same day makes this not-found one silently "already"
    st = {"threads": {"x": {"items": {"cancel|2026-12-05|10:00|||": {"status": "succeeded", "who": "piano-jamie"}}}}}
    assert F.we_cancelled(st, date(2026, 12, 5), "piano-jamie", "10:00", "klasso:a")
    assert not F.we_cancelled(st, date(2026, 12, 5), "piano-jamie", "17:15", "klasso:a")
    legacy = {"threads": {"x": {"items": {"cancel|2026-12-05||||": {"status": "succeeded"}}}}}
    assert F.we_cancelled(legacy, date(2026, 12, 5), "piano-jamie", "", "x")
    assert not F.we_cancelled(legacy, date(2026, 12, 5), "piano-jamie", "", "klasso:a")   # old record, unknown whose


def test_half_judged_thread_is_judged_again_even_if_nothing_else_changed():
    # Red if: the retry item is written this round, another item fails to read the calendar, signature unchanged → next round skipped as stale and that item is never judged
    e, th = TW.Env(), TW.thread(("them", T.OK))
    e.st["threads"][th["key"]] = {"sig": W.thread_sig(th), "items": {key_of(CANCEL): {"status": "failed", "tries": 1}}}

    def read(d, days=15):
        return None if d == date(2026, 11, 20) else reader(e.events)(d, days)   # the make-up item cannot be read
    assert W.run(threads=[th], st=e.st, conf=CONF, today=TODAY, classify=lambda _p: {"items": [CANCEL, CONFIRMED]},
                 read_events=read, execute=e.execute, push=e.push, save=lambda: None, write=True) == 1
    assert [c[0] for c in e.calls] == ["calendar.cancel_occurrence"] and not e.st["threads"][th["key"]]["sig"]


def test_same_words_after_delivery_get_a_new_handoff_id():
    # Red if: the same words reuse the old handoff id and the old delivery record lets the scheduled round settle this undelivered one
    th, rec = TW.thread(), {}
    part = {"done": [], "asks": ["同一句"], "days": [], "pend": []}
    first = F.hand_off(rec, th, dict(part), by="gmail-watch", now_ts=100.0)["handoffs"]
    retry = F.hand_off(rec, th, dict(part), by="gmail-watch", now_ts=200.0)["handoffs"]
    rec["handed"] = []
    later = F.hand_off(rec, th, dict(part), by="gmail-watch", now_ts=900.0)["handoffs"]
    assert retry == first and later != first


def test_only_the_handoffs_inside_the_sent_text_count_as_delivered():
    # Red if: the retry pushes the old body but records delivery for the new draft, so the new change is never told
    lg = L.memory_ledger()
    item = {"source": "gmail-watch", "keys": ["gmail.msg:<101@x>"], "msg_keys": ["gmail.msg:<101@x>"], "rid": "g1"}
    with lg() as x:
        mid = x.matter(item["keys"], source="gmail-watch")
        x.put_part(mid, MF.part_name("msg", "gmail-watch", "g1"), {"title": "旧", "body": "旧正文", "rid": "g1", "handoffs": ["h1"]})
        x.put_part(mid, MF.part_name("convo", "gmail-watch"), {"done": ["新改动"], "asks": [], "handoffs": ["h2"]})
    sent = []
    MF.run(item, base={"title": "t", "text": "x"}, convo_fn=None, push=lambda t, b: sent.append(b) or True, ledger=lg)
    with lg() as x:
        assert sent == ["旧正文"] and x.status(L.HANDOFF_PREFIX + "h1") and not x.status(L.HANDOFF_PREFIX + "h2")


def test_taking_over_keeps_the_composed_message_of_the_source():
    # Red if: deleting the composed draft too → the source changes the body under the same request_id, the executor rejects, and even the mail digest cannot go out
    lg = L.memory_ledger()
    with lg() as x:
        mid = x.matter(["gmail.msg:<101@x>"], source="gmail-watch")
        x.put_part(mid, "convo@gmail-watch", {"done": ["a"]})
        x.put_part(mid, "msg@gmail-watch#g1", {"title": "t", "body": "b", "rid": "g1"})
        x.drop_drafts(mid, "gmail-watch")
        assert x.part(mid, "convo@gmail-watch") is None and x.part(mid, "msg@gmail-watch#g1")["body"] == "b"


def test_second_registered_teacher_cannot_confirm_on_the_first_teachers_calendar():
    # Red if: with two registered teachers in one conversation, the second's confirmed cancellation edits the calendar by the first's keywords
    conf = {**CONF, "contact": [{**T.CONTACT, "klasso_ids": ["person.a"]},
                                {"key": "b", "label": "B", "keywords": ["游泳"], "klasso_ids": ["person.b"]}]}
    msgs = [{"id": "1", "sender": "A", "sender_id": "person.a", "text": "hi", "created": "2026-11-09T10:00:00Z"},
            {"id": "2", "sender": "B", "sender_id": "person.b", "text": "cancel", "created": "2026-11-09T11:00:00Z"}]
    th = W.klasso_thread({"cid": "c", "msgs": msgs}, conf)
    assert th["contact"]["key"] == "piano-jamie" and [m["side"] for m in th["msgs"]] == ["them", "?"]


def test_only_flag_takes_over_that_thread_only():
    # Red if: a replay with --only for one thread also sends other threads' handoffs
    old = {"by": "gmail-watch", "at": 0.0, "keys": ["gmail.thread:1"], "msg_keys": [], "id": "h",
           "part": {"done": ["改了"], "asks": [], "pend": [], "category": "gmail.course", "label": "x", "source": "s"}}
    st = {"threads": {"gmail:1": {"handed": [dict(old)]}, "gmail:2": {"handed": [{**old, "keys": ["gmail.thread:2"]}]}}, "outbox": []}
    pushed = []
    W.run(threads=[], st=st, conf=CONF, today=TODAY, classify=None, read_events=None, execute=None,
          push=lambda *a, **k: pushed.append(a) or "succeeded", save=lambda: None, write=True, only="gmail:1")
    assert len(pushed) == 1 and st["threads"]["gmail:1"]["handed"] == [] and len(st["threads"]["gmail:2"]["handed"]) == 1


def test_cancellation_without_a_time_does_not_explain_a_timed_one():
    # Red if: an old cancellation without a time acts as a wildcard and silently records another lesson that day (clear time, not found now) as "cancelled"
    st = {"threads": {"x": {"items": {"cancel|2026-12-05||||": {"status": "succeeded", "who": "piano-jamie"}}}}}
    assert not F.we_cancelled(st, date(2026, 12, 5), "piano-jamie", "10:00", "x")


def test_judge_answer_resets_the_no_answer_count_even_if_the_item_waits():
    # Red if: judged, but the conflict check temporarily unavailable keeps the old "no answer" count, so one next miss reports three in a row
    raw = {**CONFIRMED}
    _a, _p, rec = walk([raw], items_st={key_of(raw): {"status": "judge-retry", "judge_tries": 2}},
                       judge=lambda _p: {"action": "new"}, conflict=lambda new, today: {"verdict": "unreadable"})
    assert "judge_tries" not in rec["items"][key_of(raw)]


def test_merged_hand_off_uses_this_rounds_pending_list():
    # Red if: the last "still waiting" overrides what this round decided, the same notice saying both written and waiting
    th, rec = TW.thread(), {}
    F.hand_off(rec, th, {"done": [], "asks": ["问"], "days": [], "pend": ["补课"]}, by="gmail-watch", now_ts=1.0, judged=True)
    kept = F.hand_off(rec, th, {"done": [], "asks": [], "days": [], "pend": []}, by="gmail-watch", now_ts=2.0, judged=False)
    assert kept["pend"] == ["补课"]                            # not re-judged this round: carried over
    part = F.hand_off(rec, th, {"done": ["补课已加"], "asks": [], "days": [], "pend": []}, by="gmail-watch", now_ts=3.0, judged=True)
    assert part["pend"] == []


def test_merged_hand_off_keeps_previous_days_only_when_not_rejudged():
    # Red if: a withdrawn item still holds its day in the old handoff and the Gmail path therefore creates no new event that day
    th, rec = TW.thread(), {}
    F.hand_off(rec, th, {"done": ["改了"], "asks": [], "days": ["2026-12-05"], "pend": []}, by="gmail-watch", now_ts=1.0)
    kept = F.hand_off(rec, th, {"done": [], "asks": [], "days": [], "pend": []}, by="gmail-watch", now_ts=2.0, judged=False)
    assert kept["days"] == ["2026-12-05"]
    new = F.hand_off(rec, th, {"done": [], "asks": ["撤了"], "days": ["2026-12-12"], "pend": []}, by="gmail-watch", now_ts=3.0)
    assert new["days"] == ["2026-12-12"] and new["done"] == ["改了"]


def test_person_id_registered_to_two_contacts_is_not_trusted():
    # Red if: two parties under the same id in config and the first by order edits the calendar
    conf = {**CONF, "contact": [{**T.CONTACT, "klasso_ids": ["person.a"]},
                                {"key": "b", "label": "B", "keywords": ["游泳"], "klasso_ids": ["person.a"]}]}
    th = W.klasso_thread({"cid": "c", "msgs": [{"id": "1", "sender": "A", "sender_id": "person.a", "text": "cancel",
                                                "created": "2026-11-09T10:00:00Z"}]}, conf)
    assert th["msgs"][0]["side"] == "?" and th["contact"]["keywords"] == []
