# -*- coding: utf-8 -*-
"""gmail.search and gmail.send_reply with attachments / to the contact address in the body. Replays the shape of a strata notice:
sent from noreply, the body says "report to pm@...". IMAP / SMTP are all fake, ⛔ no network."""
from __future__ import annotations

import email
import hashlib
import os
import re
from datetime import datetime
from email import policy
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon.connectors import gmail as G
from gideon.connectors import gmail_find as F
from gideon.core.executor import BeforeEffectError, Executor
from gideon.core.store import Store

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 22, 17, 0, tzinfo=ZoneInfo("America/Vancouver"))
NOREPLY = "noreply@strata.example"
PAUL = "pm@strata.example"
CEIL_ID = "<ceiling@smtp.sendgrid.net>"
JPG = b"\xff\xd8\xff\xe0" + b"ceiling-1" * 20
PNG = b"\x89PNG\r\n\x1a\n" + b"ceiling-2" * 20


def mail(frm, to, subject, mid, body, *, date="Mon, 09 Nov 2026 11:52:43 -0800", bulk=False, reply_to=""):
    m = EmailMessage(policy=policy.SMTP)
    m["From"], m["To"], m["Subject"], m["Message-ID"], m["Date"] = frm, to, subject, mid, date
    if bulk:
        m["List-Unsubscribe"] = "<mailto:u@x.ca>"
    if reply_to:
        m["Reply-To"] = reply_to
    m.set_content(body)
    return bytes(m)


CEILING = mail(f"EXAMPLE STRATA <{NOREPLY}>", G.USER, "ACME COURT - Ceiling Repairs", CEIL_ID,
               f"Owners of Strata Plan EPS0000. Residents who are experiencing peeling ceiling plaster are asked to report "
               f"deficiencies to Paul Lane at {PAUL} .\nFrom: Nora Quinn, Senior Strata Agent\n[header-back@2x.png]")
SMOKE = mail(f"EXAMPLE STRATA <{NOREPLY}>", G.USER, "ACME COURT - Smoking Reminder", "<smoke@x>",
             "Strata reminder. Contact your agent nora@strata.example with questions.", date="Mon, 14 Dec 2026 10:00:00 -0800")
NEWS = mail("Listings Digest <news@listings.example>", G.USER, "Strata market news", "<news@listings>", "Strata sales are up.",
            bulk=True, date="Thu, 10 Dec 2026 10:00:00 -0800")


class World:
    def __init__(self, mails=(CEILING, SMOKE, NEWS), sent=()):
        self.boxes = {G.ALL: {100 + i: m for i, m in enumerate(mails)}, G.SENT: {500 + i: m for i, m in enumerate(sent)}}
        self.queries: list = []
        self.smtp_msgs: list = []
        self.sent_lands = True
        self.tamper = False

    def imap(self, host, port, timeout=None):
        return IMAP(self)

    def smtp(self, host, port, timeout=None):
        return SMTP(self)


class IMAP:
    def __init__(self, w):
        self.w, self.box, self.literal = w, None, None

    def login(self, user, pw):
        pass

    def logout(self):
        return "BYE", []

    def select(self, box, readonly=False):
        assert readonly is True
        self.box = box
        return "OK", [b"1"]

    def _raw(self, q):
        """(a OR b) (c OR d) -in:drafts: AND between groups, OR within, matched against the whole raw mail."""
        self.w.queries.append(q)
        if q.startswith("rfc822msgid:"):
            return []
        groups = re.findall(r"\(((?:[^()]|\([^()]*\))*)\)", q)
        frm = re.search(r"\bfrom:(\S+)", q)
        out = []
        for u, raw in self.w.boxes[self.box].items():
            m = email.message_from_bytes(raw, policy=policy.default)
            body = m.get_body(preferencelist=("plain",))
            text = f"{m['From']} {m['Subject']} {body.get_content() if body else ''}".lower()
            if (not frm or frm.group(1).lower() in str(m["From"]).lower()) and all(any(all(w in text for w in alt.strip("() ").lower().split()) for alt in g.split(" OR ")) for g in groups):
                out.append(u)
        return out

    def uid(self, cmd, *args):
        mails = self.w.boxes[self.box]
        if cmd == "SEARCH":
            if args[0] == "CHARSET":
                hit = self._raw(self.literal.decode("utf-8"))
            else:
                crit = args[1:]
                if crit[0] == "X-GM-RAW":
                    hit = self._raw(crit[1].strip('"'))
                elif crit[0] == "X-GM-THRID":
                    hit = [int(crit[1])]
                elif crit[0] == "HEADER":
                    want = crit[2].strip('"')
                    hit = [u for u, r in mails.items() if want in (email.message_from_bytes(r)["Message-ID"] or "")]
                elif crit[0] in ("TO", "FROM", "CC"):
                    want = crit[1].strip('"')
                    hit = [u for u, r in mails.items() if want in (email.message_from_bytes(r)[crit[0].title()] or "")]
                else:
                    raise AssertionError(crit)
            return "OK", [" ".join(map(str, sorted(hit))).encode()]
        if cmd == "FETCH":
            u, item = int(args[0]), args[1]
            if "RFC822.SIZE" in item:
                return "OK", [f"1 (UID {u} RFC822.SIZE {len(mails[u])})".encode()]
            if "X-GM-THRID" in item:
                return "OK", [f"1 (X-GM-THRID {u} UID {u})".encode()]
            assert "BODY.PEEK" in item, "⛔ PEEK only"
            return "OK", [(b"1 (BODY[] {n}", mails[u]), b")"]
        raise AssertionError(f"⛔ {cmd} not allowed")


