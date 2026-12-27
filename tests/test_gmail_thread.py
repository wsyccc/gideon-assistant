# -*- coding: utf-8 -*-
"""gmail.read_thread: find the original by Message-ID / sender, read the whole Gmail thread (incl. Alex's sent mail) +
Alex's past replies to this person. Fake IMAP (X-GM-THRID / TO substring match / RFC822.SIZE), ⛔ no network.
Asserted reasons / placeholders are the Chinese texts that go into the model prompt and to Alex."""
from __future__ import annotations

import email
import imaplib
from pathlib import Path

import pytest

from gideon import config as C
from gideon.connectors import gmail as G
from gideon.core.executor import Executor
from gideon.core.store import Store

ROOT = Path(__file__).resolve().parents[1]
MEL = "teacher.jamie@example.org"


def mail(frm, to, subj, mid, body, date="Wed, 11 Nov 2026 07:00:00 -0700", html=False):
    ctype = "text/html" if html else "text/plain"
    return (f"From: {frm}\r\nTo: {to}\r\nSubject: {subj}\r\nDate: {date}\r\nMessage-ID: {mid}\r\n"
            f"MIME-Version: 1.0\r\nContent-Type: {ctype}; charset=utf-8\r\n\r\n{body}\r\n").encode()


QUOTED = "Hi Jamie\r\n\r\nWe prefer Nov. 27th.\r\n\r\nThank you\r\nAlex Smith\r\n\r\nOn Mon, Nov 9, 2026 Jamie wrote:\r\n> old text\r\n"


class World:
    def __init__(self):
        self.all = {
            10: (mail(f"Jamie Lee <{MEL}>", G.USER, "Makeup lesson", "<m1@x>", "Hi parents, I need to reschedule."), "77"),
            11: (mail(f"Alex <{G.USER}>", MEL, "Re: Makeup lesson", "<m2@x>", QUOTED), "77"),
            12: (mail(f"Jamie Lee <{MEL}>", G.USER, "Re: Makeup lesson", "<m3@x>",
                      "<p>Thursday Dec 3 or <b>Sunday Dec 6 at 2:15 PM</b>?</p>", html=True), "77"),
            13: (mail("Shop <ads@shop.com>", G.USER, "Sale", "<ad@x>", "buy"), "88"),
        }
        self.sent = {
            50: (mail(G.USER, MEL, "Re: Earlier lesson tomorrow?", "<s1@x>", "Hi Jamie,\r\n\r\nYes, works great!\r\n\r\nBest,\r\nAlex"), "55"),
            51: (mail(G.USER, f"x{MEL}", "Re: other", "<s2@x>", "not her"), "56"),     # TO substring hit, but not her
            52: (mail(G.USER, MEL, "Re: Makeup lesson", "<m2@x>", QUOTED), "77"),        # the mail already in the thread
        }
        self.big: set[int] = set()
        self.fail_fetch_body = False
        self.login_fail = False
        self.selects: list = []


class FakeIMAP:
    def __init__(self, w):
        self.w, self.box = w, None

    def login(self, user, pw):
        if self.w.login_fail:
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")

    def select(self, box, readonly=False):
        assert readonly is True, "⛔ IMAP must be readonly"
        self.w.selects.append(box)
        self.box = box
        return "OK", [b"1"]

    def _mails(self):
        return self.w.sent if self.box == G.SENT else self.w.all

    def uid(self, cmd, *args):
        mails = self._mails()
        if cmd == "SEARCH":
            crit = args[1:]

            def hdr(u, k):
                return email.message_from_bytes(mails[u][0])[k] or ""
            if crit[0] == "HEADER":
                want = crit[2].strip('"')
                hit = [u for u in mails if want in hdr(u, "Message-ID")]
            elif crit[0] == "X-GM-RAW":
                hit = []
            elif crit[0] in ("FROM", "TO", "CC"):
                want = crit[1].strip('"')
                hit = [u for u in mails if want in hdr(u, crit[0].title())]       # substring match, like real IMAP
            elif crit[0] == "X-GM-THRID":
                hit = [u for u in mails if mails[u][1] == crit[1]]
            else:
                raise AssertionError(crit)
            return "OK", [" ".join(map(str, sorted(hit))).encode()]
        if cmd == "FETCH":
            u, what = int(args[0]), args[1]
            raw, thr = mails[u]
            if what == "(X-GM-THRID)":
                return "OK", [f"1 (X-GM-THRID {thr} UID {u})".encode()]
            if what == "(RFC822.SIZE)":
                return "OK", [f"1 (UID {u} RFC822.SIZE {9_000_000 if u in self.w.big else len(raw)})".encode()]
            assert "BODY.PEEK" in what, "⛔ PEEK only"
            if what == "(BODY.PEEK[])":
                if self.w.fail_fetch_body:
                    return "NO", [b"fail"]
                return "OK", [(b"1 (BODY[] {n}", raw), b")"]
            head = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
            return "OK", [(b"1 (BODY[HEADER] {n}", head), b")"]
        raise AssertionError(f"⛔ {cmd} not allowed")

    def logout(self):
        return "BYE", []


