# -*- coding: utf-8 -*-
"""One-message selling: the owner sends photos + one sentence in the Elsa DM -> register chatting -> English copy -> full preview (versioned) ->
revise back and forth -> only explicit approval freezes it for Muse; Muse's changes come back to the chat for reconfirmation. The DB is the throwaway PG from tests/pgtmp.py;
Feishu image download / preview sending / models are all fake; never touches the phone or Feishu.
Owner messages, previews and replies are Chinese by design (family-facing I/O). Tokens quoted in comments: "发吧" = go ahead / post it,
"改价" = change the price, "底价" = floor price, "加上这张 / 这几张" = add this / these photos, "去掉第 N 张" = drop photo N,
"不卖了" = not selling anymore, "学校" = school, "灯座" = lamp holder, "车位" = parking spot."""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.agents.base import AgentResult
from gideon.dev import backlogdb as BD
from gideon.idle import publish as P
from gideon.idle import sell as SELL
from gideon.idle.store import Store

NOW = datetime(2026, 11, 14, 20, 0, tzinfo=timezone.utc)
JPG = b"\xff\xd8\xff\xe0" + b"x" * 100
SAID = "帮我把这个手机在 marketplace 上卖掉 卖 800 加币"
LINK = "https://www.facebook.com/marketplace/item/1234567890/"
TITLE = "Apple iPhone 13 128GB Blue - Unlocked"
DESC = "Apple iPhone 13 with 128GB storage in blue. Unlocked, works perfectly."
LAMP_REQUEST = "这个灯坐帮我在marketplace上卖掉吧 价格我觉得20？ 或者你看看有没有更好的定价"
PICKUP = "Pickup near Example Mall, Example City"


@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return Store(c.pg("gideon_rw", name))


class Model:
    """Fake runner: compose returns fixed copy; revise returns revs in order (if none, copies the current version)."""

    def __init__(self, revs=(), fail=False):
        self.revs, self.fail, self.tasks = list(revs), fail, []

    def __call__(self, task):
        self.tasks.append(task)
        if self.fail:
            return AgentResult(ok=False)
        if task.name == "idle-sell-compose":
            return AgentResult(ok=True, data={"name_zh": "iPhone 13", "title": TITLE, "description_en": DESC,
                                              "category": "Cell Phones & Accessories", "condition": "Used - Good"})
        if self.revs:
            return AgentResult(ok=True, data=self.revs.pop(0))
        title = task.prompt.split("title: ", 1)[1].split("\n", 1)[0]
        desc = task.prompt.split("description_en: ", 1)[1].split("\n", 1)[0]
        return AgentResult(ok=True, data={"title": title, "description_en": desc, "price_cad": None, "photos": None})


class Env:
    def __init__(self, store, tmp: Path, model=None, send_fail=False):
        self.previews, self.fetched, self.send_fail = [], [], send_fail
        self.model = model or Model()
        self.ctx = SELL.Ctx(store=store, fetch=self.fetch, send_preview=self.send,
                            inbox=SELL.Inbox(tmp / "inbox.json", now=lambda: 1000.0),
                            photo_root=tmp / "photos", runner=self.model, now=lambda: NOW)

    def fetch(self, mid, key):
        self.fetched.append((mid, key))
        return JPG

    def send(self, it):
        if self.send_fail:
            raise RuntimeError("feishu down")
        self.previews.append((it["draft"]["chat"]["version"], SELL.preview_text(it), list(it["draft"]["chat"]["photos"])))
        return f"om_pv{len(self.previews)}"

    def say(self, text, mid="om_x", images=(), parent="", parts=None):
        ev = {"message_id": mid, "text": text, "images": list(images), "root_id": parent, "parent_id": parent}
        if parts:
            ev["parts"] = parts
        return SELL.handle(self.ctx, ev, who={"open_id": "ou_alex"})


def imgs(mid="om_1", n=2):
    return [{"mid": mid, "key": f"img_{mid}_{i}"} for i in range(n)]


def one(store, status="chatting"):
    rows = store.list(status)
    assert len(rows) == 1
    return rows[0]


# ---------- acceptance main path ----------

def test_photos_and_one_sentence_full_preview_then_edit_then_approve(store, tmp_path):
    # Acceptance: 2 photos + one sentence -> full English preview (title / price / full description / category / condition / pickup / photo count / destination); "价格改 780" -> v2;
    # "发吧" -> approved with v2 frozen. Fails if any preview item is dropped / the price doesn't follow the owner's words / approval isn't recognized
    env = Env(store, tmp_path)
    out = env.say(SAID, images=imgs())
    it = one(store)
    assert it["id"] in out and len(env.previews) == 1
    v, text, photos = env.previews[0]
    assert v == 1 and "【代卖预览 v1】" in text
    for want in (TITLE, "C$800", "Cell Phones & Accessories", "Used - Good", PICKUP, "照片:2 张",
                 "Facebook Marketplace", "works perfectly"):
        assert want in text, want
    assert [Path(p).name for p in photos] == ["01.jpg", "02.jpg"] and all(Path(p).read_bytes() == JPG for p in photos)
    assert str(tmp_path / "photos" / it["id"]) in photos[0]          # local on the server, never via the NAS
    assert it["name"] == "iPhone 13" and it["folder"] == ""

    out = env.say("价格改 780", mid="om_2")
    assert "v2" in out and len(env.previews) == 2 and "C$780" in env.previews[1][1]
    out = env.say("发吧", mid="om_3")
    it = one(store, "approved")
    ap = it["draft"]["chat"]["approved"]
    assert ap["version"] == 2 and ap["fp"] == SELL.fingerprint(it["draft"]) and it["draft"]["price_cad"] == 780
    assert "v2" in out and SELL.frozen_problem(it) == ""


def test_lamp_intended_price_survives_research(store, tmp_path):
    # Fails if: the owner's intended price is missed, the comparison research is skipped, or the suggested price overrides the owner's words.
    env = Env(store, tmp_path)
    reply = env.say(LAMP_REQUEST, images=imgs())
    assert "没说价格" not in reply
    assert one(store)["draft"]["price_cad"] == 20 and not env.previews
    env.ctx.research = lambda _: (15, "2 个在售样本")
    SELL.tick(env.ctx)
    d = one(store)["draft"]
    assert d["price_cad"] == 20 and LAMP_REQUEST in d["chat"]["price_note"]
    assert all(s in env.previews[-1][1] for s in ("意向价", "C$20", "C$15", "2 个在售样本"))


@pytest.mark.parametrize("text", ["价格我觉得20？", "20 左右", "20?"])
def test_tentative_price(text):
    # Fails if: the intended price is left empty.
    assert SELL.parse_price(text) == (20, "")


def test_compose_prompt_asks_for_marketplace_sales_copy():
    # Fails if: selling points, use cases, value or truthfulness requirements are removed.
    model = Model()
    SELL.compose(LAMP_REQUEST, [], runner=model)
    prompt = model.tasks[0].prompt
    assert all(x in prompt for x in ("卖点", "适用场景", "性价比", "简短有力", "不猜品牌型号", "省略"))


@pytest.mark.parametrize(("field", "value"), [
    ("description_en", "Brand and model are unknown."),
    ("title", "Lamp - model not sure"),
    ("description_en", "Brand: N/A."),
    ("title", "灯座，品牌型号不详"),
])
def test_compose_rejects_missing_information_placeholders(field, value):
    # Model output treating missing info as listing copy -> rejected and rewritten.
    def runner(_):
        return AgentResult(ok=True, data={"title": TITLE, "description_en": DESC, field: value})

    with pytest.raises(SELL.IdleError, match="缺失信息"):
        SELL.compose(LAMP_REQUEST, [], runner=runner)


def test_existing_lamp_preview_switches_to_public_pickup(store, tmp_path):
    # Existing street-address previews auto-bump the version; neither an old "发吧" nor re-specifying the address can put the address back into the listing.
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    row = one(store)
    old = {**row["draft"], "pickup_en": "Pickup at 1234 Pine Road, Example City."}
    old_fp = SELL.fingerprint(old)
    old["chat"] = {**old["chat"], "fp": old_fp, "shown": {**old["chat"]["shown"], "fp": old_fp}}
    store.transition(row["id"], "chatting", expect_rev=row["rev"], draft=old)
    SELL.tick(env.ctx)
    assert one(store)["draft"]["chat"]["version"] == 2
    assert env.say("发吧", mid="om_old_ok", parent="om_pv1") and not store.list("approved")
    for mid, said in (
        ("om_pickup", "这个不太行 我pickup的地址是1234 Pine Road Example City"),
        ("om_repeat", "不是 我的意思是pickup要在 1234 Pine Road examplecity来pickup"),
    ):
        reply = env.say(said, mid=mid, parent="om_pv1")
        assert "只在同意约见后私发" in reply
        assert PICKUP in env.previews[-1][1]
        assert "1234 Pine Road" not in env.previews[-1][1]
        assert one(store)["draft"]["pickup_en"] == PICKUP + "."


def test_explicit_pickup_override_is_audited_and_can_be_approved(store, tmp_path):
    # Another address given by the owner in person must enter the same item's preview and final draft with the words recorded; publishing still needs separate approval.
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    said = "取货地址改成 9021 Example Road, Riverton"
    reply = env.say(said, mid="om_override", parent="om_pv1")
    row = one(store)
    assert "隐私闸" in reply and "按你说的改了" in reply
    assert "Pickup at 9021 Example Road, Riverton" in env.previews[-1][1]
    assert any(o["said"] == said and o["rule"] == "门牌街道" for o in row["draft"]["chat"]["overrides"])
    assert SELL.approve_problem(row) == ""
    assert "v2" in env.say("发吧", parent="om_pv2", mid="om_approve")
    approved = one(store, "approved")
    assert approved["draft"]["chat"]["version"] == 2
    review = P.start(store, approved)
    pub = review["draft"]["publish"]
    store.transition(review["id"], "reviewing", expect_rev=review["rev"],
                     draft={**review["draft"], "publish": {**pub, "stage": "review"}})
    prompt = P.review_prompt(review["id"], pub["orig"])
    rid = f"idle-rv-{pub['key']}-{pub['seq']}"
    assert P.owner_copy_allowed(prompt, rid, store=store)
    assert not P.owner_copy_allowed(prompt + " Call 604-555-1234.", rid, store=store)
    assert not P.owner_copy_allowed(prompt, rid + "1", store=store)
    # The publish message (now referencing images just sent in chat): expected text stays in sync; the old "album" wording is no longer accepted as the current final draft
    row = store.get(review["id"])
    prid = f"idle-pb-{pub['key']}-{pub['seq']}"
    sent = {**pub, "stage": "sent", "rid": prid, "final": pub["orig"], "album": f"Gideon-{review['id']}", "photos": 2}
    store.transition(review["id"], "publishing", expect_rev=row["rev"], draft={**row["draft"], "publish": sent})
    text = " ".join(P.publish_prompt(review["id"], pub["orig"], 2).split())
    assert "I just sent in this chat" in text and P.owner_copy_allowed(text, prid, store=store)
    old = text.replace("use the 2 photo(s) I just sent in this chat", f"the 2 photo(s) in the phone gallery album Gideon-{review['id']}")
    assert old != text and not P.owner_copy_allowed(old, prid, store=store)
    # the follow-up order after CANNOT carries "second attempt"; the exception compares against the same original text
    row = store.get(review["id"])
    store.transition(review["id"], "publishing", expect_rev=row["rev"],
                     draft={**row["draft"], "publish": {**sent, "healed": {"action": "photos_missing"}}})
    again = " ".join(P.publish_prompt(review["id"], pub["orig"], 2, retry=True).split())
    assert P.owner_copy_allowed(again, prid, store=store) and not P.owner_copy_allowed(text, prid, store=store)


def test_owner_can_explicitly_request_a_placeholder(store, tmp_path):
    # The owner's explicit words can override the missing-info copy rule, applying only to that field.
    line = "Brand and model are unknown."
    env = Env(store, tmp_path, Model(revs=[{"title": TITLE, "description_en": line}]))
    env.say(SAID, images=imgs())
    said = f"描述写成「{line}」"
    reply = env.say(said, mid="om_override", parent="om_pv1")
    row = one(store)
    assert "缺失信息" in reply and "按你说的改了" in reply
    assert line in env.previews[-1][1] and not SELL.approve_problem(row)
    draft = row["draft"]
    assert P.copy_problem({**P.copy_of(draft), "title": "Model unknown"}, draft=draft)


def test_partly_applied_revision_names_unapplied_field(store, tmp_path):
    # When only the price changed, tell the owner clearly that the title request wasn't applied.
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    reply = env.say("价格改到 780，标题写短一点", mid="om_partial", parent="om_pv1")
    assert "标题还没落实" in reply and one(store)["draft"]["price_cad"] == 780


@pytest.mark.parametrize("said", ["标题改成 ThinkPad X1 Carbon Gen 12?", "描述加上 Gen 12 左右的系列名",
                                 "标题写短些，我觉得 20 左右的字符就够了"])