class SMTP:
    def __init__(self, w):
        self.w = w

    def login(self, user, pw):
        pass

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.w.smtp_msgs.append((list(to_addrs), msg))
        if self.w.sent_lands:
            raw = bytes(msg)
            if self.w.tamper:                          # the attachment did not make it into the Sent copy
                bare = EmailMessage(policy=policy.SMTP)
                for k in ("From", "To", "Subject", "Message-ID"):
                    bare[k] = msg[k]
                bare.set_content("x")
                raw = bytes(bare)
            self.w.boxes[G.SENT][900 + len(self.w.smtp_msgs)] = raw
        return {}

    def quit(self):
        pass


def use(monkeypatch, tmp_path, w):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(G, "IMAP_FACTORY", w.imap)
    monkeypatch.setattr(G, "SMTP_FACTORY", w.smtp)
    monkeypatch.setattr(G, "load_password", lambda: "pw")
    monkeypatch.setattr(G, "SLEEP", lambda s: None)
    return w


class Ctx:
    actor = "alex"


def search(**params):
    return F.search(params, Ctx())


def test_replay_strata_ceiling_picks_listed_contact(monkeypatch, tmp_path):
    # Red if: no contact address is taken from the body of a noreply mail -> no candidate; scoring ignores the topic words -> a newer smoking notice wins
    use(monkeypatch, tmp_path, World())
    r = search(terms="Strata", topic="ceiling, plaster")
    top = r["candidates"][0]
    assert (top["to"], top["message_id"], top["via"], top["sender"]) == (PAUL, CEIL_ID, "body", NOREPLY)
    assert top["subject"] == "ACME COURT - Ceiling Repairs" and r["confident"] is True
    assert all(c["to"] not in (NOREPLY, "news@listings.example", G.USER) for c in r["candidates"])
    assert not [c for c in r["candidates"] if c["to"].endswith(".png")]     # hit for real: an image file name taken for an address


def test_without_topic_many_candidates_are_not_confident(monkeypatch, tmp_path):
    # Red if: confident looks only at the score gap -> picks one of two property manager addresses itself, no button
    use(monkeypatch, tmp_path, World())
    r = search(terms="Strata")
    assert {c["to"] for c in r["candidates"]} == {PAUL, "nora@strata.example"} and r["confident"] is False


def test_hint_ids_and_alex_sent_and_real_sender(monkeypatch, tmp_path):
    person = mail("Jamie Hart <mel@x.com>", G.USER, "Piano makeup", "<mel@x>", "piano lesson", reply_to="studio@x.com")
    mine = mail(f"Alex <{G.USER}>", "Blake <banker@bank.example>, alex.alt@example.com", "Re: piano loan", "<w@x>", "piano")
    use(monkeypatch, tmp_path, World([person, mine], sent=[mine]))
    r = search(terms="piano")
    by = {c["to"]: c for c in r["candidates"]}
    assert set(by) == {"studio@x.com", "banker@bank.example"}          # Reply-To first; own mail maps to its recipient; own address does not count
    assert by["banker@bank.example"]["via"] == "to" and by["banker@bank.example"]["two_way"]
    # Red if: old mail bodies go back into the search result -> private mail of unchosen people enters the model and the checkpoint
    assert not any("style" in c for c in r["candidates"])
    hinted = search(terms="nothingmatches", hint_ids="<mel@x>")
    assert [c["to"] for c in hinted["candidates"]] == ["studio@x.com"]


