# -*- coding: utf-8 -*-
"""Elsa writes a new mail and sends it through Alex's Gmail. Sam as requester / own other mailbox / several recipients / revision / file attachments / no expiry.
Reuses test_mailcompose's setup: real executor + fake Gmail + fake Feishu + fake runner + in-memory checkpoints."""
from __future__ import annotations

import dataclasses
import importlib
import json
import time

import pytest

from feishu_bot import bot as B
from feishu_bot import mailcompose as MC, mailnew as MN
from gideon.agents.base import AgentResult
from gideon.config import Principal
from gideon.connectors import gmail as G

_t = importlib.import_module("feishu_bot.test_mailcompose")
_tb = importlib.import_module("feishu_bot.test_bot")
_gm = importlib.import_module("tests.test_gmail_find")
ALEX, SAM, OTHER = _tb.ALEX, "ou_sam", "alex.alt@example.com"
reg = _tb.reg
ASK = "给我另一个邮箱发一封邮件,附上这张图,说下周三晚上见"
PDF = b"%PDF-1.4\n" + b"strata" * 40


class Fs(_t.Fs):
    def __init__(self):
        super().__init__()
        self.sent, self.uploads, self.items, self.files = [], [], [], {"file_1": PDF}

    def send_text(self, open_id, text, *, key, id_type="open_id"):
        self.sent.append((open_id, text))
        return {"message_id": f"om_dm{len(self.sent)}", "thread_id": ""}

    def upload_image(self, data, filename="image.jpg"):
        self.uploads.append(filename)
        return f"img_up{len(self.uploads)}"

    def thread_items(self, thread_id, limit=40):
        return self.items

    def message_resource(self, mid, key, kind="image"):
        if kind == "file":
            return self.files[key]
        return super().message_resource(mid, key)


class Rig(_t.Rig):
    def __init__(self, tmp_path, reg, monkeypatch, world=None):
        reg = dataclasses.replace(reg, principals=reg.principals + (Principal("feishu", SAM, "sam"),))
        super().__init__(tmp_path, reg, monkeypatch, world)
        self.fs = Fs()
        self.run.parse = {"send": True, "terms": ["Paul"], "topic": [], "names": [], "cc_names": []}

    def say(self, text, mid="om_1", images=(), files=(), root="", sender=ALEX, chat="p2p", thread="", **kw):
        e = _tb.ev(text, mid=mid, sender=sender, **kw)
        e.update(root_id=root, thread_id=thread, chat_type=chat, images=[{"mid": mid, "key": k} for k in images],
                 files=[{"mid": mid, "key": k, "name": n} for k, n in files])
        if images:
            e["msg_type"] = "post" if text else "image"
        if files and not text:
            e["msg_type"] = "file"
        if chat == "group":
            e["mention_ids"] = ["ou_elsa"]
        return B.handle_event(e, fs=self.fs, reg=self.reg, executor=self.ex, llm_factory=lambda: self.llm, state=self.tmp)

    def card(self, label="确认"):
        """Index of the last confirm card carrying that button (for click)."""
        for i in range(len(self.fs.cards), 0, -1):
            if any(label in a["text"]["content"] for el in self.fs.cards[i - 1][1]["elements"]
                   if el.get("tag") == "action" for a in el["actions"]):
                return i
        raise AssertionError("no confirm card")

    def args(self, key="om_1"):
        return self.pending(key)["items"][0]["args"]

    def last_update(self, mid):
        return json.dumps([c for m, c in self.fs.updates if m == mid][-1], ensure_ascii=False)


@pytest.fixture
def rig(tmp_path, reg, monkeypatch):
    monkeypatch.setattr(B, "_self_ids", lambda fs, live=True: {"ou_elsa"})
    return Rig(tmp_path, reg, monkeypatch)


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False)


# ---------------------------------------------------------------- Alex: a Chinese mail with a picture to his other mailbox
def test_chinese_mail_with_a_photo_to_my_other_mailbox(rig):
    # Red check: "我另一个邮箱" not recognised -> searches contacts / falls back to chat; picture missing; sent without confirm
    assert rig.say(ASK, images=("img_a",)) == "mail-compose"
    a = rig.args()
    assert a["to"] == OTHER and len(a["attachments"].split(",")) == 1 and MN.CJK_RE.search(a["body"] + a["subject"])
    card = dumps(rig.fs.cards[-1][1])
    assert "✅ 确认发送" in card and "❌ 不发" in card and OTHER in card and a["subject"] in card
    assert "img_up1" in card and "收件人" in card and "不过期" in card
    assert rig.w.smtp_msgs == [] and rig.llm.seen == [] and rig.w.queries == []      # address given: ⛔ no search, and ⛔ no chat model
    rig.click(rig.card(), "确认")
    (rcpts, msg), = rig.w.smtp_msgs
    assert rcpts == [OTHER] and [p.get_payload(decode=True) for p in msg.iter_attachments()] == [_gm.JPG]
    assert "附件 1 个" in dumps(rig.fs.updates) + dumps(rig.fs.replies)


