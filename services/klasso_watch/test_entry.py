# -*- coding: utf-8 -*-
"""klasso-watch pushes go through the unified family-message entry graph (manual: docs/design/msg-entry.md, "Klasso conversations").

A teacher announces a lesson change in a Klasso conversation: klasso-watch used to push a digest and convo-cal's scheduled round then changed the calendar from the same thread and pushed again (two messages, same thing).
Now klasso-watch runs the conversation-calendar branch (`convo_cal.watch.klasso_branch`) in the same round and appends the changes to the digest as one message;
the scheduled round sees it handled (processing record `klasso.msg:<id>`, signature unchanged) and says nothing.
Model / calendar / executor / push / fetch are all fake, no network. Red conditions are in each test's comments."""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
from gideon.msgentry import ledger as L
from services.convo_cal import test_core as T
from services.convo_cal import watch as CV
from services.klasso_watch import watch as SW
from services.klasso_watch.test_api import CID, api_msgs, gmsg

TODAY = date(2026, 11, 10)
NOW = datetime(2026, 11, 10, 20, 30, tzinfo=timezone.utc)                      # local 11-10 12:30; teacher message sent 20:00 UTC
SENT = datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc).timestamp()
CONTACT = {**T.CONTACT, "klasso_names": ["Ms. Teacher"], "klasso_ids": ["person.teacher-0001"], "notify": "school"}
CONF = {"window_days": 400, "contact": [CONTACT], "klasso": {"self_names": ["Alex"], "self_ids": ["person.us-alex"], "notify": "school"}}
OLD = gmsg("msg.OLD", "Thanks for coming to the recital last week, everyone did great.", "2026-11-03T20:00:00.100")
NEW = gmsg("msg.NEW", T.MEL, "2026-11-10T20:00:00.100")                        # teacher announces the 12-05 afternoon lesson change (same text as the convo_cal test)
CANCEL = {"kind": "cancel", "status": "confirmed", "basis": "announced", "proposal_msg": None, "final_msg": 2, "date": "2026-12-05",
          "quote": "I will need to reschedule all afternoon lessons starting at 1:00 PM", "summary_zh": "12 月 5 日钢琴课取消"}
SUMMARY = {"title": "12 月 5 日钢琴课改期", "summary": "Ms. Teacher:12 月 5 日下午要主持音乐会,当天下午的钢琴课改期,给了补课时间选项",
           "todo": ["12 月 5 日钢琴课取消,记得调整日程", "带水壶"], "calendar": "12 月 5 日钢琴课取消"}


class Home:
    """A fake family world: Klasso (API-read conversations), klasso-watch state, convo-cal spool / state, family calendar, executor, model, push, shared processing record."""

    def __init__(self, tmp_path, *, branch=True):
        self.ss_state = tmp_path / "klasso" / "seen.json"
        self.spool = tmp_path / "convo" / "klasso"
        self.cv_path = tmp_path / "convo" / "state.json"
        self.spool.mkdir(parents=True)
        self.lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=NOW.timestamp())
        self.events = [T.PIANO_1205, T.PIANO_1128]
        self.pushes, self.cv_pushes, self.execs, self.prompts, self.branch_calls = [], [], [], [], []
        self.answer = {"items": [CANCEL]}
        self.push_status = "succeeded"
        self.branch_fail = 0
        self.branch = branch

    # ---- fake externals
    def classify(self, prompt):
        self.prompts.append(prompt)
        return self.answer

    def execute(self, cap, params, rid):
        self.execs.append((cap, params, rid))
        if cap == "calendar.cancel_occurrence":
            self.events = [e for e in self.events if e["start"] != params["occurrence"]]
        return "succeeded", {}, "ok"

    def summarize(self, items, today, images=()):
        return dict(SUMMARY)

    def push(self, t, b, rid, images=()):
        self.pushes.append((t, b))
        return self.push_status

    def cv_push(self, title, body, cat, rid, mail=None):
        self.cv_pushes.append((title, body))
        return "succeeded"

    def convo_branch(self, cid):
        self.branch_calls.append(cid)
        if self.branch_fail > 0:
            self.branch_fail -= 1
            return None
        return CV.klasso_branch(cid, conf=CONF, today=TODAY, write=True, classify=self.classify,
                                read_events=lambda d, days=15: list(self.events), execute=self.execute, ledger=self.lg,
                                path=self.cv_path, spool=self.spool, lock_timeout_s=0)

    # ---- the two scheduled jobs
    def klasso(self, msgs, sig, now=NOW):
        conv = {"sig": sig, "id": CID, "full": "x", "images": [], "api": api_msgs(msgs) if msgs is not None else None}
        d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": [conv], "conv_sigs": [sig], "feed_images": []}
        return SW.run(fetch=lambda known: d, summarize=self.summarize, push=self.push, state_path=self.ss_state, today=TODAY,
                      sleep=lambda s: None, download=lambda urls, dest: ([], []), alert_push=lambda t, b, r: "succeeded",
                      now=lambda: now, convo_spool=lambda cid, ms: CV.spool_klasso(cid, ms, d=self.spool), ledger=self.lg,
                      convo_branch=self.convo_branch if self.branch else None)

    def convo_cron(self, now_ts=NOW.timestamp()):
        st = CV.load_state(self.cv_path)
        return CV.run(threads=CV.klasso_threads(CONF, d=self.spool), st=st, conf=CONF, today=TODAY, classify=self.classify,
                      read_events=lambda d, days=15: list(self.events), execute=self.execute, push=self.cv_push,
                      save=lambda: CV.save_state(self.cv_path, st), write=True, ledger=self.lg, now_ts=now_ts)

    def baseline(self):
        self.klasso(None, "A")                               # first round builds the baseline
        self.klasso([OLD], "B")                               # first API read: old messages silently marked seen (also handed to convo-cal)
        assert self.pushes == []


