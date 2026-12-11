# -*- coding: utf-8 -*-
"""Cross-source dedupe of Klasso notification mail + child-related mail goes to the "EXS" family group.

Problem: klasso-watch pushes a class newsletter, then gmail-watch reads Klasso's notification mail for the same
message and pushes it again, so each parent receives it twice.
Rule: the conversation / post id in the mail link is checked per message against klasso-watch state
(sent: records in msg_seen / seen + feed_when).
Each test comment states the failure it guards against. Fake IMAP / model / push throughout, no network.
Chinese strings are family-facing push text (Chinese by design).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from gideon import notifycat, notifyfeishu as NF
from services.gmail_watch import watch as W
from services.gmail_watch.test_watch import Env, msg

KLASSO_FROM = "do-not-reply@notifications.klasso.example"
MAIL_DATE = "Sat, 7 Nov 2026 20:30:18 +0000"                # Date header in the captured shape
T_MAIL = datetime(2026, 11, 7, 20, 30, 18, tzinfo=timezone.utc).timestamp()
CONV = "conv.01M219BGJY65BH2G2M87PT4HB4"                  # conversation id from the mail link
SENT_K2 = f"sent:{CONV}|person.00000000-0000-4000-8000-000000000002|2026-11-07T20:30:15.637000+00:00"   # same shape as a real seen.json entry
SENT_OLD = f"sent:{CONV}|person.00000000-0000-4000-8000-000000000002|2026-11-05T23:07:19.949000+00:00"  # same conversation, two days earlier
BODY = 'Klasso (https://app.klasso.example) "Claire Morgan: Hello K2 Families, Our November newsletter is..." ' \
       f'https://app.klasso.example/messaging_app_redirect/c/{CONV}/'
HERO = {"calendar": {"action": "create", "confidence": "high", "title": "Hero Day", "date": "2026-11-13", "start": "08:30"}}
HERO_TEXT = BODY + " Hero Day is on 2026-11-13 at 08:30."
MID = "<ss@amazonses.com>"


def at(h, m):
    return datetime(2026, 11, 7, h, m, tzinfo=timezone.utc)


def klasso_mail(mid=MID, frm=KLASSO_FROM, text=BODY):
    return msg(mid, frm=frm, subj="New Message from Claire Morgan", text=text, date=MAIL_DATE)


ROUND_1345 = datetime(2026, 11, 7, 20, 45, tzinfo=timezone.utc).timestamp()     # a complete klasso-watch round after the mail
SINCE = T_MAIL - 30 * 86400                               # start of klasso-watch's unpushed ledger (upgrade day)
OK = {"ok_ts": ROUND_1345, "unpushed_since": SINCE, "blind_ts": []}


class KlassoState:
    """klasso-watch's seen.json (only ok_ts / msg_seen / seen / feed_when matter); tests mutate it freely."""
    def __init__(self, msg_seen=(SENT_OLD,), ok_ts=ROUND_1345):
        self.msg_seen, self.ok_ts, self.blind = list(msg_seen), ok_ts, []

    def __call__(self):
        return {"ok_ts": self.ok_ts, "unpushed_since": SINCE, "blind_ts": list(self.blind), "msg_seen": list(self.msg_seen), "seen": [], "feed_when": {}}


def run_at(e, p, now, ss):
    return W.run(now=now, connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push,
                 cal_write=e.cal_write, state_path=p, today=now.date(), conf=W.load_conf(), klasso_state=ss)


def baseline(tmp_path, ss):
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    run_at(e, p, at(20, 0), ss)
    return e, p


# ---------------------------------------------------------------- pure functions

def test_klasso_verdict_message_level():
    # Guards: judging "covered" just because the conversation was seen (even two days earlier) -> new message missed;
    # judging pending / down for an already handled message -> duplicate push.
    g = 3600
    assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [SENT_K2]}, T_MAIL + 60, g, [CONV]) == "handled"
    assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [SENT_OLD]}, T_MAIL + 60, g, [CONV]) == "pending"
    assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [SENT_OLD]}, T_MAIL + g + 1, g, [CONV]) == "down"
    other = SENT_K2.replace(CONV, "conv.01OTHERCONV000")
    assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [other]}, T_MAIL + 60, g, [CONV]) == "pending"
    # no id = cannot verify: not covered
    assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [SENT_K2]}, T_MAIL + 60, g, []) == "pending"
    # feed links (updates / comments cannot be matched per item): never accepted, use the grace-period fallback
    item = "item.00000000-0000-4000-8000-000000000005"
    assert W.klasso_verdict(T_MAIL, {**OK, "seen": [f"item:{item}"]}, T_MAIL + 60, 3600, [item]) == "pending"
    # sent: entries before the unpushed ledger start are ambiguous (pushed or not): not accepted
    assert W.klasso_verdict(T_MAIL, {**OK, "unpushed_since": T_MAIL + 3600, "msg_seen": [SENT_K2]}, T_MAIL + 60, 3600, [CONV]) == "pending"
    assert W.klasso_verdict(T_MAIL, {**OK, "unpushed_since": T_MAIL - 30, "msg_seen": [SENT_K2]}, T_MAIL + 60, 3600, [CONV]) == "pending"   # ambiguity window not fully covered
    # silently recorded neighbouring messages (only in unpushed) also count toward ambiguity
    near = SENT_K2.replace("20:30:15.637", "20:30:50.000")
    assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [SENT_K2], "unpushed": [near]}, T_MAIL + 60, 3600, [CONV]) == "pending"


def test_is_klasso_mail_and_ids():
    # Guards: Klasso sender not recognised (duplicate push); school mail merely mentioning app.klasso.example treated as a
    # notification; password resets treated as notifications; links only in HTML not recognised.
    conf = W.load_conf()
    h = {"from_addr": KLASSO_FROM, "from_name": "Klasso", "subject": "x"}
    assert W.is_klasso_mail(h, {"text": BODY}, conf) and W.klasso_ids({"text": BODY}) == [CONV]
    assert not W.is_klasso_mail(h, {"text": "Reset your password: https://app.klasso.example/#/reset_password?t=abc"}, conf)
    spoof = {"from_addr": "promo@evil.example", "from_name": "Klasso", "subject": "x"}     # display-name spoofing: rejected
    assert not W.is_klasso_mail(spoof, {"text": BODY}, conf)
    html_only = {"text": "Claire Morgan sent you a message", "links": [f"https://app.klasso.example/messaging_app_redirect/c/{CONV}/"]}
    assert W.is_klasso_mail(h, html_only, conf) and W.klasso_ids(html_only) == [CONV]
    assert W.klasso_ids({"text": "https://app.klasso.example/c/conv.01abcdefgh12/"}) == ["conv.01abcdefgh12"]     # lowercase ids extracted too
    assert W.klasso_ids({"text": "https://app.klasso.example/c/conv.01ab-cd_ef-gh12/"}) == ["conv.01ab-cd_ef-gh12"]   # ids with - / _ extracted in full
    school = {"from_addr": "office@exampleschool.example", "from_name": "EXS Office", "subject": "x"}
    assert not W.is_klasso_mail(school, {"text": "see https://app.klasso.example/ for photos"}, conf)


