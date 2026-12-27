# -*- coding: utf-8 -*-
"""Leftover review fixes of sending mail on their behalf: wrong / missed recipients, leaks / races / crossed items when others initiate, attachments and revision follow-ups.
Reuses the test_mailsend rig (real executor + fake Gmail / Feishu / runner)."""
from __future__ import annotations

import importlib
import time

import pytest

from feishu_bot import bot as B
from feishu_bot import mailcompose as MC, mailnew as MN, mailreply as MR
from gideon.connectors import feishu as F
from gideon.connectors import gmail as G
from gideon.connectors import gmail_send as S

_s = importlib.import_module("feishu_bot.test_mailsend")
_tb, _gm, _t = _s._tb, _s._gm, _s._t
ALEX, SAM, OTHER, ASK, PDF, dumps = _s.ALEX, _s.SAM, _s.OTHER, _s.ASK, _s.PDF, _s.dumps
reg, rig = _s.reg, _s.rig
MAIL_SAM = "给 pm@strata.example 发一封邮件,说周三见"


def raw_say(rig, text, mid, root="", sender=ALEX, **extra):
    e = _tb.ev(text, mid=mid, sender=sender)
    e.update(root_id=root, thread_id="", chat_type="p2p", images=[], files=[], **extra)
    return B.handle_event(e, fs=rig.fs, reg=rig.reg, executor=rig.ex, llm_factory=lambda: rig.llm, state=rig.tmp)


def env_for(rig, requester="alex", away=False):
    return B.mail_env(rig.fs, rig.reg, rig.ex, rig.tmp, time.time, "feishu", ALEX if requester == "alex" else SAM,
                      requester=requester, away=away)


# ---------------------------------------------------------------- recipients
@pytest.mark.parametrize("text, to, cc", [
    ("给 a@example.com 发邮件,说请转给 b@example.com", ["a@example.com"], []),
    ("给 a@example.com 发封邮件说周三见,抄送 c@example.com", ["a@example.com"], ["c@example.com"]),
    ("帮我发个邮件说明一下情况,发给 b@example.com", ["b@example.com"], []),
    ("把这个说明书发给 a@example.com", ["a@example.com"], []),
    ("给 o'connor@example.com 发邮件", [], []),
    ("给 'a@example.com' 发邮件", ["a@example.com"], []),
])
def test_recipients_are_neither_taken_from_the_message_nor_cut_off(text, to, cc):
    # Red check: "请转给 b@" in the body enters the list; o'connor@ truncated to connor@
    assert MN.explicit_recipients(text) == (to, cc)


def test_a_truncated_address_is_reported_not_sent_to(rig):
    rig.say("给 o'connor@example.com 发一封邮件,说周三见")
    assert rig.pending() is None and "o'connor@example.com" in rig.fs.replies[-1][1]


@pytest.mark.parametrize("change, to, cc", [
    ("改一下:换成 b@x.com", ["b@x.com"], ["c@x.com"]),
    ("抄送换成 d@x.com", ["a@x.com", "e@x.com"], ["d@x.com"]),
    ("把 a@x.com 换成 b@x.com", ["b@x.com", "e@x.com"], ["c@x.com"]),
    ("正文里的联系邮箱改成 z@x.com", ["a@x.com", "e@x.com"], ["c@x.com"]),
])
def test_swapping_addresses(change, to, cc):
    assert MN.revised_recipients(change, ["a@x.com", "e@x.com"], ["c@x.com"]) == (to, cc)


@pytest.mark.parametrize("change", ["去掉抄送 a@x.com 和 b@x.com", "a@x.com、b@x.com 不用抄送了"])
def test_removing_two_addresses_removes_both(change):
    assert MN.revised_recipients(change, ["k@x.com"], ["a@x.com", "c@x.com"]) == (["k@x.com"], ["c@x.com"])


def test_words_inside_the_message_do_not_make_it_a_reply():
    assert not MN.refers_to_mail("给 Alice 发邮件,说请尽快回复")
    assert MN.direct_intent("给 a@x.com 发邮件,说请尽快回复")
    assert MN.refers_to_mail("回复一下 Paul 那封邮件,说好的")


