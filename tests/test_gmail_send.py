# -*- coding: utf-8 -*-
"""`gmail.send`: new mail / reply in a thread, multiple recipients + CC, Chinese body, file attachments; Sent read-back; replay does not resend.
Real executor + fake Gmail (the one from tests/test_gmail_find.py)."""
from __future__ import annotations

import smtplib

import pytest

from gideon.connectors import gmail as G
from gideon.connectors import gmail_send as S
from gideon.core.executor import BeforeEffectError
from tests import test_gmail_find as F

TO, CC1 = "alex.alt@example.com", "friend@example.com"
PDF = b"%PDF-1.4\n" + b"lease" * 30
TXT = "第一行\n第二行\n".encode()


@pytest.fixture
def world(monkeypatch, tmp_path):
    return F.use(monkeypatch, tmp_path, F.World())


def send(e, args, rid="rid-s1"):
    return e.execute("gmail.send", args, principal_kind="cli", principal_id="alex", request_id=rid)


def args(**kw):
    return {"to": TO, "subject": "周三见", "body": "您好,\n\n周三见。\n\nAlex", **kw}


def test_new_mail_to_several_people_with_files_reads_back(world, tmp_path):
    # Red check: CC missing from SMTP recipients / original file name lost / newlines in text attachments rewritten → read-back digest mismatch
    names = [G.save_file(PDF, "租约.pdf"), G.save_file(TXT, "说明.txt"), G.save_file(F.JPG, "")]
    out = send(F.ex(tmp_path), args(to=f"{TO}, b@example.com", cc=CC1, attachments=",".join(names)))
    assert out.status == "succeeded", out.message
    (rcpts, msg), = world.smtp_msgs
    assert rcpts == [TO, "b@example.com", CC1] and msg["Cc"] == CC1 and not msg["In-Reply-To"]
    assert msg["Subject"] == "周三见" and "周三见。" in msg.get_body(preferencelist=("plain",)).get_content()
    atts = list(msg.iter_attachments())
    assert [a.get_filename() for a in atts] == ["租约.pdf", "说明.txt", "photo-3.jpg"]
    assert [a.get_payload(decode=True) for a in atts] == [PDF, TXT, F.JPG]
    v = out.receipt.verify
    assert v["attachments"] == 3 and all(v[k] for k in ("subject_ok", "to_ok", "cc_ok", "attachments_ok"))


def test_reply_joins_the_original_thread(world, tmp_path):
    out = send(F.ex(tmp_path), args(to=F.PAUL, subject="Re: ACME COURT - Ceiling Repairs", in_reply_to=F.CEIL_ID))
    assert out.status == "succeeded", out.message
    assert world.smtp_msgs[0][1]["In-Reply-To"] == F.CEIL_ID and out.receipt.result["thread"] is True


def test_missing_original_means_nothing_is_sent(world, tmp_path):
    out = send(F.ex(tmp_path), args(in_reply_to="<nope@x.y>"))
    assert out.status == "failed" and "原邮件" in out.message and world.smtp_msgs == []


@pytest.mark.parametrize("bad, why", [
    ({"to": "Gary Lane"}, "不是邮箱地址"), ({"cc": "a@b.com, 老王"}, "不是邮箱地址"),
    ({"to": ",".join(f"u{i}@x.com" for i in range(11))}, "最多"), ({"body": "  "}, "正文"),
    ({"subject": "a\nb"}, "主题"), ({"attachments": "../../etc/passwd"}, "附件"),
])
def test_bad_parameters_send_nothing(world, tmp_path, bad, why):
    out = send(F.ex(tmp_path), args(**bad))
    assert out.status != "succeeded" and why in out.message and world.smtp_msgs == []


@pytest.mark.parametrize("missing", ["to", "subject", "body"])
def test_required_parameters(world, tmp_path, missing):
    a = args()
    del a[missing]
    assert send(F.ex(tmp_path), a).status != "succeeded" and world.smtp_msgs == []


def test_only_alex_may_send(world):
    class Sam:
        actor, request_id = "sam", "r"

    with pytest.raises(BeforeEffectError, match="Alex"):
        S.send_mail(args(), Sam())
    assert world.smtp_msgs == []


def test_smtp_login_failure_is_a_clean_failure(world, tmp_path, monkeypatch):
    def deny(self, user, pw):
        raise smtplib.SMTPAuthenticationError(535, b"no")

    monkeypatch.setattr(F.SMTP, "login", deny)
    out = send(F.ex(tmp_path), args())
    assert out.status == "failed" and "登录失败" in out.message and world.smtp_msgs == []


def test_replay_and_lost_receipt_never_send_twice(world, tmp_path):
    e = F.ex(tmp_path)
    assert send(e, args()).status == "succeeded"
    again = send(e, args())
    assert again.status == "succeeded" and again.receipt.replayed and len(world.smtp_msgs) == 1
    (tmp_path / "other").mkdir()
    fresh = send(F.ex(tmp_path / "other"), args())                 # receipt lost: recognised by the Message-ID in Sent
    assert fresh.status == "succeeded" and fresh.receipt.result["already_sent"] and len(world.smtp_msgs) == 1


def test_sent_copy_without_the_attachment_is_not_success(world, tmp_path):
    world.tamper = True
    out = send(F.ex(tmp_path), args(attachments=G.save_file(PDF, "a.pdf")))
    assert out.status != "succeeded" and len(world.smtp_msgs) == 1