class Ctx:
    actor = "alex"
    request_id = "r"


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(G, "IMAP_FACTORY", lambda h, p, timeout=None: FakeIMAP(w))
    monkeypatch.setattr(G, "load_password", lambda: "pw")
    return w


def test_reads_whole_thread_with_alex_side_and_style(world):
    # Red if: only incoming mail is read, not Alex's sent ones (incomplete thread); the thread is not built by X-GM-THRID; quoted old mail not stripped; HTML not converted;
    # past replies collected by TO substring include mail to someone else (x+her address); a mail already in the thread is repeated among past replies
    r = G.read_thread({"message_id": "<m3@x>"}, Ctx())
    assert r["found"] and r["complete"] and [m["message_id"] for m in r["messages"]] == ["<m1@x>", "<m2@x>", "<m3@x>"]
    assert [m["alex"] for m in r["messages"]] == [False, True, False]
    assert r["messages"][1]["text"] == "Hi Jamie\n\nWe prefer Nov. 27th.\n\nThank you\nAlex Smith"
    assert "Sunday Dec 6 at 2:15 PM" in r["messages"][2]["text"] and "<b>" not in r["messages"][2]["text"]
    assert [s["subject"] for s in r["style"]] == ["Re: Earlier lesson tomorrow?"]
    assert r["reply"] == {"to": MEL, "in_reply_to": "<m3@x>", "subject": "Re: Makeup lesson"}    # reply to their latest mail
    assert set(world.selects) <= {G.ALL, G.SENT}


def test_by_address_uses_latest_inbound(world):
    # Red if: without a Message-ID the thread is not found via this person's latest mail
    r = G.read_thread({"address": MEL}, Ctx())
    assert r["found"] and r["reply"]["in_reply_to"] == "<m3@x>" and len(r["messages"]) == 3


def test_not_found_is_explicit_not_an_error(world):
    # Red if: a missing original raises / returns an empty thread (callers could only say "Gmail not connected")
    r = G.read_thread({"message_id": "<nope@x>"}, Ctx())
    assert r == {"found": False, "reason": "Gmail 全部邮件里没找到 Message-ID <nope@x> 这封"}
    assert G.read_thread({"address": "nobody@x.com"}, Ctx())["found"] is False


def test_only_alex_and_params_required(world):
    # Red if: Sam can read Alex's mailbox; or it reads with neither parameter given
    class Sam(Ctx):
        actor = "sam"
    with pytest.raises(G.BeforeEffectError, match="只给 Alex"):
        G.read_thread({"address": MEL}, Sam())
    with pytest.raises(G.BeforeEffectError, match="message_id 或 address"):
        G.read_thread({}, Ctx())


def test_failures_name_the_step(world):
    # Red if: login rejection / body read failure does not name the failing step (ConfirmGate / Elsa could only say "not connected")
    world.fail_fetch_body = True
    with pytest.raises(G.BeforeEffectError, match="读 Gmail 线程这一步失败"):
        G.read_thread({"address": MEL}, Ctx())
    world.fail_fetch_body, world.login_fail = False, True
    with pytest.raises(G.BeforeEffectError, match="登录被拒"):
        G.read_thread({"address": MEL}, Ctx())


def test_huge_mail_reads_headers_only(world):
    # Red if: multi-MB attachment mail is fetched whole (slow, memory-heavy);
    # or the target body was not read and complete is still true (callers would draft from it and invent dates / options)
    world.big.add(12)
    r = G.read_thread({"message_id": "<m3@x>"}, Ctx())
    assert r["messages"][2]["text"] == "(邮件太大,正文没读)" and r["messages"][2]["message_id"] == "<m3@x>"
    assert r["found"] and r["complete"] is False and "<m3@x>" in r["incomplete"] and "太大" in r["incomplete"]
    world.big = {11}                                                       # the large one is another mail in the thread → the target was read, nothing missing
    assert G.read_thread({"message_id": "<m3@x>"}, Ctx())["complete"] is True


def test_unparseable_target_body_is_incomplete(world):
    # the target has no text part (attachments only) / is unparsable → complete=false. Red if: treated as an empty body and complete
    world.all[12] = (mail(f"Jamie Lee <{MEL}>", G.USER, "Re: Makeup lesson", "<m3@x>", "x").replace(
        b"text/plain; charset=utf-8", b"application/pdf"), "77")
    r = G.read_thread({"message_id": "<m3@x>"}, Ctx())
    assert r["complete"] is False and "解析不了" in r["incomplete"] and r["reply"]["in_reply_to"] == "<m3@x>"


