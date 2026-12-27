# -*- coding: utf-8 -*-
"""Replay through the single family message entry (manual docs/design/msg-entry.md).

① "Mia Away Jan 2nd": the teacher's one reply used to be pushed by three paths: convo-cal (deletes the 1-02 piano lesson and pushes), gmail-watch (pushes "the teacher asks when to make up")
   and caldiff (sees the 1-02 lesson already deleted and asks "did you mean ballet"). Now one push, and no more "1-02 only has ballet" / "did you mean ballet".
② A Klasso push + the following Klasso notification mail (either order) yield one message.
Thread text is invented; model / calendar / executor / push / IMAP are all fake, no network. Each test's comment says when it goes red.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from gideon.msgentry import ledger as L
from services.convo_cal import watch as CV
from services.gmail_watch import caldiff as CD
from services.gmail_watch import watch as W
from services.gmail_watch.test_watch import Env, msg


@pytest.fixture(autouse=True)
def _mem_threads(monkeypatch):
    """caldiff confirm-card threads use an in-process checkpointer (⛔ no NAS PG)."""
    import contextlib
    from gideon.adapters import flowgraph as FG
    from services.gmail_watch import caldiff_cards as CC
    cp = FG.memory_checkpointer()
    monkeypatch.setattr(CC, "CHECKPOINTS", lambda flow: contextlib.nullcontext(cp))

TODAY = date(2026, 12, 14)
NOW = datetime(2026, 12, 15, 4, 30, tzinfo=timezone.utc)               # local 12-14 21:30 (BC is -07:00 all year), the Gmail round
MEL = "teacher.jamie@example.org"
MID = "<CAexampleexampleexampl2+exampleexampleexampleexamp3@mail.gmail.com>"
CONF = {"child": {"keywords": ["piano"], "course": {"addresses": [MEL]}}, "limits": {"max_per_run": 6, "max_images": 4}}
CONTACT = {"key": "piano-jamie", "label": "钢琴 Jamie", "keywords": ["钢琴", "piano"], "new_title": "钢琴补课",
           "duration_min": 30, "emails": [MEL], "notify": "course"}
CONVO = {"window_days": 400, "contact": [CONTACT]}
US1 = ("Hi Jamie,\nI'm sorry, I forgot to mention last week that we'll need to skip the January 2nd class because of a school event.\n"
       "Thanks for understanding, and see you on January 9th!\nBest Regards,\nAlex Lee")
THEM = ("Hi Alex,\nThank you for letting me know. Will you be back the week after? I'm teaching\nmakeup lessons this Sunday, Dec 20th. "
        "Let me know if we can find a time.\nThank you,\nJamie")
MAIL = msg(MID, frm=MEL, subj="Re: Mia Away Jan 2nd", text=THEM, date="Mon, 14 Dec 2026 21:20:00 -0700")
THREAD = {"key": "gmail:1800000000000000001", "contact": CONTACT, "source": "Gmail 线程「Mia Away Jan 2nd」(共 2 封,最新 2026-12-14 21:20)",
          "msgs": [{"idx": 1, "id": "<00000001@gmail.com>", "side": "us", "who": "Alex Lee", "from_addr": "alex@example.com",
                    "when": "2026-12-14 15:24", "subject": "Mia Away Jan 2nd", "text": US1},
                   {"idx": 2, "id": MID, "side": "them", "who": "Jamie Hart", "from_addr": MEL,
                    "when": "2026-12-14 21:20", "subject": "Re: Mia Away Jan 2nd", "text": THEM}]}
# what the chat calendar model reads that day: 1-02 lesson cancelled (we asked, teacher confirmed) + 12-20 make-up not settled
ITEMS = {"items": [
    {"kind": "cancel", "status": "confirmed", "basis": "agreed", "proposal_msg": 1, "final_msg": 2, "date": "2027-01-02",
     "quote": "Thank you for letting me know.", "summary_zh": "1 月 2 日(周六)的钢琴课因学校活动请假取消,老师已回信确认收到"},
    {"kind": "new", "status": "pending", "basis": "", "proposal_msg": 2, "final_msg": None, "date": "2026-12-20", "new_date": "2026-12-20",
     "quote": "makeup lessons this Sunday, Dec 20th", "summary_zh": "老师提议 12 月 20 日(周日)补课,具体几点还要等老师定"}]}
PIANO = "00000000-0000-4000-8000-0000000000B1"
LOC = "100 Example Rd #1, Example City, BC"


def piano(day: str) -> dict:
    nxt = date.fromordinal(date.fromisoformat(day).toordinal() + 1).isoformat()
    return {"summary": "钢琴课", "start": f"{day}T17:15:00-07:00", "end": f"{day}T17:45:00-07:00", "uid": PIANO,
            "recurrence_id": f"{nxt} 00:15:00+00:00", "location": LOC}


BALLET = {"summary": "到达芭蕾课", "start": "2027-01-02T11:40:00-07:00", "end": "2027-01-02T11:50:00-07:00", "uid": "BALLET-1", "location": ""}
# what the caldiff model returns (proposal mcd-00000000000001): sees only ballet left on 1-02, two questions
CD_OUT = {"has_schedule_change": True, "topic": "课程请假与补课(Jamie)", "summary": "1 月 2 日只有「到达芭蕾课」一条",
          "changes": [], "questions": [
              "老师 Jamie 提议 12 月 20 日(周日)上补课,但没给具体时间——要补吗?如果要,补哪一门课、几点?",
              "1 月 2 日(周六)请假的那节课,是指芭蕾课吗?家庭日历当天只有「到达芭蕾课」11:40–11:50 这一条,需要我把它去掉或标注请假吗?"]}
SUMMARY = {"kind": "action", "child_related": True, "child_group": "course", "title": "Jamie 老师问补课时间",
           "summary": "Jamie 收到 1 月 2 日请假,问下周来不来,本周日 12 月 20 日有补课", "key": [],
           "todo": ["回复 Jamie:12 月 20 日(周日)补课约几点"], "deadline": "", "links": [], "calendar": {"action": "none"}}


class Home:
    """A fake household: Gmail inbox, family calendar, executor, chat calendar / caldiff models, Feishu (group push + confirm card), shared processing record."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.events = [piano("2026-12-19"), piano("2027-01-02"), piano("2027-01-09"), BALLET]
        self.execs, self.cards, self.cd_prompts, self.convo_pushes = [], [], [], []
        self.lg = lambda: L.open_ledger(tmp_path / "ledger.json")
        self.convo_path = tmp_path / "convo" / "state.json"
        self.convo_path.parent.mkdir()
        self.convo_st = {"threads": {}, "outbox": []}
        self.gmail = Env({1: msg("<base@x>")}, verdict=SUMMARY)
        self.gmail_state = tmp_path / "gmail.json"
        monkeypatch.setattr(CV, "thread_for_message", lambda c, mid, frm, conf: THREAD if mid == MID else None)
        W.run(now=NOW, connect=lambda: self.gmail.conn, classify=self.gmail.classify, web=self.gmail.web, push=self.gmail.push,
              alert_push=self.gmail.alert_push, cal_write=self.gmail.cal_write, state_path=self.gmail_state, today=TODAY,
              conf=CONF, convo=CONVO)                                         # baseline

    def read_events(self, d, days=15):
        return [e for e in self.events if d.isoformat() <= e["start"][:10] < date.fromordinal(d.toordinal() + days).isoformat()]

    def execute(self, cap, params, rid):
        self.execs.append((cap, params, rid))
        if cap == "calendar.cancel_occurrence":
            self.events = [e for e in self.events if e["start"] != params["occurrence"]]
        return "succeeded", {}, "ok"

    def cd_extract(self, prompt):
        self.cd_prompts.append(prompt)
        return CD_OUT

    def cal_diff(self, h, body, *, child_sender, child_model, conf, today, already_created, known=None):
        st, _ = CD.process(h, body, child_sender=child_sender, child_model=child_model, conf=conf, today=today,
                           already_created=already_created, known=known, read_events=lambda s, n: self.read_events(s, n),
                           extract=self.cd_extract, send_card=lambda card, key: self.cards.append(card) or "om_card",
                           now_ts=NOW.timestamp())
        return st

    def convo_branch(self, h):
        return CV.mail_branch(h, conf=CONVO, today=TODAY, write=True, connect=lambda: _Imap(), classify=lambda p: ITEMS,
                              read_events=self.read_events, execute=self.execute, ledger=self.lg, path=self.convo_path)

    def gmail_round(self, now=NOW, entry=True):
        return W.run(now=now, connect=lambda: self.gmail.conn, classify=self.gmail.classify, web=self.gmail.web, push=self.gmail.push,
                     alert_push=self.gmail.alert_push, cal_write=self.gmail.cal_write, state_path=self.gmail_state, today=TODAY,
                     conf=CONF, convo=CONVO, cal_diff=self.cal_diff, convo_branch=self.convo_branch if entry else None, ledger=self.lg)

    def convo_round(self, now_ts):
        st = CV.load_state(self.convo_path)
        rc = CV.run(threads=[THREAD], st=st, conf=CONVO, today=TODAY, classify=lambda p: ITEMS, read_events=self.read_events,
                    execute=self.execute, push=lambda t, b, cat, rid, mail=None: self.convo_pushes.append((t, b, cat)) or "succeeded",
                    save=lambda: CV.save_state(self.convo_path, st), write=True, ledger=self.lg, now_ts=now_ts)
        return rc

    def messages(self) -> list[tuple[str, str]]:
        """All messages the household received: Gmail group pushes + chat calendar pushes + caldiff confirm cards."""
        return ([(t, b) for t, b, *_ in self.gmail.pushes] + [(t, b) for t, b, _ in self.convo_pushes]
                + [("caldiff 卡", str(c)) for c in self.cards])