def test_mail_to_myself_follows_the_instruction_language(tmp_path, reg, monkeypatch):
    # seen live: the other mailbox had sent English mail before -> a Chinese instruction was written in English
    old = _gm.mail(OTHER, G.USER, "hi", "<self1@x>", "Just a note to myself in English.")
    rig = Rig(tmp_path, reg, monkeypatch, _gm.World(mails=(old,)))
    rig.say(ASK)
    assert "用中文写" in rig.run.tasks[-1].prompt and MN.CJK_RE.search(rig.args()["body"])


def test_the_same_picture_sent_twice_is_attached_once(rig, monkeypatch):
    monkeypatch.setitem(_t.PHOTOS, "img_dup", _gm.JPG)
    rig.say(ASK, images=("img_a", "img_dup"))
    assert len(rig.args()["attachments"].split(",")) == 1


def test_several_recipients_and_copy(rig):
    rig.say("给 a@example.com 和 b@example.com 发一封邮件,抄送 c@example.com,说周三见")
    a = rig.args()
    assert a["to"] == "a@example.com,b@example.com" and a["cc"] == "c@example.com"
    rig.click(rig.card(), "确认")
    assert rig.w.smtp_msgs[0][0] == ["a@example.com", "b@example.com", "c@example.com"]


def test_a_mail_card_never_expires(rig, monkeypatch):
    # Red check: keeping the 24 h / 30 min limit -> the button or "做" two days later can't send
    rig.say(ASK)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3 * 86400)
    rig.click(rig.card(), "确认")
    assert len(rig.w.smtp_msgs) == 1


def test_typed_confirm_still_works_hours_later(rig, monkeypatch):
    rig.say(ASK, root="")
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 5 * 3600)
    assert rig.say("做", mid="om_2", root="om_1") != "model-blocked"
    assert len(rig.w.smtp_msgs) == 1


def test_drafting_that_fails_is_said_and_nothing_is_hung(rig):
    rig.run.body = ""
    rig.say(ASK)
    assert rig.pending() is None and rig.w.smtp_msgs == [] and "没起草出来" in rig.fs.replies[-1][1]


def test_local_chat_model_is_never_needed(rig):
    # seen live: with the local model down the reply was "can't see the photo". The send path ⛔ never goes through the chat model
    def down():
        raise AssertionError("sending must not call the chat model")

    rig.llm = None
    e = _tb.ev(ASK, mid="om_1")
    e.update(root_id="", thread_id="", images=[{"mid": "om_1", "key": "img_a"}])
    assert B.handle_event(e, fs=rig.fs, reg=rig.reg, executor=rig.ex, llm_factory=down, state=rig.tmp) == "mail-compose"
    assert rig.args()["attachments"]


# ---------------------------------------------------------------- file attachments
def test_a_file_sent_before_the_sentence_goes_along(rig):
    assert rig.say("", mid="om_f", files=(("file_1", "租约.pdf"),)) == "mail-attachment"
    assert B.NOTED_FILE in rig.fs.replies[-1][1]
    rig.say("给我另一个邮箱发一封邮件,附上刚才的文件", mid="om_2")
    rig.click(rig.card(), "确认")
    atts = list(rig.w.smtp_msgs[0][1].iter_attachments())
    assert [a.get_filename() for a in atts] == ["租约.pdf"] and atts[0].get_payload(decode=True) == PDF


def test_pictures_posted_earlier_in_the_same_topic_go_along(rig):
    rig.fs.items = [{"message_id": "om_p", "msg_type": "image", "sender": {"id": ALEX, "sender_type": "user"},
                     "body": {"content": json.dumps({"image_key": "img_b"})}}]
    rig.say("给我另一个邮箱发一封邮件,附上这张照片", mid="om_2", root="om_p", thread="omt_9")
    assert len(rig.args("om_p")["attachments"].split(",")) == 1


