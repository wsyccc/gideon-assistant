# -*- coding: utf-8 -*-
"""Whether resale with photos takes the right path (shampoo chair replay): what the system bot gets in a direct chat goes to Elsa resale; in an Elsa direct chat the model picking "dialogue"
still opens a listing; on turns with photos / a resale sentence the dialogue model does not get the old registration idle.register. Fake store / Feishu / model, ⛔ no network."""
from __future__ import annotations

import importlib
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from feishu_bot import sellhandover as SH
from gideon.agents.runner import AgentResult
from gideon.idle import sell as SELL

_tb = importlib.import_module("feishu_bot.test_bot")
_ts = importlib.import_module("feishu_bot.test_sysbot")
FakeFs, FakeEx, FakeLlm, call = _tb.FakeFs, _tb.FakeEx, _tb.FakeLlm, _tb.call
reg = _tb.reg
sys_reg = _ts.reg

#: the text of om_x100b000000000000000000000000ab5a: 4 photos + this paragraph
CHAIR = ("我要在 marketplace 上帮我卖掉这个给孩子洗头用的椅子 这个就像理发店的那种椅子一样 洗头不会把脸弄湿 "
         "很新没有用过几次 卖 40 加币 可以吧 可折叠 头枕处可以伸缩")
MID = "om_x100b000000000000000000000000ab5a"
JPG = b"\xff\xd8\xff\xe0" + b"x" * 100


class MemStore:
    def __init__(self):
        self.rows = {}

    def list(self, status=""):
        return [deepcopy(r) for r in self.rows.values() if not status or r["status"] == status]

    def get(self, item_id):
        return deepcopy(self.rows.get(item_id))

    def add(self, *, name, notes="", floor_cad=None, status="registered", draft=None):
        i = f"idle-{len(self.rows) + 1}"
        self.rows[i] = {"id": i, "name": name, "status": status, "rev": 1, "draft": draft or {}, "notes": notes,
                        "floor_cad": floor_cad, "folder": "", "condition": ""}
        return deepcopy(self.rows[i])

    def transition(self, item_id, to, *, expect="", expect_rev=None, **fields):
        row = self.rows[item_id]
        assert expect_rev in (None, row["rev"])
        row.update(fields, status=to, rev=row["rev"] + 1)
        return deepcopy(row)


def compose(task):
    return AgentResult(ok=True, data={"name_zh": "儿童洗头椅", "title": "Kids Foldable Shampoo Chair",
                                      "description_en": "A salon-style shampoo chair for kids, barely used.",
                                      "category": "Other", "condition": "Used - Like New"})