def test_nothing_reachable_names_the_closest_mail(monkeypatch, tmp_path):
    bare = mail(f"Portal <{NOREPLY}>", G.USER, "Ceiling notice", "<p@x>", "Strata ceiling. Log in to the portal.")
    use(monkeypatch, tmp_path, World([bare]))
    r = search(terms="Strata", topic="ceiling")
    assert r["candidates"] == [] and r["confident"] is False
    assert r["nearest"] == {"subject": "Ceiling notice", "sender": NOREPLY, "date": "2026-11-09"}


def test_chinese_term_uses_utf8_literal_and_words_are_cleaned(monkeypatch, tmp_path):
    w = use(monkeypatch, tmp_path, World())
    search(terms='钢琴"老师"')
    assert w.queries and "钢琴" in w.queries[-1]
    assert F.words('a(b) OR, "Example Strata"}, x, Example Strata', 5) == ["a b OR", "Example Strata"]


def test_only_alex_and_terms_required(monkeypatch, tmp_path):
    use(monkeypatch, tmp_path, World())

    class Sam:
        actor = "sam"
    with pytest.raises(BeforeEffectError):
        F.search({"terms": "Strata"}, Sam())
    with pytest.raises(BeforeEffectError):
        search(terms=" , ")


def test_imap_error_names_the_step(monkeypatch, tmp_path):
    w = use(monkeypatch, tmp_path, World())

    def boom(self, q):
        raise OSError("reset")
    monkeypatch.setattr(IMAP, "_raw", boom)
    with pytest.raises(BeforeEffectError, match="搜 Gmail 这一步失败"):
        search(terms="Strata")
    assert w.smtp_msgs == []


# ---------------------------------------------------------------- sending: attachments + contact address from the body

def ex(tmp_path):
    reg = C.load(ROOT / "config")
    return Executor(reg, Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW,
                    allow_disabled=True, allow_any_host=True)


def send(e, args, rid="rid-1"):
    return e.execute("gmail.send_reply", args, principal_kind="cli", principal_id="alex", request_id=rid)


ARGS = {"to": PAUL, "body": "Hi Paul,\n\nPlease see the photos.\n\nAlex", "in_reply_to": CEIL_ID}


def test_send_to_listed_contact_with_two_photos_and_readback(monkeypatch, tmp_path):
    # Red if: recipients only come from headers -> failed; attachment not sent / not compared on read-back -> attachments assert fails
    w = use(monkeypatch, tmp_path, World())
    names = [G.save_attachment(JPG), G.save_attachment(PNG)]
    out = send(ex(tmp_path), {**ARGS, "attachments": ",".join(names)})
    assert out.status == "succeeded", out.message
    (to, msg), = w.smtp_msgs
    assert to == [PAUL] and msg["In-Reply-To"] == CEIL_ID and msg["Subject"] == "Re: ACME COURT - Ceiling Repairs"
    atts = list(msg.iter_attachments())
    assert [a.get_filename() for a in atts] == ["photo-1.jpg", "photo-2.png"]
    assert [a.get_payload(decode=True) for a in atts] == [JPG, PNG]
    assert out.receipt.verify["attachments"] == 2 and out.receipt.verify["attachments_ok"] is True


def test_sent_copy_missing_attachment_is_not_success(monkeypatch, tmp_path):
    w = use(monkeypatch, tmp_path, World())
    w.tamper = True
    out = send(ex(tmp_path), {**ARGS, "attachments": G.save_attachment(JPG)})
    assert out.status == "unknown" and len(w.smtp_msgs) == 1


@pytest.mark.parametrize("to", ["attacker@evil.com", "someone.else@strata.example"])
def test_address_not_written_in_body_is_refused(monkeypatch, tmp_path, to):
    w = use(monkeypatch, tmp_path, World())
    out = send(ex(tmp_path), {**ARGS, "to": to})
    assert out.status == "failed" and w.smtp_msgs == []


def test_body_address_of_other_domain_needs_noreply_sender(monkeypatch, tmp_path):
    person = mail("Bob <bob@x.com>", G.USER, "hi", "<b@x>", "write to carol@y.com")
    w = use(monkeypatch, tmp_path, World([person]))
    out = send(ex(tmp_path), {**ARGS, "to": "carol@y.com", "in_reply_to": "<b@x>"})
    assert out.status == "failed" and w.smtp_msgs == []