# ---------------------------------------------------------------- Sam as requester
def test_sam_asks_alex_confirms_and_sam_sees_the_state(rig):
    # Red check: Sam can tap it / card posted to Sam / result not written back to the status card
    assert rig.say("给 pm@strata.example 发一封邮件,说周三见", sender=SAM) == "mail-compose"
    (dm_to, dm_text), = rig.fs.sent
    assert dm_to == ALEX and "Sam" in dm_text
    status_mid, status = "om_card1", dumps(rig.fs.cards[0][1])
    assert rig.fs.cards[0][0] == "om_1" and "等 Alex 确认" in status and '"action"' not in status
    assert rig.fs.cards[1][0] == "om_dm1" and "Sam" in dumps(rig.fs.cards[1][1])
    rig.click(rig.card(), "确认", sender=SAM)
    assert rig.w.smtp_msgs == [] and rig.pending("om_dm1")
    assert rig.say("做", mid="om_2", root="om_dm1", sender=SAM) != "confirmed"
    assert rig.w.smtp_msgs == []
    rig.click(rig.card(), "确认", sender=ALEX)
    assert len(rig.w.smtp_msgs) == 1 and "已发送" in rig.last_update(status_mid)


def test_alex_declining_is_written_back_to_sam(rig):
    rig.say("给 pm@strata.example 发一封邮件,说周三见", sender=SAM)
    rig.click(rig.card("不发"), "不发", sender=ALEX)
    assert rig.w.smtp_msgs == [] and "Alex 没发" in rig.last_update("om_card1")


def test_sam_from_the_family_group(rig):
    rig.say("给 pm@strata.example 发一封邮件,说周三见", sender=SAM, chat="group", mid="om_g")
    assert rig.fs.cards[0][0] == "om_g" and '"action"' not in dumps(rig.fs.cards[0][1])
    assert rig.fs.sent[0][0] == ALEX and rig.fs.cards[1][0] == "om_dm1"


def test_a_stranger_cannot_start_a_mail(rig):
    rig.say("给 pm@strata.example 发一封邮件,说周三见", sender="ou_mia")
    assert rig.pending() is None and rig.fs.sent == [] and rig.w.smtp_msgs == []


# ---------------------------------------------------------------- recipients: let him pick when unsure
def test_named_recipient_with_several_candidates_is_chosen_by_button(rig):
    rig.run.parse = {"send": True, "terms": ["Strata"], "topic": [], "names": ["Strata"], "cc_names": []}
    rig.say("给 Strata 发一封邮件,说周三见")
    assert rig.pending() is None and rig.w.smtp_msgs == []
    picker = dumps(rig.fs.cards[-1][1])
    assert _gm.PAUL in picker and "nora@strata.example" in picker
    rig.click(len(rig.fs.cards), _gm.PAUL)
    assert rig.args()["to"] == _gm.PAUL and rig.w.smtp_msgs == []


def test_nobody_found_asks_for_the_address_then_continues(rig):
    rig.run.parse = {"send": True, "terms": ["Zed"], "topic": [], "names": ["Zed"], "cc_names": []}
    rig.say("给 Zed 发一封邮件,附上这张图,说周三见", images=("img_a",))
    assert rig.pending() is None and "邮箱" in rig.fs.replies[-1][1]
    rig.say("zed@example.com", mid="om_2", root="om_1")
    a = rig.args()
    assert a["to"] == "zed@example.com" and len(a["attachments"].split(",")) == 1


# ---------------------------------------------------------------- revision
def test_revision_makes_a_new_card_and_voids_the_old(rig):
    rig.say(ASK, images=("img_a",))
    first = rig.card()
    old = rig.pending()
    rig.run.body = "改过的正文"
    assert rig.say("改一下:客气一点,去掉附件,抄送 c@example.com", mid="om_2", root="om_1") == "mail-compose"
    a = rig.args()
    assert "改过的正文" in a["body"] and a["cc"] == "c@example.com" and "attachments" not in a and a["to"] == OTHER
    assert a["subject"] == "天花板掉皮"                                    # subject follows the new draft, ⛔ not stuck on the old one
    assert rig.pending()["pid"] != old["pid"] and "客气一点" in rig.run.tasks[-1].prompt
    rig.click(first, "确认")
    assert rig.w.smtp_msgs == []
    rig.click(rig.card(), "确认")
    assert len(rig.w.smtp_msgs) == 1