def test_replay_teacher_changes_lesson_in_klasso_one_push(tmp_path):
    # A teacher announces the 12-05 afternoon lesson change in Klasso: calendar change + message digest merged into 1 message; the scheduled round says nothing.
    # Red if: the klasso-watch push skips the entry graph / carries no calendar branch (digest + another push from the scheduled round = 2 messages);
    #         after merging, "todo" still lists the 12-05 change, or "add to calendar" still suggests 12-05 (same thing said twice)
    h = Home(tmp_path)
    h.baseline()
    h.answer = {"items": []}
    h.convo_cron(SENT - 60)                                   # scheduled round before the message: old messages judged, nothing to say
    h.answer = {"items": [CANCEL]}
    h.prompts.clear()
    assert h.klasso([OLD, NEW], "C") == 0
    assert h.convo_cron(NOW.timestamp() + 600) == 0           # later scheduled round: signature unchanged, note cleared → no judging, no message
    assert len(h.pushes) == 1 and h.cv_pushes == []
    title, body = h.pushes[0]
    assert title.endswith("· 已改日历") and "已改:" in body and "12-05(周六)「钢琴课」17:15–17:45 取消" in body.split("日历(对话日历跟着这段往来)")[1]
    assert "带水壶" in body and "记得调整日程" not in body and "可加日历" not in body
    assert [c for c, _, _ in h.execs] == ["calendar.cancel_occurrence"] and len(h.prompts) == 1
    with h.lg() as led:
        assert led.status("klasso.msg:msg.NEW") == "convo-said" and led.item("klasso.msg:msg.NEW")["by"] == "klasso-watch"
        assert [o["by"] for o in led.own()] == ["klasso-entry"]


def test_old_path_without_branch_pushes_two(tmp_path):
    # Control (behaviour before the change): klasso-watch carries no branch → it pushes the digest, then the scheduled round pushes the calendar change = 2 messages.
    # Red if: this becomes 1 message = the replay above is not testing "merge", something is swallowing one path
    h = Home(tmp_path, branch=False)
    h.baseline()
    h.klasso([OLD, NEW], "C")
    h.convo_cron(NOW.timestamp() + 600)
    assert len(h.pushes) == 1 and len(h.cv_pushes) == 1


def test_cron_waits_for_klasso_watch_then_gives_up(tmp_path):
    # The scheduled round sees the spooled new message first (klasso-watch has not pushed): waits; if it never pushes (stopped / not this one), judge anyway after the wait.
    # Red if: the round does not wait, judges and pushes first (then klasso-watch pushes a digest = 2 messages); or waits forever (nobody reports the change)
    h = Home(tmp_path)
    CV.spool_klasso(CID, api_msgs([OLD, NEW]), d=h.spool)
    assert h.convo_cron(SENT + 600) == 0 and h.prompts == [] and h.cv_pushes == []
    assert h.convo_cron(SENT + CV.KLASSO_WAIT_MIN * 60 + 1) == 0 and len(h.cv_pushes) == 1


