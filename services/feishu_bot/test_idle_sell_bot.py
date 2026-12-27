# -*- coding: utf-8 -*-
"""Feishu integration for one-sentence selling: images in incoming messages (image / post), batching with images, owner DMs with photos no longer
get "text only", other people / groups ignored; the Feishu image download API. Fake store / Feishu throughout, no network. Business rules:
tests/test_idle_sell.py. Chat inputs and replies are Chinese by design."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from feishu_bot import burst as BU
from feishu_bot import listener as L
from gideon.connectors.feishu import Feishu, FeishuError

_tb = importlib.import_module("feishu_bot.test_bot")
FakeLlm, ev, run = _tb.FakeLlm, _tb.ev, _tb.run
reg = _tb.reg


def test_model_chooses_dialogue_before_legacy_sell(reg, tmp_path, monkeypatch):
    # Restoring the pre-model idle fast path would again intercept the whole sentence on "不要发" (don't post).
    from gideon.agents.runner import AgentResult

    seen = []

    def route(task):
        seen.append(task)
        return AgentResult(ok=True, data={"actions": ["dialogue"]})

    monkeypatch.setattr(B, "TURN_RUNNER", route, raising=False)
    monkeypatch.setattr(B, "_idle_sell", lambda *a: "好，先不发")
    said = "照片 1 不要发 就发照片2就行 照片1有我的脚 发吧"
    fs = _tb.FakeFs(thread=[{"id": "om_root", "from_bot": True, "text": "旧预览 v1"}])
    tag, _, _ = run(ev(said), reg, FakeLlm({"content": "你想保留第二张照片。"}), fs=fs, tmp=tmp_path)
    assert tag == "replied"
    assert seen[0].priority == "interactive"
    assert said in seen[0].prompt and "旧预览 v1" in seen[0].prompt
    assert fs.replies[-1][1] == "你想保留第二张照片。"


@pytest.mark.parametrize(("said", "steps", "status", "price", "remaining", "reply"), [
    ("照片 1 不要发 就发照片2就行 照片1有我的脚 发吧", ["idle_drop", "idle_publish"], "approved", 800, ["2.jpg"], "交给 Muse"),
    ("改价 780 然后发吧", ["idle_edit", "idle_publish"], "chatting", 780, ["1.jpg", "2.jpg"], "再回「发吧」"),
    ("先别发,标题改一下", ["idle_hold", "idle_edit"], "chatting", 800, ["1.jpg", "2.jpg"], "改好了（标题）"),
    ("好", ["idle_publish"], "chatting", 800, ["1.jpg", "2.jpg"], "请明确说"),
    ("他说「发吧」", ["idle_publish"], "chatting", 800, ["1.jpg", "2.jpg"], "请明确说"),
    ("可以发布？", ["idle_publish"], "chatting", 800, ["1.jpg", "2.jpg"], "请明确说"),
    ("发布吧", ["idle_publish"], "chatting", 800, ["1.jpg", "2.jpg"], "请直接回复最新预览"),
    ("去掉第 1 张？然后发吧", ["idle_drop", "idle_publish"], "chatting", 800, ["1.jpg", "2.jpg"], "照片没改"),
    ("去掉第 1 张，然后发吧，先别发", ["idle_drop", "idle_publish"], "chatting", 800, ["2.jpg"], "再回「发吧」"),
    ("照片 1 不要发，就发照片 1 就行 发吧", ["idle_drop", "idle_publish"], "chatting", 800, ["1.jpg"], "照片没改"),
])
def test_idle_ordered_actions(reg, tmp_path, monkeypatch, said, steps, status, price, remaining, reply):
    # Publishing on the model's word alone, reverting to the old HOLD rule, or skipping re-confirmation after a price change all fail this set.
    from copy import deepcopy

    from gideon.agents.runner import AgentResult
    from gideon.idle import sell

    draft = {"title": "iPhone 13 with case", "description_en": "A used iPhone 13 with a case.",
             "price_cad": 800, "category": "Cell Phones & Accessories", "condition": "Used - Good",
             "images": ["1.jpg", "2.jpg"], "chat": {"owner": "alex", "photos": ["/p/1.jpg", "/p/2.jpg"],
                 "version": 1, "previews": [{"mid": "om_pv1", "v": 1}]}}
    draft = {**draft, **sell.S.pickup_fields(draft)}
    if remaining == ["1.jpg"]:
        draft["images"] = ["1.jpg"]
        draft["chat"]["photos"] = ["/p/1.jpg"]
    fp = sell.fingerprint(draft)
    draft["chat"].update(fp=fp, shown={"mid": "om_pv1", "version": 1, "fp": fp})
    row = {"id": "idle-test", "status": "chatting", "rev": 1, "name": "iPhone 13", "draft": draft}

    class DraftStore:
        def list(self, status=""):
            return [deepcopy(row)] if not status or status == row["status"] else []

        def transition(self, item_id, status, *, expect, expect_rev, **fields):
            assert (item_id, expect, expect_rev) == (row["id"], row["status"], row["rev"])
            row.update(status=status, rev=row["rev"] + 1, **deepcopy(fields))
            return deepcopy(row)

    previews = []

    def preview(item):
        assert item["status"] == "chatting"
        previews.append(deepcopy(item))
        return "om_pv2"

    def edit(_):
        return AgentResult(ok=True, data={"title": "iPhone 13 and protective case",
                                          "description_en": draft["description_en"]})

    def route(task):
        assert not previews and row["rev"] == 1
        assert said in task.prompt and "om_pv1" in task.prompt
        if said != "发布吧":
            assert "旧预览" in task.prompt
        return AgentResult(ok=True, data={"actions": steps})

    monkeypatch.setattr(B, "TURN_RUNNER", route)
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: sell.Ctx(st, None, preview, sell.Inbox(tmp_path / "inbox.json"),
                                                              tmp_path, runner=edit, send_verified_preview=preview))
    fs = _tb.FakeFs(thread=[{"id": "om_pv1", "from_bot": True, "text": "旧预览 v1"}])
    e = {**ev(said), "parent_id": "om_pv1", "root_id": "om_pv1"}
    if said == "发布吧":
        e = ev(said, root_id="", thread_id="")
    B.handle_event(e, fs=fs, reg=reg, executor=_tb.FakeEx(reg), llm_factory=FakeLlm,
                   state=tmp_path, idle_store=DraftStore())
    assert (row["status"], row["draft"]["price_cad"], row["draft"]["images"]) == (status, price, remaining)
    assert reply in fs.replies[-1][1]
    if status == "approved":
        assert previews[0]["draft"]["chat"]["photos"] == ["/p/2.jpg"]
        assert row["draft"]["chat"]["approved"]["fp"] == sell.fingerprint(row["draft"])


@pytest.mark.parametrize(("said", "status", "reply"), [
    ("“发吧”", "chatting", "我得确认一下"),
    ("'发吧'", "chatting", "我得确认一下"),
    ("可以发布？", "chatting", "我得确认一下"),
    ("「发吧」", "chatting", "我得确认一下"),
    ("发吧", "approved", "交给 Muse"),
])
def test_model_outage_quote_or_question_does_not_publish(reg, tmp_path, monkeypatch, said, status, reply):
    # Model unavailable -> degraded classifier: quoting "发吧" (go ahead) or asking "可以发布?" (may I post?) in reply to the latest preview, with quotes / question mark stripped, counted as consent,
    # draft frozen and handed to Muse -> red; a plain "发吧" still finalizes (control: rejecting everything -> red). The reply must say it was simplified handling
    from copy import deepcopy

    from gideon.agents.runner import AgentResult
    from gideon.idle import sell

    draft = {"title": "iPhone 13 with case", "description_en": "A used iPhone 13 with a case.",
             "price_cad": 800, "category": "Cell Phones & Accessories", "condition": "Used - Good",
             "images": ["1.jpg", "2.jpg"], "chat": {"owner": "alex", "photos": ["/p/1.jpg", "/p/2.jpg"],
                 "version": 1, "previews": [{"mid": "om_pv1", "v": 1}]}}
    draft = {**draft, **sell.S.pickup_fields(draft)}
    fp = sell.fingerprint(draft)
    draft["chat"].update(fp=fp, shown={"mid": "om_pv1", "version": 1, "fp": fp})
    row = {"id": "idle-test", "status": "chatting", "rev": 1, "name": "iPhone 13", "draft": draft}

    class DraftStore:
        def list(self, status=""):
            return [deepcopy(row)] if not status or status == row["status"] else []

        def transition(self, item_id, status, *, expect, expect_rev, **fields):
            assert (item_id, expect, expect_rev) == (row["id"], row["status"], row["rev"])
            row.update(status=status, rev=row["rev"] + 1, **deepcopy(fields))
            return deepcopy(row)

    def no_edit(_):
        pytest.fail("quotes / questions must not be treated as draft edits")

    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=False))
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: sell.Ctx(st, None, lambda it: "om_pv2", sell.Inbox(tmp_path / "inbox.json"),
                                                              tmp_path, runner=no_edit))
    fs = _tb.FakeFs(thread=[{"id": "om_pv1", "from_bot": True, "text": "预览 v1"}])
    e = {**ev(said), "parent_id": "om_pv1", "root_id": "om_pv1"}
    B.handle_event(e, fs=fs, reg=reg, executor=_tb.FakeEx(reg), llm_factory=FakeLlm, state=tmp_path, idle_store=DraftStore())
    assert row["status"] == status and reply in fs.replies[-1][1]
    assert fs.replies[-1][1].startswith(B.modelturn.SIMPLIFIED)


def test_model_outage_announces_legacy_path(reg, tmp_path, monkeypatch):
    # If degradation silently uses keywords, the reply lacks the simplified-handling note.
    from gideon.agents.runner import AgentResult

    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=False))
    monkeypatch.setattr(B, "_sell_context", lambda *a: None)
    monkeypatch.setattr(B, "_idle_sell", lambda *a: "草稿先保留。")
    tag, fs, _ = run(ev("先不发"), reg, FakeLlm(), tmp=tmp_path)
    assert tag == "idle-sell" and fs.replies == [("om_1", "这次是简化处理。\n草稿先保留。")]


def test_routing_never_sends_pat_or_floor_to_runner(reg, tmp_path, monkeypatch):
    # If only the generic runner's output log is masked, the model still receives real credentials and the floor price.
    from gideon.agents.runner import AgentResult

    pat = "ghp_" + "T" * 36

    def route(task):
        for secret in (pat, "C$725", "TESTsigningKey7829", "fake-root-password", "fake-notice-key", "fake-now-secret",
                       "fixture-pem-body"):
            assert secret not in task.prompt
        assert "哪里不对" in task.prompt
        return AgentResult(ok=True, data={"actions": ["clarify"]})

    monkeypatch.setattr(B, "TURN_RUNNER", route)
    root = {"id": "om_root", "from_bot": True,
            "text": f"底价:C$725\n异常信息 {pat}\nprivate_key = \"TESTsigningKey7829\"\n**密码**：fake-root-password"}
    B._save(tmp_path / "notify_ctx.json", {"om_root": {"title": "测试告警",
            "body": "密钥为：fake-notice-key\n密钥是：\n-----BEGIN " + "PRIVATE KEY-----\nfixture-pem-body\n-----END " + "PRIVATE KEY-----"}})
    fs = _tb.FakeFs(thread=[root])
    said = "哪里不对\n验证码是\nfake-now-secret"
    # with no pending confirmation / plan in the thread, clarify goes to chat and the local model answers one line; only check the routing prompt is masked
    assert run(ev(said), reg, FakeLlm({"content": "你说的是哪一处?"}), fs=fs, tmp=tmp_path)[0] == "replied"


@pytest.mark.parametrize("leak", [
    "**password**: fake-md-secret",
    "Passphrase: fake md secret words",
    "密码：\n```\nfake-md-secret\n```",
    "password:\n\n~~~\nfake-md-secret\n~~~",
])
def test_routing_masks_markdown_and_fenced_credentials(reg, tmp_path, monkeypatch, leak):
    # Feishu routing goes through a runner that may fall back to Codex / Claude: any unmasked Markdown English label / passphrase / code block after a label
    # in thread root, history or current sentence -> value reaches the routing prompt -> red; over-masking swallows text after the closing fence -> trailing text lost -> red
    from gideon.agents.runner import AgentResult

    seen = []

    def route(task):
        seen.append(task.prompt)
        return AgentResult(ok=True, data={"actions": ["clarify"]})

    monkeypatch.setattr(B, "TURN_RUNNER", route)
    fs = _tb.FakeFs(thread=[{"id": "om_root", "from_bot": True, "text": f"告警说明\n{leak}\n后面的话"},
                            {"id": "om_prev", "from_bot": False, "sender": _tb.ALEX, "text": f"{leak}\n后面的话"}])
    assert run(ev(f"哪里不对\n{leak}"), reg, FakeLlm({"content": "你说的是哪一处?"}), fs=fs, tmp=tmp_path)[0] == "replied"   # clarify with nothing to continue → chat
    assert len(seen) == 1
    assert "fake-md-secret" not in seen[0] and "fake md secret" not in seen[0]
    assert "哪里不对" in seen[0] and "后面的话" in seen[0]


@pytest.mark.parametrize("text", ("查一下根因", "不需要再写排期", "他叫我先查日志，然后写排期。我这里只是转述。",
                                  "先查根因，如果我之后点头，再写排期"))
def test_model_cannot_file_backlog_for_read_only_request(reg, tmp_path, monkeypatch, text):
    # When only investigating a cause, a model wrongly choosing item creation must be blocked.
    from gideon.agents.runner import AgentResult

    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["investigate_file"]}))
    monkeypatch.setattr(B, "ELSA_INV", lambda *a, **kw: pytest.fail("must not start item creation without authorization"))
    B._save(tmp_path / "notify_ctx.json", {"om_root": {"title": "测试告警"}})
    tag, fs, ex = run(ev(text), reg, FakeLlm(), tmp=tmp_path)
    assert tag == "model-blocked" and "没有建单" in fs.replies[-1][1] and ex.calls == []


def test_outage_investigation_stays_read_only(reg, tmp_path, monkeypatch):
    # If degradation reuses the auto-create switch, a read-only investigation would be authorized to write the store.
    from gideon.agents.runner import AgentResult

    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=False))
    B._save(tmp_path / "notify_ctx.json", {"om_root": {"title": "测试告警"}})
    allowed = []

    def investigate(*args, allow_backlog, **kw):
        allowed.append(allow_backlog)
        return "调查结论"

    monkeypatch.setattr(B, "ELSA_INV", investigate)
    run(ev("查一下根因"), reg, FakeLlm(), tmp=tmp_path)
    assert allowed == [False]


def test_gap_action_cannot_confirm_reply_to_calendar_card(reg, tmp_path, monkeypatch):
    # Without reply-target validation a wrong model choice approves a capability gap although the owner replied to a calendar card.
    from gideon.agents.runner import AgentResult

    gap = {"id": "gap-test", "status": "proposed", "proposal_mid": "om_root"}
    B._save(tmp_path / B.gaps.FILE, {"gaps": {gap["id"]: gap}})
    B._save(tmp_path / "pending.json", {"om_root": {"ts": B.time.time(), "card_mid": "om_calendar",
                                                   "items": [{"cap": "calendar.create_event"}]}})

    def wrong_action(task):
        assert '"reply_to": "om_calendar"' in task.prompt
        return AgentResult(ok=True, data={"actions": ["gap_confirm"]})

    monkeypatch.setattr(B, "TURN_RUNNER", wrong_action)
    monkeypatch.setattr(B.gaps, "handle_reply", lambda *a, **kw: pytest.fail("a reply to a calendar card must not create a gap item"))
    _, fs, ex = run(ev("做", parent_id="om_calendar"), reg, FakeLlm(), tmp=tmp_path)
    assert "没有挂在方案消息上" in fs.replies[-1][1] and "还没建排期" in fs.replies[-1][1] and ex.calls == []


def test_model_outage_rejects_confirmation_of_old_card(reg, tmp_path, monkeypatch):
    # If degradation lets loose confirmation words skip card binding, a yes to an old card would execute the current calendar operation.
    from gideon.agents.runner import AgentResult

    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=False))
    args = {"title": "测试", **_tb.FP.NORM}
    model = FakeLlm(_tb.call("calendar__create_event", args), {"content": "已拟好日程。"})
    tag, fs, ex = run(ev("建个日程"), reg, model, tmp=tmp_path)
    assert tag == "replied-pending"
    assert run(ev("yes", mid="om_2", parent_id="om_old_card"), reg, FakeLlm(), fs=fs, ex=ex,
               tmp=tmp_path)[0] == "model-blocked"
    assert not ex.calls


def test_slow_turn_only_reacts_no_ack_text(reg, tmp_path, monkeypatch):
    # Design decision: a slow model must never trigger a "received, working on it" text; the reaction emoji already means "working".
    # Putting the timed acknowledgement back into bot._handle (a "received" reply before the model returns) -> red.
    from gideon.agents.runner import AgentResult

    def route(task):
        import time
        time.sleep(0.05)                      # Slower than the old timed acknowledgement (12 s, 0.01 in tests)
        return AgentResult(ok=True, data={"actions": ["clarify"]})

    class Feishu(_tb.FakeFs):
        reacted: list = []

        def react(self, *a):
            self.reacted = self.reacted + [a]

    monkeypatch.setattr(B, "TURN_RUNNER", route)
    tag, fs, _ = run(ev("然后呢"), reg, FakeLlm({"content": "你是想问哪件事?"}), fs=Feishu(), tmp=tmp_path)
    assert tag == "replied"          # nothing to "continue" in the thread: clarify goes to chat and the model asks itself
    assert fs.reacted, "reaction still present"
    assert not any("正在结合上面的对话" in r[1] or r[1].startswith("收到") for r in fs.replies)
    assert len(fs.replies) == 1


def test_system_model_picks_one_tool_without_triggering_legacy(reg, tmp_path, monkeypatch):
    # A status question stays read-only even if it contains "pause"; if the model forces pause, the execution side re-checks the owner's command.
    # Coordination routing rejects it (not a pause / resume command) → back to chat to answer directly (⛔ no dead-end canned line), still no pause / resume call
    import dataclasses

    from gideon.agents.runner import AgentResult
    from gideon.config import Principal

    reg = dataclasses.replace(reg, principals=(*reg.principals, Principal("feishu_system", "on_test", "alex")))
    fs, ex = _tb.FakeFs(), _tb.FakeEx(reg)
    examples = (("coord_status", "派活现在是暂停的吗？", "coord"),
                ("coord_pause", "派活现在是暂停的吗？", "replied"),
                ("coord_resume", "继续讨论暂停自动派", "replied"),
                ("coord_pause", "别", "replied"),
                ("coord_resume", "继续", "replied"),
                ("coord_resume", "恢复自动派", "coord"))
    for index, (action, text, expected) in enumerate(examples):
        monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": [action]}))
        e = ev(text, mid=f"om_sys{index}", union_id="on_test")
        tag = B.handle_event(e, fs=fs, reg=reg, executor=ex, llm_factory=lambda: FakeLlm({"content": "结论:派活没有暂停。\n发生了什么:队列照常在跑。\n要你做什么:不用你做。"}),
                             state=tmp_path, bot_id="system")
        assert tag == expected
    assert [call[0] for call in ex.calls] == ["dispatch.status", "queue.status", "queue.resume"]
    assert not any("未能执行" in r[1] for r in fs.replies)


def test_alex_calendar_dialogue_keeps_confirmation(reg, tmp_path, monkeypatch):
    # Model-first understanding must not let calendar writes bypass the confirm card; while the card waits, typing "好" (ok) once confirms.
    from gideon.agents.runner import AgentResult

    routes = iter(("dialogue", "pending_confirm"))
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": [next(routes)]}))
    args = {"title": "测试", **_tb.FP.NORM}
    model = FakeLlm(_tb.call("calendar__create_event", args), {"content": "已拟好日程。"})
    tag, fs, ex = run(ev("建个日程"), reg, model, tmp=tmp_path)
    assert tag == "replied-pending" and ex.calls == []
    assert run(ev("好", mid="om_2"), reg, FakeLlm(), tmp=tmp_path, fs=fs, ex=ex)[0] == "confirmed"
    assert [c[0] for c in ex.calls] == ["calendar.create_event"] and ex.calls[0][-1].startswith("fs-")


def test_image_and_post_content_parsed():
    # Incoming: image takes image_key; post (text + image in one) takes text segments + images; remove the post branch -> red (photos sent with text lost)
    assert L._images("image", json.dumps({"image_key": "img_1"}), "om_1") == [{"mid": "om_1", "key": "img_1"}]
    post = json.dumps({"title": "", "content": [[{"tag": "img", "image_key": "img_a"}], [{"tag": "img", "image_key": "img_b"}],
                                                [{"tag": "text", "text": "帮我卖掉 卖 800 加币"}]]})
    assert L._images("post", post, "om_2") == [{"mid": "om_2", "key": "img_a"}, {"mid": "om_2", "key": "img_b"}]
    assert L._text("post", post) == "帮我卖掉 卖 800 加币"
    wrapped = json.dumps({"zh_cn": json.loads(post)})
    assert L._images("post", wrapped, "om_3")[0]["key"] == "img_a" and L._text("post", wrapped).startswith("帮我卖")
    assert L._images("text", json.dumps({"text": "hi"}), "om_4") == [] and L._images("image", "{bad", "om_5") == []


def test_item_to_event_carries_images():
    m = {"message_id": "om_9", "msg_type": "image", "body": {"content": json.dumps({"image_key": "img_9"})},
         "sender": {"id": "ou_w", "sender_type": "user"}, "chat_type": "p2p"}
    assert L.item_to_event(m)["images"] == [{"mid": "om_9", "key": "img_9"}]


def test_merge_keeps_every_parts_images():
    # Batching: earlier photos must not be overwritten by a later message
    a = {"message_id": "om_1", "text": "", "images": [{"mid": "om_1", "key": "k1"}]}
    b = {"message_id": "om_2", "text": "帮我卖掉", "images": []}
    assert BU.merge_events([a, b])["images"] == [{"mid": "om_1", "key": "k1"}]


class Store:
    """Minimal fake store for sell.handle: no item being finalized."""

    def __init__(self):
        self.added = []

    def list(self, status=""):
        return []

    def add(self, **kw):
        self.added.append(kw)
        raise RuntimeError("stop here")


def test_alex_p2p_image_goes_to_sell_not_text_only(reg, tmp_path, monkeypatch):
    # Owner DMs a photo: goes to the sell inbox, no "text only" reply; remove the hook in bot -> red
    from gideon.idle import sell as SELL
    seen = []
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: (seen.append(st), SELL.Ctx(
        store=st, fetch=lambda m, k: b"", send_preview=lambda it: "", inbox=SELL.Inbox(tmp_path / "inbox.json"),
        photo_root=tmp_path / "p"))[1])
    e = ev("", msg_type="image", images=[{"mid": "om_1", "key": "img_1"}])
    tag, fs, _ = _run(e, reg, tmp_path, Store())
    assert tag == "idle-sell" and fs.replies == [] and seen
    assert SELL.Inbox(tmp_path / "inbox.json").peek("alex")[0]["key"] == "img_1"


def test_non_alex_or_group_image_not_taken(reg, tmp_path, monkeypatch):
    # Photos from others / groups never enter selling (owner DMs only)
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: pytest.fail("must not enter the sell flow"))
    actor = type("A", (), {"id": "sam"})()
    assert B._idle_sell({"chat_type": "p2p", "images": [{"mid": "m", "key": "k"}]}, actor, None, Store()) is None
    actor = type("A", (), {"id": "alex"})()
    assert B._idle_sell({"chat_type": "group", "images": [{"mid": "m", "key": "k"}]}, actor, None, Store()) is None


def test_sell_error_after_start_is_reported_not_swallowed(reg, tmp_path, monkeypatch):
    # Error after the sell flow acted: report the error honestly (never swallow it and fall back to model chat)
    from gideon.idle import sell as SELL
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: SELL.Ctx(
        store=st, fetch=lambda m, k: b"\xff\xd8\xff" + b"x", send_preview=lambda it: "", inbox=SELL.Inbox(tmp_path / "i.json"),
        photo_root=tmp_path / "p"))
    actor = type("A", (), {"id": "alex"})()
    out = B._idle_sell({"chat_type": "p2p", "message_id": "om_1", "text": "帮我卖掉 卖 800 加币",
                        "images": [{"mid": "om_1", "key": "k"}], "sender": "ou_w"}, actor, None, Store())
    # The exception may come after consent was written to the store: never claim "not handed to Muse"
    assert out and out.startswith("⛔") and "以库里为准" in out and "没有交 Muse" not in out


def test_plain_text_without_session_falls_through(reg, tmp_path, monkeypatch):
    from gideon.idle import sell as SELL
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: SELL.Ctx(
        store=st, fetch=lambda m, k: b"", send_preview=lambda it: "", inbox=SELL.Inbox(tmp_path / "i.json"), photo_root=tmp_path))
    actor = type("A", (), {"id": "alex"})()
    assert B._idle_sell({"chat_type": "p2p", "message_id": "om_1", "text": "好", "sender": "ou_w"}, actor, None, Store()) is None


def _run(e, reg, tmp, store):
    fs, ex = _tb.FakeFs(), _tb.FakeEx(reg)
    tag = B.handle_event(e, fs=fs, reg=reg, executor=ex, llm_factory=lambda: FakeLlm(), state=tmp, idle_store=store)
    return tag, fs, ex


def test_message_resource_download():
    # Fetching message images: 200 + binary -> bytes; JSON error / non-200 -> FeishuError (never store an error JSON as an image)
    calls = []

    def http(method, url, headers, body, timeout=20):
        return {"code": 0, "tenant_access_token": "t", "expire": 7200}

    def dl(url, headers, timeout=60):
        calls.append(url)
        return (200, b"\xff\xd8\xffimg") if "good" in url else (400, b'{"code":234003,"msg":"x"}')
    fs = Feishu(app_id="a", secret_fn=lambda: "s", http=http, download=dl)
    assert fs.message_resource("om_1", "good_key") == b"\xff\xd8\xffimg"
    assert calls[0].endswith("/om_1/resources/good_key?type=image")
    with pytest.raises(FeishuError):
        fs.message_resource("om_1", "bad_key")


def test_post_with_text_not_for_sell_reaches_chat(reg, tmp_path, monkeypatch):
    # Text + image in one message that is not a sale ("what is this"): photo goes to the inbox, text goes to dialogue as usual; never reply "text only"
    from gideon.idle import sell as SELL
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: SELL.Ctx(
        store=st, fetch=lambda m, k: b"", send_preview=lambda it: "", inbox=SELL.Inbox(tmp_path / "i.json"), photo_root=tmp_path))
    e = ev("这是什么", msg_type="post", images=[{"mid": "om_1", "key": "img_1"}])
    tag, fs, _ = _run(e, reg, tmp_path, Store())
    assert tag != "non-text" and not any("只能处理文字" in r[1] for r in fs.replies)


def test_merge_text_then_image_is_post_with_text():
    # Text then image batched: merged event has text, msg_type must become post for the text flow; keeping the last message's image -> red (earlier text rejected as pure image)
    a = {"message_id": "om_1", "msg_type": "text", "text": "这个怎么用", "images": []}
    b = {"message_id": "om_2", "msg_type": "image", "text": "", "images": [{"mid": "om_2", "key": "k2"}]}
    assert BU.merge_events([a, b])["msg_type"] == "post"
    c = {"message_id": "om_3", "msg_type": "image", "text": "", "images": [{"mid": "om_3", "key": "k3"}]}
    assert BU.merge_events([c, b])["msg_type"] == "image"     # All pure images: unchanged


def test_merge_pure_images_has_no_text():
    # Several pure images in a row: merged with no text (never synthesize an "N messages sent" note that selling treats as a caption while the bot replies "text only")
    a = {"message_id": "om_1", "msg_type": "image", "text": "", "images": [{"mid": "om_1", "key": "k1"}]}
    b = {"message_id": "om_2", "msg_type": "image", "text": "", "images": [{"mid": "om_2", "key": "k2"}]}
    m = BU.merge_events([a, b])
    assert m["text"] == "" and m["msg_type"] == "image" and len(m["images"]) == 2 and m["merged_ids"] == ["om_1", "om_2"]
