# -*- coding: utf-8 -*-
"""Fact check for the plain-language layer of dispatch done notices.

Replays a real backlog item (title / notes / done evidence, `tests/fixtures/backlog_1116/`) and one real history line:
the notice was rewritten from the stale creation-time title and claimed "live-tested", while later notes had narrowed the scope
and the live test only read back log=unknown (call succeeded, nobody heard it). Notice texts are Chinese by design (owner-facing).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gideon import plainout as PO
from gideon.dev import backlog as B
from gideon.dev import dispatch as D
from gideon.dev import donenotice as DN

# Test inputs and expected notice text are Chinese by design (owner-facing notices, Chinese notes).

FIX = Path(__file__).parent / "fixtures"
ITEM = B.parse(FIX / "backlog_1116" / "bl-bc4d749d.toml")
HIST = json.loads((FIX / "bl_bc4d749d_history_1116.json").read_text(encoding="utf-8"))
OUT = D.Outcome(HIST["item"], HIST["result"], HIST["detail"], agent=HIST["agent"])

# The bad rewrite that was sent (stale title + "live-tested" + the item listed as its own leftover)
BAD_1116 = ("结论:充电拔枪提醒加上了家里音箱播报,已实测\n"
            "发生了什么:车快到免费时间或超时时,会在有人的房间用音箱播出来,超时每隔一会儿再播;Alexa 恢复后 Echo 也会加入\n"
            "要你做什么:不用你做;遗留 bl-bc4d749d、bl-6b28764e、bl-801ef2a4")
GOOD = ("结论:bl-bc4d749d 充电拔枪提醒的 Echo 播报做完了,但只确认了调用成功\n"
        "发生了什么:现在只用工作室 Echo 播英文提醒;实测时调用成功,但没人确认听到 / 看到\n"
        "要你做什么:下次充电时留意 Echo 有没有播;遗留 bl-6b28764e(bl-801ef2a4 已一并修)")


@pytest.fixture
def plain_on(monkeypatch):
    monkeypatch.delenv("GIDEON_PLAIN", raising=False)


def _body(rewrite, outcomes=(OUT,), get=lambda _i: ITEM):
    by = {o.item: o for o in outcomes}
    return DN.body(list(outcomes), get, lambda f: D.notice_line(by[f["id"]], f["title"]), "都做完了",
                   D.RESULT_PLAIN, rewrite=rewrite)


def test_replay_1116_material_uses_latest_notes_not_old_title():
    # red if the material still carries title details (scope check removed, title used)
    f = DN.fact(OUT, ITEM)
    raw = DN.raw_text([f], lambda _f: "")
    for stale in ("有人的屋", "有人的房间", "恢复后", "也纳入", "say_room"):
        assert stale not in raw
    assert "只用 Echo(工作室)" in raw and "英文" in raw
    # live-test section is no longer cut at 300 chars
    assert "Gideon test." in raw and "调用成功,但没人确认听到 / 看到" in raw


def test_replay_1116_bad_rewrite_rejected_falls_back_to_code_template(plain_on):
    # red if check isn't wired into the rewrite gate / weak read-back isn't judged -> stale wording or overclaim leaks
    raw = DN.raw_text([DN.fact(OUT, ITEM)], lambda _f: "")
    assert PO.problem(BAD_1116) is None and PO.facts_problem(raw, BAD_1116) is None   # the generic gate can't catch it; only check can
    calls = []
    out = _body(lambda p: calls.append(p) or BAD_1116)
    assert calls, "the model should be asked to rewrite first"
    for bad in ("有人的房间", "恢复后", "已实测"):
        assert bad not in out
    assert "只用 Echo(工作室)" in out and "英文" in out
    assert "调用成功,但没人确认听到" in out
    assert PO.problem(out) is None


def test_replay_1116_good_rewrite_kept(plain_on):
    # red if check rejects a good rewrite (e.g. one listing other leftover tickets)
    assert _body(lambda p: GOOD) == GOOD


@pytest.mark.parametrize("bad, why", [
    (GOOD.replace("但没人确认听到 / 看到", "实测通过"), "实测通过"),
    (GOOD.replace(";实测时调用成功,但没人确认听到 / 看到", ""), "没人确认"),
    (GOOD.replace("但只确认了调用成功", "但还没人确认真听到")
         .replace("实测时调用成功,但没人确认听到 / 看到", "真播了一次执行成功"), "调用成功"),   # wording from a real Qwen rewrite
    (GOOD.replace("遗留 bl-6b28764e", "遗留 bl-bc4d749d、bl-6b28764e"), "本单"),
    (GOOD.replace("只用工作室 Echo 播英文提醒", "在有人的屋用音箱播"), "备注改掉"),
])
def test_check_rejects_each_fact_error(bad, why):
    # removing each criterion turns the matching case red
    f = DN.fact(OUT, ITEM)
    raw = DN.raw_text([f], lambda _f: "")
    prob = DN.check_for([f], raw)(bad)
    assert prob and why in prob


@pytest.mark.parametrize("ev, weak", [
    ("测试 x;实测:server 真播,执行器 succeeded,读回 call=ok、log=unknown、state=idle;知识:k", True),
    ("测试 x;实测:server 真播,读回 log=unknown;Alex 亲耳确认听到了", True),         # confirmation outside the live-test section doesn't count
    ("测试 x;实测:server 真播,读回 log=unknown,Alex 亲耳确认听到了", False),
    ("测试 x;实测:server 真推,飞书读回 message_id 已送达、私信里看到卡片", False),
    ("测试 x;实测:HA 读不回 Echo 播没播,只能认服务调用 200", True),
    ("测试 x;实测: n/a — 纯文档改动没有运行位置", False),
    ("测试 x;实测:server 真调一次,调用成功", True),                                # only "call succeeded"
    ("测试 x;实测:A 机推送 Alex 亲眼看到了;实测:B 机播报读回 log=unknown", True),   # one confirmed section doesn't mask another
    ("测试 x;实测:server 真播,读回 log=unknown,没人亲耳确认听到了", True),   # a negated confirmation doesn't count
    ("测试 x,没实测段", False),
])
def test_weak_readback(ev, weak):
    # breaking the weak-word list / confirmation exemption / live-section-only rule turns a row red
    assert DN.weak_readback(ev) is weak


def test_no_scope_notes_keeps_title_and_bans_nothing():
    # red if, without scope notes, the title is dropped or title words are still banned
    it = B.Item(id="bl-00000001", title="加个按钮:设置页右上角", status="done",
                evidence="测试 t;实测:server 真跑,页面读回按钮在", log=[{"at": "x", "text": "note:顺手改了样式"}])
    o = D.Outcome(it.id, "verified", "x")
    f = DN.fact(o, it)
    raw = DN.raw_text([f], lambda _f: "")
    assert f["scope"] == "" and "设置页右上角" in raw and not f["weak"]
    assert DN._banned([f], raw) == set()


def test_notes_after_done_ignored():
    # notes after done didn't exist when the notice was sent; counting them into scope is red
    it = B.Item(**{**ITEM.__dict__, "log": [*ITEM.log, {"at": "z", "text": "note:以后改成只用谷歌音箱播"}]})
    assert "谷歌音箱播" not in DN.scope(it) and "只用 Echo" in DN.scope(it)


def test_mixed_outcomes_fallback_keeps_blocked_line(plain_on):
    # red if non-done items are lost from the template
    blk = D.Outcome("bl-00000002", "blocked", "block:要 Alex 在 HA 里登录")
    out = _body(lambda p: "", outcomes=(OUT, blk),
                get=lambda i: ITEM if i == OUT.item else None)
    assert "bl-00000002 卡住了" in out and "bl-bc4d749d 做完了" in out
    assert PO.problem(out) is None


def test_dispatcher_summary_uses_donenotice(monkeypatch, plain_on, tmp_path):
    # red if run()'s summary is still title + truncated evidence
    d = D.Dispatcher(root=tmp_path, notice_rewrite=lambda p: BAD_1116)
    monkeypatch.setattr(D.Dispatcher, "_item", lambda self, i: ITEM)
    out = d._summary([OUT], "都做完了")
    assert "有人的房间" not in out and "没人确认听到" in out


def test_later_exclusive_note_overrides_earlier():
    # an earlier exclusive note overridden by a later one: red if both end up in the requirement
    it = B.Item(id="bl-00000003", title="加播报:卧室", status="done", evidence="t;实测:server 真播,读回 played",
                log=[{"at": "1", "text": "note:播报只用卧室音箱"}, {"at": "2", "text": "note:改成只用书房音箱"},
                     {"at": "3", "text": "done:x"}])
    sc = DN.scope(it)
    assert "书房" in sc and "卧室" not in sc


def test_na_live_not_reported_as_tested(plain_on):
    # red if an n/a live test is reported as tested in the template
    it = B.Item(id="bl-00000004", title="改文档措辞", status="done",
                evidence="提交 abc;实测: n/a — 纯文档改动没有运行位置")
    o = D.Outcome(it.id, "verified", "x")
    out = _body(lambda p: "", outcomes=(o,), get=lambda _i: it)
    assert "实测过了" not in out and "没法实测" in out


def test_fallback_without_scope_says_what_was_done(plain_on):
    # red if, without scope notes, the template reports only the title and not what the evidence says was done
    it = B.Item(id="bl-00000005", title="加个按钮", status="done",
                evidence="设置页右上角加了导出按钮;实测:server 真跑,页面读回按钮在")
    o = D.Outcome(it.id, "verified", "x")
    out = _body(lambda p: "", outcomes=(o,), get=lambda _i: it)
    assert "导出按钮" in out and "实测过了" in out


def test_same_note_later_change_wins_and_fullwidth_punct():
    # red if full-width colon/comma aren't handled, or both clauses of a self-correcting note are kept
    it = B.Item(id="bl-00000006", title="加播报：在有人的屋读出来", status="done",
                evidence="t;实测:server 真播,读回 log=unknown",
                log=[{"at": "1", "text": "note:播报只用书房音箱，后来改成只用卧室音箱"}, {"at": "2", "text": "done:x"}])
    o = D.Outcome(it.id, "verified", "x")
    f = DN.fact(o, it)
    assert "卧室" in f["scope"] and "书房" not in f["scope"]
    raw = DN.raw_text([f], lambda _f: "")
    assert "有人的屋" not in raw
    assert "有人的" in DN._banned([f], raw)