def test_revision_of_tongs_draft_by_sam_updates_both_cards(rig):
    rig.say("给 pm@strata.example 发一封邮件,说周三见", sender=SAM)
    rig.run.body = "改过的正文"
    rig.say("改一下:说周四见", mid="om_2", root="om_1", sender=SAM)
    assert "改过的正文" in rig.args("om_dm1")["body"] and rig.fs.cards[-1][0] == "om_dm1"
    assert "改过的正文" in rig.last_update("om_card1") and rig.w.smtp_msgs == []


def test_an_ordinary_sentence_is_not_a_mail(rig):
    rig.llm = _tb.FakeLlm({"content": "好的"})
    assert rig.say("明天天气怎么样") != "mail-compose"
    assert rig.pending() is None and rig.run.tasks == []


# ---------------------------------------------------------------- criteria
@pytest.mark.parametrize("text, to, cc", [
    ("发给 a@x.com,抄送 b@y.com", ["a@x.com"], ["b@y.com"]),
    ("给 a@x.com 发封邮件,cc c@z.com 说一下", ["a@x.com"], ["c@z.com"]),
    ("给 a@x.com 发邮件,正文里写上我的邮箱 me@x.com", ["a@x.com"], []),
])
def test_explicit_recipients(text, to, cc):
    assert MN.explicit_recipients(text) == (to, cc)


@pytest.mark.parametrize("text, yes", [
    (ASK, True), ("发封邮件到我邮箱", True), ("给 a@x.com 发邮件说好", True),
    ("给 a@x.com 发封邮件问他周三有空吗", True),
    ("帮我回 a@x.com 那封邮件", False), ("给 a@x.com 发邮件了吗", False), ("有没有给 a@x.com 发过邮件", False), ("先别给 a@x.com 发邮件", False), ("把这个发邮件给我", False),
])
def test_direct_intent(text, yes):
    assert MN.direct_intent(text) is yes


@pytest.mark.parametrize("instruction, theirs, lang", [
    ("用英文说周三见", [], "en"), ("写中文", ["Hello there"], "zh"), ("说周三见", ["See you, Paul"], "en"),
    ("说周三见", [], "zh"), ("say hi", [], "en"),
])
def test_language(instruction, theirs, lang):
    assert MN.language(instruction, theirs) == lang


@pytest.mark.parametrize("data", [{"subject": "", "body": "x"}, {"subject": "s", "body": ""}, {"subject": "s", "body": "english only"}])
def test_unusable_draft_is_rejected(data):
    assert MN.usable(data, "zh") == {}


def test_draft_returns_nothing_when_every_engine_fails():
    assert MN.draft("p", "zh", lambda task: AgentResult(ok=False, backend="qwen", data=None)) == {}


def test_no_digest_names_on_the_card(rig):
    rig.say(ASK, images=("img_a",))
    stored = rig.args()["attachments"]
    assert G.FILE_ATT_RE.fullmatch(stored) and stored not in dumps(rig.fs.cards[-1][1])
    assert MC.live_letter(B.mail_env(rig.fs, rig.reg, rig.ex, rig.tmp, time.time, "feishu", ALEX), "om_1")[0] == "om_1"


# ---------------------------------------------------------------- dev-review round 1
def test_an_address_inside_the_message_is_not_a_recipient():
    assert MN.explicit_recipients("给 Alice 发邮件,说请联系 support@example.com") == ([], [])
    assert MN.explicit_recipients("给 a@x.com 发邮件,把 support@y.com 写上") == (["a@x.com"], [])
    assert MN.explicit_recipients("zed@example.com") == (["zed@example.com"], [])
    assert MN.explicit_recipients("抄送给 b@y.com") == ([], ["b@y.com"])
    assert MN.explicit_recipients("email bob@x.com about lunch") == (["bob@x.com"], [])
    assert MN.revised_recipients("改一下:抄送改成 new@x.com", ["a@x.com"], ["old@x.com"]) == (["a@x.com"], ["new@x.com"])
    assert MN.revised_recipients("改一下:抄送加上 new@x.com", ["a@x.com"], ["old@x.com"])[1] == ["old@x.com", "new@x.com"]


def test_attachments_do_not_cross_between_group_and_private_chat(rig):
    rig.say("", mid="om_g", images=("img_a",), chat="group", chat_id="oc_family")
    rig.say("给我另一个邮箱发一封邮件,附上刚才的照片", mid="om_2")
    assert "attachments" not in rig.args("om_2")