class _Imap:
    def logout(self):
        return "OK", []


def test_replay_1214_three_pushes_become_one(tmp_path, monkeypatch):
    # Red if: the teacher's mail bypasses the entry graph (convo-cal / gmail-watch / caldiff each push = 3 messages); caldiff does not know we deleted the 1-02 piano lesson
    # and asks "did you mean ballet" again; the to-do list repeats the make-up item already in the chat calendar section; the chat calendar's scheduled round pushes it once more
    home = Home(tmp_path, monkeypatch)
    home.gmail.conn.mails[2] = MAIL
    assert home.convo_round(NOW.timestamp() - 300) == 0                 # the 21:25 scheduled round comes first: the new mail has not gone through Gmail → wait
    assert home.execs == [] and home.convo_pushes == []
    assert home.gmail_round() == 0
    assert [c for c, *_ in home.execs] == ["calendar.cancel_occurrence"] and home.execs[0][1]["occurrence"].startswith("2027-01-02")
    msgs = home.messages()
    assert len(msgs) == 1, msgs
    title, body = msgs[0]
    assert "已改日历" in title and "1-02" in body and "取消" in body
    assert "芭蕾" not in body and "要你做:不用做什么" in body and body.count("老师提议 12 月 20 日") == 1   # the make-up item is said once, in the chat calendar section
    assert home.cards == [] and "Gideon 取消了" in home.cd_prompts[0] and "Mia Away Jan 2nd" in home.cd_prompts[0]
    assert home.convo_round(NOW.timestamp() + 600) == 0 and len(home.messages()) == 1     # later scheduled rounds: not said again
    assert home.gmail_round() == 0 and len(home.messages()) == 1