@pytest.mark.parametrize("bad", ["/etc/hosts", "../x.jpg", "a" * 64 + ".jpg"])
def test_attachments_only_accept_stored_names(monkeypatch, tmp_path, bad):
    w = use(monkeypatch, tmp_path, World())
    out = send(ex(tmp_path), {**ARGS, "attachments": bad})
    assert out.status in ("failed", "needs_clarification", "rejected") and w.smtp_msgs == []


def test_tampered_stored_file_is_not_sent(monkeypatch, tmp_path):
    w = use(monkeypatch, tmp_path, World())
    name = G.save_attachment(JPG)
    (G.attach_dir() / name).write_bytes(PNG)
    out = send(ex(tmp_path), {**ARGS, "attachments": name})
    assert out.status == "failed" and w.smtp_msgs == []


def test_save_attachment_rejects_non_images_and_oversize_total(monkeypatch, tmp_path):
    w = use(monkeypatch, tmp_path, World())
    with pytest.raises(ValueError):
        G.save_attachment(b"#!/bin/sh")
    assert G.save_attachment(JPG) == hashlib.sha256(JPG).hexdigest() + ".jpg"
    monkeypatch.setattr(G, "MAX_ATTACH_BYTES", 10)
    out = send(ex(tmp_path), {**ARGS, "attachments": G.save_attachment(JPG)})
    assert out.status == "failed" and w.smtp_msgs == []


@pytest.mark.parametrize("addr,silent", [
    (NOREPLY, True), ("no-reply@x.com", True), ("donotreply@x.com", True), ("ownerupdates@strata.example", True),
    ("news@listings.example", True), ("pm@strata.example", False), ("reply@x.com", False), ("newsha@x.com", False)])
def test_noreply_shapes(addr, silent):
    assert bool(G.NOREPLY_RE.match(addr)) is silent


def test_confident_when_only_the_top_mail_subject_is_about_it():
    # hit for real: a mortgage reply happened to contain the word and Alex had written to it, gap only 4 -> a row of unrelated buttons
    a = {"topic": True, "in_subject": True, "score": 11}
    b = {"topic": True, "in_subject": False, "score": 7}
    assert F.confident([a, b]) is True
    assert F.confident([a, {**b, "in_subject": True}]) is False      # both subjects are about it: let him tap
    assert F.confident([{**a, "in_subject": False}, b]) is False


def test_unit_number_comes_from_mail_alex_sent_to_the_same_company(monkeypatch, tmp_path):
    # hit for real: never wrote to Paul -> draft had no unit number; he had written "unit 101" to Nora at the same property manager
    old = mail(f"Alex <{G.USER}>", "Nora <nora@strata.example>", "Gate", "<w-nora@x>", "This is the resident of unit 101.")
    other = mail(f"Alex <{G.USER}>", "friend@hotmail.com", "Hi", "<w-friend@x>", "private note")
    use(monkeypatch, tmp_path, World(sent=[old, other]))
    top = search(terms="Strata", topic="ceiling, plaster")["candidates"][0]
    assert top["to"] == PAUL and top["two_way"] is False
    got = G.read_thread({"message_id": CEIL_ID, "contact": PAUL}, Ctx())
    assert any("unit 101" in s["text"] for s in got["style"])
    assert G.read_thread({"message_id": CEIL_ID}, Ctx())["style"] == []


@pytest.mark.parametrize("sender,contact", [
    ("bob@proton.me", "carol@proton.me"),                     # a real person's mail, not an organisation notice
    ("noreply@gmx.com", "bob@gmx.com"),                       # public mail domain
    (NOREPLY, "bob@other.com"),                               # the notice asks to contact another company
])
def test_only_the_same_company_lends_its_old_mail(monkeypatch, tmp_path, sender, contact):
    # Red if: same organisation judged by mail domain alone -> old mail to an unrelated person becomes this draft's tone and facts
    notice = mail(sender, G.USER, "Ceiling", "<org@x>", f"Please contact {contact}.")
    old = mail(f"Alex <{G.USER}>", "x@" + contact.split("@")[1], "Hi", "<w-x@x>", "private note")
    use(monkeypatch, tmp_path, World([notice], sent=[old]))
    assert G.read_thread({"message_id": "<org@x>", "contact": contact}, Ctx())["style"] == []


