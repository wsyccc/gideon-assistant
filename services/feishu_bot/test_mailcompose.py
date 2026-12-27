# -*- coding: utf-8 -*-
"""Elsa finds the recipient before sending mail on their behalf. Replays a real shape: "帮我给 Strata 那个邮件发个邮件说…" + two images.
Real executor + fake Gmail (the tests/test_gmail_find.py rig: noreply property notice whose body says "report to gary.lane") + fake Feishu + fake runner + in-memory checkpoints."""
from __future__ import annotations

import contextlib
import importlib
import json
import re
import time
from pathlib import Path

import pytest

from feishu_bot import bot as B
from feishu_bot import mailcompose as MC, mailreply as MR
from gideon.adapters import flowgraph as FG
from gideon.agents.base import AgentResult
from gideon.connectors import gmail as G
from gideon.core.executor import Executor
from gideon.core.store import Store

_tb = importlib.import_module("feishu_bot.test_bot")
_gm = importlib.import_module("tests.test_gmail_find")
FakeLlm, ev, reg, call, ALEX = _tb.FakeLlm, _tb.ev, _tb.reg, _tb.call, _tb.ALEX
ROOT = Path(__file__).resolve().parents[2]
SAY = "帮我给Strata那个邮件发个邮件说我们家的主卧的天花板有这个掉墙皮的问题"
DRAFT = "Hi Paul,\n\nThe ceiling plaster in our master bedroom is peeling. Please see the attached photos.\n\nThanks,\nAlex"
PHOTOS = {"img_a": _gm.JPG, "img_b": _gm.PNG, "img_c": b"GIF89a" + b"third" * 10}


class Fs:
    def __init__(self):
        self.replies, self.cards, self.updates, self.fetched = [], [], [], []
        self.card_fail = False
        self.raw = {}                                            # thread's first message (raw Feishu API item)

    def get_message_raw(self, mid):
        return self.raw.get(mid)

    def react(self, *a):
        pass

    def thread_messages(self, *a, **k):
        return []

    def get_message(self, mid):
        return None

    def reply_text(self, mid, text, *, key, in_thread=True):
        self.replies.append((mid, text))
        return {"message_id": f"om_r{len(self.replies)}"}

    def reply_card(self, mid, card, *, key, in_thread=True):
        if self.card_fail:
            raise RuntimeError("down")
        self.cards.append((mid, card))
        return {"message_id": f"om_card{len(self.cards)}"}

    def update_card(self, mid, card):
        self.updates.append((mid, card))

    def message_resource(self, mid, key, kind="image"):
        self.fetched.append((mid, key))
        return PHOTOS[key]


class Runner:
    def __init__(self):
        self.parse = {"send": True, "terms": ["Strata"], "topic": ["ceiling", "plaster"]}
        self.body, self.tasks = DRAFT, []

    def __call__(self, task, chain=None, **kw):
        self.tasks.append(task)
        data = self.parse if task.name == "elsa-mail-compose-parse" else ({"body": self.body} if self.body else None)
        if task.name == "elsa-mail-new-draft" and data:          # new mail / revision: subject + body, in the language the prompt asks for
            zh = "用中文写" in task.prompt
            data = {"subject": "天花板掉皮" if zh else "Ceiling peeling",
                    "body": f"您好,\n\n{self.body}\n\n谢谢" if zh else self.body}
        return AgentResult(ok=data is not None, backend="qwen", data=data)