def test_a_new_mail_while_a_card_is_pending_is_not_a_revision(rig):
    rig.say(ASK, images=("img_a",))
    rig.say("给 bob@example.com 发一封邮件,主题是报价", mid="om_2", root="om_1")
    a = rig.args()
    assert a["to"] == "bob@example.com" and "attachments" not in a


def test_dropping_a_recipient_voids_the_old_card_even_if_redraft_fails(rig):
    rig.say("给 a@example.com 发一封邮件,抄送 c@example.com,说周三见")
    first = rig.card()
    rig.run.body = ""
    rig.say("改一下:去掉抄送", mid="om_2", root="om_1")
    assert rig.pending() is None and "作废" in rig.fs.replies[-1][1]
    rig.click(first, "确认")
    assert rig.w.smtp_msgs == []


def test_someone_elses_card_in_the_group_topic_cannot_be_changed(rig):
    rig.say("给 a@example.com 发一封邮件,说周三见", mid="om_g", chat="group")
    old = rig.pending("om_dm1")
    rig.say("改一下:说周四见", mid="om_2", root="om_g", chat="group", sender=SAM)
    assert rig.pending("om_dm1") == old


def test_status_card_does_not_reveal_what_was_looked_up(rig):
    rig.run.parse = {"send": True, "terms": ["Strata"], "topic": ["ceiling", "plaster"], "names": [], "cc_names": []}
    rig.say("帮我给Strata那个邮件发个邮件说天花板掉墙皮", sender=SAM)
    status = dumps(rig.fs.cards[0][1])
    assert _gm.PAUL not in status and "ACME COURT" not in status and "Alex 那边确认" in status
    assert rig.fs.cards[1][0] == "om_dm1" and _gm.PAUL in dumps(rig.fs.cards[1][1])
    assert rig.fs.cards[1][1]["elements"][-2]["actions"][0]["value"]["okey"] == "om_1"


def test_alex_typing_confirm_updates_tongs_status_card(rig):
    rig.say("给 pm@strata.example 发一封邮件,说周三见", sender=SAM)
    rig.say("做", mid="om_2", root="om_dm1")
    assert len(rig.w.smtp_msgs) == 1 and "已发送" in rig.last_update("om_card1")


def test_a_new_version_from_sam_replaces_the_card_in_alexs_chat(rig):
    rig.say("给 pm@strata.example 发一封邮件,说周三见", sender=SAM)
    first = rig.card()
    rig.run.parse = {"send": True, "terms": ["Zed"], "topic": [], "names": ["Zed"], "cc_names": []}
    rig.say("再找找,给 Zed 发邮件", mid="om_2", root="om_1", sender=SAM)
    rig.click(first, "确认")
    assert rig.w.smtp_msgs == []


def test_replying_with_the_missing_address_keeps_the_others(rig):
    rig.run.parse = {"send": True, "terms": [], "topic": [], "names": ["Zed"], "cc_names": ["Zed"]}
    rig.say("给 a@example.com 发一封邮件,抄送 Zed,说周三见")
    assert rig.pending() is None
    rig.say("zed@example.com", mid="om_2", root="om_1")
    a = rig.args()
    assert a["to"] == "a@example.com" and a["cc"] == "zed@example.com"


def test_card_is_not_claimed_while_the_origin_topic_is_busy():
    from feishu_bot.burst import Burst
    b = Burst.__new__(Burst)
    b._pending, b._out = {}, {"om_1|ou_sam": 1}
    assert b._busy(("om_dm1", "om_1")) and not b._busy(("om_dm1", "om_2"))


def test_a_file_in_the_batch_does_not_unmention_the_sentence():
    from feishu_bot.burst import merge_events
    got = merge_events([{"message_id": "a", "msg_type": "file", "text": "", "mention_ids": [], "files": [{"key": "k"}]},
                        {"message_id": "b", "msg_type": "text", "text": "发邮件", "mention_ids": ["ou_elsa"]}])
    assert got["part_mention_ids"] == [["ou_elsa"]] and got["files"]