def test_copy_edit_spec_digits_never_set_intended_price(said):
    # A spec with a trailing question mark must not change the list price either.
    assert SELL.parse_price(said) == (None, "")


def test_reviewed_address_scope_and_punctuation(store, tmp_path):
    # Changing address and price in one sentence applies both; approval still works after adding a period; a negated address never enters the draft.
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    reject = env.say("取货地址 9021 Example Road, Riverton 不要写", mid="om_no", parent="om_pv1")
    assert "这次没改" in reject and len(env.previews) == 1
    env.say("取货改到 9021 Example Road；卖 80 加币", mid="om_yes", parent="om_pv1")
    row = one(store)
    assert row["draft"]["price_cad"] == 80
    assert row["draft"]["pickup_en"] == "Pickup at 9021 Example Road."
    assert not SELL.approve_problem(row)
    env.say("取货从 9021 Example Road 改到 9041 Sample Road", mid="om_move", parent="om_pv2")
    assert one(store)["draft"]["pickup_en"] == "Pickup at 9041 Sample Road."


def test_title_override_cannot_be_reused_in_description(store, tmp_path):
    # Only the title is allowed to include the number; if the model moves it into the description, it's rejected.
    env = Env(store, tmp_path, Model(revs=[{"title": TITLE, "description_en": "Call 604-555-1234."}]))
    env.say(SAID, images=imgs())
    reply = env.say("标题加上号码 604-555-1234", mid="om_scope", parent="om_pv1")
    assert "隐私闸" in reply and len(env.previews) == 1


def test_price_research_without_copy_changes_resends_preview(store, tmp_path):
    # Same listing fingerprint, but a newly added research reference must still be delivered.
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.model.fail = True
    env.say("看看有没有更好的定价", mid="om_compare", parent="om_pv1")
    env.ctx.research = lambda _: (700, "实价参考")
    SELL.tick(env.ctx)
    assert len(env.previews) == 2 and "C$700" in env.previews[-1][1]
    assert one(store)["draft"]["price_cad"] == 800


def test_research_comparison_omits_private_copy_and_ignores_floor(monkeypatch):
    # Market comparison doesn't send contact info, nor use the floor to inflate the market price.
    from gideon.idle import research

    def investigate(item, photos):
        assert "604-555-1234" not in item["name"] + item["notes"]
        assert item["floor_cad"] is None
        return {"suggestion": {"ok": True, "list_cad": 15, "basis": "live comparables"}}

    monkeypatch.setattr(research, "investigate", investigate)
    item = {"name": "lamp", "notes": "Call 604-555-1234.", "floor_cad": 18,
            "draft": {"title": "Lamp 604-555-1234", "price_cad": 20, "chat": {"photos": []}}}
    assert SELL.research_price(item) == (15, "live comparables")


def test_config_change_requires_seeing_a_new_pickup_snapshot(store, tmp_path, monkeypatch):
    # Sent previews keep the pickup line. After moving, approval requires seeing the new address.
    from gideon.idle import scrub

    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    old = one(store)
    monkeypatch.setattr(scrub, "public_pickup", lambda: "Central Library, Riverton")
    assert PICKUP in SELL.preview_text(old)
    assert "取货配置已更新" in env.say("发吧", mid="om_approve", parent="om_pv1")
    SELL.tick(env.ctx)
    assert "Pickup near Central Library, Riverton" in env.previews[-1][1]
    assert "v2" in env.say("发吧", mid="om_approve2", parent="om_pv2")


def test_repeating_equal_price_event_cannot_undo_later_edit(store, tmp_path):
    # Redelivering an earlier confirmed same-price message must not overwrite a newer price given later.
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("价格改 800", mid="om_keep", parent="om_pv1")
    env.say("价格改 780", mid="om_change", parent="om_pv1")
    env.say("价格改 800", mid="om_keep", parent="om_pv1")
    assert one(store)["draft"]["price_cad"] == 780


def test_unapproved_pickup_is_not_sent_back_to_the_model(store, tmp_path):
    # When the owner only edits the title, the not-yet-approved per-item pickup address isn't given to the runner.
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("取货改到 9041 Sample Road, Riverton", mid="om_pickup", parent="om_pv1")
    env.say("标题写短些", mid="om_title", parent="om_pv2")
    assert env.model.tasks[-1].name == "idle-sell-revise"
    assert "9041 Sample Road" not in env.model.tasks[-1].prompt


def test_preview_idempotency_key_includes_photo_order(store, tmp_path):
    # Same version, same length, images reversed: the Feishu idempotency key must not hit the previous message.
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    row = one(store)
    keys = []

    class Feishu:
        def upload_image(self, data, name):
            return name

        def send_post(self, receiver, title, blocks, *, key):
            keys.append(key)
            return {"message_id": "om_sent"}

    send = SELL.preview_sender(Feishu())
    send(row)
    draft = row["draft"]
    swap = {**draft, "chat": {**draft["chat"], "photos": list(reversed(draft["chat"]["photos"]))}}
    send({**row, "draft": swap})
    assert len(set(keys)) == 2


def test_verified_preview_requires_matching_photos_and_text(store, tmp_path):
    # A message id present but images missing on read-back must not authorize publishing this round.
    import json

    from gideon.connectors.feishu import post_content

    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    class Feishu:
        omit_image = False

        def upload_image(self, data, name):
            return name

        def send_post(self, receiver, title, blocks, *, key):
            self.body = post_content(title, blocks[:-1] if self.omit_image else blocks)
            return {"message_id": "om_verified"}

        def get_message_raw(self, mid):
            return {"message_id": mid, "msg_type": "post", "body": {"content": json.dumps(json.loads(self.body)["zh_cn"])}}

    fs = Feishu()
    env.ctx.send_preview = SELL.preview_sender(fs, verify=True)
    fs.omit_image = True
    env.say("价格改 780", mid="om_edit")
    unseen = one(store)
    assert unseen["draft"]["chat"]["previews"][-1]["mid"] == "om_verified"
    assert not SELL._shown(unseen)
    env.ctx.send_preview = env.send
    assert SELL.tick(env.ctx) == {unseen["id"]: "shown"}
    out = env.say("发吧", mid="om_stale", parent="om_verified")
    assert "最新" in out and store.list("approved") == []
    out = env.say("发吧", mid="om_unknown", parent="om_lost_preview")
    assert "最新" in out and store.list("approved") == []
    env.say("发吧", mid="om_latest", parent="om_pv2")
    assert one(store, "approved")["draft"]["price_cad"] == 780


def test_model_cannot_invent_owner_override(store, tmp_path):
    # Private values produced by the model that aren't in the owner's current comment must not be stored or marked handled.
    env = Env(store, tmp_path, Model(revs=[{"title": TITLE, "description_en": "Call 604-555-1234."}]))
    env.say(SAID, images=imgs())
    reply = env.say("把描述写短一点", mid="om_bad", parent="om_pv1")
    assert "隐私闸" in reply and "没改" in reply
    assert len(env.previews) == 1 and "om_bad" not in one(store)["draft"]["chat"].get("edit_mids", [])


@pytest.mark.parametrize("vague", ["好", "可以", "嗯", "行吧", "ok", "不错", "差不多", "就这样吧"])
def test_vague_reply_never_approves(store, tmp_path, vague):
    # Fails if: vague replies count as approval ("好 / 可以" counting as approval)
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    out = env.say(vague, mid="om_2")
    assert store.list("approved") == [] and "发吧" in out and one(store)["status"] == "chatting"


@pytest.mark.parametrize("text", ["改一下价格 780 然后发吧", "标题加上 unlocked 再发", "发吧,价格 750"])
def test_edit_plus_consent_is_edit_not_approve(store, tmp_path, text):
    # "改 X 然后发吧": content changes -> new preview first; never publish content not yet seen
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say(text, mid="om_2")
    assert store.list("approved") == []


@pytest.mark.parametrize("text", ["发吧", "没问题", "可以发", "没问题,发吧", "好的发吧", "同意", "就这样发", "确认发布"])
def test_explicit_consent_words(text):
    # Fails if: the approval word list is narrowed so these aren't recognized
    assert SELL.classify(text) == "approve"


@pytest.mark.parametrize("text,kind", [("先别发", "hold"), ("不卖了", "cancel"), ("价格改 780", "edit"), ("去掉第2张", "edit"),
                                       ("明天几点放学", "other"), ("可以吧", "vague"), ("发吧!", "approve")])
def test_classify(text, kind):
    assert SELL.classify(text) == kind


@pytest.mark.parametrize("text", ["“发吧”", "'发吧'", "可以发布？", "发吧?", "「发吧」", "没问题？"])
def test_quoted_or_asked_consent_is_not_approval(text):
    # Fails if: the degraded classifier strips quotes / question marks before matching approval words -> quoting "发吧" or asking "可以发布？" freezes the draft as approval
    assert SELL.classify(text) == "vague"


def test_reply_to_old_preview_is_refused(store, tmp_path):
    # Approval is version-bound: replying "发吧" to the v1 preview (latest is v2) -> refused, never approve the old draft; removing the linked_v check -> fail
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("价格改 780", mid="om_2")
    out = env.say("发吧", mid="om_3", parent="om_pv1")
    assert "v1" in out and "v2" in out and store.list("approved") == []
    env.say("发吧", mid="om_4", parent="om_pv2")
    assert one(store, "approved")["draft"]["chat"]["approved"]["version"] == 2


def test_preview_not_delivered_cannot_be_approved_until_resent(store, tmp_path):
    # Preview not sent (no message_id) -> "发吧" not accepted; accepted only after the scheduled job resends. Removing the _shown check -> fail
    env = Env(store, tmp_path, send_fail=True)
    env.say(SAID, images=imgs())
    out = env.say("发吧", mid="om_2")
    assert "还没发到" in out and store.list("approved") == []
    env.send_fail = False
    assert SELL.tick(env.ctx) == {one(store)["id"]: "shown"}
    env.say("发吧", mid="om_3")
    assert one(store, "approved")


def test_photos_first_text_later_uses_inbox(store, tmp_path):
    # Photos arrive one by one first, words later: image-only messages get no reply and go to the inbox; the selling message takes the photos (order preserved)
    env = Env(store, tmp_path)
    assert env.say("", mid="om_a", images=imgs("om_a", 1)) == ""
    assert env.say("", mid="om_b", images=imgs("om_b", 1)) == ""
    assert store.list("chatting") == []
    env.say(SAID, mid="om_c")
    assert env.fetched == [("om_a", "img_om_a_0"), ("om_b", "img_om_b_0")]
    assert len(one(store)["draft"]["chat"]["photos"]) == 2 and env.ctx.inbox.peek("alex") == []


def test_sell_request_without_photos_asks_for_them(store, tmp_path):
    env = Env(store, tmp_path)
    assert "照片" in env.say(SAID) and store.list("chatting") == []


def test_question_about_marketplace_is_not_a_sell_request(store, tmp_path):
    # "上架了吗" / "能卖多少" are questions, never selling requests (that would hijack the owner's ordinary questions)
    env = Env(store, tmp_path)
    assert env.say("那个沙发上架了吗?") is None and env.say("这个手机能卖多少钱") is None
    assert env.say("Muse 在 marketplace 上回买家了吗") is None
    assert env.say("这个已经上架卖 800 加币了吗?", images=imgs()) is None
    assert not store.list("chatting")


def test_unrelated_text_during_session_falls_through(store, tmp_path):
    # Saying something else during finalization -> None (normal chat), never treated as revision feedback
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    assert env.say("明天几点放学", mid="om_2") is None and len(env.previews) == 1


def test_no_price_researched_by_tick(store, tmp_path):
    # No price -> no invented price; scheduled research finds none -> preview says price pending and can't publish; publishable once the owner states a price
    env = Env(store, tmp_path)
    out = env.say("帮我把这个手机在 marketplace 上卖掉", images=imgs())
    it = one(store)
    assert "没说价格" in out and env.previews == [] and it["draft"]["price_cad"] is None
    env.ctx.research = lambda it: (None, "可比价不足")
    SELL.tick(env.ctx)
    assert "还没定" in env.previews[-1][1] and "现在还不能发" in env.previews[-1][1]
    env.say("发吧", mid="om_2")
    assert store.list("approved") == []
    env.say("卖 650 加币", mid="om_3")
    assert "C$650" in env.previews[-1][1]


def test_no_price_research_success(store, tmp_path):
    env = Env(store, tmp_path)
    env.say("帮我把这个手机在 marketplace 上卖掉", images=imgs())
    env.ctx.research = lambda it: (720, "已成交 3 条中位数")
    SELL.tick(env.ctx)
    assert "C$720" in env.previews[-1][1] and "建议价" in env.previews[-1][1]


def test_non_cad_price_refused(store, tmp_path):
    env = Env(store, tmp_path)
    out = env.say("帮我卖掉 卖 5000 人民币", images=imgs())
    assert "加币" in out and store.list("chatting") == []