def test_cron_spoke_first_then_klasso_summary_says_calendar_already_told(tmp_path):
    # klasso-watch stopped for 45+ minutes and the scheduled round reported the calendar change first; when klasso-watch then pushes the digest: go the elsewhere way (no branch, no calendar part),
    # drop those days' "todo" entries, note that the calendar was already reported separately.
    # Red if: the scheduled round records no `klasso.msg:<id>` (klasso-watch cannot tell it was said, lists / judges again); or the digest lists the 12-05 change again
    h = Home(tmp_path)
    h.baseline()
    CV.spool_klasso(CID, api_msgs([OLD, NEW]), d=h.spool)
    h.convo_cron(SENT + CV.KLASSO_WAIT_MIN * 60 + 1)
    assert len(h.cv_pushes) == 1
    h.klasso([OLD, NEW], "C", now=datetime.fromtimestamp(SENT + 3600, timezone.utc))
    assert len(h.pushes) == 1 and len(h.execs) == 1 and h.branch_calls == []
    title, body = h.pushes[0]
    assert "对话日历已经单独说过" in body and "已改日历" not in title and "记得调整日程" not in body and "带水壶" in body


def test_branch_not_done_retries_then_pushes_summary_alone(tmp_path):
    # Calendar branch unfinished (lock wait / model failure): do not push, the whole item comes again next round; after CONVO_TRIES in a row stop waiting and push the digest.
    # Red if: the digest is pushed while the branch is unfinished (the scheduled round pushes again after changing the calendar); or it waits forever and the message never goes out
    h = Home(tmp_path)
    h.baseline()
    h.branch_fail = 99
    for _ in range(SW.CONVO_TRIES):
        assert h.klasso([OLD, NEW], "C") == 1
    assert h.pushes == [] and len(h.branch_calls) == SW.CONVO_TRIES
    assert h.klasso([OLD, NEW], "C") == 0
    assert len(h.pushes) == 1 and "已改日历" not in h.pushes[0][0] and len(h.branch_calls) == SW.CONVO_TRIES
    assert json.loads(h.ss_state.read_text())["convo_tries"] == {}
    with h.lg() as led:
        assert led.status("klasso.msg:msg.NEW") == "pushed"     # the scheduled round stops waiting and judges this thread itself


def test_crash_after_push_before_state_saved_not_pushed_again(tmp_path):
    # Pushed, then crashed before klasso-watch recorded its own state: next round the entry graph recognises it from the processing record (dup), ⛔ no re-push, no branch rerun.
    # Red if: the same item is pushed again next round (before, only seen.json guarded it and a crash meant a re-push)
    h = Home(tmp_path)
    h.baseline()
    before = h.ss_state.read_text()
    h.klasso([OLD, NEW], "C")
    h.ss_state.write_text(before)                             # state back to before the push (= crashed before writing)
    h.klasso([OLD, NEW], "C")
    assert len(h.pushes) == 1 and len(h.branch_calls) == 1
    assert "api:msg.NEW" in json.loads(h.ss_state.read_text())["msg_seen"]


def test_push_failed_resends_same_draft_without_rerunning_branch(tmp_path):
    # Push failed: next round re-pushes the same message (with the calendar part), ⛔ no branch rerun (signature recorded; a rerun would say "nothing" and lose the calendar part).
    # Red if: the re-push lacks the calendar part / the branch is called again
    h = Home(tmp_path)
    h.baseline()
    h.push_status = "failed"
    assert h.klasso([OLD, NEW], "C") == 1
    h.push_status = "succeeded"
    assert h.klasso([OLD, NEW], "C") == 0
    assert len(h.pushes) == 2 and h.pushes[0] == h.pushes[1] and "已改:" in h.pushes[1][1]
    assert len(h.branch_calls) == 1