# ---------------------------------------------------------------- leftovers from the whole-change re-review
def test_truncated_accented_address_is_not_a_contact(monkeypatch, tmp_path):
    # Red if: only the ASCII prefix is blocked -> équipe@ cut to quipe@ (never listed in the body)
    notice = mail(f"Portal <{NOREPLY}>", G.USER, "Ceiling", "<e@x>",
                  "Strata ceiling: écrire à équipe@strata.example 或发给amy@strata.example")
    use(monkeypatch, tmp_path, World([notice]))
    assert [c["to"] for c in search(terms="Strata", topic="ceiling")["candidates"]] == ["amy@strata.example"]


def test_account_address_and_stray_mentions_are_not_contacts(monkeypatch, tmp_path):
    # Red if: any well-formed address in the body counts -> a bill's account address / a third party mentioned in passing becomes a recipient
    notice = mail(f"Portal <{NOREPLY}>", G.USER, "Ceiling", "<a@x>",
                  "Strata ceiling bill.\n\nYour account email: me.alias@shaw.ca\n\nThis email was sent to old@hotmail.com\n\n"
                  "Neighbour photos from jane@elsewhere.com\n\nQuestions? Contact help@vendor.com")
    w = use(monkeypatch, tmp_path, World([notice]))
    assert [c["to"] for c in search(terms="Strata", topic="ceiling")["candidates"]] == ["help@vendor.com"]
    out = send(ex(tmp_path), {**ARGS, "to": "jane@elsewhere.com", "in_reply_to": "<a@x>"})
    assert out.status == "failed" and w.smtp_msgs == []


def html_mail(mid, html, subject="Ceiling", plain=None):
    m = EmailMessage(policy=policy.SMTP)
    m["From"], m["To"], m["Subject"], m["Message-ID"] = f"Portal <{NOREPLY}>", G.USER, subject, mid
    m["Date"] = "Mon, 09 Nov 2026 11:52:43 -0800"
    if plain is None:
        m.set_content(html, subtype="html")
    else:
        m.set_content(plain)
        m.add_alternative(html, subtype="html")
    return bytes(m)


def test_mailto_target_is_read_and_quoted_box_is_not(monkeypatch, tmp_path):
    # Red if: only visible text is read -> the contact in a mailto is lost; gmail_quote not recognised -> an address from old mail becomes a recipient
    html = ('<p>Strata ceiling: <a href="mailto:pm@strata.example?subject=x">联系物业</a></p>'
            '<div class="gmail_quote"><div>older: contact old@strata.example</div></div>')
    use(monkeypatch, tmp_path, World([html_mail("<h1@x>", html, plain="Strata ceiling: 联系物业")]))
    assert [c["to"] for c in search(terms="Strata", topic="ceiling")["candidates"]] == [PAUL]


def test_bulk_notice_from_a_stranger_is_offered_but_not_assumed(monkeypatch, tmp_path):
    # Red if: group mail is recorded only for header candidates -> one support address in a mail with unsubscribe gets accepted
    promo = mail("Shop <noreply@shop.com>", G.USER, "Strata ceiling sale", "<sale@x>",
                 "Strata ceiling. Contact help@shop.com", bulk=True)
    use(monkeypatch, tmp_path, World([promo]))
    r = search(terms="Strata", topic="ceiling")
    assert [c["to"] for c in r["candidates"]] == ["help@shop.com"] and r["confident"] is False
    old = mail(f"Alex <{G.USER}>", "mary@shop.com", "Hi", "<w-s@x>", "hello")
    use(monkeypatch, tmp_path, World([promo], sent=[old]))             # corresponded with this company before
    assert search(terms="Strata", topic="ceiling")["confident"] is True


def test_the_mail_about_the_matter_wins_over_a_hinted_unrelated_one(monkeypatch, tmp_path):
    # Red if: one address keeps only its highest total -> an unrelated mail with the notice bonus hides the one really about it, wrong thread
    about = mail(f"Portal <{NOREPLY}>", G.USER, "Owner notice", CEIL_ID, f"Strata: peeling ceiling, contact {PAUL}")
    other = mail(f"Portal <{NOREPLY}>", G.USER, "Strata gate fob", "<gate@x>", f"Strata gate. Contact {PAUL}",
                 date="Mon, 14 Dec 2026 10:00:00 -0800")
    use(monkeypatch, tmp_path, World([about, other]))
    monkeypatch.setattr(F, "_raw_search", lambda c, q: [100] if "ceiling" in q else [100, 101])
    r = search(terms="Strata", topic="ceiling", hint_ids="<gate@x>")
    assert [(c["to"], c["message_id"]) for c in r["candidates"]] == [(PAUL, CEIL_ID)]


