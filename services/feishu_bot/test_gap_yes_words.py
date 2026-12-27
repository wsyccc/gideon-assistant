# -*- coding: utf-8 -*-
"""Capability-gap proposal card: the confirm word written on the card = the word the bot accepts (manual: docs/design/capability-gap.md).

Red if: the card says reply "可以" (or 做 / 好) to create the backlog item, but the accept rule only knows DO_RE (做 / 执行), so the reply is bounced
with "please check the proposal and answer 做 or 不做" and only a second "做" creates it.
"""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from feishu_bot import gaps as G
from feishu_bot import gapwatch as W
from gideon import askwords

_tb = importlib.import_module("feishu_bot.test_bot")
FakeLlm, ev, run = _tb.FakeLlm, _tb.ev, _tb.run
reg = _tb.reg

PLAN = {"capability_id": "", "kind": "read", "title": "t", "owner_expert": "gideon-dev", "summary": "s",
        "auth_steps": [], "risks": [], "source": "model"}
GAP = {"id": "cg-6ff46776", "asker_name": "Alex", "original": "x", "missing": "y"}


def test_card_asks_for_button_and_typed_words_still_accepted():
    # Red if: the proposal card asks them to type again; or common words typed out of habit (可以 / 好 / 行) are not recognised
    text = W.compose(GAP, PLAN)
    assert askwords.template_asks(text) == [] and "点「确认执行」" in text and "点「取消」" in text
    for w in ("可以", "好", "好的", "可以的", "行", "做", "可以。", " 好 "):
        assert G.is_proposal_yes(w), w
    for w in ("可以吗", "做不做", "好像不对", "不做"):
        assert not G.is_proposal_yes(w), w


@pytest.mark.parametrize("word", ["可以", "好", "好的", "可以的", "行"])
def test_replay_1216_reply_kexi_schedules(reg, tmp_path, monkeypatch, word):
    # Red if (replay): replying "可以" to the proposal message, model picks gap_confirm, bounced with "please check... proposal unchanged" and nothing filed
    from gideon.agents.runner import AgentResult
    gap = {"id": "cg-6ff46776", "status": "proposed", "proposal_mid": "om_root"}
    B._save(tmp_path / B.gaps.FILE, {"gaps": {gap["id"]: gap}})
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["gap_confirm"]}))
    got = []
    monkeypatch.setattr(B.gaps, "handle_reply", lambda st, key, actor, text, confirmed, blf, now=None:
                        got.append((text, confirmed)) or "已排期 bl-f52da779")
    _, fs, _ex = run(ev(word, parent_id="om_root"), reg, FakeLlm(), tmp=tmp_path)
    assert got == [(word, True)] and "已排期" in fs.replies[-1][1]


def test_unclear_reply_says_why_not_mystery(reg, tmp_path, monkeypatch):
    # Red if: when not taken it only says "proposal unchanged", not why, nor that nothing was filed
    from gideon.agents.runner import AgentResult
    gap = {"id": "cg-6ff46776", "status": "proposed", "proposal_mid": "om_root"}
    B._save(tmp_path / B.gaps.FILE, {"gaps": {gap["id"]: gap}})
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["gap_confirm"]}))
    monkeypatch.setattr(B.gaps, "handle_reply", lambda *a, **k: pytest.fail("没认出确认词不能建排期"))
    _, fs, _ex = run(ev("嗯嗯再说", parent_id="om_root"), reg, FakeLlm(), tmp=tmp_path)
    reply = fs.replies[-1][1]
    assert "提议没有改动" not in reply and "还没建排期" in reply and "按钮" in reply and "cg-6ff46776" in reply


def test_why_not_taken_tells_real_state_of_scheduled_gap():
    # Red if: on redelivery / two replies the first already filed an item, but the second answers "not filed yet" (contrary to reality)
    assert "已经建了排期 bl-f52da779" in G.why_not_taken(on_proposal=True, ambiguous=False, changed=True, word_ok=True,
                                                       gap={"id": "cg-1", "status": "scheduled", "backlog_id": "bl-f52da779"})
    assert "已记为不做" in G.why_not_taken(on_proposal=True, ambiguous=False, changed=True, word_ok=True,
                                       gap={"id": "cg-1", "status": "dropped"})


def test_confirm_head_and_unclear_reply_use_same_table(tmp_path):
    # Red if: "confirm word first + edits" uses another word list (inconsistent with the accept rule) and asks them to type some word again
    assert set(G._CONFIRM_HEAD) == set(G.PROPOSAL_YES)
    assert G.classify_reply("确认执行,标题改短", False) == ("confirm", "标题改短")
    assert G.classify_reply("可以的,顺便加个测试", False) == ("confirm", "顺便加个测试")
    p = tmp_path
    with G.txn(p) as d:
        d.setdefault("gaps", {})["cg-2"] = {"id": "cg-2", "status": "proposed", "proposal_mid": "om_r"}
    out = G.handle_reply(p, "om_r", "alex", "嗯嗯再说", False, lambda: None)
    assert "按钮" in out and "还没建排期" in out


@pytest.mark.parametrize("text", ["可以，标题改成短一点", "好，先做第一步", "OK, 顺便加测试", "执行吧：先只读"])
def test_yes_with_note_uses_same_table(reg, tmp_path, monkeypatch, text):
    # Red if: the "confirm word + edits" regex still hard-codes 做 / 确认 / 执行,
    # so Alex replying as the card says ("可以, change the title...") is bounced as "not recognised"
    from gideon.agents.runner import AgentResult
    assert G.yes_with_note(text)
    gap = {"id": "cg-6ff46776", "status": "proposed", "proposal_mid": "om_root"}
    B._save(tmp_path / B.gaps.FILE, {"gaps": {gap["id"]: gap}})
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["gap_confirm"]}))
    got = []
    monkeypatch.setattr(B.gaps, "handle_reply", lambda st, key, actor, t, confirmed, blf, now=None:
                        got.append(t) or "已排期 bl-f52da779")
    _, fs, _ex = run(ev(text, parent_id="om_root"), reg, FakeLlm(), tmp=tmp_path)
    assert got == [text] and "已排期" in fs.replies[-1][1]