def test_old_paths_without_entry_would_push_three(tmp_path, monkeypatch):
    # control (original problem): without the entry graph three paths each push → 3 messages, the card asks "did you mean ballet". Red if: the replay cannot reproduce it (the previous test is then not credible)
    home = Home(tmp_path, monkeypatch)
    home.gmail.conn.mails[2] = MAIL
    home.convo_round(NOW.timestamp() + 3600)                             # waited long enough (Gmail has not seen it) → chat calendar decides itself, deletes 1-02, pushes
    home.gmail_round(entry=False)
    msgs = home.messages()
    assert len(msgs) == 3 and any("芭蕾" in b for t, b in msgs if t == "caldiff 卡")


def test_gmail_down_convo_speaks_alone_then_mail_summary_without_calendar(tmp_path, monkeypatch):
    # Red if: with Gmail watching stopped the chat calendar waits forever (nobody reports the calendar change); after Gmail recovers the mail is swallowed whole as dup (the summary loses "asks when you leave")
    # or the summary lists the calendar item the chat calendar already reported / the chat calendar reruns / caldiff asks about the same days again
    home = Home(tmp_path, monkeypatch)
    home.gmail.conn.mails[2] = MAIL
    assert home.convo_round(NOW.timestamp() + 3600) == 0                 # 21:20 + 60 minutes > wait limit
    assert len(home.convo_pushes) == 1 and "已改家庭日历" in home.convo_pushes[0][0]
    assert home.gmail_round(datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)) == 0
    assert W.load_state(home.gmail_state)["last_uid"] == 2 and len(home.execs) == 1 and home.cards == []
    assert len(home.gmail.pushes) == 1
    title, body = home.gmail.pushes[0][:2]
    assert "下周来不来" in body and "要你做:不用做什么" in body and "对话日历已经单独说过" in body
    assert "还在等对方确认" not in body and "已改日历" not in title