def test_history_with_someone_only_copied_is_found(monkeypatch, tmp_path):
    # Red if: old mail searched by To only -> no old mail readable for someone just judged "corresponded with"
    mine = mail(f"Alex <{G.USER}>", "bob@x.com", "lunch", "<w-cc@x>", "see you at noon")
    mine = mine.replace(b"Subject:", b"Cc: alice@y.com\nSubject:", 1)
    use(monkeypatch, tmp_path, World([mine], sent=[mine]))
    w = G._imap("pw")
    assert [s["text"] for s in G._style(w, "alice@y.com", set())] == ["see you at noon"]


def test_same_photo_saved_concurrently_never_shares_a_temp_file(monkeypatch, tmp_path):
    # Red if: same content shares one .tmp -> the other side cannot find the file when renaming, the image is recorded as not fetched
    use(monkeypatch, tmp_path, World())
    real, inner = os.replace, []

    def interleaved(a, b):
        if not inner:
            inner.append(1)
            G.save_attachment(JPG)
        real(a, b)
    monkeypatch.setattr(G.os, "replace", interleaved)
    name = G.save_attachment(JPG)
    assert (G.attach_dir() / name).read_bytes() == JPG and not list(G.attach_dir().glob("*.tmp"))


# ---------------------------------------------------------------- dev-review round 1
def test_address_only_in_quoted_history_is_not_a_contact(monkeypatch, tmp_path):
    notice = mail(f"Portal <{NOREPLY}>", G.USER, "Ceiling", "<q@x>",
                  "Strata ceiling: log in to the portal.\n\n> older: write to old.contact@strata.example")
    w = use(monkeypatch, tmp_path, World([notice]))
    assert search(terms="Strata", topic="ceiling")["candidates"] == []
    out = send(ex(tmp_path), {**ARGS, "to": "old.contact@strata.example", "in_reply_to": "<q@x>"})
    assert out.status == "failed" and w.smtp_msgs == []


def test_notice_hint_alone_does_not_count_as_topic_match(monkeypatch, tmp_path):
    use(monkeypatch, tmp_path, World())
    r = search(terms="Strata", topic="drywall", hint_ids="<smoke@x>")
    assert not any(c["topic"] for c in r["candidates"]) and r["confident"] is False


def test_already_sent_is_recognised_after_photos_are_gone(monkeypatch, tmp_path):
    # Red if: attachments are read before checking Sent -> mail already sent, images cleared, recorded as "failed before sending"
    w = use(monkeypatch, tmp_path, World())
    name = G.save_attachment(JPG)
    params = {**ARGS, "attachments": name}
    ctx = type("Ctx", (), {"actor": "alex", "request_id": "r-1"})()
    first = G.send_reply(dict(params, subject=""), ctx)
    (G.attach_dir() / name).unlink()
    again = G.send_reply(dict(params, subject=""), ctx)
    assert again["already_sent"] and again["attachments"] == first["attachments"] == 1 and len(w.smtp_msgs) == 1


def test_old_attachments_are_pruned_and_oversize_refused(monkeypatch, tmp_path):
    use(monkeypatch, tmp_path, World())
    old = G.attach_dir() / G.save_attachment(JPG)
    os.utime(old, (1, 1))
    new = G.save_attachment(PNG)
    assert not old.exists() and (G.attach_dir() / new).exists()
    monkeypatch.setattr(G, "MAX_ATTACH_BYTES", 4)
    with pytest.raises(BeforeEffectError, match="超过"):
        G._load_attachments([new])


# ---------------------------------------------------------------- dev-review round 2
def test_footer_and_html_quoted_addresses_are_not_contacts(monkeypatch, tmp_path):
    notice = mail(f"Portal <{NOREPLY}>", G.USER, "Ceiling", "<f@x>", "Strata ceiling. privacy@strata.example unsubscribe@x.com")
    use(monkeypatch, tmp_path, World([notice]))
    assert search(terms="Strata", topic="ceiling")["candidates"] == []
    html = EmailMessage()
    html["Subject"] = "x"
    html.set_content("<p>hi</p><blockquote>old.contact@strata.example</blockquote><p>new@strata.example</p>", subtype="html")
    assert "old.contact" not in G._text_of(bytes(html)) and "new@strata.example" in G._text_of(bytes(html))