def test_nobody_is_silently_dropped_from_a_long_list(rig):
    names = ["Amy", "Bob", "Cat", "Dan", "Eve"]
    assert [n["q"] for n in MN.needs(names[:3], names[3:], [])] == names
    assert MC.MAX_PEOPLE == S.MAX_RECIPIENTS
    rig.run.parse = {"send": True, "terms": [], "topic": [], "names": [f"N{i}x" for i in range(11)], "cc_names": []}
    rig.say("给这些人发一封邮件,抄送 c@example.com,说周三见")
    assert rig.pending() is None and "最多 10 个" in rig.fs.replies[-1][1]


def test_another_letter_is_not_the_answer_to_the_missing_address(rig):
    # Red check: the previous item's recipients / words / attachments are reused
    rig.run.parse = {"send": True, "terms": ["Zed"], "topic": [], "names": ["Zed"], "cc_names": []}
    rig.say("给 Zed 发一封邮件,附上这张图,说周三见", images=("img_a",))
    rig.run.parse = {"send": True, "terms": [], "topic": [], "names": [], "cc_names": []}
    rig.say("另给 b@example.com 发一封新邮件,说周五见", mid="om_2", root="om_1")
    a = rig.args()
    assert a["to"] == "b@example.com" and "attachments" not in a and "周三" not in rig.run.tasks[-1].prompt


def test_notification_topic_new_mail_to_several_people_gets_a_card(rig):
    root_mail = {"from_addr": "news@example.org", "from_name": "News", "message_id": "<n@x.y>"}
    e = {**_tb.ev("给 a@example.com 和 b@example.com 发一封邮件,说周三见", mid="om_2"), "root_id": "om_root", "thread_id": ""}
    got = B.mail_request(env_for(rig), e, "om_root", rig.tmp, root_mail)
    assert got and got[1] == "mail-compose" and rig.args("om_root")["to"] == "a@example.com,b@example.com"


# ---------------------------------------------------------------- initiated by someone else: races / leaks / crossed items
def test_typed_confirm_waits_while_the_origin_topic_has_unprocessed_words(rig):
    rig.say(MAIL_SAM, sender=SAM)
    assert raw_say(rig, "做", "om_2", root="om_dm1", busy=lambda topic: topic == "om_1") == "model-blocked"
    assert rig.w.smtp_msgs == [] and rig.pending("om_dm1")
    raw_say(rig, "做", "om_3", root="om_dm1", busy=lambda topic: False)
    assert len(rig.w.smtp_msgs) == 1


def test_alexs_private_edits_do_not_reach_the_requester(rig):
    rig.say(MAIL_SAM, sender=SAM)
    rig.run.body = "只给我自己看的新内容"
    rig.say("改一下:加一句", mid="om_2", root="om_dm1")
    status = rig.last_update("om_card1")
    assert "只给我自己看" in rig.args("om_dm1")["body"] and "只给我自己看" not in status and "Alex 改过稿" in status
    rig.run.body = "又改一版"
    rig.say("改一下:说周四见", mid="om_3", root="om_1", sender=SAM)          # revised from a draft containing Alex's text, still not synced
    assert "又改一版" not in rig.last_update("om_card1")


def test_status_card_hides_looked_up_addresses_inside_subject_and_body():
    card = dumps(MN.status_card({"requester": "sam", "mode": "new", "instruction": "给 Paul 发邮件",
                                 "subject": "给 paul@x.com", "body": "抄给 paul@x.com"}, "waiting"))
    assert "paul@x.com" not in card and "Alex 那边的地址" in card


def test_replying_to_an_old_status_card_does_not_cancel_the_current_letter(rig):
    rig.say(MAIL_SAM, sender=SAM)
    raw_say(rig, "取消", "om_2", root="om_1", sender=SAM, parent_id="om_old_status")
    assert rig.pending("om_dm1") and "不是现在这封" in rig.fs.replies[-1][1]
    raw_say(rig, "取消", "om_3", root="om_1", sender=SAM, parent_id="om_card1")
    assert rig.pending("om_dm1") is None


def test_two_people_in_one_group_topic_keep_their_own_cards(rig):
    # Red check: items stored by thread only → the first person's cancel withdraws someone else's / cannot withdraw
    rig.say(MAIL_SAM, sender=SAM, chat="group", mid="om_g")
    rig.say("给 b@example.com 发一封邮件,说周五见", mid="om_2", root="om_g", chat="group")
    assert rig.pending("om_dm1") and rig.pending("om_dm2")
    rig.say("取消", mid="om_3", root="om_g", chat="group", sender=SAM)
    assert rig.pending("om_dm1") is None and rig.pending("om_dm2")