def test_floor_parsed_and_kept_out_of_listing(store, tmp_path):
    env = Env(store, tmp_path)
    env.say("帮我把这个手机在 marketplace 上卖掉 卖 800 加币 底价 700", images=imgs())
    it = one(store)
    assert float(it["floor_cad"]) == 700 and it["draft"]["price_cad"] == 800
    assert "700" not in P.copy_of(it["draft"])["description"] and "仅你可见" in env.previews[0][1]


def test_two_sessions_need_reply_link(store, tmp_path):
    env = Env(store, tmp_path)
    env.say(SAID, mid="om_1", images=imgs("om_1"))
    env.say("帮我把这个耳机卖掉 卖 100 加币", mid="om_5", images=imgs("om_5", 1))
    out = env.say("发吧", mid="om_6")
    assert "2 件" in out and store.list("approved") == []
    env.say("发吧", mid="om_7", parent="om_pv2")
    assert len(store.list("approved")) == 1


def test_cancel_withdraws(store, tmp_path):
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("不卖了", mid="om_2")
    assert one(store, "withdrawn")


def test_compose_failure_left_for_tick(store, tmp_path):
    # All three model tiers fail: registered but no preview, no invented copy; written and sent next round
    env = Env(store, tmp_path, model=Model(fail=True))
    out = env.say(SAID, images=imgs())
    assert "没写出来" in out and env.previews == []
    env.say("发吧", mid="om_2")
    assert store.list("approved") == []
    env.model.fail = False
    SELL.tick(env.ctx)
    assert len(env.previews) == 1 and env.previews[0][0] == 1


def test_photo_download_failure_registers_nothing(store, tmp_path):
    env = Env(store, tmp_path)

    def boom(mid, key):
        raise OSError("net")
    env.ctx.fetch = boom
    out = env.say(SAID, images=imgs())
    assert out.startswith("⛔") and store.list("chatting") == []


def test_privacy_leak_in_copy_rejected(store, tmp_path):
    # Model writes a phone number / "at home" -> not used, never sent
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.model.revs = [{"title": "iPhone 13", "description_en": "Call 604-555-1234 or come to my home.", "price_cad": None}]
    out = env.say("描述写详细点", mid="om_2")
    assert out.startswith("⛔") and len(env.previews) == 1


def test_model_price_must_come_from_alex(store, tmp_path):
    # Model changes the price on its own (number not in the comment) -> not adopted
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.model.revs = [{"title": TITLE, "description_en": "Short.", "price_cad": 500}]
    env.say("描述写短点", mid="om_2")
    assert one(store)["draft"]["price_cad"] == 800


def test_photo_reorder_and_drop(store, tmp_path):
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs(n=3))
    env.model.revs = [{"title": TITLE, "description_en": DESC, "photos": [3, 1]}]
    env.say("去掉第 2 张,第 3 张放最前", mid="om_2")
    assert [Path(p).name for p in one(store)["draft"]["chat"]["photos"]] == ["03.jpg", "01.jpg"]
    assert "照片:2 张" in env.previews[-1][1]


def test_merged_parts_with_consent_is_edit(store, tmp_path):
    # Batched "价格改 760" + "发吧" in the thread -> treated as revision; never let the later "发吧" approve unseen changes
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("1. 价格改 760\n2. 发吧", mid="om_2", parts=["价格改 760", "发吧"])
    assert store.list("approved") == [] and "C$760" in env.previews[-1][1]


# ---------- publishing integration ----------

class Muse:
    def __init__(self, replies):
        self.replies, self.said = list(replies), []

    def chat(self, text, rid):
        self.said.append((rid, text))
        st, reply, rs = self.replies.pop(0)
        return st, {"reply": reply, "reply_status": rs}, "msg"


def pdeps(muse, cards):
    def send_card(card, key):
        cards.append((key, card))
        return f"om_c{len(cards)}"
    def send_photos(text, album, n, rid):            # the photo message: not in said; reads back n images
        muse.photos = [*getattr(muse, "photos", []), (rid, album, n)]
        return "succeeded", {"reply": f"RECEIVED: {n}", "reply_status": "done", "photos_seen": n}, "ok"
    cp = getattr(muse, "cp", None) or FG.memory_checkpointer()      # one in-memory checkpointer per test (production uses the NAS PG)
    muse.cp = cp
    return P.Deps(chat=muse.chat, peek=lambda s, r: {}, now=lambda: NOW, send_card=send_card, send_photos=send_photos,
                  push_photos=lambda it: {"album": f"Gideon-{it['id']}", "files": ["01.jpg", "02.jpg"]},
                  checkpoints=lambda flow: contextlib.nullcontext(cp))


def test_muse_changes_go_back_to_chat_then_publish_without_second_review(store, tmp_path):
    # Muse's review wants a price change -> back to the chat with a new version (stating Muse's change, never auto-published); owner "发吧" -> published without another review; link + title / price / photo count match
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("发吧", mid="om_2")
    iid = one(store, "approved")["id"]
    muse = Muse([("succeeded", "VERDICT: CHANGES PRICE: 750 REASON: similar phones sell for 750", "done")])
    cards = []
    P.step(store, iid, pdeps(muse, cards))
    it = store.get(iid)
    assert it["status"] == "chatting" and it["draft"]["price_cad"] == 750 and it["draft"]["chat"]["version"] == 2
    assert len(muse.said) == 1 and "publish it" not in muse.said[0][1] and cards == []
    SELL.tick(env.ctx)
    assert "Muse 建议改" in env.previews[-1][1] and "C$750" in env.previews[-1][1]
    env.say("发吧", mid="om_3")
    muse.replies = [("succeeded", f"Done. LINK: {LINK} TITLE: {TITLE} PRICE: $750 PHOTOS: 2", "done")]
    P.step(store, iid, pdeps(muse, cards))
    it = store.get(iid)
    assert len(muse.said) == 2 and "VERDICT" not in muse.said[1][1]     # after pushing photos it publishes directly, no second review (the 2nd message is the publish)
    assert it["status"] == "listed" and it["draft"]["publish"]["mismatch"] == [] and "PHOTOS" in muse.said[-1][1]
    assert "750" in muse.said[-1][1] and LINK in str(cards[-1][1])
    assert muse.photos == [(f"idle-ph-{it['draft']['publish']['key']}-0", f"Gideon-{iid}", 2)]   # send 2 images first, then request publishing
    assert "use the 2 photo(s) I just sent in this chat" in muse.said[-1][1]


def test_muse_ok_publishes_frozen_version(store, tmp_path):
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("价格改 780", mid="om_2")
    env.say("发吧", mid="om_3")
    iid = one(store, "approved")["id"]
    muse = Muse([("succeeded", "VERDICT: OK", "done"),
                 ("succeeded", f"LINK: {LINK} TITLE: {TITLE} PRICE: 780 PHOTOS: 1", "done")])
    P.step(store, iid, pdeps(muse, []))
    got = store.get(iid)
    assert got["status"] == "listed" and "照片数不一致:上架 1 张 ≠ 定稿 2 张" in got["draft"]["publish"]["mismatch"]
    assert all("PRICE: 780 CAD" in t and TITLE in t for _, t in muse.said)     # both review and publish send the frozen v2


def test_tampered_after_consent_not_published(store, tmp_path):
    # Content changed after approval (fingerprint mismatch) -> not handed to Muse (queued for repair with the reason); removing the frozen_problem check -> fail
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("发吧", mid="om_2")
    it = one(store, "approved")
    store.pg.run(f"UPDATE gideon.idle_item SET draft = jsonb_set(draft, '{{price_cad}}', '1') WHERE id = '{it['id']}';")
    muse = Muse([])
    P.step(store, it["id"], pdeps(muse, []))
    got = store.get(it["id"])
    assert muse.said == [] and got["draft"]["publish"]["stage"] == "repair" and "对不上" in got["draft"]["publish"]["reason"]


def test_chat_photos_missing_locally_is_no_photos(store, tmp_path):
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("发吧", mid="om_2")
    it = one(store, "approved")
    for p in it["draft"]["chat"]["photos"]:
        Path(p).unlink()
    with pytest.raises(P.NoPhotos):
        P.push_photos(it, ctx=None)


def test_check_listing_photo_count():
    # Acceptance "photo count equals the last preview": wrong / missing count from Muse -> flagged as mismatch
    final = {"title": "Lamp", "price_cad": 20}
    assert P.check_listing(f"LINK: {LINK} TITLE: Lamp PRICE: 20 PHOTOS: 2", final, 2)[1] == []
    assert P.check_listing(f"LINK: {LINK} TITLE: Lamp PRICE: 20 PHOTOS: 1", final, 2)[1] == ["照片数不一致:上架 1 张 ≠ 定稿 2 张"]
    assert P.check_listing(f"LINK: {LINK} TITLE: Lamp PRICE: 20", final, 2)[1] == ["Muse 没回照片数,核对不了"]


@pytest.mark.parametrize("text,price", [("卖 800 加币", 800), ("$650", 650), ("C$1,200", 1200), ("卖800", 800), ("价格改成 780", 780),
                                        ("128GB 的手机卖掉", None), ("卖 800 加币 底价 700", 800), ("帮我卖 2 张椅子", None)])
def test_parse_price(text, price):
    # Prices only from CAD amounts stated in the words; taking spec numbers (128GB) / quantities ("2 张", 2 photos) as prices -> fail
    assert SELL.parse_price(text)[0] == price


# ---------- review fixes ----------

def test_add_photos_after_drop_does_not_collide(store, tmp_path):
    # After deleting photo 2 (file still present), adding a photo: the new file continues from the highest index in the directory; a name collision would block it
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs(n=2))
    env.say("去掉第 2 张", mid="om_2")
    out = env.say("再加上这张照片", mid="om_3", images=imgs("om_3", 1))
    photos = [Path(p).name for p in one(store)["draft"]["chat"]["photos"]]
    assert photos == ["01.jpg", "03.jpg"] and "加上了 1 张" in out


def test_drop_photo_is_code_not_model(store, tmp_path):
    # "去掉第 2 张" is deleted by code directly, never via the model (works even with no model)
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs(n=3))
    env.model.fail = True
    env.say("去掉第二张", mid="om_2")
    assert [Path(p).name for p in one(store)["draft"]["chat"]["photos"]] == ["01.jpg", "03.jpg"]
    assert SELL.drop_only("去掉第 2 张,标题写短点", 3) is None and SELL.drop_only("去掉第 4 张", 3) is None


def test_non_cad_with_photos_keeps_them_for_next_sentence(store, tmp_path):
    # Photos and text in one message with an RMB price: photos stay in the inbox, and one more message with a CAD price starts it (never say "photos kept" and then lose them)
    env = Env(store, tmp_path)
    assert "加币" in env.say("帮我卖掉 卖 5000 人民币", images=imgs())
    env.say("帮我卖掉 卖 800 加币", mid="om_2")
    assert len(one(store)["draft"]["chat"]["photos"]) == 2


def test_floor_only_change_sends_fresh_preview(store, tmp_path):
    # Floor-only change: no version bump (not in the listing), but a new preview message must be sent (the floor is in the idempotency key); reusing the old key would be deduplicated by Feishu
    keys = []
    env = Env(store, tmp_path)
    fs = type("F", (), {"upload_image": lambda self, b, n: "img", "send_post": lambda self, to, t, bl, key: (keys.append(key), {"message_id": f"m{len(keys)}"})[1]})()
    env.ctx.send_preview = SELL.preview_sender(fs)
    env.ctx.inbox.put("alex", [])
    env.say(SAID, images=imgs())
    env.say("底价 700", mid="om_2")
    it = one(store)
    assert float(it["floor_cad"]) == 700 and len(keys) == 2 and keys[0] != keys[1] and it["draft"]["chat"]["version"] == 1


@pytest.mark.parametrize("text", ["卖 $800 USD", "$800 美元", "卖 800 美金"])
def test_explicit_non_cad_never_read_as_cad(text):
    # "$800 USD" must never be taken as 800 CAD (explicit CAD first, then exclude non-CAD, bare `$` / "卖 N" (sell N) last)
    assert SELL.parse_price(text)[0] is None and "加币" in SELL.parse_price(text)[1]
    assert SELL.parse_price("C$800,原价 6000 人民币")[0] == 800


def test_same_message_never_registers_twice(store, tmp_path):
    # Same message redelivered / batch rerun: dedup by source message id, never register another item
    env = Env(store, tmp_path)
    env.say(SAID, mid="om_dup", images=imgs())
    out = env.say(SAID, mid="om_dup", images=imgs())
    assert "登记过" in out and len(store.list()) == 1


def test_model_price_from_photo_index_not_taken(store, tmp_path):
    # "删除第 2 张并简短描述" with the model returning price=2 -> never taken as a price
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs(n=3))
    env.model.revs = [{"title": TITLE, "description_en": "Short.", "price_cad": 2, "photos": [1, 3]}]
    env.say("删除第 2 张并简短描述", mid="om_2")
    assert one(store)["draft"]["price_cad"] == 800


