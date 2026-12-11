# -*- coding: utf-8 -*-
"""feishu-bot × family face recognition: corrections in a Klasso guess-push thread are handled by code, not the model.
(test_bot.py's read pack is near budget, so new tests live here and reuse its fakes.) Chinese strings are user inputs / replies."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TB = importlib.import_module("feishu_bot.test_bot")
FakeLlm, ev, run = TB.FakeLlm, TB.ev, TB.run
reg = TB.reg            # reuse test_bot's reg fixture


@pytest.fixture(autouse=True)
def _face_state(monkeypatch, tmp_path):
    # services/ has no tests/conftest.py state-dir isolation: without this, gallery / correction records land in the server's real state dir
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "gideon-state"))


def test_face_correction_in_klasso_thread_handled_by_code_not_model(reg, tmp_path):
    # red if: bot's face_feedback step removed → "这不是 Mia" ("that's not Mia") goes to the model and the gallery is unchanged;
    # or the reply passes through the plain-language rewriter (code-finalized correction text gets rewritten)
    from gideon.face import gallery
    gallery.save_record("klasso-x", [{"img": 1, "pos": "左侧", "level": "named", "member": "mia", "name": "Mia",
                                     "sim": 0.5, "emb": [1.0, 0.0]}])
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": {"evidence": "face:klasso-x"}}))
    llm = FakeLlm()
    tag, fs, ex = run(ev("这不是 Mia"), reg, llm, tmp=tmp_path)
    assert tag == "face-reply" and llm.seen == [] and ex.calls == []
    assert fs.replies[-1][1].startswith("已纠正") and gallery.Gallery().threshold("mia") > gallery.T_NAME


def test_face_correction_redelivered_same_message_applies_once(reg, tmp_path):
    # red if: bot doesn't pass message_id to face_feedback / gallery layer doesn't dedup by message_id →
    # a Feishu redelivery (or lost bot seen-record) of the same "这不是 Mia,是妈妈" ("not Mia, it's mom") adds the same face to mom's gallery twice
    from gideon.face import gallery
    gallery.save_record("klasso-y", [{"img": 1, "pos": "左侧", "level": "named", "member": "mia", "name": "Mia",
                                     "sim": 0.5, "emb": [1.0, 0.0]}])
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": {"evidence": "face:klasso-y"}}))
    for t in ("a", "b"):        # a fresh bot state dir each time: simulates a redelivery the bot-level seen record didn't catch
        (tmp_path / t).mkdir()
        (tmp_path / t / "notify_ctx.json").write_text((tmp_path / "notify_ctx.json").read_text())
        tag, fs, _ = run(ev("这不是 Mia,是妈妈", mid="om_fix_1"), reg, FakeLlm(), tmp=tmp_path / t)
        assert tag == "face-reply"
    assert "处理过" in fs.replies[-1][1]
    assert len(gallery.Gallery().members["sam"]["embs"]) == 1