class Rig:
    def __init__(self, tmp_path, reg, monkeypatch, world=None):
        self.w = _gm.use(monkeypatch, tmp_path, world or _gm.World())
        self.fs, self.run, self.tmp, self.reg = Fs(), Runner(), tmp_path, reg
        monkeypatch.setattr(B, "RUN_AGENT", self.run)
        cp = FG.memory_checkpointer()
        monkeypatch.setattr(MC, "CHECKPOINTS", lambda flow: contextlib.nullcontext(cp))
        self.ex = Executor(reg, Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", allow_disabled=True, allow_any_host=True)
        self.llm = FakeLlm()

    def say(self, text=SAY, mid="om_1", images=(), root="", **kw):
        e = ev(text, mid=mid, **kw)
        e.update(root_id=root, thread_id="", images=[{"mid": mid, "key": k} for k in images])
        if images:
            e["msg_type"] = "post" if text else "image"
        return B.handle_event(e, fs=self.fs, reg=self.reg, executor=self.ex, llm_factory=lambda: self.llm, state=self.tmp)

    def pending(self, key="om_1"):
        try:
            return json.loads((self.tmp / "pending.json").read_text()).get(key)
        except OSError:
            return None

    def click(self, card_index, label, sender=ALEX):
        mid = f"om_card{card_index}"
        _, card = self.fs.cards[card_index - 1]
        value = next(a["value"] for el in card["elements"] if el.get("tag") == "action"
                     for a in el["actions"] if label in a["text"]["content"])
        resp, job = B.handle_card_action({"sender": sender, "value": value, "message_id": mid}, fs=self.fs, reg=self.reg,
                                         executor=self.ex, state=self.tmp)
        if job:
            job()
        return resp


@pytest.fixture
def rig(tmp_path, reg, monkeypatch):
    return Rig(tmp_path, reg, monkeypatch)


def text_of(card) -> str:
    return json.dumps(card, ensure_ascii=False)


@pytest.mark.parametrize("text", [
    SAY, "帮我给 Strata 那个邮件发个邮件说主卧天花板掉墙皮", "给Jamie发封邮件说周六晚点到", "发邮件给钢琴老师请假",
    "回一下 Strata 那封邮件", "帮我给物业那个邮件回一下说收到了", "send an email to Paul about the ceiling", "email Jamie 说下周不去",
])
def test_compose_intent(text):
    # Red check: recognising only "回" not "发" / not named references → that line falls back to plain chat and stops at a draft
    assert MC.intent(text)


@pytest.mark.parametrize("text", [
    "帮我回邮件", "给她回邮件说好", "把这个发邮件给我", "给 Strata 的邮件发了吗", "先别给 Strata 发邮件", "不要给物业发邮件",
    "给 pm@strata.example 发封邮件", "有没有给 Strata 发过邮件", "Strata 那个邮件说了什么", "给 Mia 发个提醒", "我自己给 Paul 发邮件", "don't email Paul yet",
])
def test_compose_intent_not_misfired(text):
    assert not MC.intent(text)


def test_replay_strata_with_two_photos_previews_then_sends_on_confirm(rig):
    # Red check: not going through this flow → no gmail.search, draft only; attachments lost → the 2-image assert goes red; sending without a tap → smtp non-empty
    assert rig.say(images=("img_a", "img_b")) == "mail-compose"
    assert rig.w.smtp_msgs == [] and rig.llm.seen == []
    (mid, card), = rig.fs.cards
    body = text_of(card)
    assert mid == "om_1" and _gm.PAUL in body and "ACME COURT - Ceiling Repairs" in body
    assert "2 张图" in body and "原邮件里写明发给它" in body and "The ceiling plaster" in body
    assert not re.search(r"[0-9a-f]{64}", body) and "📎 photo-1.jpg" in body     # the stored name is a content digest, ⛔ show it to them
    args = rig.pending()["items"][0]["args"]
    assert args["to"] == _gm.PAUL and args["in_reply_to"] == _gm.CEIL_ID and len(args["attachments"].split(",")) == 2
    assert args["subject"] == "Re: ACME COURT - Ceiling Repairs"
    draft = next(t for t in rig.run.tasks if t.name == "elsa-mail-draft")
    assert "peeling ceiling plaster" in draft.prompt and "附上 2 张" in draft.prompt

    rig.click(1, "确认")
    (to, msg), = rig.w.smtp_msgs
    assert to == [_gm.PAUL] and msg["In-Reply-To"] == _gm.CEIL_ID
    assert [a.get_payload(decode=True) for a in msg.iter_attachments()] == [_gm.JPG, _gm.PNG]
    assert "已完成" in text_of(rig.fs.updates[-1][1]) and "读回到了" in text_of(rig.fs.updates[-1][1])
    rig.click(1, "确认")                                          # double tap does not resend
    assert len(rig.w.smtp_msgs) == 1


def test_text_do_confirms_and_sam_cannot_pick_or_trigger(rig):
    assert rig.say() == "mail-compose"
    rig.say("做", mid="om_2", root="om_1")
    assert len(rig.w.smtp_msgs) == 1


def test_many_candidates_show_buttons_then_pick_drafts(rig):
    # Red check: picking one among several candidates itself → the first card is the confirm card
    rig.run.parse["topic"] = []
    assert rig.say(images=("img_a",)) == "mail-compose"
    (_, card), = rig.fs.cards
    assert "这封信发给哪个" in text_of(card) and "会带 1 张图" in text_of(card)
    labels = [a["text"]["content"] for el in card["elements"] if el.get("tag") == "action" for a in el["actions"]]
    assert len(labels) == 3 and labels[-1] == "都不是" and rig.pending() is None and rig.fs.replies == []
    rig.click(1, _gm.PAUL)
    assert rig.w.smtp_msgs == []
    args = rig.pending()["items"][0]["args"]
    assert args["to"] == _gm.PAUL and len(args["attachments"].split(",")) == 1
    assert "已选好收件人" in text_of(rig.fs.updates[-1][1]) and len(rig.fs.cards) == 2
    again = rig.click(1, _gm.PAUL)
    assert "处理过" in again["toast"]["content"] and len(rig.fs.cards) == 2
    rig.click(2, "确认")
    assert len(rig.w.smtp_msgs) == 1


def test_none_of_them_and_only_owner_can_pick(rig):
    rig.run.parse["topic"] = []
    rig.say()
    assert "只有 Alex" in rig.click(1, "都不是", sender="ou_mia")["toast"]["content"]
    rig.click(1, "都不是")
    assert "没有发任何邮件" in text_of(rig.fs.updates[-1][1]) and rig.pending() is None and len(rig.fs.cards) == 1


def test_draft_failure_after_pick_keeps_buttons(rig):
    rig.run.parse["topic"] = []
    rig.say()
    rig.run.body = ""
    rig.click(1, _gm.PAUL)
    retry = rig.fs.updates[-1][1]
    assert "没起草成" in text_of(retry) and "都不是" in text_of(retry) and rig.pending() is None
    rig.run.body = DRAFT
    rig.fs.cards[0] = ("om_1", retry)                             # the new-round button is on the edited card
    rig.click(1, _gm.PAUL)
    assert rig.pending()["items"][0]["args"]["to"] == _gm.PAUL


def test_nothing_found_says_what_is_missing(rig):
    rig.run.parse = {"send": True, "terms": ["Plumber"], "topic": []}
    rig.say("帮我给水管工那个邮件发个邮件说漏水")
    assert rig.fs.cards == [] and "缺收件地址" in rig.fs.replies[-1][1] and "没有发任何邮件" in rig.fs.replies[-1][1]


def test_model_says_not_mail_falls_back_to_dialogue(rig):
    rig.run.parse = {"send": False, "terms": [], "topic": []}
    rig.llm = FakeLlm({"content": "好的"})
    assert rig.say("给 Jamie 发个邮件这件事你怎么看") == "replied"
    assert rig.llm.seen and rig.fs.cards == []


def test_generic_terms_are_dropped_when_a_name_exists():
    run = Runner()
    run.parse = {"send": True, "terms": ["Strata", "property management", "Building Management"], "topic": []}
    assert MC.parse_request("帮我给Strata那个邮件发个邮件", run)["terms"] == ["Strata"]
    run.parse = {"send": True, "terms": ["property management"], "topic": []}
    assert MC.parse_request("帮我给物业发个邮件", run)["terms"] == ["property management"]      # a generic name alone must still be searched


def test_model_down_uses_english_name_from_the_sentence(rig):
    rig.run.parse = None
    assert rig.say() == "mail-compose"
    assert "这封信发给哪个" in text_of(rig.fs.cards[0][1])


def test_photos_before_and_after_are_attached(rig):
    # Red check: only this message's image → the earlier one lost; adding an image without swapping the card → count unchanged
    rig.say("", mid="om_img", images=("img_a",))
    assert rig.say(images=("img_b",)) == "mail-compose"
    assert len(rig.pending()["items"][0]["args"]["attachments"].split(",")) == 2
    rig.say("", mid="om_late", images=("img_c",))
    args = rig.pending()["items"][0]["args"]
    assert len(args["attachments"].split(",")) == 3 and len(rig.fs.cards) == 2
    assert "图加上了" in text_of(rig.fs.cards[1][1]) and rig.w.smtp_msgs == []
    assert "取代" in rig.click(1, "确认")["toast"]["content"] and rig.w.smtp_msgs == []
    rig.click(2, "确认")
    assert len(list(rig.w.smtp_msgs[0][1].iter_attachments())) == 3
    rig.say("", mid="om_after_sent", images=("img_a",))           # images after sending are not added to the old mail
    assert len(rig.fs.cards) == 2


def test_late_photo_while_picking_is_carried(rig):
    rig.run.parse["topic"] = []
    rig.say()
    rig.say("", mid="om_late", images=("img_a",))
    assert "一起带上" in rig.fs.replies[-1][1]
    rig.click(1, _gm.PAUL)
    assert rig.pending()["items"][0]["args"]["attachments"]


def test_revision_keeps_recipient_thread_and_photos(rig):
    # Red check: revision does not pin args → the model's attachments / recipient take effect
    rig.say(images=("img_a",))
    old = rig.pending()
    before = old["items"][0]["args"]
    rig.run.body = "Hi Paul, shorter. Alex"
    assert rig.say("改短一点", mid="om_2", root="om_1") == "mail-compose"
    after = rig.pending()["items"][0]["args"]
    assert after["body"] == "Hi Paul, shorter. Alex" and rig.pending()["pid"] != old["pid"]
    assert {k: after[k] for k in ("to", "in_reply_to", "attachments", "subject")} == \
        {k: before[k] for k in ("to", "in_reply_to", "attachments", "subject")}
    assert rig.llm.seen == [] and rig.w.smtp_msgs == []          # revisions go through the graph, ⛔ through the chat model
    rig.click(1, "确认")                                          # old card voided: tapping it sends nothing
    assert rig.w.smtp_msgs == []


def test_noreply_notice_thread_reply_finds_the_real_contact(rig, tmp_path):
    # Red check: replying as before in a noreply notice thread → mail to an address nobody reads
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_1": {
        "category": "gmail.home", "title": "物业:天花板掉皮要上报", "body": "-", "ts": 1,
        "mail": {"from_addr": _gm.NOREPLY, "message_id": _gm.CEIL_ID, "subject": "ACME COURT - Ceiling Repairs"}}}))
    rig.run.parse = {"send": True, "terms": [], "topic": ["ceiling"]}
    assert rig.say("帮我回这个,说主卧掉皮了", mid="om_2", root="om_1") == "mail-compose"
    assert rig.pending()["items"][0]["args"]["to"] == _gm.PAUL


def test_card_not_delivered_leaves_nothing_pending(rig):
    rig.fs.card_fail = True
    rig.say()
    assert rig.pending() is None and "确认卡没发出去" in rig.fs.replies[-1][1] and rig.w.smtp_msgs == []


