# -*- coding: utf-8 -*-
"""MyCity OTP email (otpmail.py): only City of Example City OTP emails received after the password submission count; the narrow write only moves the used email to \\Trash,
other emails / senders are never touched, never STORE / EXPUNGE / COPY. Fake IMAP, no network."""
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from services.mycity import otpmail as O

T0 = datetime(2026, 12, 6, 13, 24, 0, tzinfo=timezone.utc).timestamp()     # moment the password was submitted
# The authentication result Outlook stamps on a city OTP email (IP replaced)
AUTH_OK = ("mx.microsoft.com 1; spf=pass (sender IP is\r\n 192.0.2.1) smtp.mailfrom=city.example; dkim=pass (signature was verified)\r\n"
           " header.d=city.example;dmarc=pass action=none\r\n header.from=city.example;compauth=pass reason=100")
OTP_SUBJ = "Verification code for MyCity login"


def idate(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d-%b-%Y %H:%M:%S +0000")


def msg(frm, subj, mid, body, at, auth=(AUTH_OK,)):
    return {"from": frm, "subject": subj, "mid": mid, "body": body, "at": at, "auth": tuple(auth)}


class FakeImap:
    LIST = [b'(\\HasNoChildren) "/" Inbox', b'(\\HasNoChildren) "/" "Deleted Messages"',
            b'(\\Marked \\HasNoChildren \\Trash) "/" Deleted', b'(\\Marked \\HasNoChildren \\Junk) "/" Junk']

    def __init__(self, inbox=None, junk=None, uidvalidity=7, move_ok=True, keep_after_move=False):
        self.boxes = {"INBOX": dict(inbox or {}), "JUNK": dict(junk or {}), "DELETED": {}, "DELETED MESSAGES": {}}
        self.uidvalidity, self.move_ok, self.keep_after_move = uidvalidity, move_ok, keep_after_move
        self.sel, self.ro, self.cmds = None, None, []

    def list(self):
        return "OK", list(self.LIST)

    def select(self, box, readonly=False):
        self.sel, self.ro = box.strip('"').upper(), readonly
        self.cmds.append(("SELECT", self.sel, readonly))
        return ("OK", [b"1"]) if self.sel in self.boxes else ("NO", [b"no such box"])

    def response(self, key):
        return key, [str(self.uidvalidity).encode()]

    def _raw(self, m, header_only):
        auth = "".join(f"Authentication-Results: {a}\r\n" for a in m.get("auth") or ())
        h = (auth + f"From: City of Example City <{m['from']}>\r\nSubject: {m['subject']}\r\nMessage-ID: {m['mid']}\r\n"
             f"Content-Type: text/plain; charset=utf-8\r\n\r\n")
        return (h if header_only else h + m["body"] + "\r\n").encode()

    def uid(self, cmd, *args):
        self.cmds.append((cmd, args, self.sel, self.ro))
        box = self.boxes[self.sel]
        if cmd == "SEARCH":
            if args[:2] == (None, "UID"):
                return "OK", [args[2].encode() if int(args[2]) in box else b""]
            assert "FROM" in args
            return "OK", [b" ".join(str(u).encode() for u, m in sorted(box.items()) if "city.example" in m["from"])]
        if cmd == "FETCH":
            u, what = int(args[0]), args[1]
            assert "BODY[" not in what.replace("BODY.PEEK[", ""), "only PEEK allowed"
            if u not in box:
                return "OK", [None]
            m = box[u]
            data = self._raw(m, "HEADER" in what)
            return "OK", [(f'1 (UID {u} INTERNALDATE "{idate(m["at"])}" BODY[] {{{len(data)}}}'.encode(), data), b")"]
        if cmd == "MOVE":
            assert not self.ro, "MOVE needs a read-write open"
            u, to = int(args[0]), args[1].strip('"').upper()
            if not self.move_ok:
                return "NO", [b"denied"]
            m = box[u] if self.keep_after_move else box.pop(u)
            self.boxes[to][u + 1000] = m
            return "OK", [None]
        raise AssertionError(f"disallowed IMAP command UID {cmd}")

    def logout(self):
        self.cmds.append(("LOGOUT",))


def otp_mail(uid_at, code="482913", mid="<otp-1@city.example>", frm="donotreply@city.example", subj=OTP_SUBJ):
    return msg(frm, subj, mid, f"Your verification code is {code}", uid_at)


def test_scan_picks_newest_otp_after_password_only():
    # Regression: sender domain / subject / receive time / used emails ignored (old code, someone else's email, password-change notice)
    inbox = {
        10: otp_mail(T0 - 600, "111111", "<old@city.example>"),                       # 10 minutes before the password submission: old
        11: msg("donotreply@city.example", "MyCity Password Changed", "<pc@x>", "changed", T0 + 5),
        12: otp_mail(T0 + 20, "222222", "<evil@x>", frm="noreply@city.example.evil.com"),
        13: otp_mail(T0 + 30, "333333", "<used@city.example>"),
        14: otp_mail(T0 + 40, "444444", "<new@city.example>"),
    }
    box = O.Mailbox(FakeImap(inbox))
    refs = box.scan(T0, used=[O.sha16("<used@city.example>")])
    assert [r.uid for r in refs] == [14]
    assert box.read_code(refs[0]) == "444444"
    # read-only open
    assert all(c[2] is True for c in box._c.cmds if c[0] == "SELECT")


def test_scan_looks_in_junk_too():
    # Regression: only the inbox checked (an OTP in junk would never be found)
    box = O.Mailbox(FakeImap(junk={5: otp_mail(T0 + 10, "555555")}))
    refs = box.scan(T0)
    assert [(r.box, r.uid) for r in refs] == [("Junk", 5)]


def test_wait_code_polls_then_returns():
    # Regression: gave up after the first empty search (emails often arrive a few seconds late)
    fake = FakeImap()
    box, t = O.Mailbox(fake), [T0]

    def sleep(s):
        t[0] += s
        fake.boxes["INBOX"][20] = otp_mail(T0 + 15, "654321")
    code, ref = O.wait_code(box, T0, clock=lambda: t[0], sleep=sleep, wait_s=60, poll_s=8)
    assert (code, ref.uid) == ("654321", 20)


def test_wait_code_times_out_and_unreadable():
    # Regression: waits forever / falls back to an older code when the newest email has no readable code
    t = [T0]

    def sleep(s):
        t[0] += s
    with pytest.raises(O.OtpError) as e:
        O.wait_code(O.Mailbox(FakeImap()), T0, clock=lambda: t[0], sleep=sleep, wait_s=30, poll_s=8)
    assert e.value.kind == "none"
    inbox = {1: otp_mail(T0 + 5, "777777", "<a@city.example>"),
             2: msg("donotreply@city.example", OTP_SUBJ, "<b@city.example>", "Click the link to sign in", T0 + 9)}
    with pytest.raises(O.OtpError) as e:
        O.wait_code(O.Mailbox(FakeImap(inbox)), T0, clock=lambda: t[0], sleep=sleep, wait_s=30)
    assert e.value.kind == "unreadable"


def test_extract_code():
    # Regression: digits from an address / phone / postal code taken as the OTP, or one of two codes picked at random
    assert O.extract_code("Your verification code is 482913") == "482913"
    foot = " City of Example City 100 Main Road, Example City, BC V0X 1A1 (604) 555-4000 Copyright 2026"
    assert O.extract_code("Your verification code is 482913." + foot) == "482913"
    assert O.extract_code("Use 482913 to sign in." + foot) == "482913"
    assert O.extract_code("code 111111 or code 222222") is None
    assert O.extract_code("Your password was changed." + foot) is None


def test_subject_must_say_verification_code():
    # Regression: a subject with just code / verification counted as an OTP email (a registration barcode submitted as the OTP and then trashed)
    for s in (OTP_SUBJ, "Your one-time passcode", "Security code for your account", "MyCity 验证码"):
        assert O.is_otp("donotreply@city.example", s), s
    for s in ("Registration confirmation - code 1234", "Your class barcode", "Verification of your account", "Promo code inside"):
        assert not O.is_otp("donotreply@city.example", s), s


def test_extract_code_ambiguous_near_does_not_fall_back():
    # Regression: with 4- and 6-digit candidates next to the prompt word, fell back to "the unique long number" and picked one
    assert O.extract_code("Your code is 1234. Your verification code is 482913") is None


def test_read_code_and_trash_check_uidvalidity():
    # Regression: after a folder rebuild the same UID reads / moves a different email; UIDVALIDITY check skipped when not captured
    fake = FakeImap({30: otp_mail(T0, "123456", "<take@city.example>")}, uidvalidity=8)
    with pytest.raises(O.OtpError) as e:
        O.Mailbox(fake).read_code(O.Ref("INBOX", 7, 30, "<take@city.example>", OTP_SUBJ, T0))
    assert e.value.kind == "unreadable"
    fake = FakeImap({30: otp_mail(T0, "123456", "<take@city.example>")})
    assert O.Mailbox(fake).trash(O.Ref("INBOX", None, 30, "<take@city.example>", OTP_SUBJ, T0)).startswith("refused:")
    assert 30 in fake.boxes["INBOX"]


def test_scan_survives_unopenable_junk():
    # Regression: an unopenable junk folder fails the whole call, withholding an OTP already in the inbox
    fake = FakeImap({3: otp_mail(T0 + 5, "246810")})
    del fake.boxes["JUNK"]
    assert [r.uid for r in O.Mailbox(fake).scan(T0)] == [3]
    fake = FakeImap({3: otp_mail(T0 + 5, "246810")})
    del fake.boxes["INBOX"]
    with pytest.raises(O.OtpError):
        O.Mailbox(fake).scan(T0)


def test_used_mail_without_message_id_is_not_reused():
    # Regression: an email without Message-ID recorded as used, but scan dedupes only by Message-ID, so its old code is reused
    fake = FakeImap({8: otp_mail(T0 + 5, "135790", mid="")})
    box = O.Mailbox(fake)
    [ref] = box.scan(T0)
    assert box.scan(T0, used=[O.used_key(ref)]) == []


def test_subject_never_logged():
    # Regression: subject in logs / errors (some OTPs are written in the subject)
    logs = []
    fake = FakeImap({4: msg("donotreply@city.example", "Verification code 482913", "<s@city.example>", "Your verification code is 482913", T0 + 5)})
    code, _ = O.wait_code(O.Mailbox(fake), T0, log=logs.append, wait_s=0)
    assert code == "482913" and logs and not any("482913" in s for s in logs)
    fake = FakeImap({4: msg("donotreply@city.example", "Verification code 482913", "<s@city.example>", "no digits here", T0 + 5)})
    with pytest.raises(O.OtpError) as e:
        O.wait_code(O.Mailbox(fake), T0, wait_s=0)
    assert "482913" not in str(e.value)


def test_trash_moves_only_the_taken_uid_to_trash_folder():
    # Regression: moved to a plain folder named Deleted Messages / moved another email / deleted via STORE + EXPUNGE
    inbox = {30: otp_mail(T0 + 10, "123456", "<take@city.example>"),
             31: otp_mail(T0 + 20, "999999", "<other@city.example>"),
             32: msg("friend@example.org", "hi", "<f@x>", "hello", T0 + 30)}
    fake = FakeImap(inbox)
    box = O.Mailbox(fake)
    ref = O.Ref("INBOX", 7, 30, "<take@city.example>", OTP_SUBJ, T0 + 10)
    assert box.trash(ref) == "moved"
    assert sorted(fake.boxes["INBOX"]) == [31, 32]
    assert list(fake.boxes["DELETED"].values())[0]["mid"] == "<take@city.example>"
    assert fake.boxes["DELETED MESSAGES"] == {}
    moves = [c for c in fake.cmds if c[0] == "MOVE"]
    assert len(moves) == 1 and moves[0][1] == ("30", "Deleted")
    assert not [c for c in fake.cmds if c[0] in ("STORE", "EXPUNGE", "COPY", "APPEND")]


def test_trash_refuses_when_uid_is_not_the_taken_otp():
    # Regression: moved without verification (UID no longer the OTP email / sender changed / folder UIDVALIDITY changed)
    other = {30: msg("friend@example.org", OTP_SUBJ, "<take@city.example>", "hi", T0)}
    ref = O.Ref("INBOX", 7, 30, "<take@city.example>", OTP_SUBJ, T0)
    for fake in (FakeImap(other),
                 FakeImap({30: otp_mail(T0, mid="<different@city.example>")}),
                 FakeImap({30: otp_mail(T0, mid="<take@city.example>")}, uidvalidity=8),
                 FakeImap({30: msg("donotreply@city.example", "MyCity Password Changed", "<take@city.example>", "x", T0)})):
        assert O.Mailbox(fake).trash(ref).startswith("refused:")
        assert not [c for c in fake.cmds if c[0] == "MOVE"]
        assert 30 in fake.boxes["INBOX"]


def test_trash_gone_and_unknown():
    # Regression: MOVE sent although already gone / reports moved although still present on read-back
    ref = O.Ref("INBOX", 7, 30, "<take@city.example>", OTP_SUBJ, T0)
    fake = FakeImap({})
    assert O.Mailbox(fake).trash(ref) == "gone" and not [c for c in fake.cmds if c[0] == "MOVE"]
    still = FakeImap({30: otp_mail(T0, mid="<take@city.example>")}, keep_after_move=True)
    assert O.Mailbox(still).trash(ref).startswith("unknown:")
    denied = FakeImap({30: otp_mail(T0, mid="<take@city.example>")}, move_ok=False)
    assert O.Mailbox(denied).trash(ref).startswith("refused:")


def test_fetch_only_peek():
    # Regression: BODY[] without PEEK allowed (would mark Alex's email as read)
    box = O.Mailbox(FakeImap({1: otp_mail(T0)}))
    box._c.select("INBOX", readonly=True)
    with pytest.raises(O.OtpError):
        box._fetch(1, "(BODY[])")


def test_sender_rules():
    # Regression: domain matched by "contains" (city.example.evil.com / evilcity.example would pass)
    assert O.from_examplecity("City <donotreply@city.example>")
    assert O.from_examplecity("x@mail.city.example")
    assert not O.from_examplecity("x@city.example.evil.com")
    assert not O.from_examplecity("x@evilcity.example")
    assert O.is_otp("donotreply@city.example", OTP_SUBJ)
    assert not O.is_otp("donotreply@city.example", "MyCity Password Changed")


def test_mailbox_user_from_registry(tmp_path):
    # Regression: username hard-coded / arbitrary pick when the registry has several hotmail sources
    p = tmp_path / "deals.toml"
    p.write_text(f'[[source]]\nid = "a"\nkind = "hotmail"\nuser = "kid@example.org"\nsecret = "{O.H.TOKEN_NAME}"\n'
                 '[[source]]\nid = "b"\nkind = "rss"\n', encoding="utf-8")
    assert O.mailbox_user(p) == "kid@example.org"
    p.write_text(p.read_text() + f'[[source]]\nid = "c"\nkind = "hotmail"\nuser = "two@example.org"\nsecret = "{O.H.TOKEN_NAME}"\n')
    with pytest.raises(O.OtpError) as e:
        O.mailbox_user(p)
    assert e.value.kind == "config"


def test_connect_reads_token_only_on_server_and_never_writes_back():
    # Regression: refresh token read from the secret store on other machines / Microsoft's new refresh token written back (rotation belongs to deals-watch)
    got = []
    with pytest.raises(O.OtpError) as e:
        O.connect("kid@example.org", get=lambda n: got.append(n) or "x" * 40, host_id=lambda: "mac")
    assert e.value.kind == "secret" and got == []
    posts, fake = [], FakeImap()
    fake.authenticate = lambda mech, fn: posts.append(("auth", mech, fn(b"")))

    def post(url, form):
        posts.append(("post", form["grant_type"]))
        return 200, {"access_token": "acc-token", "refresh_token": "n" * 40}
    box = O.connect("kid@example.org", get=lambda n: "r" * 40, host_id=lambda: "server", post=post, imap=lambda: fake)
    assert isinstance(box, O.Mailbox)
    assert posts[0] == ("post", "refresh_token") and posts[1][1] == "XOAUTH2"
    assert b"auth=Bearer acc-token" in posts[1][2]


def test_forged_or_unsigned_otp_mail_is_not_used():
    # Red if: only the forgeable From + subject are checked (a newer forged email takes the only submission), or a fake auth header inside the email counts
    bad = ("mx.microsoft.com 1; spf=fail smtp.mailfrom=evil.example; dkim=none header.d=none;dmarc=fail header.from=city.example")
    other = "mx.microsoft.com 1; dkim=pass (signature was verified) header.d=email.evil.example;dmarc=fail"
    lookalike = "mx.microsoft.com 1; dkim=pass header.d=city.example.evil.example"
    inbox = {1: otp_mail(T0 + 5, "111111", "<real@city.example>")}
    for uid, auth in ((2, (bad,)), (3, (other,)), (4, (lookalike,)), (5, ()), (6, (bad, AUTH_OK))):
        inbox[uid] = dict(otp_mail(T0 + 10 + uid, "999999", f"<fake{uid}@x>"), auth=auth)
    box = O.Mailbox(FakeImap(inbox))
    assert [r.uid for r in box.scan(T0)] == [1] and box.unsigned == 5
    only_fake = O.Mailbox(FakeImap({2: inbox[2]}))
    with pytest.raises(O.OtpError) as e:
        O.wait_code(only_fake, T0, wait_s=0)
    assert e.value.kind == "unsigned"
    assert O.signed(f"Authentication-Results: {AUTH_OK}\r\n\r\n".encode())


def test_mail_already_there_before_password_is_not_this_login_s_code():
    # Red if: the previous login's code (receive time within clock skew) uses up the only submission while the new one has not arrived
    fake = FakeImap({7: otp_mail(T0 - 30, "111111", "<prev@city.example>")})
    box = O.Mailbox(fake)
    stale = box.existing(T0)
    assert stale == [O.sha16("<prev@city.example>")]
    t = [T0]

    def sleep(s):
        t[0] += s
        fake.boxes["INBOX"][8] = otp_mail(T0 + 12, "222222", "<now@city.example>")
    code, ref = O.wait_code(box, T0, used=stale, clock=lambda: t[0], sleep=sleep, wait_s=60)
    assert (code, ref.uid) == ("222222", 8)


def test_old_codes_in_a_junk_folder_we_could_not_read_are_not_used():
    # Red if: junk cannot be opened while recording old mail but opens while waiting, and the previous code (within skew) is submitted
    fake = FakeImap(junk={7: otp_mail(T0 - 30, "111111", "<prev@city.example>")})
    junk = fake.boxes.pop("JUNK")
    box = O.Mailbox(fake)
    assert box.existing(T0) == []
    fake.boxes["JUNK"] = junk
    assert box.scan(T0) == []
    fake.boxes["INBOX"][8] = otp_mail(T0 + 12, "222222", "<now@city.example>")
    assert [r.uid for r in box.scan(T0)] == [8]


def test_junk_folder_is_resolved_once_per_login():
    # Red if: LIST fails while recording (default name used), another junk folder is detected while waiting, and an old code comes from it
    fake = FakeImap()
    fake.LIST = [b'(\\HasNoChildren \\Junk) "/" Spam']
    fake.boxes["SPAM"] = {7: otp_mail(T0 - 30, "111111", "<prev@city.example>")}
    box, real_list = O.Mailbox(fake), fake.list
    fake.list = lambda: (_ for _ in ()).throw(OSError("x"))
    stale = box.existing(T0)
    fake.list = real_list
    assert box.scan(T0, used=stale) == []


def test_trash_readback_rechecks_uidvalidity():
    # Red if: the mailbox is rebuilt during the move and "not found under that UID" is reported as moved to trash
    fake = FakeImap({30: otp_mail(T0, mid="<take@city.example>")})
    real_uid = fake.uid

    def uid(cmd, *args):
        out = real_uid(cmd, *args)
        if cmd == "MOVE":
            fake.uidvalidity = 9
        return out
    fake.uid = uid
    ref = O.Ref("INBOX", 7, 30, "<take@city.example>", OTP_SUBJ, T0)
    assert O.Mailbox(fake).trash(ref).startswith("unknown:")
