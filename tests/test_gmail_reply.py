# -*- coding: utf-8 -*-
"""gmail.send_reply: Alex only, one recipient, threaded on the original, request_id idempotency, Sent read-back.
IMAP / SMTP are fakes sharing one fake mailbox world (SMTP delivery → lands in Sent), ⛔ no network.
Asserted failure messages are the Chinese texts relayed to Alex."""
from __future__ import annotations

import email
import imaplib
import smtplib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon.connectors import gmail as G
from gideon.core.executor import Executor
from gideon.core.store import Store

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 9, 9, 0, tzinfo=ZoneInfo("America/Vancouver"))
PW = "app-pw-SECRET-123"
TEACHER = "teacher.jamie@example.org"
ORIG_ID = "<CAbc123@mail.gmail.com>"


def _raw(frm, to, subject, mid, refs="", reply_to=""):
    h = f"From: Jamie <{frm}>\r\nTo: {to}\r\nSubject: {subject}\r\nMessage-ID: {mid}\r\n"
    if refs:
        h += f"References: {refs}\r\n"
    if reply_to:
        h += f"Reply-To: {reply_to}\r\n"
    return (h + "\r\n").encode()


class World:
    """Fake Gmail: two boxes, All Mail / Sent, uid → raw message."""

    def __init__(self):
        self.boxes = {G.ALL: {100: _raw(TEACHER, G.USER, "Piano lesson tomorrow", ORIG_ID, refs="<root@x>")}, G.SENT: {}}
        self.sent: list = []
        self.selects: list = []
        self.smtp_fail: str = ""          # connect / login / refuse / after
        self.sent_lands = True            # whether delivered mail lands in Sent (for read-back mismatch tests)
        self.passwords: list = []

    def imap(self, host, port, timeout=None):
        assert (host, port) == (G.IMAP_HOST, G.IMAP_PORT)
        return FakeIMAP(self)

    def smtp(self, host, port, timeout=None):
        assert (host, port) == (G.SMTP_HOST, G.SMTP_PORT)
        if self.smtp_fail == "connect":
            raise OSError("down")
        return FakeSMTP(self)


class FakeIMAP:
    def __init__(self, w):
        self.w, self.box = w, None

    def login(self, user, pw):
        assert user == G.USER
        self.w.passwords.append(pw)

    def select(self, box, readonly=False):
        self.w.selects.append((box, readonly))
        assert readonly is True, "⛔ IMAP must be opened readonly"
        self.box = box
        return "OK", [b"1"]

    def uid(self, cmd, *args):
        mails = self.w.boxes.get(self.box, {})
        if cmd == "SEARCH":
            crit = args[1:]
            if crit[0] == "HEADER":
                want = crit[2].strip('"')
                # real IMAP HEADER search is a substring match (RFC 3501 §6.4.4); the fake does the same so false hits are testable
                hit = [u for u, r in mails.items() if want in (email.message_from_bytes(r)["Message-ID"] or "")]
            elif crit[0] == "X-GM-RAW":
                hit = []
            elif crit[0] == "FROM":
                want = crit[1].strip('"')
                hit = [u for u, r in mails.items() if want in (email.message_from_bytes(r)["From"] or "")]
            else:
                raise AssertionError(crit)
            return "OK", [" ".join(map(str, hit)).encode()]
        if cmd == "FETCH":
            assert "BODY.PEEK" in args[1], "⛔ PEEK only, never mark as read"
            return "OK", [(b"1 (BODY[HEADER] {n}", mails[int(args[0])]), b")"]
        raise AssertionError(f"⛔ {cmd} not allowed")

    def logout(self):
        return "BYE", []


class FakeSMTP:
    def __init__(self, w):
        self.w = w

    def login(self, user, pw):
        assert user == G.USER
        if self.w.smtp_fail == "login":
            raise smtplib.SMTPAuthenticationError(535, b"bad")

    def send_message(self, msg, from_addr=None, to_addrs=None):
        if self.w.smtp_fail == "refuse":
            raise smtplib.SMTPRecipientsRefused({to_addrs[0]: (550, b"no")})
        if self.w.smtp_fail == "after":
            raise smtplib.SMTPServerDisconnected("dropped mid-DATA")
        self.w.sent.append((from_addr, list(to_addrs), msg))
        if self.w.sent_lands:
            self.w.boxes[G.SENT][200 + len(self.w.sent)] = bytes(msg)
        return {}

    def quit(self):
        pass


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(G, "IMAP_FACTORY", w.imap)
    monkeypatch.setattr(G, "SMTP_FACTORY", w.smtp)
    monkeypatch.setattr(G, "load_password", lambda: PW)
    monkeypatch.setattr(G, "SLEEP", lambda s: None)
    return w