def test_graph_store_down_is_said_plainly(rig, monkeypatch):
    def boom(flow):
        raise OSError("pg down")
    monkeypatch.setattr(MC, "CHECKPOINTS", boom)
    rig.say()
    assert "没有发任何邮件" in rig.fs.replies[-1][1] and rig.pending() is None


def test_notice_hints_picks_matching_records():
    ctx = {"a": {"title": "Acme Court 物业通知", "ts": 2, "mail": {"message_id": "<a@x>", "from_addr": "noreply@strata.example"}},
           "b": {"title": "无关", "ts": 3, "mail": {"message_id": "<b@x>"}}, "c": {"title": "Example Strata"}}
    assert MC.notice_hints(ctx, ["strata"]) == "<a@x>" and MC.notice_hints(ctx, []) == ""


def test_graph_routes_and_doc():
    app = MC.build(MC.Hooks(None), FG.memory_checkpointer())
    assert FG.route(app, "parse", {"outcome": "not-mail"}) == FG.END and FG.route(app, "parse", {}) == "search"
    assert FG.route(app, "parse", {"spec": {"need": []}}) == "draft" and FG.route(app, "parse", {"revise": {"pid": "p"}}) == "draft"
    assert FG.route(app, "parse", {"spec": {"need": ["Paul"]}}) == "search"
    assert FG.route(app, "search", {"outcome": "not-found"}) == FG.END
    assert FG.route(app, "search", {"confident": True}) == "draft" and FG.route(app, "search", {"confident": False}) == "record"
    assert FG.doc_problem(app, ROOT / "docs/design/gmail-compose.md", "mail-compose") is None
    from gideon.decidegraph import WIRED_BUTTONS
    assert WIRED_BUTTONS[MC.BUTTON] == "elsa"


def test_image_that_cannot_be_fetched_is_reported_on_card(rig):
    def gone(mid, key, kind="image"):
        raise RuntimeError("403")
    rig.fs.message_resource = gone
    rig.say(images=("img_a",))
    assert "有 1 张图没取到" in text_of(rig.fs.cards[0][1]) and "attachments" not in rig.pending()["items"][0]["args"]
    assert G.attach_dir().is_dir()


# ---------------------------------------------------------------- dev-review round 1
def test_photo_from_another_topic_is_not_added(rig):
    # Red check: merging images into the globally latest item → resale photos leak into an outgoing mail
    rig.say(images=("img_a",))
    rig.say("", mid="om_other", images=("img_b",), root="om_some_other_topic")
    assert len(rig.pending()["items"][0]["args"]["attachments"].split(",")) == 1 and len(rig.fs.cards) == 1


def test_photo_in_same_topic_is_added(rig):
    rig.say(images=("img_a",))
    rig.say("", mid="om_in_topic", images=("img_b",), root="om_1")
    assert len(rig.pending()["items"][0]["args"]["attachments"].split(",")) == 2


def test_earlier_photos_are_taken_only_when_close_or_same_topic(tmp_path):
    img = [{"mid": "m", "key": "k"}]
    for thread, age, asking, taken in (("", 100, "", True), ("", MC.LOOSE + 1, "", False), ("om_t", 100, "", False),
                                       ("om_t", MC.WINDOW - 1, "om_t", True), ("", MC.WINDOW + 1, "", False)):
        (tmp_path / MC.STATE_FILE).unlink(missing_ok=True)
        MC.note_images(tmp_path, img, 1000.0, thread)
        assert bool(MC._recent(tmp_path, 1000.0 + age, asking)) is taken, (thread, age, asking)


def test_confirm_clicked_while_late_photo_downloads_does_not_offer_a_second_send(rig):
    # Red check: swapping the card using a pending entry read before download → after the old card was sent, a new card that can send again is attached
    rig.say(images=("img_a",))
    real = rig.fs.message_resource

    def slow(mid, key, kind="image"):
        rig.click(1, "确认")
        return real(mid, key, kind)
    rig.fs.message_resource = slow
    rig.say("", mid="om_late", images=("img_b",))
    assert len(rig.w.smtp_msgs) == 1 and rig.pending() is None and len(rig.fs.cards) == 1


def test_confirm_clicked_while_the_new_card_is_going_out_wins(rig):
    # Red check: not comparing the old pid when swapping in a new pending → old card already sent, another resendable one attached
    rig.say(images=("img_a",))
    real = rig.fs.reply_card

    def racing(mid, card, **kw):
        out = real(mid, card, **kw)
        if len(rig.fs.cards) == 2:
            rig.click(1, "确认")
        return out
    rig.fs.reply_card = racing
    rig.say("", mid="om_late", images=("img_b",))
    assert len(rig.w.smtp_msgs) == 1 and rig.pending() is None
    assert "按原来的附件处理了" in rig.fs.replies[-1][1]


def test_resumed_old_card_never_uses_the_newer_request(tmp_path):
    MC._put_job(tmp_path, "om_1", {"ask": "mc-new", "src": "om_9"})
    env = type("E", (), {"st": tmp_path})()
    assert MC.propose(env, "om_1", {"to": "a@x.com"}, "mc-old") == (False, MC.STALE)


def test_photos_survive_a_failed_attempt(rig):
    # Red check: image taken before search and not put back on failure → retrying as prompted, the image is gone
    rig.run.parse = {"send": True, "terms": ["Plumber"], "topic": []}
    rig.say("帮我给水管工那个邮件发个邮件说漏水", images=("img_a",))
    assert rig.fs.cards == []
    rig.run.parse = {"send": True, "terms": ["Strata"], "topic": ["ceiling", "plaster"]}
    rig.say(mid="om_2")
    assert len(rig.pending("om_2")["items"][0]["args"]["attachments"].split(",")) == 1


def test_none_of_these_closes_the_request(rig):
    rig.run.parse["topic"] = []
    rig.say()
    rig.click(1, "都不是")
    n = len(rig.fs.replies)
    rig.say("", mid="om_late", images=("img_a",))
    assert not any("一起带上" in r[1] for r in rig.fs.replies[n:]) and MC._job(rig.tmp, "om_1")["status"] == "closed"


def test_late_photo_keeps_other_actions_on_the_same_card(rig):
    rig.say(images=("img_a",))
    path = rig.tmp / "pending.json"
    pend = json.loads(path.read_text())
    other = {"cap": "calendar.create_event", "args": {"title": "上门检查", "start": "2027-01-05 10:00"}}
    pend["om_1"]["items"].append(other)
    path.write_text(json.dumps(pend))
    rig.say("", mid="om_late", images=("img_b",))
    assert [h["cap"] for h in rig.pending()["items"]] == [MR.CAP_SEND, "calendar.create_event"]


def test_naming_someone_else_in_a_notice_thread_does_not_fall_back_to_its_sender(rig, tmp_path):
    # Red check: the notice mail used as a clue unconditionally → cannot find Jamie, yet drafts to the property address as the only candidate
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_1": {
        "category": "gmail.home", "title": "物业:天花板掉皮要上报", "body": "-", "ts": 1,
        "mail": {"from_addr": _gm.NOREPLY, "message_id": _gm.CEIL_ID, "subject": "ACME COURT - Ceiling Repairs"}}}))
    rig.run.parse = {"send": True, "terms": ["Jamie"], "topic": []}
    assert rig.say("给 Jamie 发个邮件说下周见", mid="om_2", root="om_1") == "mail-compose"
    assert rig.pending() is None and rig.fs.cards == [] and "缺收件地址" in rig.fs.replies[-1][1]