def test_price_only_edit_needs_no_model(store, tmp_path):
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.model.fail = True
    out = env.say("价格改成 760", mid="om_2")
    assert one(store)["draft"]["price_cad"] == 760 and "v2" in out


def test_model_price_never_taken_even_if_number_in_comment(store, tmp_path):
    # "标题加 128GB,价格别改" with the model returning 128 -> never taken as a price (prices only from code extraction of the words)
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.model.revs = [{"title": TITLE + " 128GB", "description_en": DESC, "price_cad": 128}]
    env.say("标题加 128GB,价格别改", mid="om_2")
    assert one(store)["draft"]["price_cad"] == 800


def test_merged_rerun_with_new_last_id_not_registered_twice(store, tmp_path):
    # A new message arrives while writing copy -> old batch void, batch rerun, last id changed: dedup by any source id in the batch
    env = Env(store, tmp_path)
    SELL.handle(env.ctx, {"message_id": "om_a", "text": SAID, "images": imgs("om_a"), "merged_ids": ["om_a"]}, who={})
    out = SELL.handle(env.ctx, {"message_id": "om_b", "text": SAID, "images": imgs("om_a"), "merged_ids": ["om_a", "om_b"]}, who={})
    assert "登记过" in out and len(store.list()) == 1


def test_download_failure_then_redelivery_can_retry(store, tmp_path):
    # Photo download failed and withdrawn: redelivering the same message can start over, never blocked as already registered with photos cleared
    env = Env(store, tmp_path)
    good = env.ctx.fetch

    def boom(mid, key):
        raise OSError("net")
    env.ctx.fetch = boom
    assert env.say(SAID, mid="om_r", images=imgs()).startswith("⛔")
    env.ctx.fetch = good
    env.say(SAID, mid="om_r", images=imgs())
    assert one(store)["status"] == "chatting"


# ---------- review fixes (round 2) ----------

def test_crash_before_photos_written_can_retry(store, tmp_path):
    # Process died after registering but before photos were stored: redelivering the same message -> withdraw the empty record and start over, never blocked by dedup
    env = Env(store, tmp_path)
    store.add(name="代卖物品", status="chatting", draft={"chat": {"owner": "alex", "srcs": ["om_c"], "photos": [], "todo": ["compose"]}})
    env.say(SAID, mid="om_c", images=imgs("om_c"))
    rows = {r["status"]: r for r in store.list()}
    assert rows["chatting"]["draft"]["chat"]["photos"] and rows["withdrawn"]["draft"]["chat"]["download_failed"]


def test_duplicate_does_not_clear_inbox(store, tmp_path):
    # Redelivery hitting dedup: never clear photos sent later for another item
    env = Env(store, tmp_path)
    env.say(SAID, mid="om_d", images=imgs("om_d"))
    env.say("", mid="om_e", images=imgs("om_e", 1))
    env.say(SAID, mid="om_d")
    assert [x["mid"] for x in env.ctx.inbox.peek("alex")] == ["om_e"]


def test_merged_rerun_extra_words_become_edit(store, tmp_path):
    # "价格改 760" added while writing copy -> batch rerun: the registered item is revised per the new words, never dropping the addition
    env = Env(store, tmp_path)
    SELL.handle(env.ctx, {"message_id": "om_a", "text": SAID, "images": imgs("om_a"), "merged_ids": ["om_a"]}, who={})
    out = SELL.handle(env.ctx, {"message_id": "om_b", "text": f"(连发了 2 条)\n1. {SAID}\n2. 价格改 760", "parts": [SAID, "价格改 760"], "images": imgs("om_a"),
                                "merged_ids": ["om_a", "om_b"]}, who={})
    assert len(store.list()) == 1 and one(store)["draft"]["price_cad"] == 760 and "v2" in out


def test_add_photos_same_message_twice_added_once(store, tmp_path):
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("再加上这张照片", mid="om_3", images=imgs("om_3", 1))
    out = env.say("再加上这张照片", mid="om_3", images=imgs("om_3", 1))
    assert len(one(store)["draft"]["chat"]["photos"]) == 3 and "加过了" in out


def test_add_photo_reply_targets_that_item_when_two_sessions(store, tmp_path):
    env = Env(store, tmp_path)
    env.say(SAID, mid="om_1", images=imgs("om_1"))
    env.say("帮我把这个耳机卖掉 卖 100 加币", mid="om_5", images=imgs("om_5", 1))
    env.say("加上这张照片", mid="om_9", images=imgs("om_9", 1), parent="om_pv2")
    got = {r["draft"]["price_cad"]: len(r["draft"]["chat"]["photos"]) for r in store.list("chatting")}
    assert got == {800: 2, 100: 2}


@pytest.mark.parametrize("text", ["100 dollars USD", "卖 300 块人民币"])
def test_ambiguous_dollar_words_with_non_cad_refused(text):
    assert SELL.parse_price(text)[0] is None
    assert SELL.parse_price("卖 300 块")[0] == 300 and SELL.parse_price("100 dollars")[0] == 100


def test_duplicate_with_images_does_not_refill_inbox(store, tmp_path):
    # Redelivered selling message with images: never put the old images back into the inbox (later registrations would mix in the previous item's photos)
    env = Env(store, tmp_path)
    env.say(SAID, mid="om_d", images=imgs("om_d"))
    env.say(SAID, mid="om_d", images=imgs("om_d"))
    assert env.ctx.inbox.peek("alex") == []


def test_merged_rerun_edit_applied_once(store, tmp_path):
    # A batch rerun's additional revision happens once: redelivering the same batch -> the whole batch hits dedup, never revised again
    env = Env(store, tmp_path, Model(revs=[{"title": "Unlocked iPhone 13", "description_en": DESC}]))
    SELL.handle(env.ctx, {"message_id": "om_a", "text": SAID, "images": imgs("om_a"), "merged_ids": ["om_a"]}, who={})
    batch = {"message_id": "om_b", "text": f"(连发了 2 条)\n1. {SAID}\n2. 标题写短点", "parts": [SAID, "标题写短点"],
             "images": imgs("om_a"), "merged_ids": ["om_a", "om_b"]}
    SELL.handle(env.ctx, dict(batch), who={})
    n = len(env.model.tasks)
    out = SELL.handle(env.ctx, dict(batch), who={})
    assert len(env.model.tasks) == n and "登记过" in out


def test_original_photo_message_redelivered_as_add_is_ignored(store, tmp_path):
    # Photo messages used at registration arriving again as "加上这张": dedup by source, never add the same photo twice
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs("om_1"))
    out = env.say("加上这张照片", mid="om_1", images=imgs("om_1"))
    assert len(one(store)["draft"]["chat"]["photos"]) == 2 and "加过了" in out


def test_download_failure_keeps_photos_in_inbox(store, tmp_path):
    env = Env(store, tmp_path)

    def boom(mid, key):
        raise OSError("net")
    env.ctx.fetch = boom
    env.say(SAID, mid="om_f", images=imgs("om_f"))
    assert len(env.ctx.inbox.peek("alex")) == 2


# ---------- review fixes (round 3) ----------

def test_edit_redelivered_not_applied_twice(store, tmp_path):
    # "去掉第 2 张" redelivered before being marked read: dedup by message id, never delete another photo; removing the edit_mids check -> fail (1 photo left)
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs(n=3))
    env.say("去掉第 2 张", mid="om_2")
    out = env.say("去掉第 2 张", mid="om_2")
    assert len(one(store)["draft"]["chat"]["photos"]) == 2 and "处理过" in out


def test_reply_to_very_old_preview_still_known_as_old(store, tmp_path):
    # After 30+ versions, replying "发吧" to the v1 preview: still recognized as old and refused; truncating preview records to the last 30 -> fail (treated as unversioned, approving the latest)
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    for i in range(32):
        env.say(f"价格改 {700 + i}", mid=f"om_e{i}")
    out = env.say("发吧", mid="om_ok", parent="om_pv1")
    assert "v1" in out and one(store)["status"] == "chatting"


def test_add_photo_failure_keeps_inbox(store, tmp_path):
    # "加上这张" for an inbox image failed (download failed): the image stays in the inbox; taking before adding -> fail (photo source lost)
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("", mid="om_e", images=imgs("om_e", 1))

    def boom(mid, key):
        raise OSError("net")
    env.ctx.fetch = boom
    assert env.say("加上这张照片", mid="om_6").startswith("⛔")
    assert [x["mid"] for x in env.ctx.inbox.peek("alex")] == ["om_e"]
    out = env.say("加上这张照片", mid="om_7", images=imgs("om_7", 1))     # photos and text in one message also failed: images go to the inbox
    assert out.startswith("⛔") and "om_7" in {x["mid"] for x in env.ctx.inbox.peek("alex")}


def test_merged_rerun_edit_failure_can_retry(store, tmp_path):
    # A batch rerun's additional comment fails to revise: message id not recorded, redelivery can redo; recording the source before revising -> fail (comment lost forever)
    env = Env(store, tmp_path)
    SELL.handle(env.ctx, {"message_id": "om_a", "text": SAID, "images": imgs("om_a"), "merged_ids": ["om_a"]}, who={})
    batch = {"message_id": "om_b", "text": f"(连发了 2 条)\n1. {SAID}\n2. 标题写短点", "parts": [SAID, "标题写短点"],
             "images": imgs("om_a"), "merged_ids": ["om_a", "om_b"]}
    env.model.fail = True
    assert SELL.handle(env.ctx, dict(batch), who={}).startswith("⛔")
    env.model.fail = False
    env.model.revs = [{"title": "iPhone 13 128GB", "description_en": DESC}]
    out = SELL.handle(env.ctx, dict(batch), who={})
    assert one(store)["draft"]["title"] == "iPhone 13 128GB" and "v2" in out


def test_merged_rerun_new_images_added(store, tmp_path):
    # Another image sent while writing copy -> batch rerun hits the registered item: the new image is added to it; looking only at new words -> fail (the extra photo is lost)
    env = Env(store, tmp_path)
    SELL.handle(env.ctx, {"message_id": "om_a", "text": SAID, "images": imgs("om_a"), "merged_ids": ["om_a"]}, who={})
    batch = {"message_id": "om_b", "text": f"(连发了 2 条)\n1. {SAID}\n2. ", "parts": [SAID, ""],
             "images": [*imgs("om_a"), *imgs("om_b", 1)], "merged_ids": ["om_a", "om_b"]}
    SELL.handle(env.ctx, dict(batch), who={})
    assert len(one(store)["draft"]["chat"]["photos"]) == 3
    SELL.handle(env.ctx, dict(batch), who={})                            # same batch redelivered: never add again
    assert len(one(store)["draft"]["chat"]["photos"]) == 3


def test_add_photo_from_inbox_redelivered_is_noop(store, tmp_path):
    # "加上这张照片" (image in inbox) added, then redelivered: recognized as handled by message id, never sent to the model as a revision; adding photos without recording edit_mids -> fail
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("", mid="om_e", images=imgs("om_e", 1))
    env.say("加上这张照片", mid="om_6")
    n = len(env.model.tasks)
    out = env.say("加上这张照片", mid="om_6")
    assert "处理过" in out and len(env.model.tasks) == n and len(one(store)["draft"]["chat"]["photos"]) == 3


# ---------- review fixes (round 4) ----------

def test_reply_to_approved_items_preview_not_routed_to_other(store, tmp_path):
    # A finalized, B being finalized: replying "发吧" to A's old preview -> say A is no longer being finalized, never fall back to approving B; searching previews only in chatting -> fail
    env = Env(store, tmp_path)
    env.say(SAID, mid="om_1", images=imgs("om_1"))
    env.say("发吧", mid="om_2")
    env.say("帮我把这个耳机卖掉 卖 100 加币", mid="om_5", images=imgs("om_5", 1))
    out = env.say("发吧", mid="om_6", parent="om_pv1")
    assert "不在定稿" in out and one(store, "chatting")["draft"]["price_cad"] == 100


def test_tick_skips_item_whose_photos_still_downloading(store, tmp_path):
    # Just registered, photos not yet stored: the scheduled job never races to write copy / bump versions with empty photos (start's DB write would conflict); removing the skip -> fail (model called)
    env = Env(store, tmp_path)
    store.add(name="代卖物品", status="chatting", draft={"chat": {"owner": "alex", "srcs": ["om_c"], "photos": [], "todo": ["compose"]}})
    assert SELL.tick(env.ctx) == {} and env.model.tasks == []


@pytest.mark.parametrize("text,price", [("价格降到780", 780), ("改780", 780), ("改成 760 吧", 760), ("降到 700", 700)])
def test_price_verbs_without_price_word(store, tmp_path, text, price):
    # "降到780" / "改780": code recognizes the price and changes it without the model; not recognized -> fail (the model doesn't handle prices, the old price stays)
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    n = len(env.model.tasks)
    env.say(text, mid="om_2")
    assert one(store)["draft"]["price_cad"] == price and len(env.model.tasks) == n