def ex(tmp_path):
    reg = C.load(ROOT / "config")
    return Executor(reg, Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW,
                    allow_disabled=True, allow_any_host=True)


def run(e, args, *, rid="rid-1", who=("cli", "alex")):
    return e.execute("gmail.send_reply", args, principal_kind=who[0], principal_id=who[1], request_id=rid)


BODY = "Hi Jamie,\n\n2:15-2:45 tomorrow works for us. Thank you!\n\nAlex"


def test_reply_threads_onto_latest_mail_and_reads_back_sent(world, tmp_path):
    # Red if: the reply is not threaded (no In-Reply-To / Re:), read-back does not find it in Sent by Message-ID, or the recipient is not the original sender
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert o.status == "succeeded", o.as_dict()
    (frm, to, msg), = world.sent
    assert frm == G.USER and to == [TEACHER] and msg["From"] == G.USER
    assert msg["Subject"] == "Re: Piano lesson tomorrow"
    assert msg["In-Reply-To"] == ORIG_ID and msg["References"] == f"<root@x> {ORIG_ID}"
    assert msg["Message-ID"] == G.message_id_for("rid-1") and "2:15-2:45" in msg.get_content()
    assert o.receipt.verify["sent_uid"] == 201 and o.receipt.verify["to_ok"] is True
    assert PW not in str(o.as_dict())                                   # password never in the receipt


def test_same_request_id_never_sends_twice(world, tmp_path):
    # Red if: either executor or connector lacks dedup, and a replayed confirmation (process restart redelivery) sends a second mail
    e = ex(tmp_path)
    assert run(e, {"to": TEACHER, "body": BODY}).status == "succeeded"
    again = run(e, {"to": TEACHER, "body": BODY})
    assert again.receipt.replayed and len(world.sent) == 1


def test_receipt_lost_but_mail_in_sent_does_not_resend(world, tmp_path):
    # Red if: the pre-send Sent check for the same Message-ID is removed → a lost receipt (new store) leads to a double send
    assert run(ex(tmp_path / "a"), {"to": TEACHER, "body": BODY}).status == "succeeded"
    o = run(ex(tmp_path / "b"), {"to": TEACHER, "body": BODY})
    assert o.status == "succeeded" and o.receipt.result["already_sent"] is True and len(world.sent) == 1


def test_only_alex_can_send(world, tmp_path):
    # Red if: the actor check is removed → Sam saying "do it" in the thread sends from Alex's mailbox
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY}, who=("ha_user", "ha-user-sam-example"))
    assert o.status == "failed" and "Alex" in o.message and world.sent == []


@pytest.mark.parametrize("to", [f"{TEACHER},sam@example.com", f"{TEACHER}; x@y.com", "not-an-address", ""])
def test_single_recipient_only(world, tmp_path, to):
    # Red if: the `to` format is relaxed → bulk send / multiple Cc
    o = run(ex(tmp_path), {"to": to, "body": BODY})
    assert o.status in ("needs_clarification", "failed") and world.sent == []


def test_missing_body_is_clarification(world, tmp_path):
    o = run(ex(tmp_path), {"to": TEACHER})
    assert o.status == "needs_clarification" and "body" in o.missing and world.sent == []


def test_new_recipient_without_thread_needs_subject(world, tmp_path):
    # Red if: sent with no prior mail and no subject (neither an existing thread nor an explicit new mail from Alex)
    o = run(ex(tmp_path), {"to": "new.person@example.com", "body": BODY})
    assert o.status == "failed" and "subject" in o.message and world.sent == []
    o = run(ex(tmp_path), {"to": "new.person@example.com", "body": BODY, "subject": "Hello"}, rid="rid-2")
    assert o.status == "succeeded" and world.sent[0][2]["Subject"] == "Hello" and "In-Reply-To" not in world.sent[0][2]