# ---------------------------------------------------------------- dev-review round 2
def test_photos_given_back_never_cross_into_another_topic(tmp_path):
    img = [{"mid": "m", "key": "k"}]
    for top, origin, asking, taken in ((False, "om_a", "om_b", False), (False, "om_a", "", False), (False, "om_a", "om_a", True),
                                       (True, "om_1", "", True), (True, "om_1", "om_1", True), (True, "om_1", "om_b", False)):
        (tmp_path / MC.STATE_FILE).unlink(missing_ok=True)
        MC.note_images(tmp_path, img, 1000.0, origin, kept=True, top=top)
        assert bool(MC._recent(tmp_path, 1100.0, asking)) is taken, (top, origin, asking)


def test_new_address_is_not_overridden_by_the_pending_draft(rig):
    rig.say()
    entry = rig.pending()
    assert MC.pinned_from(entry, "改短一点") and MC.pinned_from(entry, f"发给 {_gm.PAUL} 的那封改短")
    assert MC.pinned_from(entry, "另写一封给 bob@x.com 说下周见") == {} and MC.revise_block(entry, "给 bob@x.com 写") == ""


def test_late_photo_never_goes_onto_another_letter_in_the_topic(rig):
    # Red check: looking only at "pending contains a send" → the old item's images written into another mail later attached in the same thread
    rig.say(images=("img_a",))
    path = rig.tmp / "pending.json"
    pend = json.loads(path.read_text())
    pend["om_1"]["items"] = [{"cap": MR.CAP_SEND, "args": {"to": "jamie@x.com", "body": "hi", "subject": "hi"}}]
    path.write_text(json.dumps(pend))
    rig.say("", mid="om_late", images=("img_b",))
    assert "attachments" not in rig.pending()["items"][0]["args"] and len(rig.fs.cards) == 1


def test_resume_after_card_posted_does_not_draft_again(rig):
    # Red check: resume redrafts → new body, new request id; after the original card is confirmed it can send again
    rig.say()
    job = MC._job(rig.tmp, "om_1")
    env = B.mail_env(rig.fs, rig.reg, rig.ex, rig.tmp, time.time, "lark_bot", ALEX)
    drafts = len([t for t in rig.run.tasks if t.name == "elsa-mail-draft"])
    cand = job["candidate"]
    assert MC.propose(env, "om_1", cand, job["ask"]) == (True, "")
    rig.click(1, "确认")
    assert MC.propose(env, "om_1", cand, job["ask"]) == (True, "")
    assert len([t for t in rig.run.tasks if t.name == "elsa-mail-draft"]) == drafts and len(rig.fs.cards) == 1


def test_candidate_buttons_follow_the_checkpoint_and_carry_the_topic(rig):
    rig.run.parse["topic"] = []
    rig.say()
    card = rig.fs.cards[0][1]
    acts = next(el for el in card["elements"] if el.get("tag") == "action")["actions"]
    assert len(acts) == 3 and {a["value"]["key"] for a in acts} == {"om_1"}
    hooks = MC.Hooks(type("E", (), {"st": rig.tmp})())            # resume: no candidates on the instance, buttons from the count in state
    buttons = [{"value": {"choice": c.key}} for c in hooks.choices]
    made = hooks.card({"candidates": [{"to": "a@x.com"}], "key": "k"}, buttons, "")
    assert [a["value"]["choice"] for a in made["elements"][-1]["actions"]] == ["c1", "none"]


def test_pick_button_waits_behind_unprocessed_messages_of_the_topic():
    from feishu_bot import listener as L

    class Busy:
        def when_idle(self, key, fn):
            assert key == "om_1"
            return False, None
    resp, job = L.claim_card({"value": {MC.BUTTON: "mc-x", "key": "om_1"}}, Busy(), lambda: ("resp", None))
    assert job is None and resp != "resp"


def test_half_read_original_mail_is_not_drafted(tmp_path, monkeypatch):
    MC._put_job(tmp_path, "om_1", {"ask": "mc-a", "src": "om_1"})
    env = type("E", (), {"st": tmp_path, "read": lambda self, c, p: {"found": True, "complete": False, "incomplete": "没读全"}})()
    ok, msg = MC.propose(env, "om_1", {"to": "a@x.com", "message_id": "<a@x>"}, "mc-a")
    assert not ok and "没读全" in msg


def test_correction_arriving_mid_way_posts_no_old_draft(rig):
    cancelled = {"on": False}
    real = rig.run.__class__.__call__

    def run(task, chain=None, **kw):
        if task.name == "elsa-mail-draft":
            cancelled["on"] = True
        return real(rig.run, task, chain, **kw)
    B.RUN_AGENT = run
    assert rig.say(cancelled=lambda: cancelled["on"]) == "superseded"
    assert rig.fs.cards == [] and rig.pending() is None


def test_rejected_candidate_card_releases_the_request(rig):
    from gideon.connectors.feishu import FeishuError
    rig.run.parse["topic"] = []

    def reject(mid, card, **kw):
        e = FeishuError("bad card")
        e.api = True
        raise e
    rig.fs.reply_card = reject
    rig.say(images=("img_a",))
    assert "候选卡没发出去" in rig.fs.replies[-1][1] and MC._job(rig.tmp, "om_1")["status"] == "closed"


