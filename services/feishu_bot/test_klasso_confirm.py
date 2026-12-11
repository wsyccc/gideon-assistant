# -*- coding: utf-8 -*-
"""Klasso teacher-reply confirm chain: the target conversation comes only from the code-pinned notify record
(notify_ctx.klasso), model values are replaced; not a Klasso teacher-message thread = not held, Elsa gives copyable text;
after confirmation, one plain-language result line. Chinese strings are user-facing fixtures (by design)."""
from __future__ import annotations

from pathlib import Path

import pytest

from feishu_bot import bot as B
from feishu_bot import klassoreply as SR
from gideon import config as C

ROOT = Path(__file__).resolve().parents[2]
CONV = "conv.01M3SYH8EBDD76BBW2KA4NJNQ4"
TID = "person.00000000-0000-4000-8000-000000000002"
BODY = "Hi Ms. Morgan,\n\nThanks for the note.\n\nBest,\nAlex"
CTX = {"category": "klasso", "title": "Klasso·消息", "body": "Morgan 老师说明天不在",
       "klasso": {"conv_id": CONV, "teacher": "Claire  Morgan", "teacher_id": TID}}


class FakeEx:
    def __init__(self, reg):
        self.reg, self.ran = reg, []

    def prepare(self, cid, args):
        cap = self.reg.capability(cid)
        miss = [p.name for p in cap.params if p.required and not args.get(p.name)]
        if miss:
            from gideon.core.executor import Outcome
            return None, Outcome("needs_clarification", cid, "参数不全", missing=miss)
        return dict(args), None

    def execute(self, *a, **k):
        self.ran.append(a)


@pytest.fixture
def reg():
    r = C.load(ROOT / "config")
    assert r.capability(SR.CAP).status == "enabled"
    return r


def test_holds_with_code_pinned_conversation(reg):
    # red if: uses the model's conversation / teacher (a made-up conv id sends elsewhere), executes immediately, or skips PIN_HOOKS format check
    inner, held = FakeEx(reg), []
    g = B.ConfirmGate(inner, held, {SR.CAP: SR.target(CTX)})
    o = g.execute(SR.CAP, {"conv_id": "conv.01MODELMADEUPXXXXXX", "teacher": "Someone", "body": BODY},
                  principal_kind="feishu", principal_id="x")
    assert o.status == "needs_clarification" and inner.ran == []
    assert held == [{"cap": SR.CAP, "args": {"body": BODY, "conv_id": CONV, "teacher": "Claire Morgan", "teacher_id": TID}}]


def test_model_gives_only_body_still_holds(reg):
    # red if: arg precheck runs before pinning → a model that only fills body (as prompted) is rejected for missing conv_id and never gets held
    inner, held = FakeEx(reg), []
    o = B.ConfirmGate(inner, held, {SR.CAP: SR.target(CTX)}).execute(SR.CAP, {"body": BODY}, principal_kind="feishu", principal_id="x")
    assert o.status == "needs_clarification" and held and held[0]["args"]["conv_id"] == CONV


@pytest.mark.parametrize("fill", [None, {SR.CAP: {}}, {"gmail.send_reply": {"to": "a@b.com"}}])
def test_not_a_klasso_thread_refuses_and_says_copy_text(reg, fill):
    # red if: held without a notify record (DM / other thread) → unknown recipient; the refusal must make Elsa give copyable text and never promise to send
    inner, held = FakeEx(reg), []
    o = B.ConfirmGate(inner, held, fill).execute(SR.CAP, {"conv_id": CONV, "body": BODY}, principal_kind="feishu", principal_id="x")
    assert o.status == "needs_clarification" and held == [] and inner.ran == []
    assert "自己在 Klasso" in o.message and "你说发我就发" in o.message


def test_target_only_from_structured_ctx():
    # red if: guesses the conversation from the body / accepts a bad id / carries a malformed teacher_id
    assert SR.target(None) == {} and SR.target({"body": "conv.01M3SYH8EBDD76BBW2KA4NJNQ4"}) == {}
    assert SR.target({"klasso": {"conv_id": "conv.x"}}) == {}
    assert SR.target({"klasso": {"conv_id": CONV, "teacher_id": "person.bad"}}) == {"conv_id": CONV}


def test_sent_line_plain_words():
    # red if: says "sent" when read-back didn't match; unknown doesn't warn against resending
    assert "已发给 Claire" in SR.sent_line({"status": "succeeded", "result": {"teacher": "Claire Morgan"}})
    assert "一对一" in SR.sent_line({"status": "succeeded", "result": {"teacher": "Claire Morgan", "via_direct": True}})
    assert "没有重发" in SR.sent_line({"status": "succeeded", "result": {"already_sent": True}})
    u = SR.sent_line({"status": "unknown", "result": {"teacher": "Claire Morgan"}})
    assert "不会再发" in u and "已发给" not in u
    assert "没发出去" in SR.sent_line({"status": "failed", "message": "公告不能回复"})


def test_confirmed_run_reports_klasso_line(reg):
    # red if: after confirm it only replies a code like "school.klasso_reply:succeeded" without saying who / read-back
    class Out:
        def as_dict(self):
            return {"status": "succeeded", "result": {"teacher": "Claire Morgan"}}

    class Ex:
        def execute(self, *a, **k):
            return Out()

    text, st = B.run_confirmed_status(Ex(), {"items": [{"cap": SR.CAP, "args": {"conv_id": CONV, "body": BODY}}], "src": "m1"},
                                      kind="feishu", pid="x")
    assert "已发给 Claire Morgan" in text and SR.CAP not in text and st == "done"


def test_elsa_ctx_block_names_tool_without_conv_id():
    # red if: Klasso thread doesn't tell Elsa about the reply tool; raw conversation id put into the prompt (Elsa would read it out)
    blk = B.elsa_ctx_block(CTX)
    assert "school__klasso_reply" in blk and "Claire" in blk and CONV not in blk
    assert "school__klasso_reply" not in B.elsa_ctx_block({"category": "gmail", "body": "x"})


def test_card_shows_teacher_verbatim():
    from feishu_bot import cardconfirm as CC
    assert "teacher" in CC.VERBATIM_ARGS and "body" in CC.FULL_ARGS