def test_parse_body_keeps_klasso_links_from_html_part():
    # Guards: plain-text body chosen while links exist only in HTML -> links lost, notification not recognised, no conversation id.
    from services.gmail_watch import imapfetch as IM
    raw = (b"From: Klasso <do-not-reply@notifications.klasso.example>\r\nSubject: New Message\r\nMIME-Version: 1.0\r\n"
           b"Content-Type: multipart/alternative; boundary=B\r\n\r\n--B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
           b"Claire Morgan sent you a message about the November newsletter for K2 families.\r\n--B\r\n"
           b"Content-Type: text/html; charset=utf-8\r\n\r\n<a href=\"https://app.klasso.example/messaging_app_redirect/c/"
           + CONV.encode() + b"/\">Open</a>\r\n--B--\r\n")
    assert W.klasso_ids(IM.parse_body(raw)) == [CONV]


# ---------------------------------------------------------------- replay: newsletter double push

def test_replay_1107_pair_only_one_push_and_it_goes_to_exs_group(tmp_path):
    # Guards: without cross-source dedupe the Gmail copy is pushed again (2 pushes); klasso category routed back to DMs ->
    # the single push is not in the EXS group.
    ss = KlassoState(ok_ts=datetime(2026, 11, 7, 20, 15, tzinfo=timezone.utc).timestamp())
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    ss.msg_seen.append(SENT_K2)                             # that round pushed the K2 newsletter and recorded the sent: identity
    ss.ok_ts = datetime(2026, 11, 7, 20, 30, tzinfo=timezone.utc).timestamp()   # that round started before the mail (20:30:18)
    assert run_at(e, p, at(20, 43), ss) == 0                # 20:43: evidence exists but no complete round after the mail yet -> wait, do not push
    assert e.pushes == [] and MID in W.load_state(p)["defer"]
    ss.ok_ts = ROUND_1345                                   # next round completes
    assert run_at(e, p, at(20, 50), ss) == 0                # 20:50: matched -> dropped, not pushed
    st = W.load_state(p)
    assert e.pushes == [] and st["defer"] == {} and MID in st["seen"]
    # The single remaining push (klasso-watch, category=klasso) uses the production category table: goes to the "EXS"
    # family group, no DMs, read back from the group.
    t = notifycat.load()
    fs = _ChatFs()
    res = NF.deliver(t.categories["klasso"], t, title="Klasso·消息:K2 班 11 月通讯", body="正文", rid="klasso-f1d42e036a31",
                     reg=None, fs_for=lambda bot: fs, sdir=tmp_path)
    assert [(d["to"], d["via"], d["chat_id"], d["readback"]) for d in res.deliveries] == \
        [("chat", "chat", "oc_example_family_group", "ok")]
    assert all(idt == "chat_id" for _, idt, *_ in fs.sent)


def test_mail_before_klasso_watch_waits_then_dropped_when_it_processes(tmp_path):
    # Guards: pushing immediately when the mail arrives before klasso-watch (its later push = duplicate); falling back after it handled it.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    assert run_at(e, p, at(20, 32), ss) == 0
    assert e.pushes == [] and MID in W.load_state(p)["defer"]
    ss.msg_seen.append(SENT_K2)
    run_at(e, p, at(20, 50), ss)
    assert e.pushes == [] and W.load_state(p)["defer"] == {}


def test_klasso_never_processes_mail_is_fallback_pushed_once_into_group(tmp_path):
    # Guards: not pushing the mail when klasso-watch failed / only saw older messages (missed); fallback pushed more than once;
    # fallback sent as DMs.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    run_at(e, p, at(20, 43), ss)
    run_at(e, p, at(21, 10), ss)
    assert e.pushes == []
    assert run_at(e, p, at(21, 31), ss) == 0
    assert len(e.pushes) == 1 and e.pushes[0][3] == ["group"] and W.FALLBACK_NOTE in e.pushes[0][1]
    run_at(e, p, at(21, 41), ss)
    assert len(e.pushes) == 1 and W.load_state(p)["defer"] == {}


def test_late_mail_not_processed_pushes_immediately(tmp_path):
    # Guards: Gmail read it an hour late and klasso-watch never handled it -> still waiting (or not pushing).
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    assert run_at(e, p, at(21, 40), ss) == 0
    assert len(e.pushes) == 1 and e.pushes[0][3] == ["group"] and W.FALLBACK_NOTE in e.pushes[0][1]


def test_fallback_push_failure_retries_next_round_without_duplicate(tmp_path):
    # Guards: dropping the record when the fallback push fails (missed) / no retry after failure.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    run_at(e, p, at(20, 43), ss)
    e.push_status = {"group": "failed"}
    assert run_at(e, p, at(21, 31), ss) == 1 and MID in W.load_state(p)["defer"]
    e.push_status = {}
    assert run_at(e, p, at(21, 41), ss) == 0
    assert len(e.pushes) == 2 and W.load_state(p)["defer"] == {}


# ---------------------------------------------------------------- calendar

def test_deferred_mail_writes_calendar_only_after_verdict(tmp_path):
    # Guards: a deferred mail writes the calendar immediately (if later dropped, nobody knows about the new event); or the
    # calendar write is lost once klasso-watch handles it (klasso-watch does not write calendars).
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.verdict = dict(HERO)
    e.conn.mails[28300] = klasso_mail(text=HERO_TEXT)
    run_at(e, p, at(20, 32), ss)
    assert e.cals == [] and W.load_state(p)["defer"][MID]["cal"]["title"] == "Hero Day"
    ss.msg_seen.append(SENT_K2)
    run_at(e, p, at(20, 50), ss)                            # body already pushed by klasso-watch: calendar written once, group gets one extra line
    assert len(e.cals) == 1 and len(e.pushes) == 1 and e.pushes[0][1].startswith(W.CAL_DONE) and e.pushes[0][3] == ["group"]
    run_at(e, p, at(21, 0), ss)
    assert len(e.cals) == 1 and len(e.pushes) == 1


def test_deferred_mail_fallback_writes_calendar_into_pushed_text(tmp_path):
    # Guards: calendar not written on fallback push / written again when a failed resend is retried.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.verdict = dict(HERO)
    e.conn.mails[28300] = klasso_mail(text=HERO_TEXT)
    run_at(e, p, at(20, 32), ss)
    e.push_status = {"group": "failed"}
    run_at(e, p, at(21, 31), ss)
    e.push_status = {}
    run_at(e, p, at(21, 41), ss)
    assert len(e.cals) == 1 and len(e.pushes) == 2 and W.CAL_DONE in e.pushes[1][1]


def test_covered_mail_still_writes_calendar_and_notes_it(tmp_path):
    # Guards: skipping mail already pushed by klasso-watch, so auto-writable school events never reach the calendar.
    ss = KlassoState([SENT_K2])
    e, p = baseline(tmp_path, ss)
    e.verdict = dict(HERO)
    e.conn.mails[28300] = klasso_mail(text=HERO_TEXT)
    run_at(e, p, at(20, 50), ss)
    assert len(e.cals) == 1 and len(e.pushes) == 1 and e.pushes[0][1].startswith(W.CAL_DONE)