@pytest.mark.parametrize("text", ["不要改成780", "不要改成 780", "别改价", "价格别改成780刀", "别降到 780", "不用改到 $780", "价格不要改 780",
                                  "不要改成 780 或 800 加币,保持原价", "别改成780、800",
                                  "不要把价格从800改成780加币", "别从 800 降到 780"])
def test_negated_price_not_taken(store, tmp_path, text):
    # "不要改成 780" must never be taken as a price change to 780; NEG_PRICE_RE carving out negated spans removed -> fail (price becomes 780 / changed without the model)
    assert SELL.parse_price(text)[0] is None
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.model.revs = [{"title": TITLE, "description_en": DESC, "price_cad": 780}]
    env.say(text, mid="om_2")
    assert one(store)["draft"]["price_cad"] == 800


@pytest.mark.parametrize("text,price", [("改成780", 780), ("不要改成780,改成800", 800), ("别降到700,降到750", 750)])
def test_negation_only_drops_the_negated_price(text, price):
    # Negation carves out only its own span: "改成780" still recognized; "不要改成780,改成800" takes the later 800; carving the whole sentence -> fail
    assert SELL.parse_price(text)[0] == price


@pytest.mark.parametrize("text", ["标题改成 2023 款", "改成 13 Pro", "改第2张", "改成 128GB", "去掉第 2 张"])
def test_price_verbs_do_not_take_spec_numbers(text):
    assert SELL.parse_price(text)[0] is None


def test_merged_rerun_without_photos_still_edits(store, tmp_path):
    # Photos go to the inbox first and are taken at registration; an addition while writing copy -> batch rerun has no images: still dedups and revises, never replying "send photos" and dropping the addition
    env = Env(store, tmp_path)
    env.say("", mid="om_p", images=imgs("om_p"))
    SELL.handle(env.ctx, {"message_id": "om_a", "text": SAID, "images": [], "merged_ids": ["om_a"]}, who={})
    out = SELL.handle(env.ctx, {"message_id": "om_b", "text": f"(连发了 2 条)\n1. {SAID}\n2. 价格改 760", "parts": [SAID, "价格改 760"],
                                "images": [], "merged_ids": ["om_a", "om_b"]}, who={})
    assert len(store.list()) == 1 and one(store)["draft"]["price_cad"] == 760 and "v2" in out


def test_muse_unclear_review_not_counted_as_reviewed(store, tmp_path):
    # Incomplete / unattributable Muse replies: back to the chat but never recorded as reviewed; on re-approval -> reviewed again; always muse_reviewed=True -> fail (published without review)
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("发吧", mid="om_2")
    iid = one(store, "approved")["id"]
    muse = Muse([("succeeded", "VERDICT: CHANGES PRICE: 750", "partial")])
    P.step(store, iid, pdeps(muse, []))
    it = store.get(iid)
    assert it["status"] == "chatting" and not it["draft"]["chat"]["muse_reviewed"]
    SELL.tick(env.ctx)
    env.say("发吧", mid="om_3")
    muse.replies = [("succeeded", "VERDICT: OK", "done"), ("succeeded", f"LINK: {LINK} TITLE: {TITLE} PRICE: 800 PHOTOS: 2", "done")]
    P.step(store, iid, pdeps(muse, []))
    assert len(muse.said) >= 2 and "VERDICT" in muse.said[1][1]          # after the 2nd approval it reviews first, not publishing directly


# ---------- review fixes (round 5) ----------

@pytest.mark.parametrize("text", ["标题改成2行", "描述改成 3 句", "改成两段", "第一段改 2 处"])
def test_price_verbs_do_not_take_count_words(text):
    # "标题改成2行" (make the title 2 lines) must never be taken as price C$2; removing counter words like "行 / 句 / 处" (lines / sentences / places) from the exclusion list -> fail
    assert SELL.parse_price(text)[0] is None


def test_merged_rerun_new_photo_failure_goes_to_inbox(store, tmp_path):
    # New images from a batch rerun failed to download: they go to the inbox ("加上这几张" adds them later), never lost by skipping the inbox because of the dedup marker
    env = Env(store, tmp_path)
    SELL.handle(env.ctx, {"message_id": "om_a", "text": SAID, "images": imgs("om_a"), "merged_ids": ["om_a"]}, who={})

    def boom(mid, key):
        raise OSError("net")
    env.ctx.fetch = boom
    batch = {"message_id": "om_b", "text": f"(连发了 2 条)\n1. {SAID}\n2. ", "parts": [SAID, ""],
             "images": [*imgs("om_a"), *imgs("om_b", 1)], "merged_ids": ["om_a", "om_b"]}
    assert SELL.handle(env.ctx, dict(batch), who={}).startswith("⛔")
    assert [x["mid"] for x in env.ctx.inbox.peek("alex")] == ["om_b"]


# ---------- preview read-back (Feishu splits URLs in the body into a elements) ----------

KARROT = "https://www.karrotmarket.com/ca/buy-sell/bcet6s5qqv96/"
IKEA = "https://www.ikea.com/ca/en/cat/naevlinge-series-45239/"
LAMP_BASIS = (f"联网对照建议：同款样本不足。Karrot 类似款二手挂牌 C$10（{KARROT}），IKEA 加拿大类似新品 C$19.99（{IKEA}）。"
              "C$15 可作为想早点卖出的试价，也是你后来提过的价格。")


def _feishu_line(kind, val):
    """One line of a Feishu post read-back (shape of a real read-back): URLs in the body are split into
    {tag: a, href: url, text: url}, with surrounding text as separate text elements; images one img per line with width and height."""
    import re

    if kind == "img":
        return [{"tag": "img", "image_key": val, "width": 3024, "height": 4032}]
    out, at = [], 0
    for m in re.finditer(r"https?://[!-~]+", val):
        if m.start() > at:
            out.append({"tag": "text", "text": val[at:m.start()], "style": []})
        out.append({"tag": "a", "href": m.group(), "text": m.group(), "style": []})
        at = m.end()
    if at < len(val):
        out.append({"tag": "text", "text": val[at:], "style": []})
    return out


class ReadbackFeishu:
    """Fake Feishu: the same uuid key returns the original message (Feishu dedup); every image upload gets a new key; read-back splits URLs like the real thing. drop_image = images lost on delivery."""

    def __init__(self):
        self.sent, self.by_key, self.drop_image, self.uploads = [], {}, False, 0

    def upload_image(self, data, name):
        self.uploads += 1
        return f"img_{self.uploads}_{name}"

    def send_post(self, receiver, title, blocks, *, key):
        if key in self.by_key:
            return {"message_id": self.by_key[key]}
        mid = self.by_key[key] = f"om_rb{len(self.sent) + 1}"
        self.sent.append({"mid": mid, "title": title, "key": key,
                          "blocks": [b for b in blocks if not (self.drop_image and b[0] == "img")]})
        return {"message_id": mid}

    def get_message_raw(self, mid):
        import json

        m = next(x for x in self.sent if x["mid"] == mid)
        rows = [_feishu_line(kind, val) for kind, val in m["blocks"]]
        return {"message_id": mid, "msg_type": "post", "deleted": False, "updated": True, "thread_id": "omt_x",
                "body": {"content": json.dumps({"title": m["title"], "content": rows, "content_v2": rows},
                                               ensure_ascii=False)}}


def _publish(env, path, parent, mid):
    """The owner replies "发吧" to a preview: handle = degraded classification without a model; model = the model chose idle_publish (the bot's model_turn)."""
    if path == "handle":
        return env.say("发吧", mid=mid, parent=parent)
    rows = env.ctx.store.list("chatting")
    snap = {"id": rows[0]["id"], "rev": rows[0]["rev"]} if rows else None
    ev = {"message_id": mid, "text": "发吧", "sender": "ou_alex", "images": [], "parent_id": parent, "root_id": parent}
    return SELL.model_turn(env.ctx, ev, ("idle_publish",), snap, cancelled=lambda: False)


def _lamp_with_links(store, tmp_path, fs):
    env = Env(store, tmp_path)
    env.say(LAMP_REQUEST, images=imgs())
    env.ctx.send_preview = env.ctx.send_verified_preview = SELL.preview_sender(fs, verify=True)
    env.ctx.research = lambda _: (15, LAMP_BASIS)
    return env


@pytest.mark.parametrize("path", ["handle", "model"])
def test_preview_with_links_reads_back_and_publishes(store, tmp_path, path):
    # Acceptance: the preview body contains research links and the Feishu read-back splits URLs into [text, a, text, a, text] -> still read back; the owner replying "发吧" to it
    # finalizes normally, never answering "old preview". Comparing element by element with text only / dropping a elements / not rejoining per line -> fail
    fs = ReadbackFeishu()
    env = _lamp_with_links(store, tmp_path, fs)
    assert SELL.tick(env.ctx) == {one(store)["id"]: "shown"}
    mid = fs.sent[-1]["mid"]
    row = __import__("json").loads(fs.get_message_raw(mid)["body"]["content"])["content"]
    assert [e["tag"] for e in row[0]] == ["text", "a", "text", "a", "text"]      # real split shape
    it = one(store)
    assert it["draft"]["chat"]["previews"][-1] == {"v": it["draft"]["chat"]["version"], "mid": mid, "verified": True}
    out = _publish(env, path, mid, "om_go")
    assert "旧预览" not in out and "没读回" not in out
    assert one(store, "approved")["draft"]["chat"]["approved"]["version"] == it["draft"]["chat"]["version"]


@pytest.mark.parametrize("path", ["handle", "model"])
def test_unread_latest_preview_says_so_and_resends(store, tmp_path, path):
    # Read-back really failed (delivered copy missing images): the owner replying "发吧" -> say "preview not read back, resending" and resend with a new send key (never deduplicated back to the original),
    # never "old preview", never finalize; finalize only on "发吧" to the read-back resend; replying to the original again just points to the latest, never another send.
    # -2 falling into the "old preview" branch / no resend / resend reusing the original key / resending although read back -> fail
    fs = ReadbackFeishu()
    env = _lamp_with_links(store, tmp_path, fs)
    fs.drop_image = True
    SELL.tick(env.ctx)
    bad = fs.sent[-1]["mid"]
    it = one(store)
    assert it["draft"]["chat"]["previews"][-1]["verified"] is False and not SELL._shown(it)
    fs.drop_image = False
    out = _publish(env, path, bad, "om_go1")
    assert "预览没读回" in out and "重发" in out and "旧预览" not in out
    assert store.list("approved") == [] and len(fs.sent) == 2 and fs.sent[1]["key"] != fs.sent[0]["key"]
    it = one(store)
    assert SELL._shown(it) and it["draft"]["chat"]["shown"]["mid"] == fs.sent[1]["mid"]
    out = _publish(env, path, bad, "om_go2")
    assert "没读回" in out and "最新" in out and len(fs.sent) == 2 and store.list("approved") == []
    _publish(env, path, fs.sent[1]["mid"], "om_go3")
    assert one(store, "approved")["draft"]["chat"]["approved"]["version"] == it["draft"]["chat"]["version"]


@pytest.mark.parametrize("path", ["handle", "model"])
def test_unread_old_version_preview_is_still_old(store, tmp_path, path):
    # The unread one is an old version (a newer read-back version exists): say honestly it's old, never resend, never finalize. Treating all unread as "current version unread" and resending -> fail
    fs = ReadbackFeishu()
    env = _lamp_with_links(store, tmp_path, fs)
    fs.drop_image = True
    SELL.tick(env.ctx)
    old = fs.sent[-1]["mid"]
    fs.drop_image = False
    env.say("价格改 18", mid="om_edit", parent=old)
    it = one(store)
    assert SELL._shown(it) and it["draft"]["chat"]["shown"]["mid"] != old
    sent = len(fs.sent)
    out = _publish(env, path, old, "om_go")
    assert "旧预览" in out or f"v{it['draft']['chat']['version']}" in out
    assert "没读回" not in out and len(fs.sent) == sent and store.list("approved") == []


@pytest.mark.parametrize(("a", "ok"), [
    ({"tag": "a", "href": KARROT, "text": KARROT}, True),                       # real read-back: href = text
    ({"tag": "a", "href": "https://www.ikea.com/ca/", "text": "www.ikea.com/ca/"}, True),   # Feishu added a protocol prefix
    ({"tag": "a", "href": "https://evil.example/x", "text": KARROT}, False),    # displays one, points to another
    ({"tag": "a", "href": "http://" + KARROT, "text": KARROT}, False),           # already has a protocol and is wrapped again = a different address
    ({"tag": "a", "text": KARROT}, False),                                       # no href
    ({"tag": "at", "user_id": "ou_x", "text": KARROT}, False),                  # another element
])
def test_readback_link_must_point_at_shown_url(a, ok):
    # Read-back only rejoins auto-detected links: missing href / pointing elsewhere / other elements in the text line -> unequal (never a successful read-back); an added protocol prefix still matches.
    # Comparing a by text without href, or joining unknown elements as text -> fail
    shown = a["text"]
    content = {"content": [[{"tag": "text", "text": "参考("}, a, {"tag": "text", "text": ")"}]]}
    assert (SELL.readback_blocks(content) == [("text", f"参考({shown})")]) is ok