def test_in_reply_to_must_contain_recipient(world, tmp_path):
    # Red if: given an original mail, it is sent to someone outside the thread (the model mismatched thread and recipient)
    o = run(ex(tmp_path), {"to": "stranger@example.com", "body": BODY, "in_reply_to": ORIG_ID})
    assert o.status == "failed" and "不在原邮件线程" in o.message and world.sent == []
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY, "in_reply_to": "<nope@x>"}, rid="rid-2")
    assert o.status == "failed" and "没找到" in o.message and world.sent == []
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY, "in_reply_to": ORIG_ID}, rid="rid-3")
    assert o.status == "succeeded" and world.sent[0][2]["In-Reply-To"] == ORIG_ID


def test_subject_header_injection_refused(world, tmp_path):
    # Red if: newlines are allowed in the subject → a Bcc: header could be injected
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY, "subject": "Hi\r\nBcc: a@b.com"})
    assert o.status == "failed" and world.sent == []


@pytest.mark.parametrize("fail", ["connect", "login", "refuse"])
def test_failures_before_handing_over_are_failed(world, tmp_path, fail):
    # Red if: a failure before hand-off is recorded as unknown (nobody dares retry) or vice versa
    world.smtp_fail = fail
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert o.status == "failed" and world.sent == [] and PW not in o.message


def test_imap_login_refused_is_failed(world, tmp_path, monkeypatch):
    def bad(*a, **k):
        raise OSError("no route")
    monkeypatch.setattr(G, "IMAP_FACTORY", bad)
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert o.status == "failed" and world.sent == []


def test_failure_after_handing_over_is_unknown_and_not_rerun(world, tmp_path):
    # Red if: a disconnect during delivery is recorded as failed (would be resent) or a replay sends again
    world.smtp_fail = "after"
    e = ex(tmp_path)
    o = run(e, {"to": TEACHER, "body": BODY})
    assert o.status == "unknown" and "don't rerun" in o.message
    world.smtp_fail = ""
    again = run(e, {"to": TEACHER, "body": BODY})
    assert again.status == "unknown" and again.receipt.replayed and world.sent == []


def test_readback_mismatch_is_unknown(world, tmp_path):
    # Red if: SMTP accepting the mail counts as success without checking Sent
    world.sent_lands = False
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert o.status == "unknown" and "Sent 里没读到" in o.receipt.error and len(world.sent) == 1


def _waiting_ex(tmp_path, clock, notes):
    """An executor that can wait (like server: readback tick + checkpoint; an in-memory checkpoint stands in for the NAS PG)."""
    from contextlib import contextmanager

    from gideon.adapters import flowgraph as FG
    saver = FG.memory_checkpointer()

    @contextmanager
    def cp(flow):
        yield saver
    reg = C.load(ROOT / "config")
    return lambda: Executor(reg, Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: clock[0],
                            allow_disabled=True, allow_any_host=True, checkpointer=cp, can_wait=True,
                            notify=lambda cap, rec, outcome: notes.append((rec.request_id, outcome)) or "ok")


@pytest.mark.parametrize("fault", ["password", "sent_lag"])
def test_readback_error_waits_then_succeeds_without_resending(world, tmp_path, monkeypatch, fault):
    # Red if: mail handed to SMTP, but fetching gmail.app_password for readback fails (psql rc=-2) / Sent not landed yet
    # → reports "outcome unknown" on the spot; or sends again while waiting for the readback
    from datetime import timedelta

    from gideon.core import writeflow as WF
    clock, notes = [NOW], []
    mk = _waiting_ex(tmp_path, clock, notes)
    calls = {"n": 0}

    def pw():
        calls["n"] += 1
        if fault == "password" and calls["n"] == 2:        # 1st call is for sending, 2nd (readback) drops
            raise G.BeforeEffectError("cannot read secret gmail.app_password: psql rc=-2")
        return PW
    monkeypatch.setattr(G, "load_password", pw)
    world.sent_lands = fault != "sent_lag"
    o = run(mk(), {"to": TEACHER, "body": BODY})
    assert o.status == "unknown" and o.pending and "don't resend" in o.message and len(world.sent) == 1
    if fault == "sent_lag":                                 # a minute later Gmail lands it in Sent
        world.boxes[G.SENT][300] = bytes(world.sent[0][2])
    clock[0] = NOW + timedelta(minutes=1)
    WF.tick(mk())
    rec = mk().store.get("rid-1")
    assert rec.status == "succeeded" and rec.verify["to_ok"] is True and len(world.sent) == 1
    assert notes == [("rid-1", "succeeded")]