def test_covered_mail_suggestion_is_noted(tmp_path):
    # Guards: when the calendar step only yields a suggestion (not confident enough to auto-write), covered mail swallows it.
    ss = KlassoState([SENT_K2])
    e, p = baseline(tmp_path, ss)
    e.verdict = {"calendar": {"action": "create", "confidence": "low", "title": "Hero Day", "date": "2026-11-13", "start": "08:30"}}
    e.conn.mails[28300] = klasso_mail(text=HERO_TEXT)
    run_at(e, p, at(20, 50), ss)
    assert e.cals == [] and len(e.pushes) == 1 and "建议加入家庭出行日历" in e.pushes[0][1]


def test_covered_mail_calendar_failure_is_told_and_note_retried_until_sent(tmp_path):
    # Guards: the notice is swallowed when a covered mail's calendar write failed / is unknown; the extra line is lost forever if unsent.
    ss = KlassoState([SENT_K2])
    e, p = baseline(tmp_path, ss)
    e.verdict = dict(HERO)
    e.cal_status = "failed"
    e.push_status = {"group": "failed"}
    e.conn.mails[28300] = klasso_mail(text=HERO_TEXT)
    assert run_at(e, p, at(20, 50), ss) == 1
    assert len(e.pushes) == 1 and "没写成" in e.pushes[0][1] and W.load_state(p)["notes"]
    assert run_at(e, p, at(21, 0), ss) == 1                 # not sent yet: exit code 1 this round, keep retrying
    e.push_status = {}
    assert run_at(e, p, at(21, 10), ss) == 0
    assert len(e.pushes) == 3 and W.load_state(p)["notes"] == {}


def test_late_mail_not_processed_can_still_write_calendar(tmp_path):
    # Control (guards against the calendar fixtures above never reaching the create branch): a late mail not handled
    # by klasso-watch writes the calendar and pushes as usual.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.verdict = dict(HERO)
    e.conn.mails[28300] = klasso_mail(text=HERO_TEXT)
    run_at(e, p, at(21, 40), ss)
    assert len(e.cals) == 1 and len(e.pushes) == 1


# ---------------------------------------------------------------- routing / misc

def test_non_child_mail_still_alex_only_and_child_mail_group(tmp_path):
    # Guards: non-child mail going to the family group / the spouse; child mail DM'd to both parents again.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.conn.mails[2] = msg("<2@x>", frm="billing@sunlife.ca", subj="Statement")
    e.conn.mails[3] = msg("<3@x>", frm="office@exampleschool.example", subj="Field trip")
    run_at(e, p, at(21, 0), ss)
    assert [x[3] for x in e.pushes] == [["alex"], ["group"]]


def test_push_all_maps_group_to_gmail_child_without_to_and_alex_to_gmail():
    # Guards: child mail still using category=gmail with to (= DM); non-child mail without to=alex (fans out via the category table).
    calls = []

    def push(title, body, cat, rid, **kw):
        calls.append((cat, rid, kw.get("to", "")))
        return "succeeded"
    W.push_all("t", "b", "gmail-x", actors=("group",), push=push)
    W.push_all("t", "b", "gmail-y", actors=("alex",), push=push)
    W.push_all("t", "b", "gmail-z", actors=("course",), push=push)     # extracurricular courses -> gmail.course group, no to
    assert calls == [("gmail.child", "gmail-x:group", ""), ("gmail", "gmail-y:alex", "alex"), ("gmail.course", "gmail-z:course", "")]


def test_deferred_images_kept_and_sent_on_fallback_then_cleaned(tmp_path):
    # Guards: fallback push loses images selected before the grace period / copies not deleted after pushing.
    d = tmp_path / "defer" / "gmail-x"
    d.mkdir(parents=True)
    (d / "img1.png").write_bytes(b"x")
    state = {"defer": {"<m>": {"ts": T_MAIL, "title": "t", "text": "b", "actors": ["group"], "rid": "gmail-x",
                               "images": [[str(d / "img1.png"), "通讯页"]]}}, "sent": {}, "notes": {}}
    got = []

    def push(title, body, rid, images, skip, actors):
        got.append([(p.name, c) for p, c in images])
        return {a: "succeeded" for a in actors}
    assert W.resolve_deferred(state, lambda ts, ids=(): "down", push) == 0
    assert got == [[("img1.png", "通讯页")]] and state["defer"] == {} and d.exists()   # images not deleted until state is saved
    W.empty_trash(state)
    assert not d.exists()


def test_defer_queue_is_never_truncated():
    # Guards: silently dropping the oldest deferred mail when too many wait (already marked seen, UID advanced, never falls back).
    state = {"defer": {f"<{i}>": {"ts": T_MAIL, "title": f"t{i}", "text": "b", "actors": ["group"], "rid": f"r{i}"} for i in range(80)},
             "sent": {}, "notes": {}}
    sent = []
    W.resolve_deferred(state, lambda ts, ids=(): "down", lambda t, b, r, i, s, a: sent.append(t) or {"group": "succeeded"})
    assert len(sent) == 80


class _ChatFs:
    def __init__(self):
        self.sent = []

    def send_card(self, rid, card, *, key, id_type="open_id"):
        from gideon.connectors.feishu import FeishuError
        err = FeishuError("card rejected")
        err.api = True
        raise err

    def send_text(self, rid, text, *, key, id_type="open_id"):
        self.sent.append((rid, id_type, text, key))
        return {"message_id": "om_1", "thread_id": ""}

    send_post = None

    def get_message_raw(self, mid):
        return {"message_id": mid, "chat_id": self.sent[-1][0]}


def test_neighbour_message_in_same_conv_minutes_apart_is_not_covered():
    # Guards: another message in the same conversation handled minutes earlier makes this mail's new message look handled.
    for t in ("20:27:40.000", "20:29:35.000", "20:30:05.000"):   # another message 2.5 min / 43 s / 13 s earlier
        near = SENT_K2.replace("20:30:15.637", t)
        assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [near]}, T_MAIL + 60, 3600, [CONV]) == "pending"


def test_deferred_calendar_mail_has_no_contradicting_deadline_line(tmp_path):
    # Guards: a deferred mail first stores "deadline reminder (not auto-written)" and the fallback appends "written",
    # making the push contradict itself.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.verdict = {**HERO, "deadline": "2026-11-13"}
    e.conn.mails[28300] = klasso_mail(text=HERO_TEXT)
    run_at(e, p, at(20, 32), ss)
    assert "未自动写入" not in W.load_state(p)["defer"][MID]["text"]


def test_one_klasso_message_only_covers_one_mail(tmp_path):
    # Guards: two notification mails for adjacent messages in one conversation both cancelled by one handled message (second missed).
    ss = KlassoState([SENT_OLD, SENT_K2])
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    e.conn.mails[28301] = klasso_mail(mid="<ss2@amazonses.com>")      # another mail, same conversation and time
    run_at(e, p, at(20, 43), ss)
    st = W.load_state(p)
    assert st["ss_claimed"] == [SENT_K2] and "<ss2@amazonses.com>" in st["defer"] and MID not in st["defer"]