def test_too_many_photos_in_total_are_reported_not_attached(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(G, "MAX_ATTACH_BYTES", 30)
    a, b = G.save_attachment(b"\xff\xd8\xff" + b"a" * 20), G.save_attachment(b"\xff\xd8\xff" + b"b" * 20)
    assert MC._merge([a], [b]) == ([a], 1) and MC._merge([], [a]) == ([a], 0)


def test_naming_another_sender_in_a_notice_thread_searches_for_them():
    mail = {"from_addr": "office@classportal.example", "from_name": "Example Dance", "subject": "receipt"}
    assert MC.names_other("回一下 Strata 那封邮件", mail) and not MC.names_other("回一下 Example 那封邮件", mail)
    assert not MC.names_other("帮我回老师说收到了", mail)


# ---------------------------------------------------------------- dev-review round 3
def test_late_photo_only_goes_onto_its_own_letter_on_a_shared_card(rig):
    rig.say(images=("img_a",))
    path = rig.tmp / "pending.json"
    pend = json.loads(path.read_text())
    pend["om_1"]["items"].append({"cap": MR.CAP_SEND, "args": {"to": "jamie@x.com", "body": "hi", "subject": "hi"}})
    path.write_text(json.dumps(pend))
    rig.say("", mid="om_late", images=("img_b",))
    first, second = rig.pending()["items"]
    assert len(first["args"]["attachments"].split(",")) == 2 and "attachments" not in second["args"]


def test_thread_with_only_my_own_mail_can_still_be_drafted(tmp_path):
    MC._put_job(tmp_path, "om_1", {"ask": "mc-a", "src": "om_1"})
    own = {"message_id": "<a@x>", "read": True, "cut": False, "text": "hi"}
    env = type("E", (), {"st": tmp_path, "run_agent": Runner(), "superseded": lambda self: True, "read": lambda self, c, p: {
        "found": True, "complete": False, "incomplete": "线程里没有对方的来信", "messages": [own]}})()
    cand = {"to": "a@x.com", "message_id": "<a@x>", "via": "to"}
    assert MC.propose(env, "om_1", cand, "mc-a") == (False, MC.SUPERSEDED)          # passes the "not fully read" gate
    for bad in ({"read": False}, {"cut": True}):            # red check: not checking whether the mail being replied to was fully read → drafts without the body
        own.update({"read": True, "cut": False, **bad})
        ok, msg = MC.propose(env, "om_1", cand, "mc-a")
        assert not ok and "没读全" in msg


def test_address_in_a_noreply_thread_reply_stays_with_the_dialogue():
    assert MC.has_address("帮我回邮件给 bob@x.com") and not MC.intent("帮我回邮件给 bob@x.com")


def test_odd_model_output_falls_back_to_code_terms():
    run = Runner()
    run.parse = {"send": True, "terms": 7, "topic": True}
    assert MC.parse_request("帮我给Strata那个邮件发个邮件", run)["terms"] == ["Strata"]


def test_idle_pick_button_is_claimed_outside_the_burst_lock():
    from feishu_bot import listener as L
    held = []

    class Idle:
        def when_idle(self, key, fn):
            held.append(True)
            out = fn()
            held.pop()
            return True, out
    resp, job = L.claim_card({"value": {MC.BUTTON: "mc-x", "key": "om_1"}}, Idle(), lambda: (list(held), None))
    assert resp == []


# ---------------------------------------------------------------- dev-review round 2 (after commit)
def test_old_photos_do_not_ride_on_a_later_letter_to_the_same_person(rig):
    rig.say(images=("img_a",))
    path = rig.tmp / "pending.json"
    pend = json.loads(path.read_text())
    del pend["om_1"]["items"][0]["args"]["attachments"]          # another mail written after the old one was sent: same person, same thread, no images
    path.write_text(json.dumps(pend))
    rig.say("", mid="om_late", images=("img_b",))
    assert "attachments" not in rig.pending()["items"][0]["args"] and len(rig.fs.cards) == 1


def test_restart_while_fetching_photos_still_attaches_them(rig):
    rig.say("", mid="om_img", images=("img_a",))
    real = rig.fs.message_resource

    def die(mid, key, kind="image"):
        raise KeyboardInterrupt
    rig.fs.message_resource = die
    env = B.mail_env(rig.fs, rig.reg, rig.ex, rig.tmp, time.time, "lark_bot", ALEX)
    msg = {"message_id": "om_1", "text": SAY, "images": []}
    with pytest.raises(KeyboardInterrupt):
        MC._prepare_job(env, msg, "om_1")
    rig.fs.message_resource = real
    assert len(MC._prepare_job(env, msg, "om_1")["attachments"]) == 1 and MC._recent(rig.tmp, time.time(), "") == []


def test_only_the_named_word_decides_whether_it_is_someone_else():
    mail = {"from_addr": "noreply@strata.example", "from_name": "EXAMPLE STRATA", "subject": "Ceiling Repairs"}
    assert MC.names_other("回一下 Alice 那封邮件,说 ceiling 修好了", mail)


# ---------------------------------------------------------------- second acceptance: follow-up in the same thread (real message shape)
FOLLOW = "你再去找找应该可以找到我说的是哪个邮件的 完事你给我一个发给哪个邮箱发什么内容的草稿"


def raw_post(mid, text, images, sender_type="user"):
    """Shape of a real message: rich text, two images each in its own paragraph + one text paragraph."""
    rows = [[{"tag": "img", "image_key": k}] for k in images] + [[{"tag": "text", "text": text}]]
    return {"message_id": mid, "msg_type": "post", "body": {"content": json.dumps({"title": "", "content": rows})},
            "sender": {"sender_type": sender_type, "id": ALEX}, "thread_id": "omt_1"}


def broken_card(rig, key="om_1"):
    """The card attached by the chat path: has a recipient, not on the original thread, no images."""
    entry = {"ts": time.time(), "src": key, "pid": "pc-old", "actor": "alex", "rid": "r", "card_mid": "om_old",
             "shown_ts": time.time(), "items": [{"cap": MR.CAP_SEND, "args": {"to": _gm.PAUL, "body": "I can send photos",
                                                                             "subject": "Ceiling"}}]}
    (rig.tmp / "pending.json").write_text(json.dumps({key: entry}))
    return entry


def test_replay_follow_up_in_the_mail_topic_goes_through_compose_with_the_photos(rig):
    # Red check: follow-ups recognised only as "给 X 发邮件" → plain chat (rig.llm called), card without images or thread, old card still tappable
    rig.fs.raw["om_1"] = raw_post("om_1", SAY, ["img_a", "img_b"])
    old = broken_card(rig)
    assert rig.say(FOLLOW, mid="om_2", root="om_1") == "mail-compose"
    assert rig.llm.seen == [] and rig.w.smtp_msgs == []
    args = rig.pending()["items"][0]["args"]
    assert args["to"] == _gm.PAUL and args["in_reply_to"] == _gm.CEIL_ID and len(args["attachments"].split(",")) == 2
    assert sorted(rig.fs.fetched) == [("om_1", "img_a"), ("om_1", "img_b")]
    draft = next(t for t in rig.run.tasks if t.name == "elsa-mail-draft")
    assert "掉墙皮" in draft.prompt and "哪个邮件" in draft.prompt
    assert json.loads((rig.tmp / "cards_done.json").read_text())[old["pid"]] == "cancelled"
    assert rig.fs.updates[0][0] == "om_old" and "已取消" in text_of(rig.fs.updates[0][1])
    assert rig.fs.replies == []                                   # the reply is the new card itself
    resp, job = B.handle_card_action({"sender": ALEX, "message_id": "om_old", "value": {
        "act": "confirm", "pid": old["pid"], "key": "om_1", "rid": "r"}}, fs=rig.fs, reg=rig.reg, executor=rig.ex, state=rig.tmp)
    assert job is None and "处理过" in resp["toast"]["content"] and rig.w.smtp_msgs == []


def test_follow_up_with_a_live_card_only_reroutes_to_search_again(rig):
    # Red check: rewording while a card is pending also reroutes → revision searches again; "重新找" not rerouted → follow-up falls back to chat
    rig.say(images=("img_a",))
    searches = len(rig.w.queries)
    assert rig.say("草稿改短一点", mid="om_2", root="om_1") == "mail-compose"
    assert len(rig.w.queries) == searches and rig.llm.seen == []          # revision ⛔ no re-search
    assert rig.say("再找找是不是另一个邮件", mid="om_3", root="om_1") == "mail-compose"
    assert len(rig.w.queries) > searches and rig.llm.seen == []
    assert len(rig.pending()["items"][0]["args"]["attachments"].split(",")) == 1


def test_follow_up_after_the_letter_went_out_is_left_to_dialogue(rig):
    # Red check: still rerouting after sending → another send card for the same mail, old photos attached again
    rig.say(images=("img_a",))
    rig.click(1, "确认")
    rig.llm = FakeLlm({"content": "发给了 Paul。"})
    assert rig.say("刚才那个草稿发给哪个邮箱了", mid="om_2", root="om_1") == "replied"
    assert len(rig.fs.cards) == 1 and len(rig.w.smtp_msgs) == 1


@pytest.mark.parametrize("root", [
    raw_post("om_1", "这是我家天花板", ["img_a"]),                        # opening is not a send request
    raw_post("om_1", SAY, ["img_a"], sender_type="app"),                   # notification card sent by the bot
])
def test_follow_up_only_counts_in_a_topic_alex_opened_with_a_mail_request(rig, root):
    rig.fs.raw["om_1"] = root
    rig.llm = FakeLlm({"content": "好的"})
    rig.say(FOLLOW, mid="om_2", root="om_1")
    assert rig.llm.seen and rig.fs.cards == [] and rig.w.queries == []


@pytest.mark.parametrize("text,live,expected", [
    (FOLLOW, False, True), ("怎么没带图", False, True), ("草稿呢", False, True), ("做", False, False),
    ("取消", False, False), ("先别发了", False, False), ("天花板这种一般多久能修好", False, False),
    ("发给 a@b.com 吧,草稿不变", False, False), ("改短一点", True, False), ("草稿里加一句周末在家", True, False),
    ("不是这个邮件,再找找", True, True),
])
def test_follow_up_judgement(text, live, expected):
    assert MC.follow_up(text, live) is expected


def test_dialogue_never_hangs_a_send_without_the_thread_in_a_mail_topic(rig):
    # Red check: without the fallback → when the line misses the follow-up rule, chat attaches a send card without images or original thread
    rig.fs.raw["om_1"] = raw_post("om_1", SAY, ["img_a", "img_b"])
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": _gm.PAUL, "subject": "Ceiling", "body": "Hi Paul"}), {"content": "好"})
    assert not MC.follow_up("就给 Paul Lane 吧", False)
    assert rig.say("就给 Paul Lane 吧", mid="om_2", root="om_1") == "mail-compose"
    args = rig.pending()["items"][0]["args"]
    assert args["in_reply_to"] == _gm.CEIL_ID and len(args["attachments"].split(",")) == 2 and rig.w.smtp_msgs == []


def test_dialogue_send_keeps_the_photos_of_this_message(rig):
    # Red check: without the fallback → images in the same message, the chat card has no attachment
    assert not MC.intent("这两张转告一下物业")
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": _gm.PAUL, "subject": "Ceiling", "body": "Hi Paul"}), {"content": "好"})
    rig.say("这两张转告一下物业", images=("img_a", "img_b"))
    assert len(rig.pending()["items"][0]["args"]["attachments"].split(",")) == 2 and rig.w.smtp_msgs == []


def test_dialogue_send_is_not_hung_when_a_photo_cannot_be_fetched(rig):
    # Red check: attaching a card when images cannot be fetched → one tap sends mail missing images
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": _gm.PAUL, "subject": "Ceiling", "body": "Hi Paul"}), {"content": "好"})
    rig.say("这张转告一下物业", images=("missing",))
    assert rig.pending() is None and rig.fs.cards == [] and "没带上" in rig.fs.replies[-1][1]


# ---------------------------------------------------------------- review of the follow-up rerouting
def test_a_letter_to_someone_else_in_the_topic_does_not_inherit_the_request_or_photos(rig):
    # Red check: the named path carries thread words and images unconditionally → the mail to Jamie carries ceiling photos
    rig.say(images=("img_a",))
    rig.run.parse = {"send": True, "terms": ["Jamie"], "topic": []}
    fetched = len(rig.fs.fetched)
    rig.say("给 Jamie 发个邮件说下周见", mid="om_2", root="om_1")
    job = MC._job(rig.tmp, "om_1")
    assert job["images"] == [] and "掉墙皮" not in job["text"] and len(rig.fs.fetched) == fetched
    assert rig.pending() is None and "上一张确认卡已作废" in rig.fs.replies[-1][1]      # nobody found: the old card is not left tappable either


def test_same_target_named_again_keeps_the_photos(rig):
    rig.fs.raw["om_1"] = raw_post("om_1", SAY, ["img_a"])
    assert rig.say("给 Strata 那个邮件发个邮件说越掉越多了", mid="om_2", root="om_1") == "mail-compose"
    assert len(rig.pending()["items"][0]["args"]["attachments"].split(",")) == 1


def test_asking_who_the_live_card_goes_to_does_not_search_again(rig):
    rig.say()
    rig.llm = FakeLlm({"content": "发给 Paul。"})
    assert rig.say("这封草稿发给哪个邮箱", mid="om_2", root="om_1") == "replied" and len(rig.fs.cards) == 1
    assert rig.pending()


def test_after_a_revised_card_is_sent_the_topic_is_done(rig):
    # Red check: swapping the card without syncing the card id → asking about the draft after sending reattaches a mail with old images
    rig.say(images=("img_a",))
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": _gm.PAUL, "body": "shorter"}), {"content": "改好了"})
    rig.say("改短一点", mid="om_2", root="om_1")
    rig.say("做", mid="om_3", root="om_1")
    assert len(rig.w.smtp_msgs) == 1
    cards = len(rig.fs.cards)
    rig.llm = FakeLlm({"content": "发给了 Paul。"})
    assert rig.say("刚才那个草稿呢", mid="om_4", root="om_1") == "replied" and len(rig.fs.cards) == cards


def test_revision_with_a_new_photo_keeps_old_and_adds_new(rig):
    rig.say(images=("img_a",))
    rig.say("改短一点,加上这张", mid="om_2", root="om_1", images=("img_b",))
    assert len(rig.pending()["items"][0]["args"]["attachments"].split(",")) == 2


def test_a_name_that_only_shares_a_word_is_another_matter():
    # Red check: comparing only the first word → "Property Beta" reuses Property Alpha's words and photos
    topic = {"text": "给 Property Alpha 发个邮件说漏水"}
    assert MC.same_matter("给 Property Alpha 那个邮件发个邮件说又漏了", topic)
    assert not MC.same_matter("给 Property Beta 发个邮件", topic) and not MC.same_matter("给 a@b.com 发,Alpha 那件事", topic)


def test_late_photo_still_lands_after_a_revision_added_one(rig):
    # Red check: swap records only the card id not attachments → images added later do not recognise this mail and are not merged
    rig.say(images=("img_a",))
    rig.say("改短一点,加上这张", mid="om_2", root="om_1", images=("img_b",))
    assert len(MC._job(rig.tmp, "om_1")["attachments"]) == 2
    rig.say("", mid="om_late", images=("img_c",), root="om_1")
    assert len(rig.pending()["items"][0]["args"]["attachments"].split(",")) == 3


# ---------------------------------------------------------------- leftovers from the whole-section re-review
def test_photo_sent_in_chat_does_not_join_a_letter_asked_for_in_a_topic(rig):
    # Red check: images outside the thread merged into "the latest item" → another thread's mail gets unrelated photos
    rig.say(images=("img_a",), mid="om_2", root="om_topic")
    rig.say("", mid="om_late", images=("img_b",))
    assert len(rig.pending("om_topic")["items"][0]["args"]["attachments"].split(",")) == 1 and len(rig.fs.cards) == 1


def test_a_name_inside_another_name_is_another_matter():
    # Red check: substring name match → redirecting to Ann still carries Joanne's words and photos
    topic = {"text": "给 Joanne 发个邮件说漏水"}
    assert not MC.same_matter("给 Ann 发个邮件", topic) and MC.same_matter("给 Joanne 那个邮件发个邮件说又漏了", topic)


def test_revising_a_new_mail_keeps_its_photos(rig):
    # Red check: a new mail on no thread is not pinned → the revised card loses attachments
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": "bob@x.com", "subject": "Leak", "body": "Hi Bob"}), {"content": "好"})
    rig.say("发给 bob@x.com 说漏水", images=("img_a",))
    before = rig.pending()["items"][0]["args"]
    assert before["attachments"] and "in_reply_to" not in before
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": "bob@x.com", "body": "Hi Bob, shorter"}), {"content": "改好了"})
    rig.say("改短一点", mid="om_2", root="om_1")
    after = rig.pending()["items"][0]["args"]
    assert {k: after.get(k) for k in ("to", "attachments", "subject")} == {k: before[k] for k in ("to", "attachments", "subject")}
    assert after["body"] == "Hi Bob, shorter"


def test_mail_left_out_takes_its_calendar_action_with_it(rig):
    # Red check: only removing the mail → confirming the remaining card changes the calendar directly (it should wait for the mail to arrive)
    env = B.mail_env(rig.fs, rig.reg, rig.ex, rig.tmp, time.time, "lark_bot", ALEX)

    def gone(mid, key, kind="image"):
        raise RuntimeError("403")
    rig.fs.message_resource = gone
    held = [{"cap": MR.CAP_SEND, "args": {"to": "a@x.com"}}, {"cap": "calendar.create_event", "args": {}},
            {"cap": "backlog.add", "args": {}}]
    assert "日历操作也没挂" in MC.ensure_images(env, held, [{"mid": "m", "key": "k"}])
    assert [h["cap"] for h in held] == ["backlog.add"]


def notice_ctx(tmp_path, sender=_gm.NOREPLY):
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_1": {
        "category": "gmail.home", "title": "物业通知", "body": "-", "ts": 1,
        "mail": {"from_addr": sender, "message_id": _gm.CEIL_ID, "subject": "ACME COURT - Ceiling Repairs"}}}))


