# -*- coding: utf-8 -*-
"""Edits typed in a sell-preview thread (e.g. "底价10块", set floor price to 10) must go to the sell actions. Replays a real message and thread
shape: thread root = the v6 preview of a clip-on lamp holder idle-941539d0, text typed directly in the thread -> parent_id = root_id = preview id.
Fake store / Feishu / model throughout. Chat inputs and replies are Chinese by design."""
from __future__ import annotations

import importlib
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from feishu_bot import modelturn as MT

_tb = importlib.import_module("feishu_bot.test_bot")
FakeLlm, ev, reg = _tb.FakeLlm, _tb.ev, _tb.reg

ROOT = "om_x100b0000000000000000000000002c19"      # The v6 preview from the real case (not read back at the time, verified=False)
SAID = "底价10块"
PREVIEW_TEXT = ("【代卖预览 v6】夹式灯座(idle-941539d0)\n标题:White Clip-On Lamp Holder with Inline Switch\n价格:C$15\n"
                "底价:C$12〔仅你可见〕")


def lamp(verified: bool) -> dict:
    from gideon.idle import sell
    draft = {"title": "White Clip-On Lamp Holder with Inline Switch", "description_en": "White plug-in lamp holder.",
             "price_cad": 15, "category": "Home Goods", "condition": "Used - Good", "images": ["01.jpg", "02.jpg", "03.jpg"],
             "chat": {"owner": "alex", "photos": ["/p/01.jpg", "/p/02.jpg", "/p/03.jpg"], "version": 6,
                      "previews": [{"v": 5, "mid": "om_v5"}, {"v": 6, "mid": ROOT, "verified": verified}]}}
    draft = {**draft, **sell.S.pickup_fields(draft)}
    fp = sell.fingerprint(draft)
    draft["chat"]["fp"] = fp
    if verified:
        draft["chat"]["shown"] = {"mid": ROOT, "version": 6, "fp": fp}
    return {"id": "idle-941539d0", "status": "chatting", "rev": 59, "name": "夹式灯座", "floor_cad": None, "draft": draft}


class DraftStore:
    def __init__(self, row):
        self.row = row

    def list(self, status=""):
        return [deepcopy(self.row)] if not status or status == self.row["status"] else []

    def get(self, item_id):
        return deepcopy(self.row) if item_id == self.row["id"] else None

    def transition(self, item_id, status, *, expect, expect_rev, **fields):
        assert (item_id, expect, expect_rev) == (self.row["id"], self.row["status"], self.row["rev"])
        self.row.update(status=status, rev=self.row["rev"] + 1, **deepcopy(fields))
        return deepcopy(self.row)


def replay(reg, monkeypatch, tmp_path, said, route, *, verified=True, revise=None):
    from gideon.agents.runner import AgentResult
    from gideon.idle import sell

    row = lamp(verified)
    store, previews, prompts = DraftStore(row), [], []

    def preview(item, **_):
        previews.append(deepcopy(item))
        return f"om_new{len(previews)}"

    def turn(task):
        prompts.append(task.prompt)
        return AgentResult(ok=True, data={"actions": list(route)})

    def edit(task):
        return revise(task) if revise else pytest.fail("this case must not call the model to revise")

    monkeypatch.setattr(B, "TURN_RUNNER", turn)
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: sell.Ctx(st, None, preview, sell.Inbox(tmp_path / "inbox.json"),
                                                              tmp_path, runner=edit, send_verified_preview=preview))
    fs = _tb.FakeFs(thread=[{"id": ROOT, "from_bot": True, "text": PREVIEW_TEXT}])
    e = {**ev(said, mid="om_x100b0000000000000000000000005aa3"), "root_id": ROOT, "parent_id": ROOT, "thread_id": "omt_lamp"}
    tag = B.handle_event(e, fs=fs, reg=reg, executor=_tb.FakeEx(reg), llm_factory=FakeLlm, state=tmp_path, idle_store=store)
    return tag, row, fs.replies[-1][1] if fs.replies else "", prompts, previews


@pytest.mark.parametrize("verified", [True, False])
def test_real_floor_reply_in_preview_topic_writes_floor(reg, tmp_path, monkeypatch, verified):
    # Real-message replay: the model sees the current sentence with the floor-price intent kept and the amount hidden, facts mark the preview thread, idle_edit documents floor price;
    # after choosing idle_edit, floor_cad=10 reads back, version stays v6, floor price stays out of the listing. v6 not read back (verified=False) must still be written
    # (floor price is not in the listing, so any version is fine). Masking swallows the whole sentence / in_preview_topic removed / unread path resends without writing -> red
    tag, row, reply, prompts, _ = replay(reg, monkeypatch, tmp_path, SAID, ["idle_edit"], verified=verified)
    p = prompts[0]
    assert "底价[数额已隐藏]块" in p and "底价10" not in p and "C$12" not in p
    assert '"in_preview_topic": true' in p and "底价（只进库，不进广告）" in p
    assert tag == "idle-sell" and float(row["floor_cad"]) == 10
    assert row["draft"]["chat"]["version"] == 6 and row["draft"]["price_cad"] == 15
    assert "C$10" in reply and "不进广告" in reply and "v6" in reply


@pytest.mark.parametrize("route", [["dialogue"], ["clarify"]])
def test_model_picking_dialogue_on_floor_edit_falls_back_to_idle_edit(reg, tmp_path, monkeypatch, route):
    # What actually happened: the model chose dialogue -> answered "no way to change the floor price" + proposed a capability. Code falls back to idle_edit;
    # remove bot.idle_fallback -> goes to dialogue, floor price not written, reply is not "floor price changed" -> red
    tag, row, reply, _, _ = replay(reg, monkeypatch, tmp_path, SAID, route)
    assert tag == "idle-sell" and float(row["floor_cad"]) == 10 and "底价改成 C$10" in reply
    assert not (tmp_path / B.gaps.FILE).exists() or not B.gaps.load(tmp_path)["gaps"]