def test_klasso_self_check_blocked_message_is_not_covered():
    # Guards: a message blocked by klasso-watch's self-check (marked seen but not pushed to the family) also swallows the Gmail mail.
    assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [SENT_K2], "unpushed": [SENT_K2]}, T_MAIL + 60, 3600, [CONV]) == "pending"


def test_claim_only_when_mail_finishes_not_on_model_retry(tmp_path):
    # Guards: claiming evidence before a model-failure retry -> next round the same mail fails to match its own evidence and
    # is pushed as a fallback (duplicate).
    ss = KlassoState([SENT_K2])
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    e.qwen = False
    assert run_at(e, p, at(20, 43), ss) == 1 and W.load_state(p)["ss_claimed"] == []
    e.qwen = True
    assert run_at(e, p, at(20, 53), ss) == 0
    assert e.pushes == [] and W.load_state(p)["ss_claimed"] == [SENT_K2]


def test_burst_in_same_conv_is_ambiguous_and_never_covered():
    # Guards: two back-to-back messages in one conversation (one or both handled): the mail is matched to the wrong one -> may be missed.
    a = SENT_K2
    b = SENT_K2.replace("20:30:15.637", "20:30:40.000")
    assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [a, b]}, T_MAIL + 60, 3600, [CONV]) == "pending"
    assert W.klasso_verdict(T_MAIL, {**OK, "msg_seen": [b]}, T_MAIL + 60, 3600, [CONV]) == "pending"     # only the other message: outside the 30 s window


def test_legacy_defer_record_without_ids_recovers_them_from_text():
    # Guards: pre-upgrade deferred records lack ids, so after the grace period something klasso-watch already pushed is pushed again.
    state = {"defer": {MID: {"ts": T_MAIL, "title": "t", "text": f"链接:https://app.klasso.example/messaging_app_redirect/c/{CONV}/",
                             "actors": ["group"], "rid": "r"}}, "sent": {}, "notes": {}}
    pushed = []
    W.resolve_deferred(state, lambda ts, ids=(): W.klasso_verdict(ts, {**OK, "msg_seen": [SENT_K2]}, T_MAIL + 7200, 3600, ids),
                       lambda *a: pushed.append(a) or {"group": "succeeded"})
    assert pushed == [] and state["defer"] == {}


def test_fallback_failed_then_covered_still_tells_calendar_result(tmp_path):
    # Guards: fallback wrote the calendar but the push failed; next round klasso-watch matches -> record dropped, the group
    # never learns the calendar was written.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.verdict = dict(HERO)
    e.conn.mails[28300] = klasso_mail(text=HERO_TEXT)
    run_at(e, p, at(20, 32), ss)
    e.push_status = {"group": "failed"}
    run_at(e, p, at(21, 31), ss)                            # grace period over: calendar written + fallback push fails
    e.push_status = {}
    ss.msg_seen.append(SENT_K2)                             # klasso-watch handles it afterwards
    run_at(e, p, at(21, 41), ss)
    assert len(e.cals) == 1 and e.pushes[-1][1].startswith(W.CAL_DONE) and W.load_state(p)["defer"] == {}


def test_new_note_not_sent_makes_round_exit_1(tmp_path):
    # Guards: a newly recorded calendar note fails to send but the round reports success (invisible to monitoring).
    ss = KlassoState([SENT_K2])
    e, p = baseline(tmp_path, ss)
    e.verdict = dict(HERO)
    e.push_status = {"group": "failed"}
    e.conn.mails[28300] = klasso_mail(text=HERO_TEXT)
    assert run_at(e, p, at(20, 50), ss) == 1 and W.load_state(p)["notes"]


def test_evidence_needs_a_full_klasso_round_after_the_mail():
    # Guards: accepting evidence before a complete klasso-watch round after the mail -> adjacent messages split by a fetch are
    # mismatched (missed).
    assert W.klasso_verdict(T_MAIL, {**OK, "ok_ts": T_MAIL - 18, "msg_seen": [SENT_K2]}, T_MAIL + 60, 3600, [CONV]) == "pending"
    assert W.klasso_verdict(T_MAIL, {**OK, "ok_ts": T_MAIL + 61, "msg_seen": [SENT_K2]}, T_MAIL + 120, 3600, [CONV]) == "handled"


def test_unopened_you_conv_round_voids_evidence(tmp_path):
    # Guards: the teacher sends two messages back to back (msg1 recorded by some round; msg2 not yet fetched), then a parent
    # replies and the list preview becomes "You: ..." -> klasso-watch skips the conversation, msg2 never gets recorded,
    # yet ok_ts advances; msg2's notification mail is cancelled by msg1's evidence -> msg2 never pushed.
    # Design: klasso-watch records rounds with unopened "You:" conversations in blind_ts ([skip time, start of the most
    # recent earlier non-blind complete round]); gmail rejects evidence when a blind round could hide messages near the mail.
    mail2 = datetime(2026, 11, 7, 20, 30, 24, tzinfo=timezone.utc).timestamp()
    sst = {**OK, "msg_seen": [SENT_K2]}
    assert W.klasso_verdict(mail2, sst, mail2 + 60, 3600, [CONV]) == "handled"                    # no blind round: accepted as before (no collateral damage)
    blind = {**sst, "blind_ts": [at(20, 35).timestamp()]}
    assert W.klasso_verdict(mail2, blind, mail2 + 60, 3600, [CONV]) == "pending"
    assert W.klasso_verdict(mail2, blind, mail2 + 3601, 3600, [CONV]) == "down"
    early = {**sst, "blind_ts": [[mail2 - W.BLIND_W - 1, 0]]}                                   # blind round before the window: later new messages change the signature and get opened
    assert W.klasso_verdict(mail2, early, mail2 + 60, 3600, [CONV]) == "handled"
    # Same-minute identical reply (signature equals the previous round, so that round is not blind): hidden in the
    # previous blind round -- that blind round is less than a minute before msg2 and must still count.
    same_min = {**sst, "blind_ts": [[mail2 - W.AMBIG_S - 20, 0]]}
    assert W.klasso_verdict(mail2, same_min, mail2 + 60, 3600, [CONV]) == "pending"
    # A non-blind complete round later than the mail precedes the blind round: it already read messages near the mail,
    # so later "You:" blind rounds in other conversations no longer negate the evidence (fewer duplicate fallbacks).
    later = {**sst, "blind_ts": [[at(20, 50).timestamp(), at(20, 45).timestamp()]]}
    assert W.klasso_verdict(mail2, later, mail2 + 60, 3600, [CONV]) == "handled"
    near_clean = {**sst, "blind_ts": [[at(20, 50).timestamp(), mail2 + 30]]}                    # that complete round is too close to the mail (same-minute label): does not count
    assert W.klasso_verdict(mail2, near_clean, mail2 + 60, 3600, [CONV]) == "pending"
    # After the round where the signature first became "You:" (blind), the signature stays known and later rounds are
    # complete; another conversation goes blind: the first blind round still negates the evidence.
    chain = {**sst, "blind_ts": [[mail2 + 26, at(20, 15).timestamp()], [at(21, 30).timestamp(), at(21, 15).timestamp()]]}
    assert W.klasso_verdict(mail2, chain, mail2 + 60, 3600, [CONV]) == "pending"
    # Truncated blind rounds: klasso-watch moves the ledger start past the span they could cover (BLIND_REACH_S);
    # gmail rejects by that start.
    reach = W.SW.BLIND_REACH_S
    assert reach >= W.BLIND_W + 1
    folded = {**sst, "blind_ts": [], "unpushed_since": (mail2 - W.BLIND_W) + reach}
    assert W.klasso_verdict(mail2, folded, mail2 + 60, 3600, [CONV]) == "pending"
    old = {k: v for k, v in sst.items() if k != "blind_ts"}                                      # old klasso-watch did not keep this ledger: ambiguous, rejected
    assert W.klasso_verdict(mail2, old, mail2 + 60, 3600, [CONV]) == "pending"
    # End to end: Gmail handles only msg2's mail -> not skipped, enters fallback wait
    ss = KlassoState([SENT_OLD, SENT_K2])
    ss.blind = [at(20, 35).timestamp()]
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28301] = msg("<ss2@amazonses.com>", frm=KLASSO_FROM, subj="New Message from Claire Morgan", text=BODY,
                              date="Sat, 7 Nov 2026 20:30:24 +0000")
    run_at(e, p, at(20, 43), ss)
    st = W.load_state(p)
    assert st["ss_claimed"] == [] and "<ss2@amazonses.com>" in st["defer"]