def test_convo_branch_failure_retries_then_gives_up_waiting(tmp_path, monkeypatch):
    # Red if: the summary is pushed before the chat calendar branch finishes (a later calendar push = 2 messages); or it never finishes and the mail is stuck forever (all later mail stops)
    home = Home(tmp_path, monkeypatch)
    home.gmail.conn.mails[2] = MAIL
    monkeypatch.setattr(home, "convo_branch", lambda h: None)
    for _ in range(W.CONVO_TRIES):
        assert home.gmail_round() == 1 and home.gmail.pushes == []
    assert home.gmail_round() == 0 and len(home.gmail.pushes) == 1
    with home.lg() as lg:
        assert lg.status(f"gmail.msg:{MID}") == "pushed"


def test_uncovered_change_card_is_noted_in_the_one_summary(tmp_path, monkeypatch):
    # When a change in the teacher's mail not covered by the chat calendar (ask about the 1-16 lesson or not) gets a confirm card, the summary notes "a separate card exists" and the card says what to do;
    # Red if: the entry graph ignores the comparison's card result (summary does not mention the card, the family sees two messages without knowing they are one thing) / mentions a card when none was sent / extra cards
    home = Home(tmp_path, monkeypatch)
    home.gmail.conn.mails[2] = MAIL
    extra = {**CD_OUT, "questions": [*CD_OUT["questions"], "1 月 16 日(周六)那节钢琴课是不是也请假?"]}
    monkeypatch.setattr(home, "cd_extract", lambda prompt: home.cd_prompts.append(prompt) or extra)

    def cal_diff(h, body, **kw):                                # production shape: returns (status, proposal)
        return CD.process(h, body, read_events=lambda s, n: home.read_events(s, n), extract=home.cd_extract,
                          send_card=lambda card, key: home.cards.append(card) or "om_card", now_ts=NOW.timestamp(), **kw)
    monkeypatch.setattr(home, "cal_diff", cal_diff)
    assert home.gmail_round() == 0
    assert len(home.cards) == 1 and "1 月 16 日" in str(home.cards[0]) and "是指芭蕾课吗" not in str(home.cards[0])
    (push,) = home.gmail.pushes
    body = push[1]
    assert "📌 日程确认卡:1 个日程疑问,已由 Elsa 单独私信 Alex" in body and "已改日历" in push[0]
    assert home.gmail_round() == 0 and len(home.cards) == 1 and len(home.gmail.pushes) == 1


def test_no_card_no_note(tmp_path, monkeypatch):
    # Red if: the comparison sent no card (all covered by the chat calendar → skip) but the summary still says a card exists
    home = Home(tmp_path, monkeypatch)
    home.gmail.conn.mails[2] = MAIL
    monkeypatch.setattr(home, "cal_diff", lambda h, body, **kw: CD.process(
        h, body, read_events=lambda s, n: home.read_events(s, n), extract=home.cd_extract,
        send_card=lambda card, key: home.cards.append(card) or "om_card", now_ts=NOW.timestamp(), **kw))
    assert home.gmail_round() == 0 and home.cards == []
    assert "日程确认卡" not in home.gmail.pushes[0][1]


# ---------------------------------------------------------------- Klasso push + notification mail

