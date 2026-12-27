# -*- coding: utf-8 -*-
"""Feishu bot long replies are never truncated: the pending echo lands whole in one segment; an overlong confirm-card summary is sent as full text first. Fake Feishu / model / executor throughout.
Each comment states which change turns it red. Chat inputs / reply checks are Chinese by design."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# The imports below must come after the sys.path insert; reg is a test_bot fixture and must be imported to be usable as a parameter

from feishu_bot import bot as B
from feishu_bot import cardconfirm as CC
from feishu_bot.test_bot import FP, FakeFs, FakeLlm, call, ev, reg, run
from gideon import lark_long as LL

ECHO = "待确认的操作(还没执行):\n1. 建日程 {}\n回复「做」执行;回复别的内容则作废。"


def test_fit_reply_never_truncates_and_forces_break_before_echo_when_long():
    # Red if: a long answer is truncated (old behavior cut at 4000 chars plus "已截断" = "truncated") / the echo is truncated / when both do not fit, the echo is not its own segment (split across two)
    assert B.fit_reply("好", ECHO) == "好\n\n" + ECHO
    assert B.fit_reply("", ECHO) == ECHO and B.fit_reply("只有话", "") == "只有话"
    long = "长" * 9000
    out = B.fit_reply(long, ECHO)
    assert out == long + LL.BREAK + ECHO
    assert LL.split(out)[-1] == ECHO


def test_echo_cap_fits_one_part():
    # Red if: someone raises MAX_ECHO above one segment's capacity -> the echo no longer fits in a segment and gets cut in the middle
    assert B.MAX_ECHO + len("(上一条待确认作废,以这条为准)\n") <= LL.PART_BODY
    assert CC.SUMMARY_MAX <= LL.PART_BODY


class CardFs(FakeFs):
    def __init__(self, fail=False):
        super().__init__()
        self.cards, self.fail, self.sent = [], fail, []

    def reply_card(self, mid, card, *, key, in_thread=True):
        if self.fail:
            raise RuntimeError("card send failed")
        self.cards.append(card)
        self.sent.append("card")
        return {"message_id": "om_card"}

    def reply_text(self, *args, **kw):
        self.sent.append("text")
        return super().reply_text(*args, **kw)


def _summary(card) -> str:
    return next((e["text"]["content"] for e in card["elements"] if e.get("tag") == "div"), "")


def test_long_pending_summary_sent_whole_after_card(reg, tmp_path):
    # Red if: the confirm card truncates the model's summary to 300 chars (old behavior), or the summary is sent in full and repeated in the echo
    words = "这次要建的日程说明。" * 300
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": words})
    fs = CardFs()
    tag, fs, _ = run(ev("建"), reg, llm, fs=fs, tmp=tmp_path)
    assert tag == "replied-pending" and [t for _, t in fs.replies] == [words]
    assert _summary(fs.cards[0]) == CC.SUMMARY_FOLLOWS and fs.sent == ["card", "text"]


def test_short_pending_summary_stays_in_card_uncut(reg, tmp_path):
    # Red if: the summary in the card is shortened again / a short summary is also sent as a separate text (duplicate)
    words = "建一个周六的日程,下午三点。" * 40
    assert len(words) <= CC.SUMMARY_MAX
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": words})
    tag, fs, _ = run(ev("建"), reg, llm, fs=CardFs(), tmp=tmp_path)
    assert fs.replies == [] and _summary(fs.cards[0]) == words


def test_card_failure_with_long_summary_sends_one_text_reply(reg, tmp_path):
    # Red if: when the card fails and falls back to text, the long summary is sent twice, or the full echo is lost.
    words = "这次要建的日程说明。" * 300
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": words})
    tag, fs, _ = run(ev("建"), reg, llm, fs=CardFs(fail=True), tmp=tmp_path)
    texts = [t for _, t in fs.replies]
    assert len(texts) == 1 and texts[0].startswith(words) and "待确认的操作" in texts[0]


def test_pending_reply_binds_verified_recovery_instead_of_incomplete_card(reg, tmp_path):
    # After the echo loses a segment, only the resend containing the complete action may become the confirm target.
    import json

    class Recovered(CardFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            return {**super().reply_text(mid, text, key=key, in_thread=in_thread),
                    "body_message_ids": ["om_recovered"], "readback": ["ok"]}

    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": "说明"})
    run(ev("建"), reg, llm, fs=Recovered(fail=True), tmp=tmp_path)
    [pending] = json.loads((tmp_path / "pending.json").read_text()).values()
    assert pending["reply_mid"] == "om_recovered"


def _creates(ex) -> int:
    return sum(1 for c in ex.calls if c[0] == "calendar.create_event")


def test_pending_dropped_when_echo_reply_fails(reg, tmp_path):
    # Red if: the first segments of a long reply arrive but the echo segment fails (unknown outcome) and the pending entry is kept -> the owner sees only the summary, replies "做" ("do") and executes an unseen action
    from gideon.connectors.feishu import FeishuError

    class Down(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            raise FeishuError("网络错误:TimeoutError")
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": "长" * 9000})
    with pytest.raises(FeishuError):
        run(ev("建"), reg, llm, fs=Down(), tmp=tmp_path)
    tag, fs, ex = run(ev("做", mid="om_2"), reg, FakeLlm({"content": "没有要做的"}), tmp=tmp_path)
    assert _creates(ex) == 0 and tag != "confirmed"


def test_pending_dropped_when_a_part_does_not_read_back(reg, tmp_path):
    # Red if: one echo segment did not read back ok (may not have arrived) and the pending entry is kept without saying so
    class Partial(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            self.replies.append((mid, text))
            return {"message_id": "om_r", "parts": ["om_r", "om_r2"], "readback": ["ok", "missing"]} if "待确认的操作" in text \
                else {"message_id": "om_r"}
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": "长" * 9000})
    _, fs, ex = run(ev("建"), reg, llm, fs=Partial(), tmp=tmp_path)
    assert fs.replies[-1][1] == B.PENDING_UNSEEN
    tag, _, ex2 = run(ev("做", mid="om_2"), reg, FakeLlm({"content": "没有要做的"}), tmp=tmp_path)
    assert _creates(ex2) == 0 and tag != "confirmed"


def test_superseded_while_sending_long_summary_keeps_delivered_card(reg, tmp_path):
    # Red if: the delivered confirm card is not saved before the supplementary note is sent.
    flag = {"on": False}

    class Flip(CardFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            flag["on"] = True
            return super().reply_text(mid, text, key=key, in_thread=in_thread)
    words = "这次要建的日程说明。" * 300
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": words})
    fs = Flip()
    tag, fs, _ = run(ev("建", cancelled=lambda: flag["on"]), reg, llm, fs=fs, tmp=tmp_path)
    assert tag == "replied-pending" and fs.sent == ["card", "text"]
    assert B._load(tmp_path / "pending.json", {})["om_root"]["card_mid"] == "om_card"


def test_pending_not_on_disk_until_echo_delivered(reg, tmp_path):
    # Red if: the executable pending entry is persisted before the echo (last segment) is delivered -> process exits mid-send, and after restart the owner can "做" having seen only the first segments
    import json as _json
    seen = []

    class Watch(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            p = tmp_path / "pending.json"
            seen.append(bool(_json.loads(p.read_text())) if p.exists() else False)
            return super().reply_text(mid, text, key=key, in_thread=in_thread)
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": "长" * 9000})
    tag, fs, ex = run(ev("建"), reg, llm, fs=Watch(), tmp=tmp_path)
    assert tag == "replied-pending" and seen == [False]
    assert _json.loads((tmp_path / "pending.json").read_text())


def test_long_summary_partial_readback_card_says_maybe_incomplete(reg, tmp_path):
    # Red if: a segment of the long summary did not read back, yet the confirm card still says "上一条已经完整发了" ("the previous message was sent in full")
    class Part(CardFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            self.replies.append((mid, text))
            return {"message_id": "om_r", "parts": ["om_r", "om_2"], "readback": ["ok", "missing"]}
    words = "这次要建的日程说明。" * 300
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": words})
    tag, fs, _ = run(ev("建"), reg, llm, fs=Part(), tmp=tmp_path)
    assert _summary(fs.cards[0]) == CC.SUMMARY_FOLLOWS


def test_bad_part_readback_logged_not_resent(reg, tmp_path, capsys):
    # Red if: a normal long reply with incomplete segment read-back stays silent (nobody knows a segment is missing), or resends itself (may duplicate)
    class Part(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            self.replies.append((mid, text))
            return {"message_id": "om_r", "parts": ["om_r", "om_2"], "readback": ["ok", "missing"]}
    tag, fs, _ = run(ev("查一下"), reg, FakeLlm({"content": "结论:好\n发生了什么:查了\n要你做什么:不用你做"}), fs=Part(), tmp=tmp_path)
    assert len(fs.replies) == 1 and "parts read back incomplete" in capsys.readouterr().err