def test_stale_deferred_calendar_is_not_written():
    # Guards: after days of downtime / retries, still writing calendar events whose date has passed.
    state = {"defer": {MID: {"ts": T_MAIL, "ids": [CONV], "title": "t", "text": "b", "actors": ["group"], "rid": "r",
                             "cal": {"title": "Hero Day", "date": "2026-11-13", "start": "08:30"}}}, "sent": {}, "notes": {}, "cal": {}}
    cals = []
    W.resolve_deferred(state, lambda ts, ids=(): "down", lambda *a: {"group": "succeeded"},
                       lambda p, r: cals.append(p) or ("succeeded", ""), today=datetime(2026, 11, 20).date())
    assert cals == []


def _klasso_t():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("klasso_watch_t", Path(W.KLASSO_DIR) / "test_watch.py")
    T = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(T)
    return T


def test_klasso_watch_ok_ts_only_on_complete_round(tmp_path):
    # Guards: advancing ok_ts in a round where content failed to push / was deferred / only a shell was fetched / the API
    #   failed and scraping was used (no sent: identity) -> gmail assumes adjacent messages were all captured.
    import json
    T = _klasso_t()
    sp = tmp_path / "seen.json"

    def ok():
        return json.loads(sp.read_text()).get("ok_ts", 0)

    def api_conv(cid, i):
        m = {"id": f"m.{cid}", "sender": "Teacher", "sender_id": "person.t", "created": f"2026-11-07T21:0{i % 10}:00+00:00",
             "when": "Nov 7, 2026", "text": f"Message number {i} about the class trip for {cid}.", "attachments": []}
        return {"sig": f"S.{cid}", "id": cid, "full": m["text"], "images": [], "api": [m]}

    def seed(cids):
        st = json.loads(sp.read_text())
        st["api_convs"] = sorted(set(st.get("api_convs", [])) | set(cids))
        sp.write_text(json.dumps(st))
    e = T.Env(tmp_path, T.data(sigs=["A"]))
    e.run(now=lambda: at(20, 0))
    e.run(now=lambda: at(20, 15))
    assert ok() == at(20, 15).timestamp()
    seed(["conv.K2"])
    e.d = T.data(convs=[api_conv("conv.K2", 1)], sigs=["S.conv.K2"])
    e.push_status = "failed"
    assert e.run(now=lambda: at(20, 30)) == 1 and ok() == at(20, 15).timestamp()
    e.push_status = "succeeded"
    assert e.run(now=lambda: at(20, 45)) == 0 and ok() == at(20, 45).timestamp()
    e.d = T.data(convs=[{"sig": "S1", "id": "conv.ann", "full": T.SHELL_1, "images": []}], sigs=["S1"])
    assert e.run(now=lambda: at(21, 0)) == 0 and ok() == at(20, 45).timestamp()          # only a shell fetched
    e.d = T.data(convs=[T._conv("Ms. B |11/07/2026 at 1:00 PM\n\nWeb path only message about pizza day.", "W1")], sigs=["W1"])
    assert e.run(now=lambda: at(21, 5)) == 0 and ok() == at(20, 45).timestamp()          # API read failed, fell back to scraping
    n = T.W.MAX_UNITS + 1
    cids = [f"conv.X{i}" for i in range(n)]
    seed(cids)
    e.d = T.data(convs=[api_conv(c, i) for i, c in enumerate(cids)], sigs=[f"S.{c}" for c in cids])
    assert e.run(now=lambda: at(21, 15)) == 0 and ok() == at(20, 45).timestamp()         # deferred to next round
    assert e.run(now=lambda: at(21, 30)) == 0 and ok() == at(21, 30).timestamp()


def test_klasso_watch_records_blind_round_for_unopened_you_conv(tmp_path):
    # Guards: a round with a changed-signature "You: ..." conversation left unopened does not record blind_ts (gmail trusts
    #   it -> missed push); or pre-upgrade state (no blind_ts) does not move the ledger start to the upgrade time; or
    #   truncated blind rounds do not move the start; or a blind round lacks "most recent earlier non-blind complete
    #   round" / is itself treated as a non-blind complete round (wrong upper bound in gmail).
    import json
    T = _klasso_t()
    sp = tmp_path / "seen.json"

    def st():
        return json.loads(sp.read_text())
    e = T.Env(tmp_path, T.data(sigs=["A"]))
    e.run(now=lambda: at(20, 0))
    legacy = st()
    legacy.pop("blind_ts", None)
    legacy["unpushed_since"] = at(19, 0).timestamp()
    sp.write_text(json.dumps(legacy))
    e.run(now=lambda: at(20, 15))
    assert st()["blind_ts"] == [] and st()["unpushed_since"] == at(20, 15).timestamp()
    assert st()["ok_ts"] == at(20, 15).timestamp()
    e.d = {**T.data(sigs=["A", "Claire\n\nYou: thanks"]), "you_skipped": 1}
    assert e.run(now=lambda: at(20, 30)) == 0
    assert st()["blind_ts"] == [[at(20, 30).timestamp(), at(20, 15).timestamp()]]
    e.d = {**T.data(sigs=["A", "Claire\n\nYou: ok"]), "you_skipped": 1, "you_skipped_at": at(20, 32).timestamp()}
    e.run(now=lambda: at(20, 31))                                                          # list read only later: record the skip time, not the round start
    assert st()["blind_ts"] == [[at(20, 30).timestamp(), at(20, 15).timestamp()], [at(20, 32).timestamp(), at(20, 15).timestamp()]]
    s1 = st()
    s1["blind_ts"] = s1["blind_ts"][:1]
    sp.write_text(json.dumps(s1))
    e.d = T.data(sigs=["A", "Claire\n\nYou: ok"])
    e.run(now=lambda: at(20, 45))
    assert st()["blind_ts"] == [[at(20, 30).timestamp(), at(20, 15).timestamp()]]           # no longer blind: nothing added
    assert st()["clean_ts"] == at(20, 45).timestamp()
    e.d = {**T.data(sigs=["A", "Claire\n\nYou: bye"]), "you_skipped": 1}
    e.run(now=lambda: at(20, 50))
    assert st()["blind_ts"][-1] == [at(20, 50).timestamp(), at(20, 45).timestamp()] and st()["clean_ts"] == at(20, 45).timestamp()
    s0 = st()
    s0["blind_ts"] = [at(20, 30).timestamp() - i for i in range(T.W.BLIND_CAP + 3, 0, -1)] + [at(20, 30).timestamp()]   # old format (timestamp only)
    sp.write_text(json.dumps(s0))
    e.d = T.data(sigs=["A", "Claire\n\nYou: bye"])
    e.run(now=lambda: at(21, 0))
    assert st()["blind_ts"][-1] == [at(20, 30).timestamp(), 0]                              # old format reads as "previous complete round unknown"
    assert len(st()["blind_ts"]) == T.W.BLIND_CAP and st()["unpushed_since"] == at(20, 30).timestamp() - 500 + T.W.BLIND_REACH_S