def test_imap_always_readonly(world, tmp_path):
    run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert world.selects and all(ro for _, ro in world.selects)


def test_reply_to_existing_re_subject_not_doubled(world, tmp_path):
    world.boxes[G.ALL][101] = _raw(TEACHER, G.USER, "RE: Piano lesson tomorrow", "<CAdef@mail.gmail.com>")
    run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert world.sent[0][2]["Subject"] == "RE: Piano lesson tomorrow" and world.sent[0][2]["In-Reply-To"] == "<CAdef@mail.gmail.com>"


def test_registered_as_write_with_verify_on_server():
    cap = C.load(ROOT / "config").capability("gmail.send_reply")
    assert cap.kind == "write" and cap.verify and cap.runs_on == ("server",)
    assert {p.name for p in cap.params if p.required} == {"to", "body"}


def test_readback_wrong_recipient_is_unknown(world, tmp_path, monkeypatch):
    # Red if: read-back checks only the Message-ID and not the recipient (a Sent mail to someone else counts as success)
    orig = FakeSMTP.send_message

    def swap(self, msg, from_addr=None, to_addrs=None):
        out = orig(self, msg, from_addr, to_addrs)
        uid = max(self.w.boxes[G.SENT])
        self.w.boxes[G.SENT][uid] = self.w.boxes[G.SENT][uid].replace(TEACHER.encode(), b"other@example.com")
        return out
    monkeypatch.setattr(FakeSMTP, "send_message", swap)
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert o.status == "unknown" and o.receipt.verify["to_ok"] is False


def test_subject_without_in_reply_to_is_a_new_mail(world, tmp_path):
    # Red if: with a subject (explicit new mail) it still threads onto this person's latest mail
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY, "subject": "Invoice question"})
    assert o.status == "succeeded" and world.sent[0][2]["Subject"] == "Invoice question"
    assert "In-Reply-To" not in world.sent[0][2] and o.receipt.result["thread"] is False


def test_pin_thread_fixes_mail_and_subject_before_confirm(world, tmp_path):
    # Red if: pin_thread does not fill in_reply_to → "latest mail" is looked up only after confirmation, and a new mail meanwhile gets the reply
    pinned, why = G.pin_thread({"to": TEACHER, "body": BODY})
    assert why == "" and pinned == {"to": TEACHER, "body": BODY, "in_reply_to": ORIG_ID, "subject": "Re: Piano lesson tomorrow"}
    world.boxes[G.ALL][150] = _raw(TEACHER, G.USER, "Unrelated newer mail", "<newer@x>")    # a new mail arrives during confirmation
    o = run(ex(tmp_path), pinned)
    assert o.status == "succeeded" and world.sent[0][2]["In-Reply-To"] == ORIG_ID
    assert world.sent[0][2]["Subject"] == "Re: Piano lesson tomorrow"