def test_wrote_to_needs_the_exact_address(monkeypatch, tmp_path):
    # Red if: a TO substring hit counts as correspondence -> mail to joann@ adds score to ann@
    ann = mail("Ann <ann@example.com>", G.USER, "Strata", "<ann@x>", "Strata")
    mine = mail(f"Alex <{G.USER}>", "joann@example.com", "Hi", "<w-jo@x>", "x")
    use(monkeypatch, tmp_path, World([ann], sent=[mine]))
    assert search(terms="Strata")["candidates"][0]["two_way"] is False


def test_mail_i_sent_to_several_picks_the_named_one(monkeypatch, tmp_path):
    mine = mail(f"Alex <{G.USER}>", "Bob <bob@x.com>, Alice <alice@y.com>", "lunch", "<w-two@x>", "Alice lunch")
    use(monkeypatch, tmp_path, World([mine], sent=[mine]))
    assert [c["to"] for c in search(terms="Alice")["candidates"]] == ["alice@y.com"]
    assert {c["to"] for c in search(terms="lunch")["candidates"]} == {"bob@x.com", "alice@y.com"}


def test_bulk_mail_does_not_hide_a_normal_one_from_the_same_address(monkeypatch, tmp_path):
    bulk = mail("Shop <hi@shop.com>", G.USER, "Strata sale", "<bulk@x>", "Strata", bulk=True)
    plain = mail("Shop <hi@shop.com>", G.USER, "your order", "<plain@x>", "Strata order")
    use(monkeypatch, tmp_path, World([plain, bulk]))
    assert [c["message_id"] for c in search(terms="Strata")["candidates"]] == ["<plain@x>"]


def test_topical_notice_is_read_before_newer_unrelated_ones(monkeypatch, tmp_path):
    # Red if: the body read budget is spent newest first -> newer unrelated notices push out the subject match
    monkeypatch.setattr(F, "MAX_BODY_READS", 1)
    use(monkeypatch, tmp_path, World([CEILING, SMOKE]))
    assert search(terms="Strata", topic="ceiling")["candidates"][0]["to"] == PAUL


# ---------------------------------------------------------------- dev-review third time
def test_body_address_is_never_a_truncated_one(monkeypatch, tmp_path):
    notice = mail(f"Portal <{NOREPLY}>", G.USER, "Ceiling", "<o@x>", "Strata ceiling: write to o'connor@strata.example or 'amy@strata.example'")
    w = use(monkeypatch, tmp_path, World([notice]))
    assert {c["to"] for c in search(terms="Strata", topic="ceiling")["candidates"]} == {"amy@strata.example"}     # the send gate rejects apostrophes
    out = send(ex(tmp_path), {**ARGS, "to": "connor@strata.example", "in_reply_to": "<o@x>"})
    assert out.status == "failed" and w.smtp_msgs == []


def test_nested_html_quotes_are_removed():
    html = EmailMessage()
    html.set_content("<blockquote>a@old.com<blockquote>b@old.com</blockquote>c@old.com</blockquote>new@x.com", subtype="html")
    assert "old.com" not in G._text_of(bytes(html)) and "new@x.com" in G._text_of(bytes(html))


def test_cc_and_named_body_contact_are_not_dropped(monkeypatch, tmp_path):
    mine = mail(f"Alex <{G.USER}>", "Bob <bob@x.com>", "lunch", "<w-cc@x>", "lunch")
    mine = mine.replace(b"Subject:", b"Cc: Alice <alice@y.com>\nSubject:", 1)
    use(monkeypatch, tmp_path, World([mine], sent=[mine]))
    assert [(c["to"], c["two_way"]) for c in search(terms="Alice")["candidates"]] in ([], [("alice@y.com", True)])
    many = mail(f"Portal <{NOREPLY}>", G.USER, "Strata", "<m@x>", "contact a@s.com b@s.com c@s.com paul@s.com")
    use(monkeypatch, tmp_path, World([many]))
    assert search(terms="Strata, paul")["candidates"] and "paul@s.com" in [c["to"] for c in search(terms="paul, Strata")["candidates"]]