def test_same_minute_same_reply_known_you_sig_still_voids_neighbor_evidence(tmp_path):
    # Scenario: teacher msg1 is opened and recorded (SENT_K2); a parent replies "ok"; the next round first sees the
    # preview "You: ok 8:30 PM" -> skipped, blind round recorded; teacher msg2 follows and the parent replies "ok" again in
    # the same minute -> list signature unchanged, so the next round skips by "known signature" without counting
    # you_skipped, and clean_ts / ok_ts advance; msg2 is never read.
    # Guards: later complete rounds erasing / changing the first blind round's upper bound, or gmail judging by clean_ts
    # instead of per blind round -> msg2's mail cancelled by msg1's evidence, never pushed.
    import json
    T = _klasso_t()
    sp = tmp_path / "seen.json"
    sig = "Ms. Claire\n\nYou: ok\n8:30 PM"

    def t(h, m, s):
        return datetime(2026, 11, 7, h, m, s, tzinfo=timezone.utc)
    e = T.Env(tmp_path, T.data(sigs=["A"]))
    e.run(now=lambda: at(20, 0))
    e.run(now=lambda: at(20, 15))                                                             # non-blind complete round
    s = json.loads(sp.read_text())
    s["msg_seen"] = [*s.get("msg_seen", []), SENT_K2]                                        # msg1 opened and recorded by a round
    s["unpushed_since"] = SINCE
    sp.write_text(json.dumps(s))
    e.d = {**T.data(sigs=["A", sig]), "you_skipped": 1, "you_skipped_at": t(20, 30, 20).timestamp()}
    e.run(now=lambda: t(20, 30, 19))                                                          # signature first becomes "You:" -> blind round
    e.d = T.data(sigs=["A", sig])                                                             # known signature: fetch_real does not count you_skipped
    e.run(now=lambda: t(20, 31, 30))
    sst = json.loads(sp.read_text())
    assert sst["clean_ts"] == t(20, 31, 30).timestamp() and sst["ok_ts"] == t(20, 31, 30).timestamp()   # complete round advances (scenario holds)
    mail2 = t(20, 30, 24).timestamp()                                                         # msg2's notification mail
    assert W.klasso_verdict(mail2, {**sst, "blind_ts": []}, mail2 + 80, 3600, [CONV]) == "handled"   # without the blind record it would be cancelled by msg1
    assert W.klasso_verdict(mail2, sst, mail2 + 80, 3600, [CONV]) == "pending"                # the first blind round still negates the evidence
    assert W.klasso_verdict(mail2, sst, mail2 + 3601, 3600, [CONV]) == "down"                 # grace period over -> mail pushed as fallback
    e.run(now=lambda: t(21, 30, 0))                                                           # more complete rounds do not erase it
    assert W.klasso_verdict(mail2, json.loads(sp.read_text()), mail2 + 3601, 3600, [CONV]) == "down"


def test_parse_body_keeps_late_klasso_link_after_many_others():
    # Guards: many other Klasso links (logo / settings / unsubscribe) precede the real message link in HTML, which gets cut off after 20.
    from services.gmail_watch import imapfetch as IM
    junk = "".join(f'<a href="https://app.klasso.example/settings/{i}">x</a>' for i in range(30))
    raw = (b"From: Klasso <do-not-reply@notifications.klasso.example>\r\nSubject: New Message\r\nMIME-Version: 1.0\r\n"
           b"Content-Type: multipart/alternative; boundary=B\r\n\r\n--B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
           + b"Claire Morgan sent you a message about the November newsletter for K2 families. " * 30 + b"\r\n--B\r\n"
           b"Content-Type: text/html; charset=utf-8\r\n\r\n" + junk.encode()
           + b'<a href="https://app.klasso.example/messaging_app_redirect/c/' + CONV.encode() + b'/">Open</a>\r\n--B--\r\n')
    assert W.klasso_ids(IM.parse_body(raw)) == [CONV]


def test_future_mail_date_is_clamped_to_now(tmp_path):
    # Guards: sender clock wrong, Date days in the future -> mail waits until then before fallback (family gets nothing meanwhile).
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    future = msg("<fut@x>", frm=KLASSO_FROM, subj="New Message", text=BODY, date="Fri, 13 Nov 2026 20:30:18 +0000")
    e.conn.mails[28301] = future
    run_at(e, p, at(20, 43), ss)
    assert W.load_state(p)["defer"]["<fut@x>"]["ts"] == at(20, 43).timestamp()


def test_klasso_watch_ok_ts_not_advanced_when_conv_list_truncated(tmp_path):
    # Guards: advancing ok_ts in a round whose conversation list exceeds the per-round open limit (later conversations may be unseen).
    import json
    T = _klasso_t()
    e = T.Env(tmp_path, T.data(sigs=["A"]))
    e.run(now=lambda: at(20, 0))
    e.run(now=lambda: at(20, 15))
    e.d = {**T.data(sigs=["A"]), "conv_truncated": True}
    e.run(now=lambda: at(20, 30))
    assert json.loads((tmp_path / "seen.json").read_text())["ok_ts"] == at(20, 15).timestamp()


def test_klasso_mail_judged_ad_still_goes_to_defer_even_without_config_list(tmp_path):
    # Guards: without klasso.example in the configured list, the model classifies Klasso mail as ads and drops it -> neither
    # pushed nor queued for fallback.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.verdict = {"kind": "ad"}
    e.conn.mails[28300] = klasso_mail()
    conf = W.load_conf()
    conf["child"] = {**conf["child"], "school": {**conf["child"]["school"], "domains": [d for d in conf["child"]["school"]["domains"] if d != "klasso.example"]}}
    W.run(now=at(20, 43), connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push,
          cal_write=e.cal_write, state_path=p, today=at(20, 43).date(), conf=conf, klasso_state=ss)
    assert MID in W.load_state(p)["defer"]