def test_reply_to_an_explicit_address_in_a_noreply_thread_is_not_pinned_to_the_notice(rig, tmp_path):
    # Red check: pre-reading and pinning the notice sender as before → the model's address overwritten by noreply
    notice_ctx(tmp_path)
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": "bob@x.com", "subject": "Leak", "body": "Hi Bob"}), {"content": "好"})
    rig.say("帮我回邮件给 bob@x.com 说漏水", mid="om_2", root="om_1")
    assert rig.pending()["items"][0]["args"]["to"] == "bob@x.com"


def test_name_in_the_notice_subject_is_not_the_sender():
    # Red check: a name in the subject taken as sender → "回一下 Alice 那封" replies to the property manager
    assert MC.names_other("回一下 Alice 那封邮件", {"from_addr": "office@pm.com", "from_name": "PM", "subject": "Alice 's leak"})


def test_old_picker_dies_once_another_letter_is_hung_in_the_topic(rig):
    # Red check: the picker card checks only the request id → after a new draft, the old button redrafts and overwrites the new card
    rig.run.parse["topic"] = []
    rig.say()
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": "bob@x.com", "subject": "Leak", "body": "Hi Bob"}), {"content": "好"})
    rig.say("发给 bob@x.com 吧", mid="om_2", root="om_1")
    assert rig.pending()["items"][0]["args"]["to"] == "bob@x.com"
    drafts = len([t for t in rig.run.tasks if t.name == "elsa-mail-draft"])
    rig.click(1, _gm.PAUL)
    assert rig.pending()["items"][0]["args"]["to"] == "bob@x.com"
    assert len([t for t in rig.run.tasks if t.name == "elsa-mail-draft"]) == drafts