# ---------------------------------------------------------------- dev-review round 2
def test_a_file_and_the_sentence_sent_in_one_burst(rig):
    # Red check: the merged header contains "回复" -> treated as a reply, dropped into normal chat, file lost too
    from feishu_bot.burst import merge_events
    got = merge_events([
        {**_tb.ev("", mid="om_f"), "root_id": "", "thread_id": "", "msg_type": "file", "chat_type": "p2p",
         "files": [{"mid": "om_f", "key": "file_1", "name": "租约.pdf"}]},
        {**_tb.ev("给 a@example.com 发一封邮件,附上这个文件,说周三见", mid="om_2"), "root_id": "", "thread_id": ""}])
    assert B.handle_event(got, fs=rig.fs, reg=rig.reg, executor=rig.ex, llm_factory=lambda: rig.llm, state=rig.tmp) == "mail-compose"
    a = rig.args("om_2")
    assert a["to"] == "a@example.com" and a["attachments"] and "in_reply_to" not in a and MN.CJK_RE.search(a["body"])


@pytest.mark.parametrize("change, to, cc", [
    ("去掉 b@x.com", ["a@x.com"], ["c@x.com"]),
    ("不要 c@x.com 抄送了", ["a@x.com", "b@x.com"], []),
    ("把 d@x.com 抄送上", ["a@x.com", "b@x.com"], ["c@x.com", "d@x.com"]),
    ("抄送一份给 d@x.com", ["a@x.com", "b@x.com"], ["c@x.com", "d@x.com"]),
    ("cc 给 d@x.com", ["a@x.com", "b@x.com"], ["c@x.com", "d@x.com"]),
])
def test_removing_and_copying_addresses(change, to, cc):
    assert MN.revised_recipients(change, ["a@x.com", "b@x.com"], ["c@x.com"]) == (to, cc)


def test_a_name_followed_by_its_address_is_not_searched():
    assert MN.needs(["张三"], [], ["zhang@x.com"], "给张三 zhang@x.com 发邮件") == []
    assert MN.needs(["John"], [], ["j.smith@x.com"], "给 John j.smith@x.com 发邮件") == []
    assert [n["q"] for n in MN.needs(["Tom"], [], ["customer@x.com"])] == ["Tom"]


@pytest.mark.parametrize("instruction, lang", [
    ("把中文改成英文", "en"), ("别用中文,用英文写", "en"), ("给中文学校发邮件,用英文写", "en"), ("改成中文", "zh"),
])
def test_the_language_asked_for_wins(instruction, lang):
    assert MN.language(instruction) == lang


def test_an_english_letter_may_name_a_chinese_person():
    assert MN.usable({"subject": "Hi", "body": "Dear Sir, please ask 王伟 to call me back about the lease."}, "en")


def test_no_attachments_means_none_even_if_one_was_just_sent(rig):
    rig.say("", mid="om_img", images=("img_a",))
    rig.say("给我另一个邮箱发一封邮件,不带附件,说周三见", mid="om_2")
    assert "attachments" not in rig.args("om_2")


def test_another_group_member_does_not_inherit_the_request(rig):
    rig.say("给 a@example.com 发一封邮件,附上这张图", mid="om_g", chat="group", images=("img_a",))
    env = B.mail_env(rig.fs, rig.reg, rig.ex, rig.tmp, time.time, "feishu", SAM, requester="sam", away=True)
    assert MC.topic_request(env, {"sender": SAM, "root_id": "om_g", "text": "给我也发一封"}, "om_g") is None


def test_sam_cancels_from_the_origin_topic(rig):
    rig.say("给 pm@strata.example 发一封邮件,说周三见", sender=SAM)
    card = rig.card()
    rig.say("取消", mid="om_2", root="om_1", sender=SAM)
    assert "作废" in rig.fs.replies[-1][1] and rig.pending("om_dm1") is None
    rig.click(card, "确认")
    assert rig.w.smtp_msgs == []


def test_replies_to_sam_never_carry_looked_up_addresses(rig):
    rig.run.parse = {"send": True, "terms": ["Strata"], "topic": ["ceiling", "plaster"], "names": [], "cc_names": []}
    rig.say("帮我给Strata那个邮件发个邮件说天花板掉墙皮", sender=SAM)
    rig.say("改发给 Alice", mid="om_2", root="om_1", sender=SAM)
    assert "作废" in rig.fs.replies[-1][1] and _gm.PAUL not in rig.fs.replies[-1][1]


def test_a_long_message_id_stays_readable_on_the_wire():
    from gideon.connectors import gmail_send as S
    irt = "<" + "A" * 90 + "@namprd01.prod.outlook.com>"
    msg = S.build_message({"to": ["a@x.com"], "cc": [], "subject": "Re: x", "body": "hi"},
                          orig={"message_id": irt, "references": ""}, msgid="<m@gmail.com>", files=[])
    assert f"In-Reply-To: {irt}".encode() in bytes(msg)