def test_later_mail_in_thread_does_not_move_reply_target(world):
    # a newer mail arrives in the thread after the notified one → the target stays the notified mail, the new one is only listed in later;
    # Red if: the target becomes this person's latest mail in the thread / the new mail is mixed into messages
    r = G.read_thread({"message_id": "<m1@x>", "address": MEL}, Ctx())
    assert r["reply"]["in_reply_to"] == "<m1@x>" and r["complete"] is True
    assert [m["message_id"] for m in r["messages"]] == ["<m1@x>"]
    assert [m["message_id"] for m in r["later"]] == ["<m3@x>"]                 # Alex's own mail is not new incoming mail


def test_before_also_bounds_target_inside_thread(world):
    # an old card with only address + before, and she replied again in the thread after the card → still the pre-card mail. Red if: before only bounds the anchor
    world.all[16] = (mail(f"Jamie Lee <{MEL}>", G.USER, "Re: Makeup lesson", "<m5@x>", "Actually Dec 3 is full",
                          date="Sat, 14 Nov 2026 09:00:00 -0800"), "77")
    before = str(int(G._ts("Thu, 12 Nov 2026 00:00:00 -0800")))
    r = G.read_thread({"address": MEL, "before": before}, Ctx())
    assert r["reply"]["in_reply_to"] == "<m3@x>" and [m["message_id"] for m in r["later"]] == ["<m5@x>"]


def test_anchor_always_in_window_of_long_thread(world):
    # the notified mail is not within the latest THREAD_MAX of the thread, yet found=true without reading it. Red if: the window is the thread tail
    for i in range(G.THREAD_MAX + 2):
        world.all[100 + i] = (mail(f"Alex <{G.USER}>", MEL, "Re: Makeup lesson", f"<w{i}@x>", "ok"), "77")
    r = G.read_thread({"message_id": "<m1@x>"}, Ctx())
    assert r["messages"][-1]["message_id"] == "<m1@x>" and r["reply"]["in_reply_to"] == "<m1@x>" and r["complete"]
    assert [m["message_id"] for m in r["later"]] == ["<m3@x>"]       # even if the first mails are all Alex's, later incoming mail is not missed
    for i in range(G.LATER_MAX + 1):
        world.all[200 + i] = (mail(f"Jamie Lee <{MEL}>", G.USER, "Re: Makeup lesson", f"<n{i}@x>", "new"), "77")
    later = [m["message_id"] for m in G.read_thread({"message_id": "<m1@x>"}, Ctx())["later"]]
    assert later == [f"<n{i}@x>" for i in range(1, G.LATER_MAX + 1)]   # take the newest, not the oldest
    assert G.read_thread({"message_id": "<m1@x>"}, Ctx())["later_total"] == G.LATER_MAX + 2   # total (m3 + new ones) given separately


def test_empty_body_fetch_is_not_read(world, monkeypatch):
    # FETCH OK without body bytes → not read (⛔ never an empty text/plain read in full). Red if: complete is still true
    orig = FakeIMAP.uid

    def uid(self, cmd, *args):
        if cmd == "FETCH" and args[1] == "(BODY.PEEK[])" and int(args[0]) == 12:
            return "OK", [b"1 (UID 12)"]
        return orig(self, cmd, *args)
    monkeypatch.setattr(FakeIMAP, "uid", uid)
    r = G.read_thread({"message_id": "<m3@x>"}, Ctx())
    assert r["complete"] is False and r["messages"][-1]["read"] is False