def test_pin_thread_new_mail_and_failures(world, monkeypatch):
    args = {"to": "new@example.com", "body": BODY, "subject": "Hello"}
    assert G.pin_thread(args) == (args, "")                                  # subject only = new mail, no threading
    assert G.pin_thread({"to": "new@example.com", "body": BODY})[0] is None   # no prior mail and no subject
    assert G.pin_thread({"to": "a@b.com,c@d.com", "body": BODY})[0] is None
    monkeypatch.setattr(G, "IMAP_FACTORY", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    p, why = G.pin_thread({"to": TEACHER, "body": BODY})
    assert p is None and "Gmail" in why and PW not in why


def test_from_substring_match_is_not_the_sender(world, tmp_path):
    # Red if: IMAP FROM is a substring match, alice@x.com hits malice@x.com, and taking the latest hit replies to the wrong thread
    world.boxes[G.ALL][300] = _raw("alice@x.com", G.USER, "From Alice", "<alice1@x>")
    world.boxes[G.ALL][301] = _raw("malice@x.com", G.USER, "From Malice", "<malice1@x>")
    pinned, _ = G.pin_thread({"to": "alice@x.com", "body": BODY})
    assert pinned["in_reply_to"] == "<alice1@x>"
    run(ex(tmp_path), {"to": "alice@x.com", "body": BODY})
    assert world.sent[0][2]["In-Reply-To"] == "<alice1@x>"


def test_scan_limit_says_not_found_instead_of_no_mail(world, monkeypatch):
    # Red if: when the last N FROM hits are all look-alike false hits, it says "no mail from them" (there is older mail), or replies to a false hit
    monkeypatch.setattr(G, "LATEST_SCAN", 2)
    world.boxes[G.ALL][300] = _raw("alice@x.com", G.USER, "From Alice", "<alice1@x>")
    for u in (301, 302):
        world.boxes[G.ALL][u] = _raw("malice@x.com", G.USER, "From Malice", f"<malice{u}@x>")
    p, why = G.pin_thread({"to": "alice@x.com", "body": BODY})
    assert p is None and "近 2 封" in why


def test_imap_login_failure_closes_socket(world, monkeypatch):
    # Red if: the connection is not closed after a login rejection, so cron / retries accumulate sockets
    closed = []

    class Bad(FakeIMAP):
        def login(self, user, pw):
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")

        def shutdown(self):
            closed.append(1)
    monkeypatch.setattr(G, "IMAP_FACTORY", lambda *a, **k: Bad(world))
    p, why = G.pin_thread({"to": TEACHER, "body": BODY})
    assert p is None and "登录被拒" in why and closed == [1] and PW not in why


def test_body_over_limit_refused(world, tmp_path):
    o = run(ex(tmp_path), {"to": TEACHER, "body": "x" * (G.MAX_BODY + 1)})
    assert o.status == "failed" and world.sent == []


LOOKALIKE = f"<fwd.{ORIG_ID}>"          # another mail whose Message-ID header contains the full target (with brackets): a real IMAP HEADER substring hit


def test_in_reply_to_substring_hit_is_not_the_original(world, tmp_path):
    # Red if: _find_msgid does not verify exact equality → in_reply_to resolves to a newer mail containing the target, replying to the wrong thread
    world.boxes[G.ALL][101] = _raw(TEACHER, G.USER, "Other thread", LOOKALIKE)
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY, "in_reply_to": ORIG_ID})
    assert o.status == "succeeded", o.as_dict()
    assert world.sent[0][2]["Subject"] == "Re: Piano lesson tomorrow" and world.sent[0][2]["In-Reply-To"] == ORIG_ID


def test_sent_substring_hit_does_not_block_send_or_fake_readback(world, tmp_path):
    # Red if: an old Sent mail whose Message-ID contains ours → the pre-send check wrongly says already_sent and nothing is sent,
    # or read-back accepts that mail as an impostor (succeeded although nothing reached Sent)
    mine = G.message_id_for("rid-1")
    world.boxes[G.SENT][150] = _raw(G.USER, TEACHER, "Old", f"<old.{mine}>")
    world.sent_lands = False
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert len(world.sent) == 1 and not o.receipt.result.get("already_sent")
    assert o.status == "unknown" and "Sent 里没读到" in o.receipt.error


def test_find_msgid_returns_only_exact_matches(world):
    # Red if: _find_msgid returns the raw SEARCH result (substring hits mixed in)
    world.boxes[G.ALL][101] = _raw("other@x.com", G.USER, "Other", LOOKALIKE)
    c = world.imap(G.IMAP_HOST, G.IMAP_PORT)
    G._select(c, G.ALL)
    assert G._search(c, "HEADER", "Message-ID", f'"{ORIG_ID}"') == [100, 101]   # precondition: the fake IMAP really returns two substring hits
    assert G._find_msgid(c, G.ALL, ORIG_ID) == [100]
    assert G._find_msgid(c, G.ALL, LOOKALIKE) == [101]


def test_sent_check_header_fetch_failure_does_not_send(world, tmp_path, monkeypatch):
    # Red if: a FETCH failure while verifying headers is swallowed as "not found" by the X-GM-RAW fallback's except → pre-send check passes, possible double send
    mine = G.message_id_for("rid-1")
    world.boxes[G.SENT][150] = _raw(G.USER, TEACHER, "Old", mine)
    real_headers, real_search = G._headers, G._search

    def gm_raw_only(c, *crit):                      # HEADER search in Sent finds nothing, only X-GM-RAW hits (fallback branch)
        if c.box == G.SENT:
            return [150] if crit[0] == "X-GM-RAW" else []
        return real_search(c, *crit)

    def flaky(c, uid):
        if c.box == G.SENT:
            raise imaplib.IMAP4.error("FETCH failed")
        return real_headers(c, uid)
    monkeypatch.setattr(G, "_search", gm_raw_only)
    monkeypatch.setattr(G, "_headers", flaky)
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert o.status == "failed" and world.sent == []