def test_unread_preview_add_photo_keeps_images(store, tmp_path):
    # Replying to an unread current preview with images to add: say not read back and resend; attached photos go to the inbox (never dropped) and can be added later with "加上". The -2 branch returning early and dropping images -> fail
    fs = ReadbackFeishu()
    env = _lamp_with_links(store, tmp_path, fs)
    fs.drop_image = True
    SELL.tick(env.ctx)
    bad = fs.sent[-1]["mid"]
    fs.drop_image = False
    it = one(store)
    pics = imgs("om_more", 1)
    ev = {"message_id": "om_add", "text": "加上这张", "sender": "ou_alex", "images": pics, "parent_id": bad, "root_id": bad}
    out = SELL.model_turn(env.ctx, ev, ("idle_add",), {"id": it["id"], "rev": it["rev"]}, cancelled=lambda: False)
    assert "预览没读回" in out and "存着" in out and len(fs.sent) == 2
    assert [(x["mid"], x["key"]) for x in env.ctx.inbox.peek("alex")] == [(x["mid"], x["key"]) for x in pics]
    assert len(one(store)["draft"]["chat"]["photos"]) == 2


def test_unread_preview_resend_after_pickup_change_says_updated(store, tmp_path, monkeypatch):
    # Pickup config changed before resending (send refreshes the pickup line and bumps the version): the reply must say it was updated to the new version, never "content unchanged". Removing the version comparison -> fail
    fs = ReadbackFeishu()
    env = _lamp_with_links(store, tmp_path, fs)
    fs.drop_image = True
    SELL.tick(env.ctx)
    bad, v = fs.sent[-1]["mid"], one(store)["draft"]["chat"]["version"]
    fs.drop_image = False
    monkeypatch.setattr(SELL.S, "public_pickup", lambda: "Harbor Centre Mall, Example City")
    out = env.say("发吧", mid="om_go", parent=bad)
    nv = one(store)["draft"]["chat"]["version"]
    assert nv == v + 1 and f"更新成 v{nv}" in out and "内容没变" not in out and "Harbor Centre" in fs.sent[-1]["blocks"][0][1]


@pytest.mark.parametrize("path", ["handle", "model"])
def test_unread_preview_same_event_redelivered_resends_once(store, tmp_path, path):
    # The resend was also unread, and after the reply failed Feishu redelivers the same "发吧": the send key follows the owner's message id, so Feishu dedups to the same message, never an extra send.
    # Send key back to the number of sends / without the message id -> fail
    fs = ReadbackFeishu()
    env = _lamp_with_links(store, tmp_path, fs)
    fs.drop_image = True
    SELL.tick(env.ctx)
    bad = fs.sent[-1]["mid"]
    assert "也没读回" in _publish(env, path, bad, "om_go1") and len(fs.sent) == 2
    _publish(env, path, bad, "om_go1")
    assert len(fs.sent) == 2 and store.list("approved") == []


def test_unread_preview_publish_with_photo_says_unread(store, tmp_path):
    # Replying "发吧" to the unread current version with images: still say not read back and resend, images to the inbox; never just reply "this also has new photos" without mentioning read-back or resending.
    # Moving the -2 check back after the image check -> fail
    fs = ReadbackFeishu()
    env = _lamp_with_links(store, tmp_path, fs)
    fs.drop_image = True
    SELL.tick(env.ctx)
    bad = fs.sent[-1]["mid"]
    fs.drop_image = False
    it = one(store)
    pics = imgs("om_pic", 1)
    ev = {"message_id": "om_go", "text": "发吧", "sender": "ou_alex", "images": pics, "parent_id": bad, "root_id": bad}
    out = SELL.model_turn(env.ctx, ev, ("idle_publish",), {"id": it["id"], "rev": it["rev"]}, cancelled=lambda: False)
    assert "预览没读回" in out and "存着" in out and len(fs.sent) == 2 and store.list("approved") == []
    assert [x["mid"] for x in env.ctx.inbox.peek("alex")] == ["om_pic"]


# ---------- in a preview thread "底价10块" is a selling action recognized by code ----------

@pytest.mark.parametrize(("text", "floor"), [("底价10块", True), ("底价改成 10", True), ("底价 C$10", True),
                                             ("把底价设为10加币", True), ("底价10块可以吗？", False), ("底价不要10", False),
                                             ("底价10，标题改短", False), ("底价 10 人民币", False), ("10块", False),
                                             ("底价改成 C$10", True), ("底价-10块", False), ("“底价10块”", False),
                                             ("底价1，20块", False), ("底价 -C$10", False), ("底价 10.50", True)])
def test_floor_only_recognises_bare_floor_statements(text, floor):
    # Fails if: the criterion is loosened to questions / negations / extra requests -> mistaken as floor-only, skipping model revision; "底价10块" not recognized -> fail
    assert SELL.floor_only(text) is floor


@pytest.mark.parametrize(("text", "action"), [("底价10块", "idle_edit"), ("改价 12", "idle_edit"), ("价格改成12加币", "idle_edit"),
                                              ("去掉第 2 张", "idle_drop"), ("标题改短点", None), ("15", None),
                                              ("改价 12 吗", None), ("不要改成 12", None), ("价格改成1，200加币", None),
                                              ("“删掉第2张”", None), ("他说「去掉第 2 张」", None), ("改价 -12", None),
                                              ("改价 10.50", "idle_edit")])
def test_code_action_only_for_unambiguous_edits(text, action):
    # The fallback only accepts revisions code can parse; bare numbers / questions / negations / copy requests turned into selling actions -> fail
    assert SELL.code_action(text, 3) == action


def test_parse_floor_reads_thousands_separator():
    # "底价 1,200" truncated to 1 -> wrong floor -> fail
    assert SELL.parse_floor("底价 1,200") == 1200 and SELL.parse_floor("底价 C$1，200 加币") == 1200
    assert SELL.parse_floor("底价 700，卖 800") == 700


@pytest.mark.parametrize(("text", "floor", "price"), [
    ("底价：\nC$725", 725, None),            # newline after colon: floor not recognized -> 725 taken as public list price -> fail
    ("底价不变，标价改20块", None, 20),       # number taken across a comma: 20 taken as the floor, this price change lost -> fail
    ("底价改成 C$10", 10, None),             # window too narrow: C$10 taken as public list price -> fail
])
def test_floor_and_price_parse_never_swap(text, floor, price):
    assert SELL.parse_floor(text) == floor and SELL.parse_price(text)[0] == price


def test_revise_prompt_hides_floor_amount():
    # "底价改成 C$10，标题改短" goes through model revision: the floor amount entering a prompt that may degrade to cloud -> fail
    from gideon.agents.runner import AgentResult

    seen = []

    def runner(task):
        seen.append(task.prompt)
        return AgentResult(ok=True, data={"title": "Lamp", "description_en": "A lamp."})

    d = {"title": "White Clip-On Lamp", "description_en": "A white lamp.", "price_cad": 15, "category": "Home Goods",
         "condition": "Used - Good", "images": ["1.jpg"], "chat": {"photos": ["/p/1.jpg"], "overrides": []}}
    SELL.revise({"draft": d}, "底价改成 C$10，标题改短", runner=runner)
    assert seen and "C$10" not in seen[0] and "底价改成 C$[数额已隐藏]" in seen[0]


def test_floor_only_edit_writes_floor_without_model_or_new_version(store, tmp_path):
    # "底价10块": code writes floor_cad=10 directly and reports the read-back value; never calls model revision, never bumps the listing version, never puts the floor in the listing;
    # going through revise (reporting "not changed" without a model) or a reply without the read-back value -> fail
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.model.fail = True
    out = env.say("底价10块", mid="om_2", parent="om_pv1")
    it = one(store)
    assert float(it["floor_cad"]) == 10 and it["draft"]["chat"]["version"] == 1
    assert "C$10" in out and "不进广告" in out and "v1" in out
    assert "C$10" not in it["draft"].get("description_en", "") and it["draft"]["price_cad"] == 800


@pytest.mark.parametrize(("said", "floor"), [("底价改成 C$10", 10), ("底价 10.123", 10.12)])
def test_floor_edit_never_lands_in_public_price(store, tmp_path, said, floor):
    # "底价改成 C$10": with a 4-char FLOOR_RE window the floor isn't recognized and C$10 is written into the listing as the public price -> fail;
    # the DB stores two decimals; reading back 10.12 vs 10.123 falsely reporting "not written" -> fail
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    out = env.say(said, mid="om_2", parent="om_pv1")
    it = one(store)
    assert it["draft"]["price_cad"] == 800 and float(it["floor_cad"]) == floor and "没写进去" not in out


# ---------- unrelated DM messages during finalization aren't captured as revision feedback ----------

class LampModel(Model):
    """compose names the item "夹式灯座" (clip-on lamp holder); otherwise same as Model."""

    def __call__(self, task):
        res = super().__call__(task)
        if task.name == "idle-sell-compose":
            res = AgentResult(ok=True, data={**res.data, "name_zh": "夹式灯座"})
        return res


#: Reconstructed from quotes of two real messages (a deals question about a credit-card travel credit on a forum,
#: e.g. "美卡101星球上 Amex 商白 $200 航空报销绑了西南、怎么反真钱")
LUMAO_ORIGINAL = "帮我去撸毛的美卡101星球上找一下 Amex商白 200的报销 航空报销绑了西南 怎么反真钱"


@pytest.mark.parametrize("text", [
    LUMAO_ORIGINAL,
    "美卡101星球上 Amex 商白 $200 航空报销绑了西南、怎么反真钱?",                    # deals: contains $200 (a number next to a price)
    "帮我看看学校12月22号到1月2号放假那周还要不要交作业",                            # school: number + "交 / 要"
    "日历上周六3点那个游泳课改到4点,再加一个提醒",                                   # calendar: number + "改 / 加"
    "帮我换个思路想想这周末带孩子去哪里玩比较好,预算200左右",                          # long sentence without topic words: "换" + number
])
def test_unrelated_top_level_message_is_not_an_edit(store, tmp_path, text):
    # With an item being finalized, messages neither replying to a preview nor about this item -> handle returns None for the normal Elsa flow, never a revision (no revision model call, no new preview,
    # no "this comment wasn't applied" reply). Removing the addressed gate in handle / dropping topic words from OFFTOPIC_RE / putting bare \d back into EDIT_RE -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    it = one(store)
    assert it["name"] == "夹式灯座"
    n_tasks = len(env.model.tasks)
    assert env.say(text, mid="om_2") is None
    after = one(store)
    assert after["rev"] == it["rev"] and len(env.previews) == 1
    assert len(env.model.tasks) == n_tasks                    # revision model not called
    assert "om_2" not in SELL._done(after["draft"]["chat"])


@pytest.mark.parametrize("text", [
    "那个灯座帮我写得再短一点吧,另外再写上能夹在桌边用",                              # long sentence, only the name fragment "灯座"
    "这件帮我写得再短一点吧,另外再写上能夹在桌边用",                                # long sentence, only the pointer "这件"
])
def test_long_top_level_edit_naming_the_item_still_edits(store, tmp_path, text):
    # Long sentences clearly addressing this item still revise with a new preview; removing addressed's name-fragment / pointer criteria -> None here -> fail
    env = Env(store, tmp_path, LampModel(revs=[{"title": "Clip-on Desk Lamp", "description_en": DESC + " Clamps to a desk."}]))
    env.say(SAID, images=imgs())
    out = env.say(text, mid="om_2")
    assert out and "v2" in out and len(env.previews) == 2 and one(store)["draft"]["title"] == "Clip-on Desk Lamp"


def test_short_top_level_comment_without_change_falls_through_but_reply_is_told(store, tmp_path):
    # Short messages not replying to a preview with no extractable change -> None, fall through (never "this comment wasn't applied"); the same sentence as a preview reply still says not applied.
    # Removing _edit's replied check -> the first says "not applied" -> fail; forcing replied False -> the second returns None -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    assert env.say("图片看着有点暗", mid="om_2") is None
    assert "还没落实" in env.say("图片看着有点暗", mid="om_3", parent="om_pv1")
    assert len(env.previews) == 1


@pytest.mark.parametrize("text,kind", [("美卡101星球", "other"), ("今天101路公交几点", "other"), ("780加币", "edit"),
                                       ("$780", "edit"), ("改价 780", "edit"), ("卖 25 块", "edit")])
def test_edit_digits_must_be_price_adjacent(text, kind):
    # EDIT_RE numbers only next to price / currency words; bare \d back -> "美卡101星球" classified as edit -> fail; removing the currency-adjacent branch -> "780加币" not recognized -> fail
    assert SELL.classify(text) == kind


