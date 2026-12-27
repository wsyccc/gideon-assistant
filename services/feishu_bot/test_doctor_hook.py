# -*- coding: utf-8 -*-
"""gideon-doctor hook wired into the bot's real main flow: owner dissatisfied → intervention ticket; after each turn,
record reply / capability calls / reasoning tier. Fake Feishu / model / executor throughout; tickets go to the test
temp state dir (conftest). Chinese strings are user inputs / replies (by design)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot.test_bot import FakeLlm, call, ev, reg, run  # reg is a fixture (injected by name by pytest)
from gideon.config import registry
from gideon.doctor import store as DS

PHOTO = "照片 1 不要发 就发照片2就行 照片1有我的脚  发吧"


def test_state_is_sandboxed():
    # if conftest doesn't point the state dir into a temp dir, bot tests write intervention tickets into the real ~/.local/state → server cron treats them as real
    assert "gideon-state" in os.environ["GIDEON_STATE_DIR"] and str(Path.home() / ".local/state") not in os.environ["GIDEON_STATE_DIR"]


def test_alex_repeat_same_becomes_strong_case(reg, tmp_path):
    # hook moved away / owner's original words not recorded → the repeated photo-1 request isn't recognized → red
    run(ev(PHOTO, mid="om_a"), reg, FakeLlm({"content": "好,先不发。"}), tmp=tmp_path)
    assert DS.cases() == {}
    run(ev(PHOTO, mid="om_b"), reg, FakeLlm({"content": "好,先不发。"}), tmp=tmp_path)
    [c] = DS.cases().values()
    assert (c["mid"], c["rule"], c["level"], c["actor"], c["thread_id"]) == ("om_b", "repeat-same", "strong", "alex", "omt_1")


def test_ordinary_turn_and_non_owner_make_no_case(reg, tmp_path):
    # intervene on every message / no identity check → red (not every conversation is reviewed; the child saying "you're wrong" is not owner dissatisfaction)
    run(ev("谢谢", mid="om_c"), reg, FakeLlm({"content": "不客气"}), tmp=tmp_path)
    run(ev("你错了", mid="om_d", sender="ou_mia"), reg, FakeLlm(), tmp=tmp_path)
    assert DS.cases() == {}


def test_turn_done_records_reply_and_calls(reg, tmp_path):
    # turn finished without recording reply / capability calls → the expert can't see what that turn looked up → red
    run(ev("家里有人吗", mid="om_e"), reg, FakeLlm(call("ha__presence", {}), {"content": "都在家"}), tmp=tmp_path)
    [row] = [r for r in DS.turns("om_root") if r.get("mid") == "om_e"]
    assert row["reply"] == "都在家" and [c["cap"] for c in row["calls"]] == ["ha.presence"]


# ------------------------------------------------------------------ Sam / grandma

GRANDMA = "ou_example04"
SAM = "ou_example02"


@pytest.fixture
def real():
    return registry()          # real actors.toml for grandma's / Sam's identity and read-only profile


def test_grandma_complaint_becomes_case_and_turn_is_recorded(real, tmp_path):
    # grandma's path not hooked / turn not recorded -> nobody handles her dissatisfaction and the expert can't see the turn -> fails
    run(ev("给我讲讲立春", mid="om_g1", sender=GRANDMA), real, FakeLlm({"content": "立春是春天开头的节气。"}), tmp=tmp_path)
    assert DS.cases() == {}
    [row] = [r for r in DS.turns("om_root") if r.get("mid") == "om_g1"]
    assert row["actor"] == "grandma" and row["path"] == "family-read" and "节气" in row["reply"]
    run(ev("你错了,根本不对", mid="om_g2", sender=GRANDMA), real, FakeLlm({"content": "我再想想。"}), tmp=tmp_path)
    [c] = DS.cases().values()
    assert (c["mid"], c["actor"], c["sender"], c["level"]) == ("om_g2", "grandma", GRANDMA, "strong")


def test_sam_complaint_becomes_case(real, tmp_path):
    # Alex only -> Sam's "你错了" unhandled -> fails
    run(ev("你错了", mid="om_t1", sender=SAM), real, FakeLlm({"content": "我再看看。"}), tmp=tmp_path)
    [c] = DS.cases().values()
    assert (c["actor"], c["sender"]) == ("sam", SAM)


def test_grandma_group_message_without_at_makes_no_case(real, tmp_path):
    # group messages without @Elsa counted as her dissatisfaction with Elsa -> fails
    run(ev("你错了", mid="om_g3", sender=GRANDMA, chat_type="group", chat_id="oc_example_family_group",
           mention_ids=[]), real, FakeLlm(), tmp=tmp_path)
    assert DS.cases() == {}


def test_case_time_and_reply_target_come_from_what_they_sent(real, tmp_path):
    # using processing time: a reply delivered while queued counts as seen; batching drops the previous message's quote -> fails
    e = ev("你错了", mid="om_t9", sender=SAM)
    e.update(recv_ts=1000.0, part_reply_to=["om_old", ""])
    run(e, real, FakeLlm({"content": "我再看看。"}), tmp=tmp_path)
    [c] = DS.cases().values()
    assert c["ts"] == 1000.0 and c["aimed"] == "om_old"