def test_pending_mail_family_day_line_survives_when_klasso_handles_later(tmp_path):
    # Guards: while the mail waits for klasso-watch the family day is already written and "added to calendar" lives only in the
    # stored body; klasso-watch then covers it -> body dropped, only cal_line sent -> the group never learns it was added.
    from datetime import date
    from gideon import school_family_day as F
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail(text=BODY + "\nFamily Morning: Nov. 25th")

    def fam(raw, mt, td):
        return [F.Result(d, "succeeded") for d in F.detect(raw, td, model_text=mt)]

    def go(now):
        return W.run(now=now, connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push,
                     cal_write=e.cal_write, state_path=p, today=now.date(), conf=W.load_conf(), klasso_state=ss, family_cal=fam)
    go(at(20, 32))
    assert e.pushes == [] and MID in W.load_state(p)["defer"]
    ss.msg_seen.append(SENT_K2)
    go(at(20, 50))
    assert len(e.pushes) == 1 and "已加日历:2026-11-25" in e.pushes[0][1] and e.pushes[0][3] == ["group"]
    assert W.load_state(p)["defer"] == {} and date(2026, 11, 25) > at(20, 50).date()


def test_deferred_fallback_push_keeps_original_mail():
    # Guards: after a Klasso mail enters the deferred queue, the fallback push loses the original mail -> replying in the thread
    # has to guess the address from the body.
    m = {"from_addr": "t@school.ca", "message_id": "<m@x>"}
    state = {"defer": {"<m@x>": {"ts": T_MAIL, "title": "t", "text": "b", "actors": ["group"], "rid": "r", "mail": m}},
             "sent": {}, "notes": {}}
    got = []

    def push(title, body, rid, images, skip, actors, **kw):
        got.append(kw.get("mail"))
        return {a: "succeeded" for a in actors}
    W.resolve_deferred(state, lambda ts, ids=(): "down", push)
    assert got == [m]


# ---------------------------------------------------------------- replay: a teacher's thank-you note pushed twice

K_MID = "<0101000000000000-00000000-0000-4000-8000-000000000000-000000@us-west-2.amazonses.com>"   # Message-ID in the captured shape
K_DATE = "Tue, 8 Dec 2026 15:17:45 +0000"
K_T = datetime(2026, 12, 8, 15, 17, 45, tzinfo=timezone.utc).timestamp()
K_CONV = "conv.01M62568RSJXDCXTR786F4AGFX"
K_TEACHER = "person.00000000-0000-4000-8000-000000000006"
K_CREATED = "2026-12-08T15:17:42.681000+00:00"                    # createDate of the sent: record in seen.json
K_BODY = ('(https://app.klasso.example) "Emma Clark: Dear K Families, Thank you so much for the lo..." "Dear K Families, Thank you so much '
          'for the lovely Christmas card and the Amazon giftcard. Sincerely, Mrs. Clark" '
          f'(https://app.klasso.example/messaging_app_redirect/c/{K_CONV}/) View Emma Clark’s Message')
K_OK_STUCK = 1796629506.304293                                    # ok_ts stuck since the previous day
K_SINCE = 1794239104.929221                                       # unpushed_since
K_BLIND = [[1796630504.0961292, 1796629506.304293]]               # last blind_ts entry (previous day; cannot hide this mail)


def _k_conv(*msgs):
    SA = W.SW.A
    people = json.dumps({"data": {"person1": {"person": {"id": K_TEACHER, "displayName": "Emma Clark"}}}})
    body = json.dumps({"data": {"conversation": {"conversation": {"id": K_CONV, "messagesConnection": {"edges": [
        {"message": {"id": mid, "contentPreview": text[:50], "createDate": created, "authorId": K_TEACHER, "isRemoved": False,
                     "content": text, "item": None}} for mid, text, created in msgs]}}}}})
    return SA.parse_captured([{"url": "u", "body": people}, {"url": "u", "body": body}])[K_CONV]


K_OLD = ("msg.01M5OLD", "Reminder: winter concert next week.", "2026-12-01T18:00:00.000000+00:00")
K_NEW = ("msg.01M8KINN", "Dear K Families, Thank you so much for the lovely Christmas card and the Amazon giftcard.", K_CREATED)


def _klasso_round_1208(tmp_path, *, conv_ok: bool = True):
    """Replay of a klasso-watch round: the teacher's conversation (first in the list, auto-opened by the panel) is fully
    read via the API and the new message pushed; list items 5-8 fail to open (conv_unopened=4) -> the round's ok_ts
    stays stuck. Returns seen.json after the push."""
    st = tmp_path / "klasso.json"
    st.write_text(json.dumps({"seen": [], "conv_sigs": [], "msg_seen": ["api:msg.01M5OLD"], "fails": 0, "alerted": {},
                              "ok_ts": K_OK_STUCK, "unpushed": [], "unpushed_since": K_SINCE, "blind_ts": K_BLIND,
                              "clean_ts": K_OK_STUCK, "api_convs": [K_CONV]}))
    d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "feed_images": [], "conv_unopened": 4,
         "convs": [{"sig": "Emma Clark\nAnnouncement from Emma Clark\n8:17 AM", "id": K_CONV, "full": "x", "images": [],
                    "api": _k_conv(K_OLD, K_NEW)}], "conv_sigs": ["Emma Clark\nAnnouncement from Emma Clark\n8:17 AM"]}
    pushed = []
    W.SW.run(fetch=lambda known: d, summarize=lambda items, today, images=(): {"title": "Clark 老师圣诞感谢函", "summary": "S"},
             push=lambda t, b, rid, images=(): (pushed.append(t), "succeeded")[1], state_path=st, today=datetime(2026, 12, 8).date(),
             sleep=lambda s: None, download=lambda urls, dest: ([], []), alert_push=lambda t, b, rid: "succeeded",
             now=lambda: datetime(2026, 12, 8, 15, 30, 15, tzinfo=timezone.utc))
    sst = json.loads(st.read_text())
    assert pushed == ["Klasso·消息:Clark 老师圣诞感谢函"] and sst["ok_ts"] == K_OK_STUCK     # same title as the observed push
    if not conv_ok:                                                  # pre-change shape: no per-conversation complete rounds
        sst.pop("conv_ok", None)
    return sst


def test_replay_1208_parker_mail_handled_by_conversation_coverage(tmp_path):
    # Guards: klasso-watch pushed this message, but other conversations failed to open and ok_ts stalled; gmail trusting only
    # the round ok_ts judges down after the grace period and pushes it again as a fallback (a visible duplicate).
    sst = _klasso_round_1208(tmp_path)
    assert sst["conv_ok"][K_CONV]["t"] == datetime(2026, 12, 8, 15, 30, 15, tzinfo=timezone.utc).timestamp()
    assert W.klasso_verdict(K_T, sst, K_T + 2 * 3600, 3600, [K_CONV]) == "handled"
    (tmp_path / "x").mkdir()
    old = _klasso_round_1208(tmp_path / "x", conv_ok=False)
    assert W.klasso_verdict(K_T, old, K_T + 2 * 3600, 3600, [K_CONV]) == "down"          # ok_ts only: fallback (the original bug)


