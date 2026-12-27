# -*- coding: utf-8 -*-
"""Decision reply word list and removal of exit-text promises (`gideon.askwords`). Pure functions, no DB, no network."""
from __future__ import annotations

import pytest

from gideon import askwords as AW


@pytest.mark.parametrize("word", ["修", "做", "加", "可以", "好", "好的", "行", "修吧", "好的做吧", " 可以。", "OK"])
def test_yes_words_are_recognized(word):
    # acceptance: with a pending item in the topic these are accepted at once
    assert AW.is_yes(word) and not AW.is_no(word)


@pytest.mark.parametrize("word", ["取消", "不做", "撤", "撤了", "算了", "不用"])
def test_no_words_are_recognized(word):
    assert AW.is_no(word) and not AW.is_yes(word)


@pytest.mark.parametrize("text", ["做不做", "怎么修", "可以吗", "好像不对", "加个测试", "撤销哪条排期", "", "行不行"])
def test_questions_and_sentences_are_not_verdicts(text):
    assert not AW.is_yes(text) and not AW.is_no(text)


@pytest.mark.parametrize(("text", "kept"), [
    ("端口是通知接收端开的。回「修」我就建单派。", "端口是通知接收端开的。"),
    ("还没有这个能力。要不要加?回「加」我就建排期。", "还没有这个能力。要不要加?"),
    ("要是同意,回复『可以』我就执行。", ""),
    ("查到了原因,想做进去的话回个做我就排。", "查到了原因。"),
])
def test_strip_removes_the_promise_and_keeps_facts(text, kept):
    cleaned, removed = AW.strip_asks(text)
    assert cleaned == kept and len(removed) == 1


def test_strip_keeps_label_line_meaningful():
    text = "结论:可以登记。\n要你做什么:回「做」我就去登记。"
    assert AW.strip_asks(text)[0] == "结论:可以登记。\n要你做什么:不用回话。"
    assert AW.strip_asks(text, replace="点下面卡片上的按钮。")[0].endswith("要你做什么:点下面卡片上的按钮。")


@pytest.mark.parametrize("text", ["他回「做」之后就走了。", "群里老师说「好的」。", "这个接口回了「稍后再试」。", "周五 4 点上课。", ""])
def test_strip_leaves_reports_about_others_alone(text):
    assert AW.strip_asks(text) == (text, [])


def test_strip_never_edits_drafts_to_be_sent():
    # a draft to be sent is left untouched (even "回「好」我就…" inside it is text for the recipient)
    draft = "周五我来接。回「好」我就确认。"
    text = f"草稿如下:\n{draft}\n回「发」我就发。"
    cleaned, removed = AW.strip_asks(text, keep=(draft,))
    assert draft in cleaned and "回「发」" not in cleaned and len(removed) == 1


@pytest.mark.parametrize("word", ["做了", "修了", "加了", "执行了"])
def test_done_reports_are_not_authorization(word):
    # review: "做了" tells the bot the user finished it themself, ⛔ must not confirm the pending item
    assert not AW.is_yes(word)


def test_negated_mention_is_not_a_promise():
    text = "这条已经建单,你不用回「做」。"
    assert AW.strip_asks(text) == (text, [])


@pytest.mark.parametrize(("text", "want"), [
    ("回「做」我就重启服务,最多停 30 秒。", "点「确认」我就重启服务,最多停 30 秒。"),
    ("要你做什么:回「修」我就建单派。", "要你做什么:点「确认」我就建单派。"),
    ("请回『做』以确认仅重启测试实例,生产实例不动。", "请点「确认」以确认仅重启测试实例,生产实例不动。"),
    ("请回『做』后先备份,验证备份可恢复再修改配置。", "请点「确认」后先备份,验证备份可恢复再修改配置。"),
    ("回「取消」我就不执行。", "点「取消」我就不执行。"),
    ("回「做」\uff0c我就只重启测试服务。", "点「确认」\uff0c我就只重启测试服务。"),
])
def test_with_buttons_only_the_typed_word_is_swapped(text, want):
    # review: deleting the whole sentence would drop steps and safeguards; turning "回取消" into "确认" would reverse the meaning
    assert AW.strip_asks(text, buttons=True)[0] == want


def test_quoting_a_third_party_is_not_a_promise():
    text = "老师说「好」,你可以周五来接。"
    assert AW.strip_asks(text) == (text, [])
