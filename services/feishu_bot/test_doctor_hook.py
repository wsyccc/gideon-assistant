# -*- coding: utf-8 -*-
"""gideon-doctor hook wired into the bot's real main flow: owner dissatisfied → intervention ticket; after each turn,
record reply / capability calls / reasoning tier. Fake Feishu / model / executor throughout; tickets go to the test
temp state dir (conftest). Chinese strings are user inputs / replies (by design)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot.test_bot import FakeLlm, call, ev, reg, run  # reg is a fixture (injected by name by pytest)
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
