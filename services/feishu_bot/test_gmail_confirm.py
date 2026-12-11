# -*- coding: utf-8 -*-
"""Confirmation echo for reply drafts: ConfirmGate has holds_writes (the gateway lets gmail.send_reply through only for it);
PIN_HOOKS pins the target mail before holding; draft body / recipient / subject are shown in full, as plain text, in both
the text echo and the confirm card. Chinese strings are user-facing (by design)."""
from __future__ import annotations

from pathlib import Path

import pytest

from feishu_bot import bot as B
from feishu_bot import cardconfirm as CC
from gideon import config as C

ROOT = Path(__file__).resolve().parents[2]
LONG = "Hi Jamie,\n\n" + "Thank you so much for offering the earlier slot, see [this](http://x.y) *note*. " * 4 + "\n\nBest,\nAlex"
PINS: list = []


def fake_pin(args):
    PINS.append(dict(args))
    if args["to"] == "nobody@x.com":
        return None, "和 nobody@x.com 没有来信可接"
    return {**args, "in_reply_to": "<orig@x>", "subject": "Re: Piano"}, ""


class FakeEx:
    def __init__(self, reg):
        self.reg, self.ran = reg, []

    def prepare(self, cid, args):
        return dict(args), None

    def execute(self, *a, **k):
        self.ran.append(a)


@pytest.fixture
def gate(monkeypatch):
    PINS.clear()
    monkeypatch.setattr(B, "PIN_HOOKS", {"gmail.send_reply": "feishu_bot.test_gmail_confirm:fake_pin"})
    reg = C.load(ROOT / "config")
    assert reg.capability("gmail.send_reply").status == "enabled"
    inner, held = FakeEx(reg), []
    return B.ConfirmGate(inner, held), inner, held


def test_confirm_gate_pins_thread_before_holding(gate):
    # red if: ConfirmGate loses holds_writes (gateway would reject Feishu replies too) / PIN_HOOKS not called (finds "latest mail" only after confirm,
    # so a new mail arriving during confirmation gets the reply) / write capability executed immediately
    g, inner, held = gate
    assert g.holds_writes is True and B.PIN_HOOKS["gmail.send_reply"]
    o = g.execute("gmail.send_reply", {"to": "a@b.com", "body": LONG}, principal_kind="feishu", principal_id="x")
    assert o.status == "needs_clarification" and inner.ran == [] and PINS == [{"to": "a@b.com", "body": LONG}]
    assert held == [{"cap": "gmail.send_reply", "args": {"to": "a@b.com", "body": LONG, "in_reply_to": "<orig@x>", "subject": "Re: Piano"}}]


def test_pin_failure_holds_nothing(gate):
    # red if: held for confirmation even when pinning fails (no prior mail / Gmail unreadable) → owner confirms something that can't be sent
    g, inner, held = gate
    o = g.execute("gmail.send_reply", {"to": "nobody@x.com", "body": "hi"}, principal_kind="feishu", principal_id="x")
    assert o.status == "needs_clarification" and "没有来信" in o.message and held == [] and inner.ran == []


def test_real_pin_hook_is_the_gmail_connector():
    assert B.PIN_HOOKS["gmail.send_reply"] == "gideon.connectors.gmail:pin_thread"
    assert callable(C.resolve_handler(B.PIN_HOOKS["gmail.send_reply"]))


def test_echo_and_card_show_full_draft_verbatim():
    # red if: body / subject / recipient truncated to 120 chars, squeezed into JSON as \n escapes, or rendered as Markdown (links / asterisks altered)
    reg = C.load(ROOT / "config")
    subj = "Re: " + "Lesson time change for this week " * 5
    held = [{"cap": "gmail.send_reply", "args": {"to": "a@b.com", "body": LONG, "subject": subj}}]
    echo = B.echo_pending(reg, held)
    assert LONG in echo and '"to": "a@b.com"' in echo and "\\n" not in echo and subj in echo
    fields = {f["text"]["content"].split(":\n")[0]: f for f in CC._fields(held[0]["args"])}
    assert fields["body"]["text"] == {"tag": "plain_text", "content": f"body:\n{LONG}"} and fields["body"]["is_short"] is False
    assert fields["subject"]["text"] == {"tag": "plain_text", "content": f"subject:\n{subj}"}
    assert fields["to"]["text"]["tag"] == "plain_text" and fields["to"]["is_short"] is True
    other = CC._fields({"title": "x" * 300})[0]["text"]                 # other capabilities' args still lark_md + truncation
    assert other["tag"] == "lark_md" and len(other["content"]) < 200


def test_longest_allowed_draft_still_fits_echo():
    # red if: connector body / subject limits exceed what the echo can show (bot voids pending items over MAX_ECHO) → valid long mails can never be confirmed
    from gideon.connectors import gmail as G
    reg = C.load(ROOT / "config")
    args = {"to": "a" * 40 + "@example.com", "body": "y" * G.MAX_BODY, "subject": "s" * G.MAX_SUBJECT,
            "in_reply_to": "<" + "m" * 250 + ">"}
    assert len(B.echo_pending(reg, [{"cap": "gmail.send_reply", "args": args}])) + 60 <= B.MAX_ECHO   # 60 = headroom for the "previous one voided" prefix