def test_switching_to_another_address_voids_the_old_card_even_if_no_new_one(rig):
    # Red check: the old card swapped only once the new one attaches → when the new draft fails, the old-recipient one is still tappable
    rig.say()
    rig.run.body = ""                                                    # the new draft cannot be produced
    rig.say("改发给 bob@x.com", mid="om_2", root="om_1")
    assert rig.pending() is None and "旧确认卡已作废" in rig.fs.replies[-1][1]
    rig.click(1, "确认")
    assert rig.w.smtp_msgs == []
    assert MC.retargets("抄一下 bob@x.com 写进正文", _gm.PAUL) == "" and MC.retargets(f"发给 {_gm.PAUL} 改短", _gm.PAUL) == ""


def test_restart_between_new_card_and_job_record_still_recognises_both(rig):
    # Red check: new attachments recorded before swapping the card (or not recorded the other way round) → unrecognised after a mid-way restart, the image-less old card stays tappable
    rig.say(images=("img_a",))
    env = B.mail_env(rig.fs, rig.reg, rig.ex, rig.tmp, time.time, "lark_bot", ALEX)
    msg = {"message_id": "om_late", "images": [{"mid": "om_late", "key": "img_b"}]}
    real = rig.fs.reply_card

    def die(mid, card, **kw):
        raise KeyboardInterrupt
    rig.fs.reply_card = die
    with pytest.raises(KeyboardInterrupt):
        MC.late_images(env, msg)
    rig.fs.reply_card = real
    assert MC.late_images(env, msg) == ""                          # replay: still swaps to the card with two
    assert len(rig.pending()["items"][0]["args"]["attachments"].split(",")) == 2
    job = MC._job(rig.tmp, "om_1")
    assert len(job["attachments"]) == 2 and "next" not in job and job["pid"] == rig.pending()["pid"]


def test_pg_checkpoint_never_holds_old_mail_text(rig):
    # Red check: old mails from search results enter state → plaintext mail (possibly credentials) lands in the NAS checkpoint DB
    old = _gm.mail(f"Alex <{G.USER}>", "nora@strata.example", "Gate", "<w-m@x>", "Strata door password is hunter2secret")
    rig.w.boxes[G.SENT] = {500: old}
    rig.run.parse["topic"] = []
    rig.say()
    with MC._checkpoints() as cp:
        _snap, vals = MC.DG.peek(MC.build(MC.Hooks(None), cp), MC.FLOW, MC.ask_id("om_1"))
    assert vals["candidates"] and "hunter2secret" not in json.dumps(vals["candidates"])


def test_calendar_half_of_a_compose_sentence_is_said_not_dropped(rig):
    # Red check: the fast path returns directly → the calendar action in the same sentence vanishes silently
    rig.say("帮我给Strata那个邮件发个邮件说天花板掉皮,顺便建个日历提醒")
    assert rig.pending() and "日历那部分这次没做" in rig.fs.replies[-1][1]


def test_picker_card_older_than_its_photos_says_so_instead_of_drafting(rig):
    # Red check: images purged yet a "带 1 张图" confirm card is produced; tapping confirm cannot send
    rig.run.parse["topic"] = []
    rig.say(images=("img_a",))
    for f in G.attach_dir().iterdir():
        f.unlink()
    rig.click(1, _gm.PAUL)
    assert rig.pending() is None and "图已经过期" in text_of(rig.fs.updates[-1][1])


def test_slow_checkpoint_store_answers_the_click_in_time(rig, monkeypatch):
    # Red check: waiting synchronously for the DB in the callback → Feishu 3 s timeout
    import threading
    rig.run.parse["topic"] = []
    rig.say()
    gate, real = threading.Event(), MC.CHECKPOINTS
    monkeypatch.setattr(MC, "CLICK_BUDGET", 0.05)

    @contextlib.contextmanager
    def slow(flow):
        gate.wait(5)
        with real(flow) as cp:
            yield cp
    monkeypatch.setattr(MC, "CHECKPOINTS", slow)
    env = B.mail_env(rig.fs, rig.reg, rig.ex, rig.tmp, time.time, B.PRINCIPAL_KIND, ALEX)
    value = next(a["value"] for el in rig.fs.cards[0][1]["elements"] if el.get("tag") == "action"
                 for a in el["actions"] if _gm.PAUL in a["text"]["content"])
    resp, job = MC.handle_action(env, {"value": value, "message_id": "om_card1"}, is_owner=True)
    assert "有点慢" in resp["toast"]["content"] and job is not None and rig.pending() is None
    gate.set()
    job()
    assert rig.pending()["items"][0]["args"]["to"] == _gm.PAUL


def test_pick_click_does_not_overtake_a_correction_that_arrived_during_the_read():
    # Red check: releasing the lock during the DB read and enqueuing directly after → a correction arriving meanwhile queues behind the old pick, old draft attached first
    from feishu_bot import listener as L
    put, idle = [], iter([True, False])

    class Burst:
        def when_idle(self, key, fn):
            return (True, fn()) if next(idle) else (False, None)
    resp, job = L.claim_card({"value": {MC.BUTTON: "mc-x", "key": "om_1"}}, Burst(), lambda: ("resp", lambda: None), put.append)
    assert put == [] and job is None and resp != "resp"