@pytest.mark.parametrize("text,want", [
    (LUMAO_ORIGINAL, False), ("帮我看看学校下周放几天假", False), ("这周日历上有什么安排", False),
    ("帮我换个思路想想这周末带孩子去哪里玩比较好", False), ("明天几点放学?", False),
    ("发吧", True), ("改价 780 然后发吧", True), ("先别发", True), ("灯座不卖了", True), ("idle-xyz 标题改短", True),
    ("那个灯座的价格你觉得定多少合适呢?", True), ("夹式灯座", True), ("底价10块", True),
])
def test_addressed(text, want):
    # Criteria table: id / name fragment / field name / short message -> about this item; other topics / long sentences / long questions -> not. Changing ADDRESSED_MAX / removing criteria -> fail
    rows = [{"id": "idle-xyz", "name": "夹式灯座"}]
    assert SELL.addressed(text, rows) is want


def test_top_level_cancel_must_name_the_item(store, tmp_path):
    # "车位不卖了" is short but doesn't name this item -> never withdraw the clip-on lamp being finalized (withdrawn can't come back);
    # whole-sentence "不卖了" / "灯座不卖了" still withdraw. Removing the naming check in the cancel branch -> the first withdraws the lamp -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    assert env.say("车位不卖了", mid="om_2") is None and one(store)["status"] == "chatting"
    assert "不卖了" in env.say("灯座不卖了", mid="om_3") and store.list("withdrawn")


def test_bare_cancel_phrase_still_withdraws(store, tmp_path):
    # With one item being finalized, a whole-sentence "不卖了" still withdraws; removing the CANCEL_RE.fullmatch check -> None -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    assert "已撤下" in env.say("不卖了", mid="om_2") and store.list("withdrawn")


def test_merged_batch_drops_unrelated_parts(store, tmp_path):
    # Batched "学校报名费 C$200" + "改价 30 块" -> only the latter changes the price to C$30, never writing C$200 as the list price.
    # Removing the batch filter -> the whole batch parsed together, price taken as 200 -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    out = env.say("1. 学校报名费 C$200\n2. 改价 30 块", mid="om_3", parts=["学校报名费 C$200", "改价 30 块"])
    assert out and one(store)["draft"]["price_cad"] == 30


def test_top_level_photos_with_unrelated_text_go_to_inbox(store, tmp_path):
    # Unreplied "学校作业要加一张照片" + image -> image to the inbox, normal flow, never added to the lamp;
    # "加上这几张" still adds. Removing the addressed check in the image branch -> the school photo is added to the lamp -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    assert env.say("学校作业要加一张照片", mid="om_2", images=imgs("om_2", 1)) is None
    assert len(one(store)["draft"]["chat"]["photos"]) == 2 and env.ctx.inbox.peek("alex")
    env.ctx.inbox.take("alex")
    assert "加上了 1 张" in env.say("加上这几张", mid="om_3", images=imgs("om_3", 1))


def test_pointer_beats_offtopic_word(store, tmp_path):
    # "这件的标题改成适合学校用" clearly refers to this item -> revises as usual, never let through because of "学校".
    # Moving _POINTER_RE back after topic words -> None -> fail
    env = Env(store, tmp_path, LampModel(revs=[{"title": "Clip Lamp for School Desk", "description_en": DESC}]))
    env.say(SAID, images=imgs())
    out = env.say("这件的标题改成适合学校用", mid="om_2")
    assert out and one(store)["draft"]["title"] == "Clip Lamp for School Desk"


@pytest.mark.parametrize("text", ["卖 800", "我觉得 780", "20?"])
def test_price_parser_prices_are_edits(text):
    # With bare \\d removed, prices the existing parser recognizes still count as revisions; removing classify's parse_price fallback -> other -> fail
    assert SELL.classify(text) == "edit"


def test_name_bits_skip_offtopic_words():
    # "学校" in an item named "学校书包" must not be a name fragment (else every school message would address it); removing the _name_bits filter -> fail
    rows = [{"id": "idle-b", "name": "学校书包"}]
    assert not SELL.addressed("帮我看看学校12月22号到1月2号放假那周还要不要交作业", rows)
    assert SELL.addressed("那个书包帮我写得再短一点吧,另外再写上可以装电脑", rows)


def test_top_level_cancel_with_generic_word_needs_this_item(store, tmp_path):
    # "车位不卖了,帮我撤掉车位广告" only has the generic "广告" -> never withdraw the lamp being finalized; cancellation needs id / name / "this one".
    # Removing strict from the cancel check -> the lamp is withdrawn -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    assert env.say("车位不卖了,帮我撤掉车位广告", mid="om_2") is None and one(store)["status"] == "chatting"
    assert "已撤下" in env.say("这件不卖了", mid="om_3")


def test_merged_photo_batch_with_unrelated_part_adds_nothing(store, tmp_path):
    # Batched "这件加上这张照片" + "学校作业照片" with images -> nothing added for the batch (photos to the inbox), never adding the school photo to the listing.
    # Image branch judged by the whole batch text again -> added -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    env.say("1. 这件加上这张照片\n2. 学校作业照片", mid="om_3", images=imgs("om_3", 2),
            parts=["这件加上这张照片", "学校作业照片"])
    assert len(one(store)["draft"]["chat"]["photos"]) == 2 and len(env.ctx.inbox.peek("alex")) == 2


def test_merged_batch_keeps_followup_without_topic_word(store, tmp_path):
    # "改价 780" + "刚才那个数字是美元,记得换算后再改": the latter has no topic words -> stays in the batch and is parsed together;
    # USD stated -> price unchanged (never written as C$780). Changing the batch filter to drop everything not naming the item -> written as 780 -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    env.say("1. 改价 780\n2. 刚才那个数字是美元,记得换算后再改", mid="om_3",
            parts=["改价 780", "刚才那个数字是美元,记得换算后再改"])
    assert one(store)["draft"]["price_cad"] == 800


def test_merged_batch_names_skipped_unrelated_part(store, tmp_path):
    # "明天学校几点放学" + "改价 30 块" -> the price change happens, and the reply says the school message wasn't handled and should be resent (never silently swallowed).
    # Removing the "not handled" note from the reply -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    out = env.say("1. 明天学校几点放学\n2. 改价 30 块", mid="om_3", parts=["明天学校几点放学", "改价 30 块"])
    assert one(store)["draft"]["price_cad"] == 30 and "「明天学校几点放学」" in out and "没处理" in out


def test_field_edit_with_topic_word_still_edits(store, tmp_path):
    # "标题里加一句适合学校和办公室使用" edits the title (field name + edit verb), never let through because of "学校";
    # asking "学校通知的标题是什么" still doesn't count. Removing the _FIELD_EDIT_RE check -> None -> fail
    env = Env(store, tmp_path, LampModel(revs=[{"title": "Clip Lamp - School & Office", "description_en": DESC}]))
    env.say(SAID, images=imgs())
    out = env.say("标题里加一句适合学校和办公室使用", mid="om_2")
    assert out and one(store)["draft"]["title"] == "Clip Lamp - School & Office"
    assert not SELL.addressed("学校通知的标题是什么", [{"id": "idle-x", "name": "夹式灯座"}])


@pytest.mark.parametrize("text", ["卖 0", "卖 800 美元"])
def test_invalid_price_is_still_an_edit(store, tmp_path, text):
    # "卖 0" / "卖 800 美元" parse with an error reason -> still a revision, replying with a price hint (never falling through unhandled).
    # classify back to looking only at the parsed value -> None -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    out = env.say(text, mid="om_2")
    assert out and "没改价格" in out and one(store)["draft"]["price_cad"] == 800


def test_named_edit_without_change_is_told(store, tmp_path):
    # Unreplied but naming this item, "这件的标题改一下" with no change -> say clearly it wasn't applied (never silently let through).
    # _edit's replied without _names_it -> None -> fail
    env = Env(store, tmp_path, LampModel())
    env.say(SAID, images=imgs())
    out = env.say("这件的标题改一下", mid="om_2")
    assert out and "还没落实" in out


def test_inbox_take_keeps_photos_that_arrived_after_the_peek(tmp_path):
    # Red if: photos that arrived after the inbox was peeked (while the images were being used) are cleared too (the queue lets other threads run in parallel)
    box = SELL.Inbox(tmp_path / "inbox.json", now=lambda: 1000.0)
    box.put("alex", [{"mid": "m1", "key": "a"}])
    seen = box.peek("alex")
    box.put("alex", [{"mid": "m2", "key": "b"}])
    assert [x["mid"] for x in box.take("alex", seen)] == ["m1"]
    assert [x["mid"] for x in box.peek("alex")] == ["m2"]
    assert [x["mid"] for x in box.take("alex")] == ["m2"] and box.peek("alex") == []


# ---------- follow-up fixes: unread preview, replayed floor price, asked / quoted cancel ----------

def _say_model(env, actions, text, mid, parent="", **ev):
    rows = env.ctx.store.list("chatting")
    snap = {"id": rows[0]["id"], "rev": rows[0]["rev"]} if rows else None
    ev = {"message_id": mid, "text": text, "sender": "ou_alex", "images": [], "parent_id": parent, "root_id": parent, **ev}
    return SELL.model_turn(env.ctx, ev, actions, snap, cancelled=lambda: False)


def test_opinion_on_unread_preview_is_reported_as_not_applied(store, tmp_path):
    # Red if: an opinion on the unread current version only gets "I will resend", so it looks applied; a bare "发吧" must not carry that sentence
    fs = ReadbackFeishu()
    env = _lamp_with_links(store, tmp_path, fs)
    fs.drop_image = True
    SELL.tick(env.ctx)
    bad = fs.sent[-1]["mid"]
    fs.drop_image = False
    before = one(store)["draft"]["price_cad"]
    out = _say_model(env, ("idle_edit",), "价格改 18", "om_e1", parent=bad)
    assert "这条意见还没执行" in out and "新预览" in out and one(store)["draft"]["price_cad"] == before
    assert "还没执行" not in _say_model(env, ("idle_publish",), "发吧", "om_go", parent=bad)


@pytest.mark.parametrize("path", ["handle", "model"])
@pytest.mark.parametrize("text", ["底价10块", "标题改短一点，底价10块"])
def test_replayed_floor_never_overwrites(store, tmp_path, path, text):
    # Red if: an old "底价10块" redelivered after a restart overwrites the floor 20 set later
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("底价20块", mid="om_new", parent="om_pv1")
    if path == "handle":
        ev = {"message_id": "om_old", "text": text, "images": [], "parent_id": "om_pv1", "root_id": "om_pv1",
              "replayed": True}
        out = SELL.handle(env.ctx, ev, who={"open_id": "ou_alex"})
    else:
        out = _say_model(env, ("idle_edit",), text, "om_old", parent="om_pv1", replayed=True)
    assert float(one(store)["floor_cad"]) == 20 and "重放" in out and "底价" in out


def test_floor_only_reply_to_unread_preview_needs_readback_to_publish(store, tmp_path):
    # Red if: a floor-only reply to the unread current version makes the next unread preview count as verified and publishable with "发吧".
    # Uses the real preview_sender(verify=True): the default send of real_ctx must read back
    fs = ReadbackFeishu()
    env = _lamp_with_links(store, tmp_path, fs)
    fs.drop_image = True
    SELL.tick(env.ctx)
    bad = fs.sent[-1]["mid"]
    out = _say_model(env, ("idle_edit",), "底价10块", "om_f", parent=bad)
    it = one(store)
    assert float(it["floor_cad"]) == 10 and not SELL._shown(it), out
    assert all(not p["verified"] for p in it["draft"]["chat"]["previews"])
    ctx = SELL.real_ctx(store, fs)
    with pytest.raises(SELL.PreviewUnverified):
        ctx.send_preview(it)


@pytest.mark.parametrize("text", ["不卖了？", "“不卖了”", "不卖了?"])
def test_asked_or_quoted_cancel_never_withdraws(store, tmp_path, text):
    # Red if: normalization drops the question mark, so a question withdraws the draft (model picking cancel / degraded path)
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    for out in (_say_model(env, ("idle_cancel",), text, "om_c1", parent="om_pv1"),
                env.say(text, mid="om_c2", parent="om_pv1"), env.say(text, mid="om_c3")):
        assert "请明确说" in out and one(store)["status"] == "chatting"
    assert "已撤下" in env.say("不卖了", mid="om_c4")


@pytest.mark.parametrize("second", ["“发吧”", "可以发吗？"])
def test_merged_consent_with_quote_only_asks(store, tmp_path, second):
    # Red if: a degraded batch "发吧" + "“发吧”" is turned into a revision and the model changes a draft nobody asked to change
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    calls, before = len(env.model.tasks), one(store)["draft"]
    out = env.say(second, mid="om_2", parent="om_pv1", parts=["发吧", second])
    assert "确认一下" in out and len(env.model.tasks) == calls
    assert one(store)["status"] == "chatting" and one(store)["draft"] == before