SS_MSG = ("Dear K2 Families,​ We’re excited to share some wonderful news! Ms. Tina Harmon, one of our EXS Grade 2 teachers, "
          "is starting a reading club for the whole grade after the break.")
CONVID = "conv.01EXAMPLECONVERSATION00007"
SS_MAIL_TEXT = (f'Klasso (https://app.klasso.example) "Claire Morgan: Dear K2 Families, ​ We’re excited to share some ..." '
                f'"Dear K2 Families, ​ We’re excited to share some wonderful news! Ms. Tina Harmon, one of our EXS Grade 2 '
                f'teachers, is starting a reading club for the whole grade after the break." '
                f'https://app.klasso.example/messaging_app_redirect/c/{CONVID}/')
SS_DATE = "Sun, 6 Dec 2026 23:54:03 +0000"
T_SS = datetime(2026, 12, 6, 23, 54, 3, tzinfo=timezone.utc)


def _ss_env():
    e = Env({1: msg("<base@x>")}, verdict={"kind": "info", "child_related": True, "title": "K2 喜报"})
    return e


def _gmail(e, p, now, lg):
    return W.run(now=now, connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push,
                 cal_write=e.cal_write, state_path=p, today=now.date(), conf=W.load_conf(), convo={},
                 klasso_state=lambda: {"ok_ts": 0, "unpushed_since": 0, "blind_ts": [], "msg_seen": [], "seen": [], "feed_when": {}},
                 ledger=lg)


def test_klasso_pushed_then_mail_recognized_by_snippet(tmp_path):
    # A klasso-watch push more than an hour after the mail time, not covered by a whole-round ok_ts, used to fail the old check → Gmail pushed it again as fallback.
    # Red if: the processing record has the same text pushed by klasso-watch and Gmail still judges it down by time window and pushes (2 messages)
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=T_SS.timestamp() + 3600)
    e, p = _ss_env(), tmp_path / "g.json"
    _gmail(e, p, datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), lg)
    with lg() as led:
        led.add_snips([SS_MSG], by="klasso", ref=CONVID)                # that klasso-watch push (snippet bookkeeping: see the klasso_watch tests)
    e.conn.mails[2] = msg("<ss1@amazonses.com>", frm="do-not-reply@notifications.klasso.example", subj="New Message from Claire Morgan",
                          text=SS_MAIL_TEXT, date=SS_DATE)
    _gmail(e, p, datetime(2026, 12, 7, 1, 30, tzinfo=timezone.utc), lg)  # past the grace period
    assert e.pushes == []


def test_same_text_pushed_in_another_conversation_does_not_cover_mail(tmp_path):
    # Red if: another conversation (another class) pushed the same words and Gmail swallows this conversation's notification mail as already pushed
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=T_SS.timestamp() + 3600)
    e, p = _ss_env(), tmp_path / "g.json"
    _gmail(e, p, datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), lg)
    with lg() as led:
        led.add_snips([SS_MSG], by="klasso", ref="conv.01OTHERCLASS00000000000")
    e.conn.mails[2] = msg("<ss1@amazonses.com>", frm="do-not-reply@notifications.klasso.example", subj="New Message from Claire Morgan",
                          text=SS_MAIL_TEXT, date=SS_DATE)
    _gmail(e, p, datetime(2026, 12, 7, 1, 30, tzinfo=timezone.utc), lg)
    assert len(e.pushes) == 1