def test_too_many_substring_hits_is_undecidable_not_missing(world, tmp_path, monkeypatch):
    # Red if: the real hit is pushed out of the verification range by many substring false hits and treated as "not found" → double send
    monkeypatch.setattr(G, "LATEST_SCAN", 2)
    mine = G.message_id_for("rid-1")
    world.boxes[G.SENT][150] = _raw(G.USER, TEACHER, "Mine", mine)
    for u in (151, 152):
        world.boxes[G.SENT][u] = _raw(G.USER, TEACHER, "Lookalike", f"<fwd{u}.{mine}>")
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert o.status == "failed" and world.sent == []


def test_sent_check_empty_fetch_is_undecidable(world, tmp_path, monkeypatch):
    # Red if: FETCH OK without header data is treated as "no match" → pre-send check passes, possible double send
    world.boxes[G.SENT][150] = _raw(G.USER, TEACHER, "Old", G.message_id_for("rid-1"))
    real = G._headers
    monkeypatch.setattr(G, "_headers", lambda c, uid: {**real(c, uid), "message_id": ""} if c.box == G.SENT else real(c, uid))
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert o.status == "failed" and world.sent == []


def test_msgid_with_rfc_comment_still_matches(world, tmp_path):
    # Red if: an original Message-ID header with a valid comment `<id> (comment)` is judged a mismatch → cannot reply to it
    world.boxes[G.ALL][100] = _raw(TEACHER, G.USER, "Piano lesson tomorrow", f"{ORIG_ID} (sent (via) phone)")   # nested comments are valid too
    c = world.imap(G.IMAP_HOST, G.IMAP_PORT)
    assert G._find_msgid(c, G.ALL, ORIG_ID) == [100]


def test_is_msgid_comments_nested_escaped_and_linear():
    # Red if: nested / escaped-paren comments are not recognized; parentheses inside the msg-id are stripped as comments;
    # substrings (wrapped as <fwd.…>) or targets hidden in comments count; deeply nested malicious headers take quadratic time
    import time as _t
    assert G._is_msgid("<a@b>", "<a@b>") and G._is_msgid(" <a@b> (x (y) z)", "<a@b>")
    assert G._is_msgid(r"(a \) b) <a@b>", "<a@b>")                         # an escaped parenthesis inside a comment does not close it
    assert G._is_msgid("<abc@[foo(bar)]>", "<abc@[foo(bar)]>")              # parentheses inside a domain literal are not comments
    assert not G._is_msgid("<fwd.<a@b>>", "<a@b>") and not G._is_msgid("(<a@b>)", "<a@b>")
    assert not G._is_msgid("(<a@b>", "<a@b>") and not G._is_msgid("<a@b> x", "<a@b>")
    assert not G._is_msgid("<a@b> )(", "<a@b>")                              # an extra closing parenthesis is unbalanced
    assert G._is_msgid("(see <a@b>) <a@b>", "<a@b>")                         # the first occurrence is inside a comment; the second is the real one
    assert G._is_msgid("<a@b>" + "(" * 400 + ")" * 400, "<a@b>")             # deep nesting within the limit is still recognized


def test_overlong_msgid_header_is_undecidable(world, tmp_path):
    # Red if: an overlong header with thousands of targets in comments is checked quadratically (hangs);
    # or an overlong header counts as "no match" → Sent actually has it and the pre-send check double-sends. Must be undecidable: failed, not sent, and fast
    import time as _t
    mine = G.message_id_for("rid-1")
    world.boxes[G.SENT][150] = _raw(G.USER, TEACHER, "Mine", "(" + f"{mine} " * 5000 + ") " + mine)
    t0 = _t.monotonic()
    o = run(ex(tmp_path), {"to": TEACHER, "body": BODY})
    assert o.status == "failed" and world.sent == [] and _t.monotonic() - t0 < 2