def test_entry_keys_and_branch_only_for_api_conversation_messages():
    # Red if: conversation messages are not recorded as `klasso.msg:<id>` (the scheduled round cannot tell); attachment re-sends / feed / merged notifications also run the calendar branch
    conv = {"kind": "消息", "key": f"conv:{CID}:api:abc", "msg_ids": ["msg.NEW"]}
    assert SW.entry_keys([conv]) == ([f"klasso.conv:{CID}", "klasso.msg:msg.NEW"], ["klasso.msg:msg.NEW"])
    assert SW.branch_conv([conv]) == CID
    assert SW.branch_conv([{**conv, "att_catch": True}]) == ""
    feed = {"kind": "动态", "key": "item:item.123"}
    assert SW.entry_keys([feed]) == (["klasso.item:item:item.123"], ["klasso.item:item:item.123"]) and SW.branch_conv([feed]) == ""
    web = {"kind": "消息", "key": f"conv:{CID}:blk:xyz"}
    assert SW.entry_keys([web]) == ([f"klasso.item:conv:{CID}:blk:xyz"], [f"klasso.item:conv:{CID}:blk:xyz"]) and SW.branch_conv([web]) == ""
    catch = {"kind": "消息", "key": f"conv:{CID}:api-catch:q", "att_catch": True}
    assert f"klasso.conv:{CID}" not in SW.entry_keys([catch])[0]     # attachment re-sends get no conversation key: ⛔ take over the branch result saved from the failed main push
    two = [conv, {**conv, "key": "conv:conv.OTHER:api:x", "msg_ids": ["msg.O"]}]    # a merged empty-message unit may span two conversations
    assert SW.branch_conv(two) == "" and not [k for k in SW.entry_keys(two)[0] if k.startswith("klasso.conv:")]   # ⛔ merge two conversations into one thing


def test_branch_unexpected_error_pushes_summary_not_retry(monkeypatch):
    # Red if: errors that recur every round (unreadable config / code error) count as "unfinished" (None): each teacher message held CONVO_TRIES rounds, digest / family-day calendar write rerun each round
    def boom():
        raise ValueError("bad toml")
    monkeypatch.setattr(CV, "load_conf", boom)
    assert SW.convo_branch_real(CID, today=TODAY, write=False, ledger=L.memory_ledger()) == {}


def test_drop_handled_only_those_days():
    # Red if: convo-cal handled only 12-05 but the 12-20 make-up todo / same-day form are dropped too; or the 12-05 "add to calendar" stays
    s = {"todo": ["12 月 5 日钢琴课取消", "12 月 20 日补课几点要回老师", "12 月 5 日上课前交表"], "calendar": "12 月 5 日钢琴课取消"}
    out = SW.drop_handled(s, ["2026-12-05"])
    assert out["todo"] == ["12 月 20 日补课几点要回老师", "12 月 5 日上课前交表"] and out["calendar"] == ""
    assert SW.drop_handled({"calendar": "12/5 和 12/20 两节课"}, ["2026-12-05"])["calendar"] == "12/5 和 12/20 两节课"
    assert SW.drop_handled({"calendar": "12 月 5 日 家长开放日"}, ["2026-12-05"])["calendar"] == "12 月 5 日 家长开放日"   # another activity the same day


def test_klasso_thread_keys_and_wait_rules(tmp_path):
    # Red if: the scheduled round records no message keys (klasso-watch cannot tell it was said); our own / already seen by klasso-watch / future-dated messages also make the round wait
    CV.spool_klasso(CID, api_msgs([OLD, NEW]) + [{"id": "msg.US", "sender": "Alex", "sender_id": "person.us-alex",
                                                  "created": "2026-11-10T20:10:00", "text": "Thanks!"}], d=tmp_path)
    (th,) = CV.klasso_threads(CONF, d=tmp_path)
    keys, msg_keys = CV.thread_keys(th)
    assert keys[0] == f"klasso.conv:{CID}" and msg_keys == ["klasso.msg:msg.OLD", "klasso.msg:msg.NEW", "klasso.msg:msg.US"]
    lg = L.memory_ledger(now=NOW.timestamp())
    with lg() as led:
        assert CV.wait_for_klasso(th, led, SENT + 60, 2700)
        led.mark("klasso.msg:msg.NEW", "seen", by="klasso-watch")
        assert not CV.wait_for_klasso(th, led, SENT + 60, 2700)              # our own message (20:10) does not count
        assert not CV.wait_for_klasso({**th, "msgs": [{**th["msgs"][1], "id": "msg.X"}]}, led, SENT - 60, 2700)   # send time in the future
        assert not CV.wait_for_gmail(th, led, SENT + 60, 2700)               # Klasso conversations do not wait for Gmail