def test_not_yet_in_sent_is_unknown_not_resent(world, tmp_path):
    world.sent_lands = False
    out = send(F.ex(tmp_path), args())
    assert out.status == "unknown" and len(world.smtp_msgs) == 1


def test_partially_refused_is_not_reported_as_done(world, tmp_path, monkeypatch):
    real = F.SMTP.send_message

    def part(self, msg, from_addr=None, to_addrs=None):
        real(self, msg, from_addr, to_addrs)
        return {CC1: (550, b"no")}

    monkeypatch.setattr(F.SMTP, "send_message", part)
    out = send(F.ex(tmp_path), args(cc=CC1))
    assert out.status != "succeeded" and out.receipt.verify["refused"] == [CC1]


def test_stored_files(world):
    with pytest.raises(ValueError):
        G.save_file(b"", "a.pdf")
    name = G.save_file(PDF, "../we ird/\n租约.PDF")
    assert G.FILE_ATT_RE.fullmatch(name) and name.endswith(".pdf")
    assert "/" not in G.original_name(name) and "\n" not in G.original_name(name)
    assert G.save_file(F.PNG, "shot.jpg").endswith(".png")           # the extension follows the content
    assert S.file_names([G.save_file(b"x" * 8, "")]) == ["attachment-1.bin"]


def test_same_bytes_under_two_names_stay_two_attachments(world, tmp_path):
    # Red check: the original-name record is shared by content digest → the later upload renames the earlier one
    a, b = G.save_file(PDF, "合同.pdf"), G.save_file(PDF, "报价.pdf")
    assert a != b and G.original_name(a) == "合同.pdf" and G.digest_of(a) == G.digest_of(b)
    assert G.original_name(G.save_file(b"abc", "x.name")) == "x.name" and G.save_file(b"abc", "x.name").endswith(".bin")


def test_sent_copy_with_other_body_or_lost_thread_is_not_success(world, tmp_path, monkeypatch):
    real = F.SMTP.send_message

    def swap(self, msg, from_addr=None, to_addrs=None):
        del msg["In-Reply-To"]
        msg.set_content("something else")
        return real(self, msg, from_addr, to_addrs)

    monkeypatch.setattr(F.SMTP, "send_message", swap)
    out = send(F.ex(tmp_path), args(to=F.PAUL, in_reply_to=F.CEIL_ID))
    assert out.status != "succeeded" and not out.receipt.verify["body_ok"] and not out.receipt.verify["thread_ok"]


def test_gmail_rejecting_the_message_is_a_clean_failure(world, tmp_path, monkeypatch):
    def refuse(self, msg, from_addr=None, to_addrs=None):
        raise smtplib.SMTPDataError(552, b"5.7.0 blocked")

    monkeypatch.setattr(F.SMTP, "send_message", refuse)
    out = send(F.ex(tmp_path), args())
    assert out.status == "failed" and "552" in out.message


def test_already_sent_reply_survives_a_deleted_original(world, tmp_path):
    a = args(to=F.PAUL, in_reply_to=F.CEIL_ID)
    assert send(F.ex(tmp_path), a).status == "succeeded"
    world.boxes[G.ALL].clear()
    (tmp_path / "other").mkdir()
    again = send(F.ex(tmp_path / "other"), a)
    assert again.status == "succeeded" and again.receipt.result["already_sent"] and len(world.smtp_msgs) == 1


def test_refused_addresses_survive_a_lost_receipt(world, tmp_path, monkeypatch):
    # Red check: with the receipt lost, replay looks only at To / Cc in Sent → judged fully successful
    real = F.SMTP.send_message

    def part(self, msg, from_addr=None, to_addrs=None):
        real(self, msg, from_addr, to_addrs)
        return {CC1: (550, b"no")}

    monkeypatch.setattr(F.SMTP, "send_message", part)
    send(F.ex(tmp_path), args(cc=CC1), rid="rid-lost")
    fresh = tmp_path / "again"
    fresh.mkdir()
    out = send(F.ex(fresh), args(cc=CC1), rid="rid-lost")          # new store = receipt lost
    assert len(world.smtp_msgs) == 1 and out.status != "succeeded" and out.receipt.verify["refused"] == [CC1]


def test_reply_header_uses_the_checked_message_id_only():
    msg = S.build_message({"to": ["a@x.com"], "cc": [], "subject": "Re: x", "body": "hi", "irt": "<a@b.com>"},
                          orig={"message_id": "<a@b.com> (comment)", "references": ""}, msgid="<m@gmail.com>", files=[])
    assert str(msg["In-Reply-To"]) == "<a@b.com>"


@pytest.mark.parametrize("change, bad", [({"body": "您好, 周三见。 Alex"}, "body_ok"), ({"irt": "<x@y.com>"}, "thread_ok")])
def test_reflowed_body_or_unexpected_thread_fails_the_readback(world, tmp_path, monkeypatch, change, bad):
    real = S._sent_copy
    monkeypatch.setattr(S, "_sent_copy", lambda c, uid: {**real(c, uid), **change})
    out = send(F.ex(tmp_path), args())
    assert out.status != "succeeded" and out.receipt.verify[bad] is False