def test_mail_fallback_first_then_klasso_skips(tmp_path):
    # Red if: Gmail already pushed as fallback and klasso-watch then reads the same item and pushes it (2 messages)
    from services.klasso_watch import watch as SW
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=T_SS.timestamp() + 3600)
    e, p = _ss_env(), tmp_path / "g.json"
    _gmail(e, p, datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), lg)
    e.conn.mails[2] = msg("<ss1@amazonses.com>", frm="do-not-reply@notifications.klasso.example", subj="New Message from Claire Morgan",
                          text=SS_MAIL_TEXT, date=SS_DATE)
    _gmail(e, p, datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc), lg)   # within the grace period: wait first
    assert e.pushes == []
    _gmail(e, p, datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc), lg)   # still unmatched after the grace period: push once as fallback
    assert len(e.pushes) == 1
    item = {"kind": "消息", "key": f"conv:{CONVID}:api:x", "text": "Claire Morgan | Sun\n\n" + SS_MSG, "snip_texts": [SS_MSG]}
    assert SW.snip_covered(item, lg)
    assert not SW.snip_covered({**item, "images": ["https://x/1.jpg"]}, lg)     # has images: the mail has none, ⛔ counted as covered
    assert not SW.snip_covered({**item, "snip_texts": [SS_MSG, "Reminder: pajama day is tomorrow, bring a stuffie to class please."]}, lg)
    # the fallback record carries the mail time; klasso-watch checks against this message's send time — the same sentence resent next day ⛔ is cancelled out by this mail
    # Red if: fallback does not record the mail time (mt), or snip_covered does not compare with snip_at
    with lg() as led:
        mts = [s.get("mt") for s in led.d["snips"] if s["by"] == "gmail-fallback"]
    assert mts == [W._ts(SS_DATE)]
    assert SW.snip_covered({**item, "snip_at": [mts[0] - 120]}, lg)
    assert not SW.snip_covered({**item, "snip_at": [mts[0] + 86400]}, lg)


def test_mail_fallback_with_unreadable_date_records_no_mail_time(tmp_path):
    # Red if: an unreadable Date header makes ts fall back to the round time but it is recorded in mt as the mail time → the message itself (sent hours earlier) does not match
    # and klasso-watch pushes it again; if unreadable do not record mt (check by the old record-time rule)
    from services.klasso_watch import watch as SW
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=T_SS.timestamp() + 7 * 3600)
    e, p = _ss_env(), tmp_path / "g.json"
    _gmail(e, p, datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), lg)
    e.conn.mails[2] = msg("<ss1@amazonses.com>", frm="do-not-reply@notifications.klasso.example", subj="New Message from Claire Morgan",
                          text=SS_MAIL_TEXT, date="not a date")
    _gmail(e, p, datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc), lg)
    _gmail(e, p, datetime(2026, 12, 7, 7, 0, tzinfo=timezone.utc), lg)
    assert len(e.pushes) == 1
    with lg() as led:
        assert [s.get("mt") for s in led.d["snips"] if s["by"] == "gmail-fallback"] == [None]
    item = {"kind": "消息", "key": f"conv:{CONVID}:api:x", "text": "Claire Morgan | Sun\n\n" + SS_MSG, "snip_texts": [SS_MSG],
            "snip_at": [T_SS.timestamp()]}
    assert SW.snip_covered(item, lg)


# ---------------------------------------------------------------- the two new inputs of caldiff

def test_own_changes_text_marks_ours_and_skips_past():
    # Red if: the lesson Gideon deleted is not told to the model (seen as an external change) / past changes are also put in the prompt
    own = [{"op": "cancel", "day": "2027-01-02", "summary": "01-02(周六)「钢琴课」取消", "source": "Gmail 线程「Mia Away Jan 2nd」"},
           {"op": "move", "day": "2026-12-01", "summary": "旧的", "source": "x"}]
    t = CD.own_changes_text(own, TODAY)
    assert "Gideon 取消了" in t and "2027-01-02" in t and "旧的" not in t and CD.own_changes_text([], TODAY) == ""


def test_drop_handled_days_only_those_days():
    # Red if: questions / changes for days the chat calendar handled remain (same thing asked twice); changes on other days are wrongly removed
    diff = {"actions": [{"op": "cancel", "expected_start": "2027-01-02T17:15:00-07:00"},
                        {"op": "cancel", "expected_start": "2026-12-26T17:15:00-07:00"}],
            "questions": CD_OUT["questions"] + ["12 月 26 日还上课吗?"]}
    out = CD.drop_handled_days(diff, ["2026-12-20", "2027-01-02"], TODAY)
    assert [a["expected_start"][:10] for a in out["actions"]] == ["2026-12-26"] and out["questions"] == ["12 月 26 日还上课吗?"]
    assert CD.drop_handled_days(diff, [], TODAY) is diff


