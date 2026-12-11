# -*- coding: utf-8 -*-
"""React with an emoji on receipt: fixtures reused from test_bot. Chat inputs are Chinese by design."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

T = importlib.import_module("feishu_bot.test_bot")
F = T.F
FakeLlm, ev, run, reg = T.FakeLlm, T.ev, T.run, T.reg


class ReactFs(T.FakeFs):
    def __init__(self):
        super().__init__()
        self.reactions, self.order = [], []

    def react(self, mid, emoji_type="OnIt"):
        self.reactions.append((mid, emoji_type))
        self.order.append("react")

    def reply_text(self, mid, text, *, key, in_thread=True):
        self.order.append("reply")
        return super().reply_text(mid, text, key=key, in_thread=in_thread)


class OrderLlm(FakeLlm):
    def __init__(self, order, *turns):
        super().__init__(*turns)
        self.order = order

    def chat(self, msgs, tools, **kw):
        self.order.append("model")
        return super().chat(msgs, tools, **kw)


def test_reaction_before_model_then_reply(reg, tmp_path):
    # Remove fs.react from bot.py -> red; move react after the model -> ordering red
    fs = ReactFs()
    tag, fs, _ = run(ev(), reg, OrderLlm(fs.order, {"content": "好"}), fs=fs, tmp=tmp_path)
    assert tag == "replied" and fs.reactions == [("om_1", "OnIt")]
    assert fs.order == ["react", "model", "reply"]


def test_reaction_failure_does_not_block_reply(reg, tmp_path):
    class Bad(ReactFs):
        def react(self, *a, **k):
            raise F.FeishuError("没权限")
    tag, fs, _ = run(ev(), reg, FakeLlm({"content": "好"}), fs=Bad(), tmp=tmp_path)
    assert tag == "replied" and fs.replies


def test_ignored_paths_get_no_reaction(reg, tmp_path):
    # Unregistered speaker / group message only @-ing others still got a reaction -> red
    fs = ReactFs()
    run(ev(sender="ou_stranger"), reg, FakeLlm(), fs=fs, tmp=tmp_path)
    run(ev(mid="om_2", chat_type="group", mention_ids=["ou_sam_xxx"]), reg, FakeLlm(), fs=fs, tmp=tmp_path)
    assert fs.reactions == []


def test_client_react_posts_reaction_endpoint():
    log = []
    c = F.Feishu(secret_fn=lambda: "S", http=T.make_http(log), now=lambda: 0)
    c.react("om_9", "OnIt")
    assert log[-1][1].endswith("/om_9/reactions")
    assert log[-1][3] == {"reaction_type": {"emoji_type": "OnIt"}}
