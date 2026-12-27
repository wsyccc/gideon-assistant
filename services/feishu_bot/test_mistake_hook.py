# -*- coding: utf-8 -*-
"""The mistake book wired into the bot's real flow: a correction records the previous wrong answer, approval promotes it, flagging fetches the topic text, sending a revised draft approves it. Fake Feishu / model throughout."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from feishu_bot.test_bot import ALEX, FakeFs, FakeLlm, ev, reg, run  # reg is a fixture (injected by name by pytest)
from gideon.agents import mbquality as MQ
from gideon.agents import mistakebook as MB


@pytest.fixture
def mb(tmp_path, monkeypatch):
    p = tmp_path / "mb" / "samples.jsonl"
    monkeypatch.setenv(MB.PATH_ENV, str(p))
    monkeypatch.delenv(MB.OFF_ENV, raising=False)
    return p


def m(i, who, text):
    return {"id": i, "from_bot": who == "bot", "text": text, "sender": "" if who == "bot" else ALEX, "ts": ""}


THREAD = [m("om_root", "user", "周五有钢琴课吗"), m("om_b1", "bot", "周五没有钢琴课。")]


def corrections():
    return [v for v in MQ.views() if v["signal"] == MB.SIGNAL_PUSHBACK]


def test_pushback_stores_previous_answer_and_approval_confirms_it(mb, reg, tmp_path):
    # Red if: the wrong answer written empty again / the original question missing / "对了" doesn't promote the candidate
    fs = FakeFs(list(THREAD) + [m("om_u2", "user", "不对,你没看日历")])
    run(ev("不对,你没看日历", mid="om_u2"), reg, FakeLlm({"content": "周五下午四点有钢琴课。"}), fs, tmp=tmp_path)
    [v] = corrections()
    assert (v["question"], v["wrong"]) == ("周五有钢琴课吗", "周五没有钢琴课。")
    assert "四点" in v["right"] and not v["confirmed_by"] and MQ.classify(v)[0] == MQ.PENDING
    assert v["meta"]["reply_mid"] == "om_r"                  # the one the fake Feishu sent
    fs.thread += [m("om_r", "bot", "周五下午四点有钢琴课。"), m("om_u3", "user", "对了")]
    run(ev("对了", mid="om_u3"), reg, FakeLlm({"content": "好的。"}), fs, tmp=tmp_path)
    [v] = corrections()
    assert v["confirmed_by"] == "owner" and MQ.classify(v)[0] == MQ.TRAINABLE


def test_quick_flag_reads_the_real_thread_and_takes_the_right_answer(mb, reg, tmp_path):
    # Red if: flagging calls a method the Feishu client doesn't have (question / wrong answer empty) / "正解:" not taken as a confirmed answer
    fs = FakeFs(list(THREAD) + [m("om_f", "user", "标错 没读日历 正解:周五下午四点有钢琴课。")])
    tag, *_ = run(ev("标错 没读日历 正解:周五下午四点有钢琴课。", mid="om_f", parent_id="om_b1"), reg, FakeLlm(), fs, tmp=tmp_path)
    [v] = [x for x in MQ.views() if x["signal"] == MB.SIGNAL_FEISHU_FLAG]
    assert tag == "mistakebook-flagged" and (v["question"], v["wrong"]) == ("周五有钢琴课吗", "周五没有钢琴课。")
    assert (v["right"], v["confirmed_by"], v["reason"]) == ("周五下午四点有钢琴课。", "owner", "没读日历")
    assert MQ.classify(v)[0] == MQ.TRAINABLE


def test_sending_the_edited_draft_confirms_it(mb):
    # Red if: after the revised draft is confirmed and sent it is still a candidate in the mistake book
    body = "Hi there, Friday at four works for us, thank you!"
    r = MB.record_sample(signal=MB.SIGNAL_DRAFT_EDITED, source="feishu_bot.gmail.send_reply", qwen_output="Hi, ok.",
                         final_answer=body, messages=[{"role": "user", "content": "客气一点"}], meta={"message_id": "om_1"})

    class Ex:
        def execute(self, cap, args, **kw):
            return type("R", (), {"as_dict": lambda self: {"status": "succeeded", "message": "", "data": {}}})()

    _, status = B.run_confirmed_status(Ex(), {"src": "om_1", "items": [{"cap": B.MR.CAP_SEND, "args": {"to": "a@example.org", "body": body}}]},
                                       kind="feishu", pid=ALEX)
    [v] = [x for x in MQ.views() if x["id"] == r["id"]]
    assert status == "done" and v["confirmed_by"] == "owner"


def test_history_stops_at_the_current_message(mb):
    # Red if: on replay / concurrency replies after this turn count as "before", so the new reply is taken as the corrected old one
    fs = FakeFs([*THREAD, m("om_u2", "user", "不对"), m("om_late", "bot", "改好了")])
    got = B.mistake_history(fs, {"thread_id": "omt_1", "message_id": "om_u2"}, None, "om_root")
    assert [x["id"] for x in got] == ["om_root", "om_b1"]


def test_flag_typed_in_a_notification_thread_takes_the_latest_answer(mb, reg, tmp_path):
    # Red if: typing "标错" directly in the topic (parent = root notification) records that notification as the wrong answer
    fs = FakeFs([m("om_n", "bot", "通知:有新邮件"), m("om_u1", "user", "里面说什么"), m("om_b1", "bot", "说停课。"),
                 m("om_f", "user", "标错 说错了")])
    run(ev("标错 说错了", mid="om_f", parent_id="om_n", root_id="om_n"), reg, FakeLlm(), fs, tmp=tmp_path)
    [v] = [x for x in MQ.views() if x["signal"] == MB.SIGNAL_FEISHU_FLAG]
    assert (v["question"], v["wrong"]) == ("里面说什么", "说停课。")