def test_a_cancel_button_still_updates_the_requester_after_a_restart(rig):
    rig.say(MAIL_SAM, sender=SAM)
    index = rig.card("不发")
    value = next(a["value"] for el in rig.fs.cards[index - 1][1]["elements"] if el.get("tag") == "action"
                 for a in el["actions"] if "不发" in a["text"]["content"])
    B.handle_card_action({"sender": ALEX, "value": value, "message_id": f"om_card{index}"}, fs=rig.fs, reg=rig.reg,
                         executor=rig.ex, state=rig.tmp)          # job not run = restart
    assert not any(m == "om_card1" for m, _ in rig.fs.updates)
    assert B.recover_executions(rig.tmp, fs=rig.fs, reg=rig.reg, executor=rig.ex) == 1
    assert "Alex 没发" in rig.last_update("om_card1")


@pytest.mark.parametrize("stage", ["draft", "hold"])
def test_a_failing_redraft_still_voids_a_card_whose_copy_was_removed(rig, monkeypatch, stage):
    rig.say("给 a@example.com 发一封邮件,抄送 c@example.com,说周三见")

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(*((MN, "draft") if stage == "draft" else (B.ConfirmGate, "execute")), boom)
    rig.say("改一下:去掉抄送", mid="om_2", root="om_1")
    assert rig.pending() is None and "作废" in rig.fs.replies[-1][1]


# ---------------------------------------------------------------- attachments and follow-ups
def test_a_file_uploaded_after_the_card_can_be_added(rig):
    rig.say(ASK)
    rig.say("", mid="om_f", root="om_1", files=(("file_1", "租约.pdf"),))
    rig.say("改一下:附上刚才那个文件", mid="om_2", root="om_1")
    assert [G.original_name(n) for n in rig.args()["attachments"].split(",")] == ["租约.pdf"]


def test_asking_for_a_file_that_is_not_there_is_said_on_the_card(rig):
    rig.say(ASK)
    rig.say("改一下:附上刚才那个文件", mid="om_2", root="om_1")
    assert "没找到新的" in dumps(rig.fs.cards[-1][1])


def test_pictures_already_in_another_letter_do_not_tag_along(rig):
    rig.fs.items = [{"message_id": "om_p", "msg_type": "image", "sender": {"id": ALEX, "sender_type": "user"},
                     "body": {"content": '{"image_key": "img_b"}'}}]
    rig.say("给我另一个邮箱发一封邮件,附上这张照片", mid="om_2", root="om_p", thread="omt_9")
    rig.say("给 bob@example.com 发一封邮件,附上这张照片", mid="om_3", root="om_p", thread="omt_9", images=("img_a",))
    assert len(rig.args("om_p")["attachments"].split(",")) == 1
    rig.say("给 amy@example.com 发一封邮件,附上那张照片", mid="om_4", root="om_p", thread="omt_9")   # nothing else to attach = means that one
    assert rig.args("om_p")["attachments"]


def test_changing_the_person_keeps_the_latest_wording(rig):
    rig.say("给 a@example.com 发一封邮件,说周三见")
    rig.run.body = "改成周四了"
    rig.say("改一下:说周四见", mid="om_2", root="om_1")
    rig.say("改发给 Bob", mid="om_3", root="om_1")
    rig.say("bob@example.com", mid="om_4", root="om_1")
    assert rig.args()["to"] == "bob@example.com" and "上一版草稿" in rig.run.tasks[-1].prompt
    assert "改成周四了" in rig.run.tasks[-1].prompt


def test_a_revised_reply_card_still_names_the_thread(rig):
    rig.run.parse = {"send": True, "terms": ["Strata"], "topic": ["ceiling", "plaster"], "names": [], "cc_names": []}
    rig.say("帮我给Strata那个邮件发个邮件说天花板掉墙皮", sender=SAM)
    rig.say("改一下:客气一点", mid="om_2", root="om_dm1")
    assert "接这条线程" in dumps(rig.fs.cards[-1][1])


def test_a_reply_with_a_file_goes_through_gmail_send(rig):
    # Red check: a file stuffed into an image-only send_reply → the card attaches, rejected only on tap
    held = [{"cap": MR.CAP_SEND, "args": {"to": _gm.PAUL, "body": "Hi", "subject": "Re: x", "in_reply_to": _gm.CEIL_ID}}]
    assert MC.ensure_images(env_for(rig), held, [{"mid": "om_f", "key": "file_1", "name": "a.pdf"}]) == ""
    assert [h["cap"] for h in held] == [MR.CAP_NEW] and held[0]["args"]["attachments"]