def test_mail_branch_part_in_ledger_before_note_cleared(tmp_path, monkeypatch):
    # Red if: the chat calendar branch clears the note on disk before handing back to the entry graph; a crash in between → calendar changed, nobody says (next round note empty, signature unchanged)
    home = Home(tmp_path, monkeypatch)
    part = home.convo_branch({"message_id": MID, "from_addr": "teacher.jamie@example.org"})
    assert part["done"] and CV.load_state(home.convo_path)["threads"][THREAD["key"]]["note"] == {}
    with home.lg() as lg:
        assert lg.part(lg.find([f"gmail.msg:{MID}"]), "convo@gmail-watch") == part


def test_private_dm_failed_then_finished_next_round_not_swallowed_as_dup(tmp_path, monkeypatch):
    # Red if: the group push succeeded but the personal link DM did not go out, the next round judges dup → "chat calendar already said it" skips the whole mail, the DM is never sent
    home = Home(tmp_path, monkeypatch)
    monkeypatch.setattr(W, "private_text", lambda title, held: "个人链接:https://x/p")
    home.gmail.conn.mails[2] = MAIL
    home.gmail.push_status = {W.PRIV_MARK: "failed"}
    assert home.gmail_round() == 1
    home.gmail.push_status = {}
    assert home.gmail_round() == 0
    priv = [p for p in home.gmail.pushes if W.PRIV_MARK in p[3]]
    assert len(priv) == 2 and priv[-1][0].startswith("Jamie 老师问补课时间")
    assert len([p for p in home.gmail.pushes if W.PRIV_MARK not in p[3]]) == 1


def test_drop_todo_days_only_schedule_todos_on_handled_days():
    # Red if: the chat calendar handled 12-20 and "hand in the form" on that day is also removed from the summary (lost); or the make-up item is not removed (listed twice)
    s = {"todo": ["回复 Jamie:12 月 20 日(周日)补课约几点", "12 月 20 日前交报名表", "12 月 20 日上课前交报名表", "带水壶"]}
    assert W.drop_todo_days(s, ["2026-12-20"])["todo"] == ["12 月 20 日前交报名表", "12 月 20 日上课前交报名表", "带水壶"]
    assert W.drop_todo_days({"todo": ["确认 12 月 20 日和 12 月 27 日的补课时间"]}, ["2026-12-20"])["todo"] == ["确认 12 月 20 日和 12 月 27 日的补课时间"]


def test_crash_after_group_push_before_gmail_state_resumes_private_dm(tmp_path, monkeypatch):
    # Red if: crash after the entry graph records pushed but before gmail records sent → next round dup skips the mail, the DM is never sent; recording cd_meta while the DM failed (that path only resends the card)
    home = Home(tmp_path, monkeypatch)
    monkeypatch.setattr(W, "private_text", lambda title, held: "个人链接:https://x/p")
    home.gmail.conn.mails[2] = MAIL
    real = W.push_private

    def crash(*a, **k):
        raise KeyboardInterrupt("crashed before the DM")
    monkeypatch.setattr(W, "push_private", crash)
    with pytest.raises(KeyboardInterrupt):
        home.gmail_round()
    monkeypatch.setattr(W, "push_private", real)
    home.gmail.push_status = {W.PRIV_MARK: "failed"}
    assert home.gmail_round() == 1
    assert not (W.load_state(home.gmail_state).get("cd_meta") or {})
    home.gmail.push_status = {}
    assert home.gmail_round() == 0
    assert len([p for p in home.gmail.pushes if W.PRIV_MARK not in p[3]]) == 1
    assert [p[2] for p in home.gmail.pushes if W.PRIV_MARK in p[3]][-1].endswith(":pl1")


def test_mail_with_post_item_not_recognized_by_message_snippet(tmp_path):
    # Red if: the mail also links to a post (item.x) and is skipped entirely on the chat message snippet alone (the new post is lost)
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=T_SS.timestamp() + 3600)
    e, p = _ss_env(), tmp_path / "g.json"
    _gmail(e, p, datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), lg)
    with lg() as led:
        led.add_snips([SS_MSG], by="klasso", ref=CONVID)
    e.conn.mails[2] = msg("<ss1@amazonses.com>", frm="do-not-reply@notifications.klasso.example", subj="New Message from Claire Morgan",
                          text=SS_MAIL_TEXT + " https://app.klasso.example/item.0123456789abcdef", date=SS_DATE)
    _gmail(e, p, datetime(2026, 12, 7, 1, 30, tzinfo=timezone.utc), lg)
    assert len(e.pushes) == 1