def test_replayed_batch_rerun_never_overwrites_floor(store, tmp_path):
    # Red if: a replayed batch (registration words + an old "底价10块") hits the existing item via _rerun and, without the replay mark, overwrites the later floor
    env = Env(store, tmp_path)
    env.say(SAID, images=imgs())
    env.say("底价20块", mid="om_new", parent="om_pv1")
    ev = {"message_id": "om_old", "text": "底价10块", "images": [], "parts": [SAID, "帮我卖 底价10块"],
          "merged_ids": ["om_x", "om_old"], "replayed": True}
    ev["text"] = "帮我卖掉 底价10块"
    ev["parts"] = [SAID, "帮我卖掉 底价10块"]
    SELL.handle(env.ctx, ev, who={"open_id": "ou_alex"})
    assert float(one(store)["floor_cad"]) == 20


# ---------- copy blocked / not written ----------

class CopyModel(Model):
    """compose returns the descriptions in descs one by one (then stays on the last); None = no model is available."""

    def __init__(self, *descs):
        super().__init__()
        self.descs = list(descs)

    def __call__(self, task):
        if task.name != "idle-sell-compose":
            return super().__call__(task)
        self.tasks.append(task)
        desc = self.descs.pop(0) if len(self.descs) > 1 else self.descs[0]
        if desc is None:
            return AgentResult(ok=False)
        return AgentResult(ok=True, data={"name_zh": "洗头椅", "title": TITLE, "description_en": desc,
                                          "category": "Other", "condition": "Used - Good"})


AT_HOME = "Great for washing your kid's hair at home."


def told_env(store, tmp_path, *descs):
    env = Env(store, tmp_path, model=CopyModel(*descs))
    env.told = []

    def tell(it, text):
        env.told.append(text)
        return f"om_stuck{len(env.told)}"
    env.ctx.tell = tell
    return env


def composes(env):
    return [t for t in env.model.tasks if t.name == "idle-sell-compose"]


def test_blocked_copy_is_rewritten_with_the_reason(store, tmp_path):
    # Red if: the first version (with "at home") is blocked by the privacy gate and is not rewritten with the reason in the same round
    env = told_env(store, tmp_path, AT_HOME, DESC)
    env.say(SAID, images=imgs())
    first, second = composes(env)
    assert "上一版被代码校验拦下" not in first.prompt
    assert "「at home」(在家类)" in second.prompt
    assert len(env.previews) == 1 and "at home" not in env.previews[0][1] and env.told == []
    assert "compose_fail" not in one(store)["draft"]["chat"]


def test_blocked_feedback_never_repeats_private_values():
    # Red if: the rewrite instructions echo a phone number / person name value (they are sent to a cloud model)
    with pytest.raises(SELL.CopyRejected) as e:
        SELL.compose("卖椅子", [], runner=CopyModel("Call 604-555-1234 and ask Mia."), family_names=("Mia",))
    assert "604" not in e.value.hint and "Mia" not in e.value.hint
    assert "电话类内容" in e.value.hint and "家人名类内容" in e.value.hint


def test_always_blocked_copy_tells_alex_once_and_stops(store, tmp_path):
    # Red if: after 3 blocks in a row Alex is not told where it is stuck, or the scheduled job keeps calling the model / repeating itself
    env = told_env(store, tmp_path, AT_HOME)
    out = env.say(SAID, images=imgs())
    assert "单独发你了" in out and "自动重写" not in out
    assert len(composes(env)) == 3 and env.previews == []
    assert len(env.told) == 1 and "3 次" in env.told[0] and "at home" in env.told[0] and "不自动重试" in env.told[0]
    iid = one(store)["id"]
    assert SELL.tick(env.ctx) == {iid: "stuck:compose"}
    SELL.tick(env.ctx)
    assert len(composes(env)) == 3 and len(env.told) == 1


def test_reply_to_stuck_note_rewrites_with_his_words(store, tmp_path):
    # Red if: a reply to the "stuck" note saying how to write it does not rewrite and preview at once (the item is identified even with two being finalized)
    env = told_env(store, tmp_path, AT_HOME)
    env.say(SAID, images=imgs())
    iid = one(store)["id"]
    store.add(name="另一件", status="chatting", draft={"chat": {"owner": "alex", "photos": [], "todo": ["compose"]}})
    env.model.descs = [DESC]
    out = env.say("就说适合小孩洗头", mid="om_2", parent="om_stuck1")
    assert "文案写好了" in out and len(env.previews) == 1
    assert "补充:就说适合小孩洗头" in composes(env)[-1].prompt
    assert "compose_fail" not in store.get(iid)["draft"]["chat"]


def test_price_said_while_copy_pending_is_kept_and_floor_never_reaches_model(store, tmp_path):
    # Red if: a price / floor change while copy is pending is lost, or the floor amount enters the copy prompt
    env = told_env(store, tmp_path, AT_HOME)
    env.say(SAID + ",底价 650", images=imgs())
    assert "650" not in composes(env)[0].prompt
    env.model.descs = [DESC]
    out = env.say("价格改 780,底价改成 660", mid="om_2")
    it = one(store)
    assert "价格记下了" in out and "底价记下了" in out
    assert it["draft"]["price_cad"] == 780 and float(it["floor_cad"]) == 660
    assert all("650" not in t.prompt and "660" not in t.prompt for t in composes(env))


def test_model_unavailable_tells_after_three_rounds_and_keeps_retrying(store, tmp_path):
    # No model available: say so once after 3 rounds, keep retrying, preview once it works. Red if: said in round 1 / never / stops after saying it
    env = told_env(store, tmp_path, None)
    env.say(SAID, images=imgs())
    SELL.tick(env.ctx)
    assert env.told == []
    SELL.tick(env.ctx)
    SELL.tick(env.ctx)
    assert len(env.told) == 1 and "接着自动重试" in env.told[0] and len(composes(env)) == 4
    env.model.descs = [DESC]
    SELL.tick(env.ctx)
    assert len(env.previews) == 1


def test_stopping_after_a_retrying_note_is_said_again(store, tmp_path):
    # Said "will keep retrying" first, later stopped by a block -> stopping must be said again. Red if: it stops silently
    env = told_env(store, tmp_path, None)
    env.say(SAID, images=imgs())
    SELL.tick(env.ctx)
    SELL.tick(env.ctx)
    env.model.descs = [AT_HOME]
    SELL.tick(env.ctx)
    SELL.tick(env.ctx)
    assert len(env.told) == 2 and "不自动重试" in env.told[1]


def test_stuck_note_not_sent_is_retried(store, tmp_path):
    # A note that failed to send does not count as said: resend next round, never rewrite
    env = told_env(store, tmp_path, AT_HOME)
    real = env.ctx.tell

    def boom(it, text):
        raise RuntimeError("feishu down")
    env.ctx.tell = boom
    env.say(SAID, images=imgs())
    env.ctx.tell = real
    SELL.tick(env.ctx)
    assert len(env.told) == 1 and len(composes(env)) == 3


def test_new_photo_unparks_stuck_copy(store, tmp_path):
    env = told_env(store, tmp_path, AT_HOME)
    env.say(SAID, images=imgs())
    env.model.descs = [DESC]
    env.say("加上这张照片", mid="om_3", images=imgs("om_3", 1), parent="om_stuck1")
    SELL.tick(env.ctx)
    assert len(env.previews) == 1


def test_teller_key_distinguishes_episodes():
    # resending the same stuck episode = same key (Feishu dedups); the stop note and the retry note use different keys
    class FS:
        def __init__(self):
            self.keys = []

        def send_text(self, to, text, *, key):
            self.keys.append(key)
            return {"message_id": "om_t"}
    fs = FS()
    tell = SELL.teller(fs)
    it = {"id": "idle-x", "draft": {"chat": {"open_id": "ou_1", "compose_fail": {"at": "t1", "parked": False}}}}
    assert tell(it, "a") == "om_t"
    tell(it, "a")
    it["draft"]["chat"]["compose_fail"]["parked"] = True
    tell(it, "b")
    assert fs.keys[0] == fs.keys[1] != fs.keys[2]


def test_private_values_in_hints_never_reach_model():
    # phone / email / family names in added words: never into a copy prompt that may degrade to cloud
    model = CopyModel(DESC)
    SELL.compose("卖椅子;补充:联系 604-555-1234 a@b.com 找 Mia", [], runner=model, family_names=("Mia",))
    prompt = model.tasks[0].prompt
    assert "604-555" not in prompt and "a@b.com" not in prompt and "Mia" not in prompt and "卖椅子" in prompt


def test_missing_keys_are_rewritten_not_called_unavailable():
    # the last tier returned JSON with missing keys: counts as badly written (rewrite / stop at the limit), not "model unavailable"
    from gideon.agents.base import Attempt
    with pytest.raises(SELL.CopyRejected):
        SELL.compose("卖椅子", [], runner=lambda _: AgentResult(ok=False, attempts=[Attempt("qwen", "invalid_output", "")]))


def test_old_stuck_note_still_points_at_its_item(store, tmp_path):
    # after unparking, replying to the old "stuck" note still means that item, never another one being finalized
    env = told_env(store, tmp_path, AT_HOME)
    env.say(SAID, images=imgs())
    iid = one(store)["id"]
    env.model.descs = [DESC]
    env.say("重写", mid="om_2", parent="om_stuck1")
    other = store.add(name="另一件", status="chatting",
                      draft={"chat": {"owner": "alex", "photos": [], "todo": ["compose"]}})
    target, _, _ = SELL.turn_target(store, {"parent_id": "om_stuck1"})
    assert target["id"] == iid != other["id"]


def test_rewrite_word_is_recognised_by_code():
    assert SELL.code_action("重写", 4) == "idle_edit" and SELL.code_action("重写 一下", 4) == "idle_edit"
    assert SELL.code_action("要重写吗?", 4) is None


def test_delete_photo_while_stuck_unparks(store, tmp_path):
    # delete a photo while there is no copy: code deletes it directly and unparks the rewrite
    env = told_env(store, tmp_path, AT_HOME)
    env.say(SAID, images=imgs())
    env.model.descs = [DESC]
    env.say("删掉第 2 张", mid="om_2", parent="om_stuck1")
    it = one(store)
    assert len(it["draft"]["chat"]["photos"]) == 1 and "compose_fail" not in it["draft"]["chat"]
    SELL.tick(env.ctx)
    assert len(env.previews) == 1


def test_research_and_pickup_said_while_stuck_are_not_lost(store, tmp_path):
    # "查行情" goes into the research todo; "取货改到…" is written into the draft by code
    env = told_env(store, tmp_path, AT_HOME)
    env.say(SAID, images=imgs())
    env.model.descs = [DESC]
    env.say("查一下二手行情,取货改到 123 Main Street,标题也改一下", mid="om_2", parent="om_stuck1")
    it = one(store)
    assert "123 Main Street" in it["draft"]["pickup_en"] and "price" in it["draft"]["chat"]["todo"]
    assert all("123 Main" not in t.prompt for t in composes(env))


def test_start_reply_carries_reason_when_note_not_sent(store, tmp_path):
    # DM not sent: never say it was sent separately; the reason goes straight into the reply
    env = told_env(store, tmp_path, AT_HOME)

    def boom(it, text):
        raise RuntimeError("feishu down")
    env.ctx.tell = boom
    out = env.say(SAID, images=imgs())
    assert "单独发你了" not in out and "at home" in out


def test_fullwidth_email_in_hints_never_reaches_model():
    model = CopyModel(DESC)
    SELL.compose("卖椅子;补充:alice＠example．com", [], runner=model)
    assert "alice" not in model.tasks[0].prompt


def test_invalid_output_from_an_earlier_tier_still_counts():
    # an earlier tier wrote missing keys, a later one was unavailable: still rewrite as badly written
    from gideon.agents.base import Attempt
    res = AgentResult(ok=False, attempts=[Attempt("qwen", "invalid_output", ""), Attempt("codex", "unavailable", "")])
    with pytest.raises(SELL.CopyRejected):
        SELL.compose("卖椅子", [], runner=lambda _: res)


def test_delete_mixed_with_other_words_while_stuck_is_not_half_applied(store, tmp_path):
    # photo deletion mixed with other requests: never preview with the photo to delete; process nothing
    env = told_env(store, tmp_path, AT_HOME)
    env.say(SAID, images=imgs())
    env.model.descs = [DESC]
    out = env.say("删掉第 2 张,标题改成儿童洗头椅", mid="om_2", parent="om_stuck1")
    assert "单独说" in out and env.previews == [] and len(composes(env)) == 3
    assert "om_2" not in one(store)["draft"]["chat"].get("edit_mids", [])


def test_old_stuck_note_is_stale_after_a_newer_version(store, tmp_path):
    # replying to an old stuck note after a new version (photos may be reordered): treated as the old version
    env = told_env(store, tmp_path, AT_HOME)
    env.say(SAID, images=imgs())
    env.model.descs = [DESC]
    env.say("重写", mid="om_2", parent="om_stuck1")
    env.say("价格改 780", mid="om_3", parent="om_pv1")
    target, _, linked = SELL.turn_target(store, {"parent_id": "om_stuck1"})
    assert linked == 1 and target["draft"]["chat"]["version"] == 2