def test_klasso_branch_lock_busy_or_spool_missing_does_not_hold_message(tmp_path):
    # Lock not obtained / conversation not spooled = not judged: return {} (digest pushed, conversation goes to the scheduled round), ⛔ None (holding the teacher's message for 3 rounds, ~45 min).
    # Red if: lock busy / not spooled returns None (urgent messages like a same-day cancellation are held); or not judged yet signature recorded / state written (the round thinks it was judged)
    import fcntl
    path = tmp_path / "state.json"
    assert CV.klasso_branch(CID, conf=CONF, today=TODAY, write=True, path=path, spool=tmp_path / "none", lock_timeout_s=0,
                            ledger=L.memory_ledger()) == {}
    CV.spool_klasso(CID, api_msgs([NEW]), d=tmp_path / "sp")
    with open(tmp_path / "watch.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        assert CV.klasso_branch(CID, conf=CONF, today=TODAY, write=True, path=path, spool=tmp_path / "sp", lock_timeout_s=0,
                                ledger=L.memory_ledger(), classify=lambda p: {"items": []}, sleep=lambda s: None) == {}
    assert not path.exists()


def test_replay_cron_running_summary_pushed_now_cron_tells_calendar(tmp_path):
    # The scheduled round holds the lock (with IMAP + model it may take minutes): klasso-watch still pushes the digest (⛔ no holding); the conversation goes to the round, which reports the change separately.
    # Red if: nothing pushed while the lock is busy (rc 1, retry); or afterwards the scheduled round still waits for klasso-watch (nothing in the record) / does not judge
    import fcntl
    h = Home(tmp_path)
    h.baseline()
    with open(h.cv_path.parent / "watch.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        assert h.klasso([OLD, NEW], "C") == 0
    assert len(h.pushes) == 1 and "已改日历" not in h.pushes[0][0] and h.execs == []
    assert h.convo_cron(SENT + 600) == 0 and len(h.cv_pushes) == 1 and len(h.execs) == 1


def test_silent_or_skipped_messages_marked_seen_so_cron_does_not_wait(tmp_path):
    # Conversation messages klasso-watch handled without pushing through the entry graph (first read record-only / covered by Gmail fallback) are marked seen: the scheduled round need not wait 45 minutes.
    # Red if: those messages have no status and the scheduled round always waits the full time before changing the calendar
    h = Home(tmp_path)
    h.baseline()
    with h.lg() as led:
        assert led.status("klasso.msg:msg.OLD") == "seen"                  # first API read is record-only
        led.add_body("Klasso: Ms. Teacher: " + SW.A._md_text(T.MEL), by="gmail-fallback", ref=CID)   # Gmail already pushed this from the notification mail
    assert h.klasso([OLD, NEW], "C") == 0 and h.pushes == []
    with h.lg() as led:
        assert led.status("klasso.msg:msg.NEW") == "seen"
    assert h.convo_cron(SENT + 600) == 0 and len(h.cv_pushes) == 1          # no wait: judged and reported separately


def test_unstable_keys_not_judged_dup_stable_ones_are(tmp_path):
    # Red if: web-fallback notification / feed keys (relative days / ordinals) are judged dup in the 60-day ledger and a genuinely new item colliding days later is swallowed; or API-id items are re-pushed after a crash
    lg = L.memory_ledger(now=NOW.timestamp())
    sent = []
    send = lambda t, b: sent.append(t) or "succeeded"
    notif = [{"kind": "通知", "key": "notif:Tuesday, Nov 10|Mia's item was updated.#0", "text": "x"}]
    feed = [{"kind": "动态", "key": "item:item.123", "text": "x"}]
    for unit in (notif, notif, feed, feed):
        SW.entry_push(unit, "T", "B", SW.request_id_for(unit), send, ledger=lg)
    assert len(sent) == 3 and SW.entry_stable(feed) and not SW.entry_stable(notif)


def test_klasso_branch_dry_run_writes_nothing(tmp_path, monkeypatch):
    # Red if: a dev-session dry-run branch writes convo-cal state / the real processing record / really calls the executor (the real round then thinks it was judged and skips the calendar write)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    CV.spool_klasso(CID, api_msgs([NEW]), d=tmp_path / "sp")
    calls = []
    part = CV.klasso_branch(CID, conf=CONF, today=TODAY, write=False, spool=tmp_path / "sp",
                            classify=lambda p: {"items": [{**CANCEL, "final_msg": 1}]}, read_events=lambda d, days=15: [T.PIANO_1205],
                            execute=lambda c, p, r: calls.append(c) or ("succeeded", {}, ""))
    assert part["days"] == ["2026-12-05"] and calls == []
    assert not (tmp_path / "state" / "convo_cal" / "state.json").exists()
    assert not (tmp_path / "state" / "msgentry" / "ledger.json").exists()