def test_fallback_push_unknown_not_recorded_as_covered(tmp_path):
    # Red if: an unknown fallback push result is recorded as "Gmail pushed it" → actually not delivered and klasso-watch does not push either
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=T_SS.timestamp() + 3600)
    e, p = _ss_env(), tmp_path / "g.json"
    _gmail(e, p, datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), lg)
    e.push_status = {"group": "unknown"}
    e.conn.mails[2] = msg("<ss1@amazonses.com>", frm="do-not-reply@notifications.klasso.example", subj="New Message from Claire Morgan",
                          text=SS_MAIL_TEXT, date=SS_DATE)
    _gmail(e, p, datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc), lg)
    _gmail(e, p, datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc), lg)
    assert e.pushes
    with lg() as led:
        assert not led.covered([SS_MSG], by="gmail-fallback")
    lg2 = lambda: L.open_ledger(tmp_path / "ledger2.json", now=T_SS.timestamp() + 3600)
    e2, p2 = _ss_env(), tmp_path / "g2.json"                            # first seen only after the grace period: the immediate fallback path
    _gmail(e2, p2, datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), lg2)
    e2.push_status = {"group": "unknown"}
    e2.conn.mails[2] = e.conn.mails[2]
    _gmail(e2, p2, datetime(2026, 12, 7, 1, 30, tzinfo=timezone.utc), lg2)
    assert e2.pushes
    with lg2() as led:
        assert not led.covered([SS_MSG], by="gmail-fallback")


def test_drop_handled_days_keeps_other_class_and_multi_day_questions():
    # Red if: the chat calendar handled 1-02 piano and the separate ballet change that day / a question spanning 1-02 and 1-09 are removed too
    diff = {"actions": [{"op": "cancel", "expected_start": "2027-01-02T17:15", "params": {"title": "钢琴课"}},
                        {"op": "cancel", "expected_start": "2027-01-02T11:40", "params": {"title": "芭蕾课"}}],
            "questions": ["1 月 2 日那节是哪门?", "1 月 2 日和 1 月 9 日都停吗?"]}
    out = CD.drop_handled_days(diff, ["2027-01-02"], TODAY, ["钢琴", "piano"])
    assert [a["params"]["title"] for a in out["actions"]] == ["芭蕾课"] and out["questions"] == ["1 月 2 日和 1 月 9 日都停吗?"]


def test_dup_resume_with_only_caldiff_mark_counts_group_as_pushed(tmp_path, monkeypatch):
    # Red if: last round only recorded the card mark, crashed after delivering the group summary and before writing gmail state → next dup does not see the summary as pushed, this mail stays partial and blocks later ones
    home = Home(tmp_path, monkeypatch)
    home.gmail.conn.mails[2] = MAIL
    with home.lg() as lg:
        lg.mark(f"gmail.msg:{MID}", "pushed", by="gmail-watch", title="Jamie 老师问补课时间")
    st = W.load_state(home.gmail_state)
    st["sent"][MID] = [W.CALDIFF_MARK]
    W.save_state(home.gmail_state, st)
    assert home.gmail_round() == 0 and home.gmail.pushes == []


def test_mail_branch_dry_run_never_writes_real_ledger(tmp_path, monkeypatch):
    # Red if: a dev-session dry-run of the chat calendar branch without an injected ledger writes into the real processing record → the real round reuses the simulated result and skips the real calendar write
    home = Home(tmp_path, monkeypatch)
    real = tmp_path / "real-ledger.json"
    monkeypatch.setattr(L, "default_path", lambda: real)
    part = CV.mail_branch({"message_id": MID, "from_addr": "teacher.jamie@example.org"}, conf=CONVO, today=TODAY, write=False,
                          connect=lambda: _Imap(), classify=lambda p: ITEMS, read_events=home.read_events, execute=home.execute,
                          path=home.convo_path)
    assert part["done"] and not real.exists() and home.execs == []