def test_margin_rule_looks_at_every_other_candidate():
    a, b, c = ({"topic": t, "in_subject": False, "score": s} for t, s in ((True, 17), (False, 12), (True, 11)))
    assert F.confident([a, b, c]) is False and F.confident([a, b]) is True


# ---------------------------------------------------------------- dev-review round 2 (after commit)
def test_half_addresses_and_unsendable_ones_are_dropped(monkeypatch, tmp_path):
    notice = mail(f"Portal <{NOREPLY}>", G.USER, "Ceiling", "<h@x>",
                  "Strata ceiling: first!last@strata.example o'connor@strata.example mailto:ok@strata.example")
    use(monkeypatch, tmp_path, World([notice]))
    assert [c["to"] for c in search(terms="Strata", topic="ceiling")["candidates"]] == ["ok@strata.example"]


def test_someone_i_only_cc_counts_as_written_to(monkeypatch, tmp_path):
    mine = mail(f"Alex <{G.USER}>", "bob@x.com", "hi", "<w-c@x>", "x")
    mine = mine.replace(b"Subject:", b"Cc: alice@y.com\nSubject:", 1)

    class C:
        def uid(self, cmd, *a):
            return ("OK", [b"7" if a[1] == "CC" else b""]) if cmd == "SEARCH" else ("OK", [(b"", mine)])
    assert F._wrote_address(C(), "alice@y.com") is True


def test_a_name_only_found_in_the_body_is_offered_not_assumed(monkeypatch, tmp_path):
    # Red if: a single hit is accepted -> looking for Alice but drafting straight to Bob who mentions her
    use(monkeypatch, tmp_path, World([mail("Bob <bob@x.com>", G.USER, "hi", "<b@x>", "Alice says hello")]))
    r = search(terms="Alice")
    assert [c["to"] for c in r["candidates"]] == ["bob@x.com"] and r["confident"] is False


def test_history_with_a_longer_domain_is_not_history_with_this_one(monkeypatch, tmp_path):
    # Red if: TO substring as correspondence -> having written to vendor.com.au trusts an unknown group mail from vendor.com
    promo = mail("Shop <noreply@vendor.com>", G.USER, "Strata ceiling", "<sale@x>", "Contact help@vendor.com", bulk=True)
    old = mail(f"Alex <{G.USER}>", "x@vendor.com.au", "Hi", "<w-v@x>", "hello")
    use(monkeypatch, tmp_path, World([promo], sent=[old]))
    assert search(terms="Strata", topic="ceiling")["confident"] is False


def test_contact_cue_does_not_carry_into_the_next_sentence(monkeypatch, tmp_path):
    # Red if: the contact cue carries across sentences -> the former tenant's address in the next sentence becomes a recipient
    notice = mail(f"Portal <{NOREPLY}>", G.USER, "Ceiling", "<s@x>",
                  "Strata ceiling: contact us in the portal. Former tenant was old@hotmail.com")
    use(monkeypatch, tmp_path, World([notice]))
    assert search(terms="Strata", topic="ceiling")["candidates"] == []


def test_the_only_subject_match_is_never_pushed_off_the_buttons():
    # Red if: top four by total only -> the one about this matter cannot be tapped
    ranked = [{"to": str(i), "in_subject": False} for i in range(4)] + [{"to": "hit", "in_subject": True}]
    assert [c["to"] for c in F._shortlist(ranked)] == ["0", "1", "2", "hit"]


def test_sent_copy_without_body_is_retried_not_called_missing():
    # Red if: a FETCH without body counts as zero attachments -> recorded unknown right away, no second read-back
    class C:
        def uid(self, cmd, *a):
            return "OK", [b")"]
    with pytest.raises(G.ReadbackError):
        G._sent_digests(C(), 1)


@pytest.mark.parametrize("body", [
    "Strata ceiling: do not send photos to old@strata.example",
    "Strata ceiling: Former tenant was third@gmail.com",
])
def test_excluded_and_public_mailbox_addresses_are_not_contacts(monkeypatch, tmp_path, body):
    # Red if: "send" ignores negation / same public mail domain counts as one organisation -> an excluded or passing address becomes a recipient
    sender = "noreply@gmail.com" if "gmail" in body else NOREPLY
    use(monkeypatch, tmp_path, World([mail(f"Portal <{sender}>", G.USER, "Ceiling", "<n@x>", body)]))
    assert search(terms="Strata", topic="ceiling")["candidates"] == []