# ---------------------------------------------------------------- leftovers from the re-review (batch two)
def test_someone_named_with_the_same_first_name_is_another_person():
    # Red check: comparing only the first word / substring → "回一下 Alice Wong 那封" replies to Alice Chen
    mail = {"from_addr": "alice.chen@x.com", "from_name": "Alice Chen"}
    assert MC.names_other("回一下 Alice Wong 那封邮件", mail) and not MC.names_other("回一下 Alice 那封邮件,说 ok", mail)


def test_a_name_only_mentioned_in_the_first_request_is_another_matter():
    # Red check: searching the new name in the whole old request → the mail to Bob carries Alice's item words and photos
    assert not MC.same_matter("给 Bob 发个邮件", {"text": "给 Alice 发个邮件说 Bob 家漏水"})


def test_switching_by_name_drops_the_pin_but_a_mentioned_address_keeps_it(rig):
    # Red check: "改发给 Bob" still pins the old recipient; mentioning another address in the body drops all attachments and the thread
    rig.say(images=("img_a",))
    entry = rig.pending()
    assert MC.pinned_from(entry, "改发给 Bob") == {}
    assert MC.pinned_from(entry, "正文补上我朋友的邮箱 friend@x.com")["attachments"]
    rig.say("改发给 Bob", mid="om_2", root="om_1")
    assert "旧确认卡已作废" in rig.fs.replies[-1][1] and rig.pending() is None
    rig.say("bob@x.com", mid="om_3", root="om_1")                       # replying with an address: draft on with the words and photos
    args = rig.pending()["items"][0]["args"]
    assert args["to"] == "bob@x.com" and args["attachments"] == entry["items"][0]["args"]["attachments"]


def test_chat_photo_does_not_ride_into_a_request_made_inside_a_topic(rig):
    # Red check: images sent alone in chat pulled into an item started in any thread → confirm card only shows a count, unrelated private photo sent
    rig.say("", mid="om_img", images=("img_b",))
    rig.say(images=("img_a",), mid="om_2", root="om_topic")
    assert len(rig.pending("om_topic")["items"][0]["args"]["attachments"].split(",")) == 1


def test_noreply_notice_is_never_pinned_even_when_the_parser_says_not_mail(rig, tmp_path):
    # Red check: parsing says not a send → falls back to chat, still pinning the unread address as recipient
    notice_ctx(tmp_path)
    rig.run.parse = {"send": False, "terms": [], "topic": []}
    rig.llm = FakeLlm(*[{"content": "好的"}] * 4)
    assert rig.say("帮我回这个", mid="om_2", root="om_1") == "replied" and rig.pending() is None


def test_dialogue_send_pinned_to_another_mail_goes_back_to_compose(rig):
    # Red check: looking only at whether in_reply_to exists → pinned to another recent mail from the same person, photos go to the wrong thread
    rig.w.boxes[G.ALL][200] = _gm.mail(f"Paul <{_gm.PAUL}>", G.USER, "Lunch", "<lunch@x>", "lunch?")
    rig.fs.raw["om_1"] = raw_post("om_1", SAY, ["img_a"])
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": _gm.PAUL, "body": "Hi Paul"}), {"content": "好"})
    assert rig.say("就给 Paul Lane 吧", mid="om_2", root="om_1") == "mail-compose"
    assert rig.pending()["items"][0]["args"]["in_reply_to"] == _gm.CEIL_ID


def test_earlier_photos_join_an_explicit_address_letter_when_asked(rig):
    # Red check: fallback takes only this message and the thread's original images → "附上刚才的照片" yields a card with no attachment
    rig.say("", mid="om_img", images=("img_a",))
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": "bob@x.com", "subject": "Leak", "body": "Hi Bob"}), {"content": "好"})
    rig.say("给 bob@x.com 发邮件,附上刚才的照片", mid="om_2")
    assert rig.pending("om_2")["items"][0]["args"]["attachments"]


def test_my_own_sent_mail_must_be_read_whole_even_with_an_earlier_inbound(tmp_path):
    # Red check: one old incoming mail counts as fully read → drafts although the mail to reply to was not read
    MC._put_job(tmp_path, "om_1", {"ask": "mc-a", "src": "om_1"})
    env = type("E", (), {"st": tmp_path, "read": lambda self, c, p: {
        "found": True, "complete": True, "messages": [{"message_id": "<a@x>", "read": True, "cut": True}]}})()
    ok, msg = MC.propose(env, "om_1", {"to": "a@x.com", "message_id": "<a@x>", "via": "to"}, "mc-a")
    assert not ok and "没读全" in msg


def test_another_address_still_unpins_a_revision_unless_it_is_body_content(rig):
    # Red check: only "给 x@" adjacent recognised → "改发给 Bob <bob@x.com>" "邮箱 bob@x.com" still pinned to the old recipient
    rig.say(images=("img_a",))
    entry = rig.pending()
    for text in ("改发给 Bob <bob@x.com>", "收件人不对,邮箱 bob@x.com"):
        assert MC.pinned_from(entry, text) == {}, text
    assert MC.retargets("改发给 Bob <bob@x.com>", _gm.PAUL) == "bob@x.com"
    assert MC.pinned_from(entry, "正文里加上我的邮箱 me2@x.com")


def test_two_letter_surnames_tell_people_apart():
    # Red check: dropping two-letter words → Alice Wu and Alice Li count as one person
    assert not MC.same_matter("给 Alice Li 发个邮件", {"text": "给 Alice Wu 发个邮件说漏水"})
    assert MC.names_other("回一下 Alice Li 那封邮件", {"from_name": "Alice Wu", "from_addr": "aw@x.com"})


def test_attached_earlier_photo_is_not_reused_by_the_next_letter(rig):
    # Red check: not removing from the staging pool after attaching → carried again by the next mail that mentions photos
    rig.say("", mid="om_img", images=("img_a",))
    rig.llm = FakeLlm(call("gmail__send_reply", {"to": "bob@x.com", "subject": "Leak", "body": "Hi Bob"}), {"content": "好"})
    rig.say("给 bob@x.com 发邮件,附上刚才的照片", mid="om_2")
    assert MC._recent(rig.tmp, time.time(), "") == []


def test_my_read_mail_is_drafted_even_if_an_older_inbound_is_not(tmp_path):
    # Red check: still judged by the old incoming mail's complete → refuses to draft although the mail being replied to was read fully
    MC._put_job(tmp_path, "om_1", {"ask": "mc-a", "src": "om_1"})
    env = type("E", (), {"st": tmp_path, "run_agent": Runner(), "superseded": lambda self: True, "read": lambda self, c, p: {
        "found": True, "complete": False, "incomplete": "要回的那封太大",
        "messages": [{"message_id": "<a@x>", "read": True, "cut": False}]}})()
    assert MC.propose(env, "om_1", {"to": "a@x.com", "message_id": "<a@x>", "via": "to"}, "mc-a") == (False, MC.SUPERSEDED)


def test_mail_compose_turn_keeps_real_receipts_for_doctor(rig):
    # The turn ring records only {"cap": …} → ability name recorded empty, this round's search / read receipts lost, review gets no evidence → red
    from gideon.doctor import store as DS
    assert rig.say(images=("img_a",)) == "mail-compose"
    [row] = DS.turns("om_1")
    calls = {c["cap"]: c for c in row["calls"]}
    assert set(calls) == {"gmail.search", "gmail.read_thread"}, row["calls"]
    assert calls["gmail.search"]["status"] == "succeeded" and _gm.PAUL in calls["gmail.search"]["proof"][0]
    assert "ACME COURT - Ceiling Repairs" in calls["gmail.read_thread"]["subjects"]
