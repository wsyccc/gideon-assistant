# -*- coding: utf-8 -*-
"""Klasso conversation pushes record the conversation / teacher: notify_ctx.klasso is the only source that pins the
conversation for "reply to the teacher" in a thread. Fetch / download / summary / push are all fakes (network-sealed);
fixtures reuse test_api's sanitized API shapes."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("klasso_test_api_for_pin", HERE / "test_api.py")   # Reuse fixtures (test_api adds this directory to sys.path itself)
T = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(T)
W = T.W


class PinEnv(T.Env):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.kw: list[dict] = []

    def push(self, t, b, rid, images=(), **kw):
        self.kw.append(kw)
        return super().push(t, b, rid, images)

    def run(self, convs, pin=True):
        d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": convs, "conv_sigs": [c["sig"] for c in convs], "feed_images": []}
        return W.run(fetch=lambda known: d, summarize=self.summarize, push=self.push, state_path=self.state, today=T.TODAY,
                     sleep=lambda s: None, download=self.download, alert_push=self.alert, now=lambda: T.NOW, pin_reply=pin)


def test_conversation_push_carries_conv_and_teacher(tmp_path):
    # Fails if: a conversation push lacks the klasso pin (thread replies cannot find the conversation) / teacher is not the new message's sender
    e = PinEnv(tmp_path)
    e.run([T.conv("A", None)])
    e.run([T.conv("B", [T.OLD])])
    e.run([T.conv("C", [T.OLD, T.NEW])])
    assert len(e.pushed) == 1
    assert e.kw[-1]["klasso"] == {"conv_id": T.CID, "teacher": "Ms. Teacher", "teacher_id": T.TEACHER}


def test_pin_off_by_default_for_old_push_signatures(tmp_path):
    # Fails if: klasso is passed to push without pin_reply (legacy push(t,b,rid,images) callers / test doubles would break)
    e = PinEnv(tmp_path)
    e.run([T.conv("A", None)], pin=False)
    e.run([T.conv("B", [T.OLD])], pin=False)
    e.run([T.conv("C", [T.OLD, T.NEW])], pin=False)
    assert len(e.pushed) == 1 and "klasso" not in e.kw[-1]


def test_reply_target_only_for_single_real_conversation():
    # Fails if: feed / notifications / hashed web-path conversation ids / two conversations in one unit get pinned -> reply to the wrong conversation
    m = {"kind": "消息", "key": "conv:conv.01M3SYH8EBDD76BBW2KA4NJNQ4:api:abc", "reply_to": {"teacher": "Ms. T"}}
    assert W.reply_target([m]) == {"conv_id": "conv.01M3SYH8EBDD76BBW2KA4NJNQ4", "teacher": "Ms. T"}
    assert W.reply_target([{"kind": "消息", "key": "conv:1a2b3c4d5e:xyz"}]) is None
    assert W.reply_target([{"kind": "动态", "key": "item:1"}]) is None
    assert W.reply_target([m, {"kind": "消息", "key": "conv:conv.01M7KQP9BV8SACMW9AADBTQ753:api:x"}]) is None
    assert W.reply_target([]) is None