def test_an_unknown_next_picker_is_not_success(rig, monkeypatch):
    MC._put_job(rig.tmp, "om_1", {"ask": "mc-1", "src": "om_1"})

    class Run:
        values = {"sent": "unknown"}

    monkeypatch.setattr(MC.FG, "run_thread", lambda *a, **k: Run())
    ok, why = MC.continue_search(env_for(rig), {"ask": "mc-1", "key": "om_1", "src": "om_1", "text": "t"},
                                 {"to": ["a@x.com"], "cc": [], "need": [{"q": "B", "cc": False}], "mode": "new"})
    assert not ok and "不确定" in why and MC._job(rig.tmp, "om_1")["ask"] == "mc-1"


def test_a_job_with_a_live_card_is_not_evicted(rig):
    MC._save(rig.tmp / "pending.json", {"t": {"pid": "pc-live"}})
    MC._put_job(rig.tmp, "old", {"pid": "pc-live"})
    for i in range(MC.KEEP_JOBS + 5):
        MC._put_job(rig.tmp, f"k{i}", {"pid": f"pc-{i}"})
    assert MC._job(rig.tmp, "old") and not MC._job(rig.tmp, "k0")


def test_the_same_bytes_under_two_names_do_not_eat_an_extra_slot(rig, monkeypatch):
    monkeypatch.setattr(MC, "MAX_IMAGES", 3)
    rig.fs.files = {"a": PDF, "b": PDF, "c": PDF + b"other"}
    refs = [{"mid": "m", "key": k, "name": f"{k.upper()}.pdf"} for k in ("a", "b", "a", "c")]
    names, failed = MC.save_images(rig.fs, refs)
    assert len(names) == 3 and failed == 0


def test_replacing_a_card_in_place_tells_the_earlier_requester(rig):
    rig.say(MAIL_SAM, sender=SAM)
    rig.say("给 b@example.com 发一封邮件,说周五见", mid="om_2", root="om_dm1")
    assert "换了新版" in rig.last_update("om_card1")


def test_thread_listing_without_a_next_page_token_is_not_complete(monkeypatch):
    client = F.Feishu.__new__(F.Feishu)
    monkeypatch.setattr(client, "_call", lambda *a, **k: {"items": [{"message_id": "a"}], "has_more": True})
    with pytest.raises(F.FeishuError):
        client.thread_items("omt_1")


def test_the_recorded_file_name_is_swapped_in_whole(monkeypatch, tmp_path):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    swapped = []
    real = G.os.replace
    monkeypatch.setattr(G.os, "replace", lambda a, b: (swapped.append(str(b)), real(a, b)))
    name = G.save_file(PDF, "合同.pdf")
    assert any(x.endswith(f"{name}.name") for x in swapped) and G.original_name(name) == "合同.pdf"


# ---------------------------------------------------------------- round 4 re-review
@pytest.mark.parametrize("text", [
    "给 bob@x.com 发邮件,请他把发票发给 amy@y.com", "send an email to bob@x.com asking him to forward it to amy@y.com",
])
def test_an_address_he_should_forward_to_is_not_a_recipient(text):
    assert MN.explicit_recipients(text) == (["bob@x.com"], [])


def test_adding_a_recipient_keeps_the_others():
    assert MN.revised_recipients("改一下:收件人加上 c@x.com", ["a@x.com"], []) == (["a@x.com", "c@x.com"], [])


@pytest.mark.parametrize("instruction, lang", [("别用英文", "zh"), ("改一下:不要用英文", "zh"), ("别用中文", "en")])
def test_a_banned_language_is_not_the_one_asked_for(instruction, lang):
    assert MN.language(instruction) == lang


def test_an_old_status_card_cannot_revise_the_current_letter(rig):
    rig.say(MAIL_SAM, sender=SAM)
    old = rig.pending("om_dm1")
    raw_say(rig, "改一下:说周四见", "om_2", root="om_1", sender=SAM, parent_id="om_old_status")
    assert rig.pending("om_dm1") == old and "不是现在这封" in rig.fs.replies[-1][1]