def test_registered_read_capability_through_executor(world, tmp_path):
    # Red if: the capability is unregistered / not read-only / executor arg validation accepts an invalid Message-ID
    reg = C.load(ROOT / "config")
    cap = reg.capability("gmail.read_thread")
    assert cap.kind == "read" and list(cap.runs_on) == ["server"]
    e = Executor(reg, Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", allow_disabled=True, allow_any_host=True)
    o = e.execute("gmail.read_thread", {"message_id": "<m1@x>"}, principal_kind="cli", principal_id="alex")
    assert o.status == "succeeded" and o.receipt.result["reply"]["to"] == MEL
    bad = e.execute("gmail.read_thread", {"message_id": "no-brackets"}, principal_kind="cli", principal_id="alex")
    assert bad.status in ("needs_clarification", "failed", "invalid") and bad.status != "succeeded"


@pytest.mark.parametrize("text,want", [
    ("Hi\n\nOK\n\nOn Tue, Nov 10, 2026 at 7:24 AM Alex <w@x> wrote:\n> old", "Hi\n\nOK"),
    ("Hi\n> quoted line\nBye", "Hi\nBye"),
    ("Thanks\n\n在 2026年11月10日 写道:\nold", "Thanks"),
])
def test_strip_quoted(text, want):
    assert G.strip_quoted(text) == want


def test_multi_person_thread_replies_to_the_notified_sender(world):
    # after finding the thread by the notified Message-ID, another person replies later → the reply must not be redirected to them
    world.all[14] = (mail("Morgan <morgan@musicschool.example>", G.USER, "Re: Makeup lesson", "<m4@x>", "I am the director."), "77")
    r = G.read_thread({"message_id": "<m3@x>"}, Ctx())
    assert r["reply"] == {"to": MEL, "in_reply_to": "<m3@x>", "subject": "Re: Makeup lesson"}
    assert len(r["messages"]) == 3 and [m["message_id"] for m in r["later"]] == ["<m4@x>"]   # the later mail is listed separately as a notice


def test_before_limits_address_lookup_to_mail_already_there(world):
    # an old card with only an address → only mail present when the card was pushed counts. Red if: before is ignored and a later new thread is picked
    world.all[15] = (mail(f"Jamie Lee <{MEL}>", G.USER, "Totally new topic", "<new@x>", "new", date="Sat, 14 Nov 2026 09:00:00 -0800"), "99")
    assert G.read_thread({"address": MEL}, Ctx())["reply"]["in_reply_to"] == "<new@x>"
    before = str(int(G._ts("Thu, 12 Nov 2026 00:00:00 -0800")))
    r = G.read_thread({"address": MEL, "before": before}, Ctx())
    assert r["reply"]["in_reply_to"] == "<m3@x>"
    assert G.read_thread({"address": MEL, "before": "1000000000"}, Ctx())["found"] is False


def test_no_inbound_from_addr_up_to_anchor_is_incomplete(world):
    # the notified mail is Alex's own and there is no incoming mail at or before the anchor → complete=false, ⛔ never fall back to the thread tail / his own mail
    world.all = {11: world.all[11]}
    r = G.read_thread({"message_id": "<m2@x>"}, Ctx())
    assert r["complete"] is False and "没有对方的来信" in r["incomplete"]


def test_long_target_body_is_reread_or_incomplete(world, monkeypatch):
    # the target body longer than the thread excerpt is truncated yet complete=true (later options lost).
    # Red if: no re-read with the large limit / over the large limit still counts as fully read
    long = "Option A on Dec 3.\r\n" + "x" * (G.THREAD_CHARS + 100) + "\r\nOption B on Dec 6 at 2:15."
    world.all[12] = (mail(f"Jamie Lee <{MEL}>", G.USER, "Re: Makeup lesson", "<m3@x>", long), "77")
    r = G.read_thread({"message_id": "<m3@x>"}, Ctx())
    assert r["complete"] is True and "Option B on Dec 6" in r["messages"][-1]["text"]
    monkeypatch.setattr(G, "TARGET_CHARS", G.THREAD_CHARS + 50)
    r = G.read_thread({"message_id": "<m3@x>"}, Ctx())
    assert r["complete"] is False and "没读全" in r["incomplete"]


def test_message_id_and_address_must_agree(world):
    # Message-ID and address both given but that mail is from someone else → never silently fall back to their older mail. Red if: found=true with <m1@x>
    world.all[14] = (mail("Morgan <morgan@musicschool.example>", G.USER, "Re: Makeup lesson", "<m4@x>", "I am the director."), "77")
    r = G.read_thread({"message_id": "<m4@x>", "address": MEL}, Ctx())
    assert r["found"] is False and "对不上" in r["reason"]


def test_receipt_mail_carries_code_extracted_payment(world):
    # Red if: read_thread lacks the code-extracted payment facts → Elsa reading the mail still calls "Paid via PAD 0042" (pre-authorized bank debit)
    # "the card ending 0042" / omits the amount; non-payment mail must not get a payment field
    world.all[20] = (mail("Classportal <noreply@classportal.example>", G.USER, "***PAYMENT RECEIVED***", "<pay@x>",
                          "Payment Summary\r\nAmount Paid\r\n11/15/2026\r\n157.00\r\nPayment:\r\n 157.00\r\nPaid via PAD 0042\r\nSUCCESS"), "99")
    r = G.read_thread({"message_id": "<pay@x>"}, Ctx())
    assert r["messages"][-1]["payment"] == "扣款:157.00 加元,PAD 预授权银行扣款 尾号 0042(从银行账户直接扣,不是信用卡)"
    assert all("payment" not in m for m in G.read_thread({"message_id": "<m3@x>"}, Ctx())["messages"])
