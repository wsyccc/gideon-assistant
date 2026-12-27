# -*- coding: utf-8 -*-
"""Elsa replies pass the plain-language exit gate. Remove plainout.gate from bot.say -> red (raw technical text sent to the owner)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot.test_bot import FakeLlm, ev, reg, run  # noqa: E402,F401


def test_elsa_reply_goes_through_plain_gate(reg, tmp_path, monkeypatch):
    from gideon import plainout
    monkeypatch.delenv(plainout.OFF_ENV, raising=False)
    monkeypatch.setattr(plainout, "default_rewrite", lambda: (lambda _p: ""))
    raw = "swscan 命中 GHSA-xxxx-1234,见 /home/alex/services/report.json"
    _, fs, _ = run(ev(), reg, FakeLlm({"content": raw}), tmp=tmp_path)
    sent = fs.replies[-1][1]
    # Elsa answers go through the Q&A gate (never the three-part form); technical identifiers are still removed
    assert "GHSA-" not in sent and "/home/alex" not in sent and "结论:" not in sent


def test_elsa_answer_is_one_titled_card_not_alert_format(reg, tmp_path, monkeypatch):
    # Replay of "how do I donate to EXS again": Elsa's answer still going through the three-part gate (rewritten as
    # conclusion / what happened / what you need to do),
    # keeping the "不是故障" (not a fault) / "细节:" (details) fold, the card title being "Elsa", or an extra "收到..."
    # ("got it...") message -> red
    import json

    from gideon import lark_render, plainout
    from tests.test_plain_answer import BAD, GOOD
    monkeypatch.delenv(plainout.OFF_ENV, raising=False)
    monkeypatch.setattr(plainout, "default_rewrite", lambda: (lambda _p: GOOD))
    _, fs, _ = run(ev(text="怎么给EXS 捐款来着？"), reg, FakeLlm({"content": BAD}), tmp=tmp_path)
    assert len(fs.replies) == 1
    sent = fs.replies[0][1]
    assert sent.startswith("# 给 EXS 捐款可以网上捐或者寄支票\n") and "结论:" not in sent and "要你做什么" not in sent
    mt, content = lark_render.render(sent, "elsa")[0]
    card = json.loads(content)
    assert mt == "interactive" and card["header"]["title"]["content"] == "给 EXS 捐款可以网上捐或者寄支票"
    assert "collapsible_panel" not in content and "不是故障" not in content and "慈善收据" in content
    # An answer where the model already wrote a title is sent as-is, and the card title is that title
    _, fs2, _ = run(ev(text="怎么给EXS 捐款来着？", mid="om_2"), reg, FakeLlm({"content": GOOD}), tmp=tmp_path)
    assert fs2.replies[0][1] == GOOD
    assert json.loads(lark_render.render(GOOD, "elsa")[0][1])["header"]["title"]["content"] == "给 EXS 捐款的两种办法"


def test_elsa_draft_reply_keeps_letter_verbatim(reg, tmp_path, monkeypatch):
    # A reply that carried a full English letter came out of the Feishu exit as only a summary. Red: bot.say's gate does not split drafts and lacks keep_drafts
    from gideon import plainout
    monkeypatch.delenv(plainout.OFF_ENV, raising=False)
    summary = "结论:回信拟好了。\n发生了什么:拟了感谢老师的回信。\n要你做什么:不用你做"
    monkeypatch.setattr(plainout, "default_rewrite", lambda: (lambda _p: summary))
    raw = (Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "elsa_draft_1117.txt").read_text().rsplit("\n---", 1)[0] + "\n---"
    _, fs, _ = run(ev("给我可以复制的回信范例，我自己发"), reg, FakeLlm({"content": raw}), tmp=tmp_path)
    sent = fs.replies[-1][1]
    assert plainout.drafts(raw)[0] in sent and "So far she's been completely herself" in sent
    assert plainout.drafts_problem(raw, sent) is None


def test_recovery_resend_uses_same_answer_exit_as_say(reg, tmp_path, monkeypatch):
    # Elsa's confirmed-execution result goes through the Q&A gate in say, but the restart resend used the three-part form -> different body = different dedup key -> sent twice. Red
    import importlib

    from gideon import plainout
    B = importlib.import_module("feishu_bot.bot")
    _tb = importlib.import_module("feishu_bot.test_bot")
    monkeypatch.delenv(plainout.OFF_ENV, raising=False)
    monkeypatch.setattr(plainout, "default_rewrite", lambda: (lambda _p: ""))
    llm = _tb.FakeLlm(_tb.call("calendar__create_event", {"title": "x", "date": "2026-11-06", "start": "09:00:00",
                                                           "duration_min": 60, "force_new": False}), {"content": "好"})
    _, fs, ex = run(ev("建"), reg, llm, tmp=tmp_path)
    real = fs.reply_text

    def boom(*a, **k):
        raise RuntimeError("发送失败")
    fs.reply_text = boom
    try:
        run(ev("做", mid="om_2"), reg, _tb.FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    except RuntimeError:
        pass
    rec = next(iter(B._load(tmp_path / "executing.json", {}).values()))
    assert rec["answer"] is True
    fs.reply_text = real
    assert B.recover_executions(tmp_path, fs=fs, reg=reg, executor=ex) == 1
    assert fs.replies[-1][1] == B.exit_text(rec["text"], answer=True)


def test_rewritten_answer_cannot_add_a_confirmation_request_without_a_card(reg, tmp_path, monkeypatch):
    # Red: the draft never hit the exit gate, the rewrite layer adds reply-a-word confirmation wording and it goes out as is.
    from feishu_bot import bot as B

    monkeypatch.setattr(B, "exit_text", lambda *_a, **_kw: "稿子在下面，没问题回我一声再发。")
    tag, fs, ex = run(ev("帮我看看"), reg, FakeLlm({"content": "我看看。"}), tmp=tmp_path)
    assert tag == "replied" and fs.replies == [("om_1", B.CC.PENDING_MISSING)] and ex.calls == []