def test_redraft_keeps_the_other_items_on_the_card(rig):
    rig.say("给 a@example.com 发一封邮件,说周三见")
    entry = rig.pending()
    extra = {"cap": "calendar.create_event", "args": {"title": "周三见"}}
    MC._save(rig.tmp / "pending.json", {"om_1": {**entry, "items": [*entry["items"], extra]}})
    rig.say("改一下:说周四见", mid="om_2", root="om_1")
    assert [h["cap"] for h in rig.pending()["items"]] == [MR.CAP_NEW, extra["cap"]]


def test_a_failed_status_update_is_retried_after_restart(rig, monkeypatch):
    rig.say(MAIL_SAM, sender=SAM)
    real = rig.fs.update_card
    monkeypatch.setattr(rig.fs, "update_card", lambda mid, card: (_ for _ in ()).throw(RuntimeError("down")) if mid == "om_card1" else real(mid, card))
    rig.click(rig.card("不发"), "不发", sender=ALEX)
    monkeypatch.setattr(rig.fs, "update_card", real)
    assert B.recover_executions(rig.tmp, fs=rig.fs, reg=rig.reg, executor=rig.ex) == 1
    assert "Alex 没发" in rig.last_update("om_card1")


def test_replacing_recipients_is_not_appending():
    assert MN.revised_recipients("收件人换成 n@x.com,同时发给 s@x.com", ["a@x.com"], []) == (["n@x.com", "s@x.com"], [])


def test_a_domain_that_spells_a_speech_verb_does_not_start_the_message():
    assert MN.explicit_recipients("send an email to alice@asking.com and bob@example.com")[0] == ["alice@asking.com",
                                                                                                 "bob@example.com"]


def test_dropping_the_calendar_item_while_rewording(rig):
    rig.say("给 a@example.com 发一封邮件,说周三见")
    entry = rig.pending()
    MC._save(rig.tmp / "pending.json", {"om_1": {**entry, "items": [*entry["items"], {"cap": "calendar.create_event",
                                                                                      "args": {"title": "t"}}]}})
    rig.say("改一下:语气客气一点,取消日历操作", mid="om_2", root="om_1")
    assert [h["cap"] for h in rig.pending()["items"]] == [MR.CAP_NEW]


@pytest.mark.parametrize("text, attach", [("帮我回复,附上这个文件", True), ("帮我回复,文件仅供参考,不要附上", False)])
def test_when_a_batched_file_counts_as_an_attachment(text, attach):
    assert bool(MN.ADD_FILES_RE.search(text) and not MN.NO_ATTACH_RE.search(text)) is attach


def test_a_status_card_that_stays_broken_is_given_up_after_a_few_restarts(rig, monkeypatch):
    B.exec_cancelled(rig.tmp, {"pid": "pc-x", "mail": {"status_mid": "om_gone", "requester": "sam"}})
    monkeypatch.setattr(rig.fs, "update_card", lambda mid, card: (_ for _ in ()).throw(RuntimeError("gone")))
    for _ in range(B.OWED_TRIES):
        assert B.recover_executions(rig.tmp, fs=rig.fs, reg=rig.reg, executor=rig.ex) == 0
    assert B._load(B._exec_path(rig.tmp), {}) == {}


def test_swapping_an_address_in_the_text_keeps_the_recipient():
    assert MN.revised_recipients("把正文里的 a@x.com 换成 b@x.com", ["a@x.com"], []) == (["a@x.com"], [])


def test_rewording_in_the_same_sentence_does_not_stop_adding_a_recipient():
    assert MN.revised_recipients("把语气改成正式一点,收件人加上 c@x.com", ["a@x.com"], []) == (["a@x.com", "c@x.com"], [])


def test_an_address_after_a_slash_is_not_cut_off():
    assert MN.explicit_recipients("给 qa/ops@example.com 发邮件") == ([], [])


@pytest.mark.parametrize("change, to", [
    ("改用 n@x.com,同时发给 s@x.com", ["n@x.com", "s@x.com"]),
    ("改一下正文里的邮箱,把 a@x.com 换成 b@x.com", ["a@x.com", "k@x.com"]),
    ("正文里的地址改一下,收件人加上 c@x.com", ["a@x.com", "k@x.com", "c@x.com"]),
    ("把收件人名单里面的 a@x.com 换成 b@x.com", ["b@x.com", "k@x.com"]),
])
def test_text_words_do_not_move_the_recipients(change, to):
    assert MN.revised_recipients(change, ["a@x.com", "k@x.com"], []) == (to, [])