def test_replay_1208_parker_end_to_end_not_pushed_twice(tmp_path):
    # Guards: klasso-watch pushed the message and gmail pushes its notification mail again (duplicate); or the body still goes
    # to the group after judging handled.
    sst = _klasso_round_1208(tmp_path)
    ss = lambda: sst
    e, p = baseline(tmp_path, ss)
    e.conn.mails[29056] = msg(K_MID, frm=KLASSO_FROM, subj="New Message from Emma Clark", text=K_BODY, date=K_DATE)
    t = datetime(2026, 12, 8, 15, 40, tzinfo=timezone.utc)
    run_at(e, p, t, ss)
    run_at(e, p, t.replace(hour=16, minute=30), ss)
    assert e.pushes == [] and W.load_state(p)["defer"] == {}


def test_conv_ok_of_other_conversation_or_too_early_is_not_evidence():
    # Guards: another conversation's conv_ok counting as this mail's complete round; or conv_ok earlier than the mail (that round
    # lacked it) counting; or a malformed conv_ok raising.
    base = {"ok_ts": K_OK_STUCK, "unpushed_since": K_SINCE, "blind_ts": K_BLIND, "msg_seen": [f"sent:{K_CONV}|{K_TEACHER}|{K_CREATED}"]}
    ok = {"t": K_T + 600, "old": K_T - 86400, "n": 20}
    assert W.klasso_evidence(K_CONV, K_T, {**base, "conv_ok": {K_CONV: ok}})
    assert not W.klasso_evidence(K_CONV, K_T, {**base, "conv_ok": {"conv.01OTHER0000000": ok}})
    assert not W.klasso_evidence(K_CONV, K_T, {**base, "conv_ok": {K_CONV: {**ok, "t": K_T + 30}}})   # less than 60 s after the mail
    assert not W.klasso_evidence(K_CONV, K_T, {**base, "conv_ok": {K_CONV: {"t": "x", "old": 0, "n": 1}}})
    assert not W.klasso_evidence(K_CONV, K_T, {**base, "conv_ok": {K_CONV: K_T + 600}})            # old format / malformed
    assert not W.klasso_evidence(K_CONV, K_T, {**base, "conv_ok": [K_CONV]})
    # The page (latest 20 on first screen) is full and its earliest item is later than mail-60s: neighbouring messages
    # near the mail may be off-page -> rejected
    assert not W.klasso_evidence(K_CONV, K_T, {**base, "conv_ok": {K_CONV: {**ok, "old": K_T - 30}}})
    # Less than half a page = the whole conversation is present (the announcement conversation has one message): accepted
    assert W.klasso_evidence(K_CONV, K_T, {**base, "conv_ok": {K_CONV: {**ok, "old": K_T - 3, "n": 1}}})


def test_fallback_note_says_missed_only_when_msg_seen_has_nothing_near():
    # Guards: klasso-watch did record (push) this conversation's message around the mail time, yet the fallback note says the
    # watcher missed it; or it says "maybe duplicate" when truly missed / other conversation / an hour earlier.
    sent = f"sent:{K_CONV}|{K_TEACHER}|{K_CREATED}"
    assert W.fallback_note(K_T, {"msg_seen": [sent]}, [K_CONV]) == W.MAYBE_DUP_NOTE and "没抓到" not in W.MAYBE_DUP_NOTE
    assert W.fallback_note(K_T, {"msg_seen": []}, [K_CONV]) == W.FALLBACK_NOTE
    assert W.fallback_note(K_T, {"msg_seen": [], "unpushed": [sent]}, [K_CONV]) == W.MAYBE_DUP_NOTE    # silently recorded / missing attachments / unknown: it was seen too
    assert W.fallback_note(K_T, {"msg_seen": [sent.replace(K_CONV, "conv.01OTHER0000000")]}, [K_CONV]) == W.FALLBACK_NOTE
    assert W.fallback_note(K_T + 3600, {"msg_seen": [sent]}, [K_CONV]) == W.FALLBACK_NOTE      # the one an hour earlier does not count


def test_deferred_fallback_uses_maybe_dup_note_when_klasso_recorded_it(tmp_path):
    # Guards: the fallback push (still unmatched after the grace period, e.g. two adjacent messages -> ambiguous) hard-codes
    # "watcher missed it", wrongly blaming klasso-watch.
    ss = KlassoState(msg_seen=(SENT_OLD, SENT_K2, SENT_K2.replace("20:30:15.637", "20:30:40.000")))   # two messages within 25 s in one conversation: ambiguous
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    run_at(e, p, at(20, 43), ss)
    run_at(e, p, at(21, 31), ss)
    assert len(e.pushes) == 1 and W.MAYBE_DUP_NOTE in e.pushes[0][1] and W.FALLBACK_NOTE not in e.pushes[0][1]


def test_fallback_note_fixed_once_so_retry_body_is_identical(tmp_path):
    # Guards: fallback push fails / crashes before saving, and the next round recomputes the note from the new klasso ledger ->
    # body changes, the executor rejects the same request_id, and the mail is never delivered.
    ss = KlassoState()
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    run_at(e, p, at(20, 43), ss)
    e.push_status = {"group": "failed"}
    run_at(e, p, at(21, 31), ss)
    assert W.load_state(p)["defer"][MID]["note"] == W.FALLBACK_NOTE
    ss.msg_seen += [SENT_K2, SENT_K2.replace("20:30:15.637", "20:30:40.000")]   # later the ledger shows two adjacent messages (ambiguous, still unmatched)
    e.push_status = {}
    run_at(e, p, at(21, 41), ss)
    assert len(e.pushes) == 2 and e.pushes[0][1] == e.pushes[1][1] and W.FALLBACK_NOTE in e.pushes[1][1]


def test_legacy_defer_without_note_key_keeps_old_note(tmp_path):
    # Guards: a pre-upgrade defer record (no note key; may already have been pushed with the old note, state.sent not necessarily
    # set) gets re-annotated "maybe duplicate" from the new ledger -> body changes, executor rejects the same request_id,
    # the record never clears.
    ss = KlassoState(msg_seen=(SENT_OLD, SENT_K2, SENT_K2.replace("20:30:15.637", "20:30:40.000")))
    e, p = baseline(tmp_path, ss)
    e.conn.mails[28300] = klasso_mail()
    run_at(e, p, at(20, 43), ss)
    st = W.load_state(p)
    assert st["defer"][MID]["note"] == ""                      # created after upgrade: has a note key (empty = undecided)
    del st["defer"][MID]["note"]                               # make it look pre-upgrade
    W.save_state(p, st)
    run_at(e, p, at(21, 31), ss)
    assert len(e.pushes) == 1 and W.FALLBACK_NOTE in e.pushes[0][1] and W.MAYBE_DUP_NOTE not in e.pushes[0][1]