class SysFs(FakeFs):
    def __init__(self, fail=False):
        super().__init__()
        self.fetched, self.fail = [], fail

    def message_resource(self, mid, key, kind="image"):
        self.fetched.append((mid, key))
        if self.fail:
            raise RuntimeError("down")
        return JPG


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Fake resale environment: records which Feishu client sends the preview; the Elsa app always fails to fetch images from the system bot chat."""
    w = type("W", (), {})()
    w.store, w.previews, w.tmp = MemStore(), [], tmp_path
    w.elsa = object()                                   # the Elsa app's client (only used to compare identity)

    def no_elsa_fetch(mid, key):
        raise AssertionError("the Elsa app cannot fetch images from the system bot chat")

    def make(store, fs):
        def send(it):
            w.previews.append((fs, it["draft"]["chat"]["open_id"], SELL.preview_text(it)))
            return f"om_pv{len(w.previews)}"
        return SELL.Ctx(store=store, fetch=no_elsa_fetch if fs is w.elsa else fs.message_resource, send_preview=send,
                        inbox=SELL.Inbox(tmp_path / "elsa_inbox.json"), photo_root=tmp_path / "photos", runner=compose)

    monkeypatch.setattr(B, "SELL_CTX", make)
    monkeypatch.setattr(SH, "ELSA_FS", lambda: w.elsa)
    return w


def chair_post(text=CHAIR, **kw):
    images = [{"mid": MID, "key": f"img_{i}"} for i in range(4)]
    return {"message_id": MID, "chat_type": "p2p", "msg_type": "post", "text": text, "images": images,
            "sender": "ou_sys_alex", "union_id": _ts.UNION, "thread_id": "omt_000000000000d3ee", "root_id": "",
            "parent_id": "", **kw}


def no_model(task):
    raise AssertionError("the model should not be asked")


def says_dialogue(task):
    return AgentResult(ok=True, data={"actions": ["dialogue"]})


class ToolLlm(FakeLlm):
    def __init__(self, *turns):
        super().__init__(*turns)
        self.tools = []

    def chat(self, msgs, tools, **kw):
        self.tools.append({t["function"]["name"] for t in tools})
        return super().chat(msgs, tools, **kw)


def run_system(w, sys_reg, ev, *, fs=None, llm=None, ex=None):
    fs, ex = fs or SysFs(), ex or FakeEx(sys_reg)
    state = w.tmp / "system"
    state.mkdir(exist_ok=True)
    tag = B.handle_event(ev, fs=fs, reg=sys_reg, executor=ex, llm_factory=lambda: llm or FakeLlm(), state=state,
                         bot_id="system", shared=w.tmp, idle_store=w.store)
    return tag, fs, ex


def pending(w):
    return str(B._load(w.tmp / "system" / "pending.json", {}))


def test_system_bot_chair_goes_to_elsa_sell(world, sys_reg, monkeypatch):
    # Bug: the system bot branch always carries not system → model dialogue → idle.register confirm card (selling price 40 taken as original price). Drop the sell_handover node → red
    monkeypatch.setattr(B, "TURN_RUNNER", no_model, raising=False)
    tag, fs, ex = run_system(world, sys_reg, chair_post())
    assert tag == "sell-handover" and ex.calls == []
    [row] = world.store.list("chatting")
    assert row["draft"]["price_cad"] == 40 and len(row["draft"]["chat"]["photos"]) == 4
    assert [k for _, k in fs.fetched] == ["img_0", "img_1", "img_2", "img_3"]          # images fetched through the system app
    [(via, open_id, text)] = world.previews
    assert via is world.elsa and open_id == "" and "C$40" in text      # preview sent via Elsa; ⛔ do not record the system app's open_id
    [(mid, reply)] = fs.replies
    assert mid == MID and row["id"] in reply and "Elsa 私聊" in reply and "在上面" not in reply
    assert "idle.register" not in pending(world)


def test_system_bot_redelivery_does_not_register_twice(world):
    # redelivery / rerun of the same message: ⛔ no second listing
    SH.run(chair_post(), SysFs(), world.store)
    again = SH.run(chair_post(), SysFs(), world.store)
    assert len(world.store.list()) == 1 and "已经登记过" in again and len(world.previews) == 1


@pytest.mark.parametrize("said", ["帮我卖掉这个,定多少钱合适", "帮我卖掉这个 卖 40 美元", "想卖这个,帮我代卖吗"])
def test_system_bot_unclear_sell_gets_fixed_reply(world, sys_reg, monkeypatch, said):
    # unsure / price not in CAD: a fixed reply asking to send it to Elsa, ⛔ no listing, ⛔ not handed to the model
    monkeypatch.setattr(B, "TURN_RUNNER", no_model, raising=False)
    tag, fs, ex = run_system(world, sys_reg, chair_post(said))
    assert tag == "sell-handover" and world.store.list() == [] and ex.calls == []
    assert "Elsa 私聊" in fs.replies[0][1] and "没登记" in fs.replies[0][1]


def test_system_bot_download_failure_says_so(world, sys_reg, monkeypatch):
    # image download fails: say honestly it was not opened and ask to send to Elsa; ⛔ do not say it was handed to Elsa
    monkeypatch.setattr(B, "TURN_RUNNER", no_model, raising=False)
    tag, fs, _ = run_system(world, sys_reg, chair_post(), fs=SysFs(fail=True))
    reply = fs.replies[0][1]
    assert tag == "sell-handover" and world.store.list("chatting") == [] and world.previews == []
    assert reply.startswith("⛔") and "没下载下来" in reply and "Elsa 私聊" in reply and "交给 Elsa" not in reply


def test_system_bot_store_down_says_so(world, sys_reg, monkeypatch):
    # item store unreachable: say honestly it was not opened, ⛔ not handed to the dialogue model
    monkeypatch.setattr(B, "TURN_RUNNER", no_model, raising=False)
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: (_ for _ in ()).throw(RuntimeError("pg down")))
    tag, fs, _ = run_system(world, sys_reg, chair_post())
    assert tag == "sell-handover" and "没开成" in fs.replies[0][1] and world.store.list() == []


@pytest.mark.parametrize("said", ["代卖的预览不对,帮我修一下", "这个应用上架了吗", "看下这张截图里的设备是什么"])
def test_system_bot_other_picture_talk_not_taken_and_no_legacy_register(world, sys_reg, monkeypatch, said):
    # reporting a resale bug / asking something else: ⛔ no listing; the dialogue model does not get idle.register either (forced calls refused, ⛔ no confirm card)
    monkeypatch.setattr(B, "TURN_RUNNER", says_dialogue, raising=False)
    llm = ToolLlm(call("idle__register", {"name": "洗头椅", "price": "40"}), *[{"content": "这张图我看不了。"}] * 4)
    tag, _, ex = run_system(world, sys_reg, chair_post(said), llm=llm)
    assert tag != "sell-handover" and world.store.list() == []
    assert llm.tools and not any("idle__register" in t for t in llm.tools)
    assert not any(c[0] == "idle.register" for c in ex.calls) and "idle.register" not in pending(world)


def run_elsa(w, reg, ev, *, llm=None):
    fs, ex = SysFs(), FakeEx(reg)
    tag = B.handle_event(ev, fs=fs, reg=reg, executor=ex, llm_factory=lambda: llm or FakeLlm(), state=w.tmp, idle_store=w.store)
    return tag, fs, ex


def elsa_post(text=CHAIR, **kw):
    return {**chair_post(text), "sender": _tb.ALEX, "union_id": "", "thread_id": "", **kw}


@pytest.mark.parametrize("said", [CHAIR, "这是儿童洗头椅,想卖 40 刀"])
@pytest.mark.parametrize("picked", [["dialogue"], ["clarify"], ["idle_inbox", "dialogue"]])
def test_elsa_sell_post_starts_even_if_model_picks_dialogue(world, reg, monkeypatch, said, picked):
    # Bug: the model picks dialogue → images only reach the inbox → the dialogue model calls idle.register. Drop the resale re-route in idle_fallback → red
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": picked}), raising=False)
    tag, _, ex = run_elsa(world, reg, elsa_post(said))
    assert tag == "idle-sell" and ex.calls == []
    [row] = world.store.list("chatting")
    assert row["draft"]["price_cad"] == 40 and len(row["draft"]["chat"]["photos"]) == 4 and world.previews


@pytest.mark.parametrize("said", ["帮我卖掉这把洗头椅 卖 40 加币", "这把洗头椅想卖 40 刀"])
def test_elsa_photos_first_then_sentence_starts(world, reg, monkeypatch, said):
    # photos arrive first (into the inbox), words later, the model picks dialogue again: still open a listing. Drop inbox_photos → red
    monkeypatch.setattr(B, "TURN_RUNNER", says_dialogue, raising=False)
    SELL.Inbox(world.tmp / "elsa_inbox.json").put("alex", [{"mid": "om_p", "key": "k1"}])
    tag, _, _ = run_elsa(world, reg, _tb.ev(said, thread_id="", root_id=""))
    assert tag == "idle-sell" and len(world.store.list("chatting")) == 1


@pytest.mark.parametrize("said", ["帮我代卖这个坏了一个角的椅子 卖 5 加币", "帮我卖掉,修复过一次,卖 5 加币",
                                  "帮我代卖这台咖啡机，偶尔会报错，卖 20 加币"])
def test_defect_wording_is_still_a_listing(said):
    # describing the item's flaws ⛔ is not reporting a resale bug
    assert SELL.is_new_listing(said)


def test_elsa_model_down_want_to_sell_still_starts(world, reg, monkeypatch):
    # model unavailable, keyword path: "want to sell for N" with a photo opens a listing too
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=False), raising=False)
    tag, _, _ = run_elsa(world, reg, elsa_post("这是儿童洗头椅,想卖 40 刀"))
    assert tag == "idle-sell" and len(world.store.list("chatting")) == 1


@pytest.mark.parametrize("ev", [
    elsa_post("我想卖 30 刀", root_id="om_pv", parent_id="om_pv"),     # replying to something else: a price change, ⛔ code must not force a new one
    elsa_post("这张是我们店里要卖 3 块的吗"),
    elsa_post("代卖的预览不对,修一下"),
    elsa_post("不想卖 40 了"),
])
def test_elsa_fallback_leaves_non_new_listing_alone(ev):
    assert B.idle_fallback(ev, ("dialogue",), None, {}, None, None) == ("dialogue",)


@pytest.mark.parametrize("said", ["帮我卖掉那把洗头椅", "这是洗头椅,想卖 40 刀"])
def test_text_sell_sentence_has_no_legacy_register(world, reg, monkeypatch, said):
    # resale in words only (no photo): idle.register is neither in the tool list nor in "all capabilities", and a forced call does not run
    monkeypatch.setattr(B, "TURN_RUNNER", says_dialogue, raising=False)
    llm = ToolLlm(call("gideon_list_all_capabilities", {}), call("idle__register", {"name": "洗头椅"}),
                  *[{"content": "发张照片给我。"}] * 4)
    _, _, ex = run_elsa(world, reg, _tb.ev(said, thread_id="", root_id=""), llm=llm)
    assert len(llm.tools) >= 3 and not any("idle__register" in t for t in llm.tools)
    listing = next(m["content"] for m in llm.seen[1] if m.get("role") == "tool")
    assert "idle.list" in listing and "idle.register" not in listing
    assert not any(c[0] == "idle.register" for c in ex.calls)


def test_replay_cli_is_dry_run_by_default(world, sys_reg, capsys):
    # the rerun command is read-only by default: ⛔ no listing / message
    content = ('{"title":"","content":[[{"tag":"img","image_key":"img_0"}],'
               '[{"tag":"text","text":"帮我卖掉 卖 40 加币"}]]}')
    raw = {"message_id": MID, "msg_type": "post", "thread_id": "omt_x",
           "sender": {"sender_type": "user", "id": _ts.UNION}, "body": {"content": content}}
    fs, asked = SysFs(), []
    fs.get_message_raw = lambda mid, **kw: asked.append(kw) or raw
    assert SH.main([MID], fs=fs, idle_store=world.store, reg=sys_reg) == 0
    assert world.store.list() == [] and fs.replies == [] and "1 images" in capsys.readouterr().out
    assert asked == [{"user_id_type": "union_id"}]          # the system bot identifies people by union_id
    assert SH.main([MID, "--real"], fs=fs, idle_store=world.store, reg=sys_reg) == 0
    assert len(world.store.list("chatting")) == 1 and fs.replies[0][0] == MID


def test_replay_cli_refuses_other_senders(world, sys_reg):
    # a post with images sent to the system bot by someone else: ⛔ no listing, ⛔ no forwarding to Alex
    raw = {"message_id": MID, "msg_type": "text", "sender": {"sender_type": "user", "id": "on_stranger"},
           "body": {"content": '{"text":"帮我卖掉 卖 40 加币"}'}}
    fs = SysFs()
    fs.get_message_raw = lambda mid, **kw: raw
    assert SH.main([MID, "--real"], fs=fs, idle_store=world.store, reg=sys_reg) == 1
    assert world.store.list() == [] and fs.replies == []


def test_error_after_registering_says_do_not_resend(world, monkeypatch):
    # error only after the write: read back shows it registered → ⛔ do not ask to resend (a resend has a new message id, dedup misses it, two listings)
    real = SELL.handle

    def then_fail(*a, **kw):
        real(*a, **kw)
        raise RuntimeError("boom")

    monkeypatch.setattr(SELL, "handle", then_fail)
    reply = SH.run(chair_post(), SysFs(), world.store)
    [row] = world.store.list("chatting")
    assert row["id"] in reply and "别重发" in reply and "发到 Elsa 私聊。" not in reply


@pytest.mark.parametrize("said", ["取消代卖这把椅子", "先别帮我卖掉这个", "不想卖掉这个了", "上架功能坏了,查一下", "代卖又没走,看截图"])
def test_not_a_new_listing(said):
    # cancel / negation / bug report: ⛔ not a new listing
    assert not SELL.is_new_listing(said) and not SELL.mentions_selling(said)


def test_original_price_is_not_the_asking_price():
    # "原价 100,想卖 40": the listed price is 40; remove _ORIG_PRICE_RE → red
    assert SELL.parse_price("这把椅子原价 100 加币，我想卖 40 加币")[0] == 40
    assert SELL.parse_price("帮我卖掉,买来花了100刀")[0] is None


def test_reply_to_old_preview_with_photo_does_not_start_new(world):
    # the model picked idle_start but this is "想卖 30" replying to an old preview: ⛔ no new one
    ctx = B._sell_context(SysFs(), world.store)
    ev = elsa_post("我想卖 30 刀", root_id="om_pv", parent_id="om_pv")
    out = SELL.model_turn(ctx, ev, ("idle_start",), None, cancelled=lambda: False)
    assert "还没登记" in out and world.store.list() == []


@pytest.mark.parametrize("said", ["这把椅子要卖 40 加币吗？", "这个要卖 40 加币？"])
def test_fullwidth_question_is_not_a_listing(said):
    assert not SELL.is_new_listing(said)


def test_system_reply_with_photo_does_not_start_new(world):
    # "想卖 30" with a photo in an already handed-over thread: ⛔ no second listing of the same item
    reply = SH.run(chair_post("我想卖 30 刀", root_id=MID, parent_id=MID), SysFs(), world.store)
    assert world.store.list() == [] and "Elsa 私聊" in reply and "没动" in reply


def test_system_superseded_while_waiting_does_nothing(world):
    # while waiting for the lock he added "don't sell yet": the old batch ⛔ does not open one
    assert SH.run(chair_post(), SysFs(), world.store, superseded=lambda: True) is None
    assert world.store.list() == [] and world.previews == []


def test_merged_rerun_failure_still_finds_earlier_item(world):
    # a merged-batch rerun hits the listing opened under an older message id and adding photos fails: read-back must recognise every id of the batch, ⛔ no resend request
    SH.run(chair_post(), SysFs(), world.store)
    merged = chair_post(message_id="om_later", merged_ids=[MID, "om_later"],
                        images=[{"mid": "om_later", "key": "extra"}])
    reply = SH.run(merged, SysFs(fail=True), world.store)
    assert len(world.store.list()) == 1 and "别重发" in reply and "发到 Elsa 私聊。" not in reply


def test_sell_at_original_price_keeps_that_price():
    assert SELL.parse_price("帮我代卖，原价 100 加币，按原价卖")[0] == 100
    assert SELL.parse_price("原价 100 加币，按原价打五折卖 50 加币")[0] == 50


def test_model_down_photos_first_then_want_to_sell(world, reg, monkeypatch):
    # photos already in the inbox, model unavailable: "想卖 40 刀" opens a listing via the keyword path too
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=False), raising=False)
    SELL.Inbox(world.tmp / "elsa_inbox.json").put("alex", [{"mid": "om_p", "key": "k1"}])
    tag, _, _ = run_elsa(world, reg, _tb.ev("这把椅子想卖 40 刀", thread_id="", root_id=""))
    assert tag == "idle-sell" and len(world.store.list("chatting")) == 1


def test_inbox_photos_do_not_turn_price_change_into_new_item():
    # one being finalised and other images in the inbox: "我想卖 30" is a price change
    ev = _tb.ev("我想卖 30", thread_id="", root_id="")
    facts = {"inbox_photos": 1, "active_listings": [{"id": "idle-1"}]}
    assert B.idle_fallback(ev, ("dialogue",), None, facts, None, None) == ("dialogue",)


def test_replay_reply_key_differs_between_failure_and_success(world, sys_reg):
    raw = {"message_id": MID, "msg_type": "post", "sender": {"sender_type": "user", "id": _ts.UNION},
           "body": {"content": '{"title":"","content":[[{"tag":"img","image_key":"img_0"}],'
                               '[{"tag":"text","text":"帮我卖掉 卖 40 加币"}]]}'}}
    keys = []
    for fail in (True, False):
        fs = SysFs(fail=fail)
        fs.get_message_raw = lambda mid, **kw: raw
        fs.reply_text = lambda mid, text, *, key, in_thread=True: keys.append(key)
        exs = SH.main([MID, "--real"], fs=fs, idle_store=world.store, reg=sys_reg)
        assert exs == (1 if fail else 0)      # returns 0 although nothing was opened → red
    assert len(keys) == 2 and keys[0] != keys[1]


def test_asking_about_listing_is_not_a_listing():
    assert not SELL.is_new_listing("这个商品需要上架吗？")
    assert SELL.is_new_listing("帮我卖掉这个,价格我觉得20？")


def test_negated_or_thousands_original_price():
    assert SELL.parse_price("原价 100 加币，别按原价卖")[0] is None
    assert SELL.parse_price("原价 1，200 加币，想卖 40 加币")[0] == 40


def test_old_inbox_photos_never_push_out_this_message(world):
    # 10 old images in the inbox: this message's 4 must enter the draft; over the limit the oldest are dropped
    ctx = B._sell_context(SysFs(), world.store)
    ctx.inbox.put("alex", [{"mid": "om_old", "key": f"o{i}"} for i in range(10)])
    SELL.handle(ctx, elsa_post(), who={"open_id": "ou_w"}, action="start")
    [row] = world.store.list("chatting")
    srcs = row["draft"]["chat"]["photo_srcs"]
    assert len(srcs) == 10 and {f"{MID}:img_{i}" for i in range(4)} <= set(srcs)


@pytest.mark.parametrize("said", ["卖家想卖 40 刀，我打算买这把椅子", "他们想卖 40 刀，值不值", "看中一把椅子，对方打算卖 40 刀"])
def test_someone_else_selling_is_not_my_listing(said):
    # someone else wants to sell: ⛔ not Alex's resale; remove _OTHERS_SELL_RE → red
    assert not SELL.is_new_listing(said) and not SELL.mentions_selling(said)


def test_asking_to_sell_for_a_friend_still_lists():
    assert SELL.is_new_listing("朋友想卖 40 刀，帮我代卖")


@pytest.mark.parametrize("said", ["帮我代卖，原价 100 加币，不要按原价卖", "原价 100 加币，不想照原价出", "原价 100 加币，不要原价卖"])
def test_refusing_original_price_never_lists_at_it(said):
    assert SELL.parse_price(said)[0] is None


@pytest.mark.parametrize("said", ["原价 100 美元，我想卖 40", "原价 US$100，我想卖 40 刀", "买来 300 人民币，想卖 40"])
def test_foreign_original_price_does_not_block_the_asking_price(said):
    # original price in a foreign currency: cut out together with the currency, the selling price is still read; cutting only digits → "price not in CAD" → red
    assert SELL.parse_price(said) == (40, "")


def test_message_already_merged_as_edit_is_not_opened_again(world):
    # images added by batching are only recorded in chat.edit_mids: rerunning that one ⛔ opens no second listing
    world.store.add(name="椅子", status="chatting", draft={"chat": {"srcs": ["om_first"], "edit_mids": [MID]}})
    reply = SH.run(chair_post(), SysFs(), world.store)
    assert len(world.store.list()) == 1 and "idle-1" in reply and not world.previews
