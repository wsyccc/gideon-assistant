# -*- coding: utf-8 -*-
"""Replay of Elsa multi-intent / bad-call degradation and escalation.

Replays the 3rd message of a Feishu private-chat thread "今天有钢琴课吗":
「对 取消 然后得写排期啊 以后得收到这种邮件开思考更新日历啊 日历要作为唯一真源存在的」
Checks:
1. a Card 2.0 historical bot card's body is restored from convo_turn (the Lark API returns only the title), so the model sees turn 2's "cancel 12-26";
2. multi-intent (action + backlog / rule) starts at the high thinking tier, tools include calendar.cancel_occurrence + backlog.add;
3. bad call / empty capability name / max_rounds / tool_leak / deadline escalate first (Qwen xhigh → cloud), never send partial_text directly;
4. when degraded with a pending write (held) in the same turn, keep the confirm card and fill in the explanation;
5. when everything falls back, partial_text echoes only Alex's latest sentence and plain capability names, never GUARD / empty "「」" / deal knowledge cards.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace as N

from gideon import plainout
from gideon.gateway import thinking

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

T = importlib.import_module("feishu_bot.test_bot")
FakeEx, FakeFs, ev, run, reg, call = T.FakeEx, T.FakeFs, T.ev, T.run, T.reg, T.call
B = importlib.import_module("feishu_bot.bot")

TURN3 = "对 取消 然后得写排期啊 以后得收到这种邮件开思考更新日历啊 日历要作为唯一真源存在的"
TURN2_FULL = (
    "# 钢琴课圣诞放假安排(来自 Jamie 老师邮件)\n\n"
    "找到了!Jamie 老师 12 月 1 日发的「Winter winter recital & winter break dates」:\n"
    "- 寒假:12 月 19 日(周六)~ 1 月 1 日(周五)\n"
    "- 只有 **12 月 26 日(周六)17:15** 这一次撞上了寒假,需要取消。\n\n"
    "要不要我把 **12 月 26 日那次钢琴课取消**?你说一声我就改。"
)
TURN1_FULL = "# 今天有钢琴课 🎹\n\n有的。据家庭日历,Mia 今天(周六)17:15–17:45 有钢琴课,地点在 100 Example Rd #1。"


class EffortRecordingLlm:
    """Returns scripted rounds, recording the messages, tools and effort of each chat."""

    def __init__(self, *turns):
        self.turns = list(turns)
        self.seen = []
        self.tools = []
        self.efforts = []

    def chat(self, msgs, tools, **kw):
        self.seen.append(list(msgs))
        self.tools.append([t["function"]["name"] for t in tools])
        self.efforts.append(kw.get("effort"))
        last = msgs[-1] if msgs else {}
        if last.get("role") == "tool" and '"read_card_first"' in str(last.get("content")):
            prev = next(m for m in reversed(msgs) if m.get("role") == "assistant" and m.get("tool_calls"))
            return {"content": "", "tool_calls": prev["tool_calls"]}
        return self.turns.pop(0)


class CardFs(FakeFs):
    """Fake Feishu client supporting reply_card."""

    def __init__(self, thread=None, root=None):
        super().__init__(thread=thread, root=root)
        self.cards = []

    def reply_card(self, mid, card, *, key, in_thread=True):
        self.cards.append((mid, card))
        return {"message_id": "om_card_1", "thread_id": "omt_1"}


class FakeMem:
    """Fakes the NAS convo_turn: stores full bot replies, used to restore bodies from Card 2.0 titles."""

    def __init__(self, turns):
        self._turns = list(turns)
        self.archived = []

    def rolled_ids(self, key):
        return set()

    def turns(self, key, after=0):
        return [t for t in self._turns if t.get("id", 0) > after]

    def summary(self, key):
        return {"summary": "", "upto": 0, "rolled": 0}

    def facts(self, query, **kw):
        return []

    def old_turns(self, key, query, **kw):
        return []

    def void_after_negation(self, key, text):
        return 0

    def count(self, key):
        return len(self._turns)

    def archive(self, key, rows):
        self.archived.extend(rows)
        return len(rows)

    def rollup(self, key, ask):
        return None


class PianoEx(FakeEx):
    """calendar.events returns the 12-26 piano lesson; writes are held by ConfirmGate."""

    def execute(self, cid, args, **kw):
        out = super().execute(cid, args, **kw)
        if cid == "calendar.events":
            res = {"events": [{"uid": "piano-uid-1", "summary": "钢琴课", "start": "2026-12-26T17:15:00-07:00",
                               "location": "100 Example Rd #1"}]}
            out.receipt = N(status="succeeded", result=res, replayed=False, as_dict=lambda: {"status": "succeeded", "result": res})
        return out


def _piano_thread():
    """Real Lark API read-back shape: a Card 2.0 bot card keeps only its title, no body."""
    return [
        {"id": "om_u1", "from_bot": False, "text": "今天有钢琴课吗", "sender": T.ALEX, "ts": "1"},
        {"id": "om_b1", "from_bot": True, "text": "今天有钢琴课 🎹", "sender": "", "ts": "2"},
        {"id": "om_u2", "from_bot": False, "text": "你看看我的 gmail 钢琴课老师应该发了圣诞节怎么放假 然后新学期什么时候开始上课吧", "sender": T.ALEX, "ts": "3"},
        {"id": "om_b2", "from_bot": True, "text": "钢琴课圣诞放假安排(来自 Jamie 老师邮件)", "sender": "", "ts": "4"},
        {"id": "om_u3", "from_bot": False, "text": TURN3, "sender": T.ALEX, "ts": "5"},
    ]


def _piano_mem():
    return FakeMem([
        {"id": 1, "message_id": "om_u1", "role": "user", "speaker": "Alex", "text": "今天有钢琴课吗"},
        {"id": 2, "message_id": "om_u1:reply", "role": "bot", "speaker": "Gideon", "text": TURN1_FULL},
        {"id": 3, "message_id": "om_u2", "role": "user", "speaker": "Alex", "text": "你看看我的 gmail 钢琴课老师应该发了圣诞节怎么放假"},
        {"id": 4, "message_id": "om_u2:reply", "role": "bot", "speaker": "Gideon", "text": TURN2_FULL},
    ])


def test_real_piano_thread_shape_hydrates_card2_and_handles_both_intents(reg, tmp_path, monkeypatch):
    # Red if: build_context does not restore Card 2.0 bodies from convo_turn → the model cannot see 12-26; or thinking stays medium / no backlog.add; or remember crashes on the card path
    mem = _piano_mem()
    monkeypatch.setattr(B, "MEMORY_FACTORY", lambda bot_id: mem)
    B._MEM_CACHE.clear()
    fs = CardFs(_piano_thread())
    llm = EffortRecordingLlm(
        call("calendar__events", {"calendar": "family", "start": "2026-12-26", "days": 7}),
        {"content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "calendar__cancel_occurrence",
                                      "arguments": json.dumps({"uid": "piano-uid-1", "occurrence": "2026-12-26T17:15:00-07:00"})}},
            {"id": "c2", "function": {"name": "backlog__add",
                                      "arguments": json.dumps({"title": "收到课程放假邮件开思考更新日历(日历作唯一真源)",
                                                               "notes": TURN3})}},
        ]},
        {"content": "已整理好两项待确认:取消 12 月 26 日钢琴课,并建排期记下「收到放假邮件开思考更新日历,日历作唯一真源」的规矩。"},
    )
    tag, fs, ex = run(ev(TURN3, mid="om_u3", root_id="om_u1"), reg, llm, fs=fs, ex=PianoEx(reg), tmp=tmp_path)
    B._MEM_CACHE.clear()
    assert tag == "replied-pending"
    first_user_prompt = llm.seen[0][-1]["content"]
    assert "12 月 26 日" in first_user_prompt and "要不要我把" in first_user_prompt
    assert llm.efforts[0] == thinking.HIGH
    assert "calendar__cancel_occurrence" in llm.tools[0] and "backlog__add" in llm.tools[0]
    assert len(fs.cards) == 1 and ex.calls == [("calendar.events", {"calendar": "family", "start": "2026-12-26", "days": 7}, "feishu", T.ALEX, None)]
    pend = json.loads((tmp_path / "pending.json").read_text())["om_u1"]
    caps = [it["cap"] for it in pend["items"]]
    assert "calendar.cancel_occurrence" in caps and "backlog.add" in caps
    assert mem.archived and all("「」" not in str(c) for c in fs.cards)


def test_malformed_tool_call_escalates_to_xhigh_before_cloud(reg, tmp_path, monkeypatch):
    # Red if: the tool loop gets an empty / partial capability name and sends partial_text without escalating to xhigh
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: (_ for _ in ()).throw(AssertionError("xhigh 解决就不该走云端")))
    llm = EffortRecordingLlm(
        {"content": "", "tool_calls": [{"id": "bad1", "function": {"name": "", "arguments": "{}"}}]},
        {"content": "已查明:12 月 26 日停课。"},
    )
    tag, fs, _ = run(ev("帮我查一下钢琴课"), reg, llm, tmp=tmp_path)
    assert tag == "replied"
    assert llm.efforts == [thinking.WORK, thinking.XHIGH]
    assert "12 月 26 日停课" in fs.replies[-1][1]
    assert "「」" not in fs.replies[-1][1] and "以下「话题上下文」" not in fs.replies[-1][1]


def test_malformed_tool_call_still_bad_at_xhigh_escalates_to_cloud(reg, tmp_path, monkeypatch):
    # Red if: xhigh still gets a partial capability name (feishu. / calendar.) and partial_text goes to Alex without escalating to the cloud
    deep_seen = {}

    def fake_deep(question, ctx, reply, calls, **kw):
        deep_seen.update(question=question, reply=reply)
        return "云端复查:需要取消 12 月 26 日的钢琴课,并记下自动更新日历的排期。"

    monkeypatch.setattr(B, "DEEP_AGENT", fake_deep)
    llm = EffortRecordingLlm(
        {"content": "", "tool_calls": [{"id": "b1", "function": {"name": "feishu.", "arguments": "{}"}}]},
        {"content": "", "tool_calls": [{"id": "b2", "function": {"name": "calendar.", "arguments": "{}"}}]},
    )
    tag, fs, _ = run(ev(TURN3), reg, llm, tmp=tmp_path)
    assert tag == "replied"
    assert llm.efforts == [thinking.HIGH, thinking.XHIGH]
    assert deep_seen["question"] == TURN3
    assert "云端复查" in fs.replies[-1][1]
    assert "feishu." not in fs.replies[-1][1] and "calendar." not in fs.replies[-1][1]


def test_max_rounds_and_all_escalations_fail_fallback_is_clean_and_no_guard(reg, tmp_path, monkeypatch):
    # Red if: max_rounds does not escalate / when all tiers fail the fallback echoes GUARD, empty "「」" or a deal knowledge card
    deep_called = []

    def fake_deep(*a, **k):
        deep_called.append(1)
        return None

    monkeypatch.setattr(B, "DEEP_AGENT", fake_deep)
    monkeypatch.setattr("gideon.gateway.agent.MAX_ROUNDS", 2)
    monkeypatch.setattr(plainout, "enabled", lambda: True)
    turns_one = [
        call("gideon_list_all_capabilities", {}),
        call("calendar__events", {"start": "today", "days": 7}),
        call("feishu__recent_threads", {"hours": "24"}),
    ]
    llm = EffortRecordingLlm(*(turns_one + turns_one))
    tag, fs, _ = run(ev(TURN3), reg, llm, tmp=tmp_path)
    assert tag == "replied" and deep_called == [1]
    out = fs.replies[-1][1]
    assert "以下「话题上下文」" not in out and "话题上下文" not in out
    assert "「」" not in out and "feishu." not in out and "calendar." not in out
    assert "gideon_list_all_capabilities" not in out
    assert TURN3[:15] in out


def test_degraded_with_held_write_still_escalates_and_sends_confirm_card(reg, tmp_path, monkeypatch):
    # Red if: the calendar cancel already held in the same turn (held non-empty) then degrades → no cloud / confirm card lost / GUARD garbage stuffed in the card
    deep_called = []

    def fake_deep(question, ctx, reply, calls, **kw):
        deep_called.append(question)
        return "取消 12 月 26 日钢琴课已放进确认卡;建排期与记规矩将在你确认后或另起一轮处理。"

    monkeypatch.setattr(B, "DEEP_AGENT", fake_deep)
    fs = CardFs(_piano_thread())
    monkeypatch.setattr(B, "MEMORY_FACTORY", lambda bot_id: _piano_mem())
    B._MEM_CACHE.clear()
    llm = EffortRecordingLlm(
        call("calendar__cancel_occurrence", {"uid": "piano-uid-1", "occurrence": "2026-12-26T17:15:00-07:00"}),
        {"content": "", "tool_calls": [{"id": "b1", "function": {"name": "", "arguments": "{}"}}]},
        {"content": "", "tool_calls": [{"id": "b2", "function": {"name": "calendar.", "arguments": "{}"}}]},
    )
    tag, fs, _ = run(ev(TURN3, mid="om_u3", root_id="om_u1"), reg, llm, fs=fs, ex=PianoEx(reg), tmp=tmp_path)
    B._MEM_CACHE.clear()
    assert tag == "replied-pending"
    assert deep_called == [TURN3]
    assert len(fs.cards) == 1
    card_json = json.dumps(fs.cards[0][1], ensure_ascii=False)
    assert "取消 12 月 26 日钢琴课" in card_json
    assert "以下「话题上下文」" not in card_json and "「」" not in card_json


def test_llm_truncated_after_held_write_still_sends_confirm_card(reg, tmp_path, monkeypatch):
    # Red if: truncation after a write is held → held lost, or the tool-less cloud invents amounts / offers
    from gideon.gateway.llm import LLMTruncated

    class TruncAfterHold(EffortRecordingLlm):
        def chat(self, msgs, tools, **kw):
            if not self.turns:
                raise LLMTruncated("output truncated")
            return super().chat(msgs, tools, **kw)

    monkeypatch.setattr(B, "RUN_AGENT", lambda *a, **k: (_ for _ in ()).throw(AssertionError("已有 held 时不应调无工具云端")))
    fs = CardFs(_piano_thread())
    monkeypatch.setattr(B, "MEMORY_FACTORY", lambda bot_id: _piano_mem())
    B._MEM_CACHE.clear()
    llm = TruncAfterHold(
        call("calendar__cancel_occurrence", {"uid": "piano-uid-1", "occurrence": "2026-12-26T17:15:00-07:00"}),
    )
    tag, fs, _ = run(ev(TURN3, mid="om_u3", root_id="om_u1"), reg, llm, fs=fs, ex=PianoEx(reg), tmp=tmp_path)
    B._MEM_CACHE.clear()
    assert tag == "replied-pending" and len(fs.cards) == 1
    card_json = json.dumps(fs.cards[0][1], ensure_ascii=False)
    assert "Cancel one instance of a recurring event" in card_json and "其余请求暂未核实处理完" in card_json


def test_xhigh_retry_merges_held_items_preserves_truncation_and_avoids_double_gap(reg, tmp_path, monkeypatch):
    # Red if: (1) xhigh only holds the backlog create yet overwrites the whole batch, losing the first round's calendar cancel;
    # (2) truncation after xhigh holds the backlog create drops it; (3) the first round reported a gap and the xhigh rerun records it again
    from feishu_bot import gaps as G
    from gideon.gateway.llm import LLMTruncated

    class TruncOnLast(EffortRecordingLlm):
        def chat(self, msgs, tools, **kw):
            if not self.turns:
                raise LLMTruncated("truncated")
            return super().chat(msgs, tools, **kw)

    fs = CardFs(_piano_thread())
    monkeypatch.setattr(B, "MEMORY_FACTORY", lambda bot_id: _piano_mem())
    B._MEM_CACHE.clear()
    llm = TruncOnLast(
        call("calendar__cancel_occurrence", {"uid": "piano-uid-1", "occurrence": "2026-12-26T17:15:00-07:00"}),
        call("report_capability_gap", {"question": "自动同步", "missing": "收到邮件自动改日历"}),
        {"content": "", "tool_calls": [{"id": "b1", "function": {"name": "feishu.", "arguments": "{}"}}]},
        # xhigh rerun: hold backlog.add, then truncate
        call("backlog__add", {"title": "收到放假邮件自动更新日历", "notes": TURN3}),
    )
    tag, fs, _ = run(ev(TURN3, mid="om_u3", root_id="om_u1"), reg, llm, fs=fs, ex=PianoEx(reg), tmp=tmp_path)
    B._MEM_CACHE.clear()
    assert tag == "replied-pending" and len(fs.cards) == 1
    caps = [it["cap"] for it in json.loads((tmp_path / "pending.json").read_text())["om_u1"]["items"]]
    assert "calendar.cancel_occurrence" in caps and "backlog.add" in caps
    # the gap is recorded once only, and the xhigh rerun no longer offers report_capability_gap
    gvals = list(G.load(tmp_path)["gaps"].values())
    assert len(gvals) == 1 and gvals[0]["count"] == 1 and "report_capability_gap" not in llm.tools[-1]


def test_degraded_deals_question_does_not_bypass_deals_gate(reg, tmp_path, monkeypatch):
    # Red if: a degraded deals question bypasses the deals outlet gate and the cloud invents offers
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: (_ for _ in ()).throw(AssertionError("撸毛问题降级不该走云端")))
    llm = EffortRecordingLlm(
        {"content": "", "tool_calls": [{"id": "b1", "function": {"name": "", "arguments": "{}"}}]},
        {"content": "", "tool_calls": [{"id": "b2", "function": {"name": "deals.", "arguments": "{}"}}]},
    )
    tag, fs, ex = run(ev("Amex 商白有什么开卡 offer"), reg, llm, tmp=tmp_path)
    assert tag == "replied" and any(c[0] == "deals.search" for c in ex.calls)


def test_hydrate_handles_first_turn_archive_other_app_card_and_rolled_pair():
    # Red if: (1) the first archive stores the short title under the Feishu id and skips the full <user>:reply body;
    # (2) a title-less third-party card is wrongly filled in as a Gideon reply; (3) an already merged pair wrongly filters the execution-result card later in the same turn
    mem = FakeMem([
        {"id": 1, "message_id": "om_b1", "role": "bot", "speaker": "Gideon", "text": "今天有钢琴课 🎹"},
        {"id": 2, "message_id": "om_u1:reply", "role": "bot", "speaker": "Gideon", "text": TURN1_FULL},
        {"id": 3, "message_id": "om_u2:reply", "role": "bot", "speaker": "Gideon", "text": TURN2_FULL},
    ])
    msgs = [
        {"id": "om_u1", "from_bot": False, "text": "今天有钢琴课吗"},
        {"id": "om_b1", "from_bot": True, "text": "今天有钢琴课 🎹"},
        {"id": "om_other", "from_bot": True, "text": "[interactive消息]"},
        {"id": "om_u2", "from_bot": False, "text": "看邮件"},
        {"id": "om_b2", "from_bot": True, "text": "钢琴课圣诞放假安排(来自 Jamie 老师邮件)"},
        {"id": "om_exec", "from_bot": True, "text": "已按确认执行: 取消成功"},
    ]
    got = B._hydrate_bot_replies(msgs, mem, "om_u1", rolled={"om_u2", "om_u2:reply"})
    by_id = {m["id"]: m["text"] for m in got}
    assert "100 Example Rd #1" in by_id["om_b1"]            # short title falls back to the full <u1>:reply text
    assert by_id["om_other"] == "[interactive消息]"      # title-less third-party card not filled in
    assert by_id["om_b2"] if False else "om_b2" not in by_id
    assert by_id["om_exec"] == "已按确认执行: 取消成功"  # later execution result in the same turn not filtered


def test_merge_held_replaces_same_cap_on_xhigh_and_preserves_round1_calls(reg, tmp_path, monkeypatch):
    # Red if: (1) after xhigh corrects the same capability (date changed) both versions enter the confirm card;
    # (2) xhigh replacing r loses the first round's calls / evidence; (3) with held items the cloud summary saying "cancelled" for the unexecuted is not blocked
    deep_args = {}

    def fake_deep(question, ctx, reply, calls, **kw):
        deep_args.update(caps=[c["capability"] for c in calls], accept=kw.get("accept"))
        return "待确认取消 12 月 26 日钢琴课,排期后续跟进。"

    monkeypatch.setattr(B, "DEEP_AGENT", fake_deep)
    fs = CardFs(_piano_thread())
    monkeypatch.setattr(B, "MEMORY_FACTORY", lambda bot_id: _piano_mem())
    B._MEM_CACHE.clear()
    llm = EffortRecordingLlm(
        call("calendar__events", {"calendar": "family", "start": "2026-12-26", "days": 7}),
        call("calendar__cancel_occurrence", {"uid": "piano-uid-1", "occurrence": "2026-12-19T17:15:00-07:00"}),
        {"content": "", "tool_calls": [{"id": "b1", "function": {"name": "feishu.", "arguments": "{}"}}]},
        # xhigh corrects to 12-26 and adds backlog.add, then still triggers a bad call to the cloud
        call("calendar__cancel_occurrence", {"uid": "piano-uid-1", "occurrence": "2026-12-26T17:15:00-07:00"}),
        call("backlog__add", {"title": "收到放假邮件自动更新日历", "notes": TURN3}),
        {"content": "", "tool_calls": [{"id": "b2", "function": {"name": "calendar.", "arguments": "{}"}}]},
    )
    tag, fs, _ = run(ev(TURN3, mid="om_u3", root_id="om_u1"), reg, llm, fs=fs, ex=PianoEx(reg), tmp=tmp_path)
    B._MEM_CACHE.clear()
    assert tag == "replied-pending"
    items = json.loads((tmp_path / "pending.json").read_text())["om_u1"]["items"]
    cal_items = [it for it in items if it["cap"] == "calendar.cancel_occurrence"]
    assert len(cal_items) == 1 and cal_items[0]["args"]["occurrence"].startswith("2026-12-26")
    assert any(it["cap"] == "backlog.add" for it in items)
    assert "calendar.events" in deep_args["caps"]
    from feishu_bot import deepanswer as DA
    assert deep_args["accept"]("已取消 12 月 26 日钢琴课", DA.Deep("已取消 12 月 26 日钢琴课")) is False
    assert "尚未执行,等你确认" in json.dumps(fs.cards[0][1], ensure_ascii=False)


def test_hydrate_ignores_other_app_card_with_same_prefix_and_deals_down_uses_hydrated_body(reg, tmp_path, monkeypatch):
    # Red if: (1) a same-prefix card from another app takes the body-restore slot;
    # (2) a deals_down follow-up "the second one's link" reads only un-restored history and misses the 〔O9〕 id in the body
    mem = FakeMem([
        {"id": 1, "message_id": "om_u1:reply", "role": "bot", "speaker": "Gideon", "text": TURN2_FULL},
    ])
    msgs = [
        {"id": "om_u1", "from_bot": False, "text": "查邮件", "sender": T.ALEX},
        {"id": "om_other", "from_bot": True, "text": "钢琴课圣诞放假安排(来自 Jamie 老师邮件)", "sender": "cli_other_app"},
        {"id": "om_mine", "from_bot": True, "text": "钢琴课圣诞放假安排(来自 Jamie 老师邮件)", "sender": "cli_example01"},
    ]
    got = B._hydrate_bot_replies(msgs, mem, "om_u1", own_senders={"cli_example01"})
    by_id = {m["id"]: m["text"] for m in got}
    assert "12 月 26 日" not in by_id["om_other"]
    assert "12 月 26 日" in by_id["om_mine"]

    # deals_down follow-up: the offer id is only in the Card 2.0 body
    deals_mem = FakeMem([
        {"id": 1, "message_id": "om_u1:reply", "role": "bot", "speaker": "Gideon",
         "text": "# 信用卡优惠\n\n推荐〔O9〕Amex 商白开卡奖励 100k。"},
    ])
    monkeypatch.setattr(B, "MEMORY_FACTORY", lambda bot_id: deals_mem)
    B._MEM_CACHE.clear()
    fs = FakeFs([
        {"id": "om_u1", "from_bot": False, "text": "有什么开卡优惠", "sender": T.ALEX},
        {"id": "om_b1", "from_bot": True, "text": "信用卡优惠", "sender": ""},
        {"id": "om_u2", "from_bot": False, "text": "那个怎么申请", "sender": T.ALEX},
    ])
    llm = EffortRecordingLlm(
        {"content": "", "tool_calls": [{"id": "b1", "function": {"name": "", "arguments": "{}"}}]},
        {"content": "", "tool_calls": [{"id": "b2", "function": {"name": "deals.", "arguments": "{}"}}]},
    )
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: (_ for _ in ()).throw(AssertionError("撸毛追问降级不该走云端")))
    tag, fs, ex = run(ev("那个怎么申请", mid="om_u2", root_id="om_u1"), reg, llm, fs=fs, tmp=tmp_path)
    B._MEM_CACHE.clear()
    assert tag == "replied" and any(c[0] == "deals.search" for c in ex.calls)


def test_need_exs_portal_requirement_preserved_on_degraded_deepanswer(reg, tmp_path, monkeypatch):
    # Red if: after the parent says "check the portal", the tool loop degrades and the cloud re-check accept still takes Klasso as high-priority evidence
    from feishu_bot import deepanswer as DA
    monkeypatch.setattr(B.SCACHE, "lookup", lambda params, **kw: {"ok": True, "stale": False, "results": []})
    seen = {}

    def fake_deep(question, ctx, reply, calls, **kw):
        seen["accept"] = kw["accept"]
        return "据 EXS 门户 12-12:明天停课。"

    monkeypatch.setattr(B, "DEEP_AGENT", fake_deep)
    llm = EffortRecordingLlm(
        {"content": "", "tool_calls": [{"id": "b1", "function": {"name": "school.", "arguments": "{}"}}]},
        {"content": "", "tool_calls": [{"id": "b2", "function": {"name": "", "arguments": "{}"}}]},
    )
    run(ev("去 portal 看明天学校有没有课"), reg, llm, tmp=tmp_path)
    acc = seen["accept"]
    assert acc("据 Klasso:明天没课。", DA.Deep("据 Klasso:明天没课。", evidence=[{"cap": "school.klasso_search", "quote": "no school"}])) is False
    assert acc("据 EXS 门户:明天没课。", DA.Deep("据 EXS 门户:明天没课。", evidence=[{"cap": "school.exs_search", "quote": "no school"}])) is True