@pytest.mark.parametrize(("said", "route", "check"), [
    ("改价 12", ["dialogue"], lambda r: r["draft"]["price_cad"] == 12 and r["draft"]["chat"]["version"] == 7),
    ("去掉第 2 张", ["dialogue"], lambda r: r["draft"]["images"] == ["01.jpg", "03.jpg"]),
    ("改价 12", ["idle_edit"], lambda r: r["draft"]["price_cad"] == 12),
    ("去掉第 2 张", ["idle_drop"], lambda r: r["draft"]["images"] == ["01.jpg", "03.jpg"]),
])
def test_same_topic_price_and_photo_edits(reg, tmp_path, monkeypatch, said, route, check):
    # Same family: change price / remove a photo; model choice honored, wrong dialogue choice falls back in code; fallback missing price / photo edits -> red
    tag, row, _, _, _ = replay(reg, monkeypatch, tmp_path, said, route)
    assert tag == "idle-sell" and check(row)


def test_same_topic_title_edit_goes_through_model_revise(reg, tmp_path, monkeypatch):
    # Same family: title edits need model copywriting -> only the model's idle_edit counts (fallback does not take over); title written into v7
    from gideon.agents.runner import AgentResult

    def revise(task):
        assert "Clip Lamp" in task.prompt
        return AgentResult(ok=True, data={"title": "Clip Lamp with Switch", "description_en": "White plug-in lamp holder."})

    tag, row, reply, _, _ = replay(reg, monkeypatch, tmp_path, "标题改成 Clip Lamp with Switch", ["idle_edit"], revise=revise)
    assert tag == "idle-sell" and row["draft"]["title"] == "Clip Lamp with Switch" and "标题" in reply
    assert B.idle_fallback({"text": "标题改成 Clip Lamp"}, ("dialogue",), row, {"listing": {"in_preview_topic": True}},
                           None, None) == ("dialogue",)


@pytest.mark.parametrize(("facts", "entry", "images"), [
    ({"listing": {"in_preview_topic": False}}, None, None),      # Not in a preview thread
    ({"listing": {"in_preview_topic": True}}, {"items": []}, None),  # Thread has pending confirmations
    ({"listing": {"in_preview_topic": True}}, None, [{"mid": "m", "key": "k"}]),   # Photos attached
])
def test_fallback_only_in_clean_preview_topic(facts, entry, images):
    # Fallback widened to normal threads / coexisting confirmations / attached photos -> steals other intents -> red
    row = lamp(True)
    e = {"text": SAID, **({"images": images} if images else {})}
    assert B.idle_fallback(e, ("dialogue",), row, facts, entry, None) == ("dialogue",)
    assert B.idle_fallback({"text": SAID}, ("idle_hold",), row, {"listing": {"in_preview_topic": True}}, None, None) == ("idle_hold",)


def test_gap_recorder_skips_idle_capable_gap_in_preview_topic(tmp_path):
    # In a preview thread, a model reporting "change floor price" as a missing capability -> must not record a gap (else gapwatch DMs a capability proposal); other threads still record -> red if either flips
    actor = type("A", (), {"id": "alex", "name": "Alex"})()
    e = {"text": SAID, "sender": "ou_w"}
    rec = B.gap_recorder(tmp_path, e, actor, "om_1", "omt_lamp", True, lambda: 1000.0)
    with pytest.raises(B.IdleCapableNotGap):          # The gateway then honestly says "gap not recorded", never "noted"
        rec(SAID, "给已登记的闲置物品设置 / 修改底价(floor_cad)的能力")
    assert not B.gaps.load(tmp_path)["gaps"]
    assert rec("给广告照片自动加水印", "给照片加水印")["outcome"] == "new"      # Things the sell flow cannot do are still recorded
    assert not B.IDLE_GAP_RE.search("自动监测同类价格并通知我") and B.IDLE_GAP_RE.search("设置 / 修改底价")
    rec2 = B.gap_recorder(tmp_path, e, actor, "om_1", "omt_x", False, lambda: 1000.0)
    assert rec2(SAID, "给已登记的闲置物品设置 / 修改底价(floor_cad)的能力")["outcome"] == "new"


@pytest.mark.parametrize(("text", "kept", "hidden"), [
    ("底价10块", "底价[数额已隐藏]块", "10"),
    ("底价不能低于 C$1,200", "底价不能低于 C$[数额已隐藏]", "1,200"),
    ("底价:\nC$725", "底价:\nC$[数额已隐藏]", "725"),
])
def test_redact_hides_amount_keeps_intent(text, kept, hidden):
    # Whole segment replaced by a placeholder (model cannot tell it is a floor-price edit) or amount left unmasked (thousands separators / far apart) -> red
    out = MT.redact(text)
    assert kept in out and hidden not in out


@pytest.mark.parametrize(("text", "kept", "public"), [
    ("底价10，卖20", "底价[数额已隐藏]，卖20", "20"),
    ("底价10卖20", "底价[数额已隐藏]卖20", "20"),
    ("底价不变，标价改20块", "底价不变，标价改20块", "20"),
])
def test_redact_twice_keeps_public_price(text, kept, public):
    # History lines masked once and the whole prompt masked again: the second pass crosses the placeholder and hides the public price, or crosses a comma and hides the price as floor -> red
    out = MT.redact(MT.redact(text))
    assert kept in out and public in out
