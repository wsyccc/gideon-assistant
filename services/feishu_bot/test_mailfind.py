# -*- coding: utf-8 -*-
"""Reply exit and group chat for finding old mail. Replays Alex's words: the mail was found and read, the reply had "确认后我发" but no action was pending
→ the exit replaced the whole text with "nothing confirmable was prepared this time" and not a word of the found mail went out. Feishu / model / executor are all fake."""
from __future__ import annotations

from feishu_bot import bot as B
from feishu_bot import cardconfirm as CC
from feishu_bot import coursebreak as CB
from feishu_bot.test_bot import FakeEx, FakeFs, FakeLlm, call, ev, reg, run

ASK = "你帮我找找有个我们公寓 strata的邮件吧 说天花板墙皮脱落的事情 我现在要发邮件"
FOUND = ("找到了,是 11-09 那封「ACME COURT - Ceiling Repairs」,报修联系人 pm@strata.example。\n"
         "告诉我想写什么,我起草好给你看,确认后我发。")


def test_found_mail_survives_the_confirmation_gate(reg, tmp_path):
    # Red check: the exit replaces the whole text with PENDING_MISSING → subject and contact are both gone
    llm = FakeLlm({"content": FOUND}, {"content": FOUND})
    tag, fs, ex = run(ev(ASK), reg, llm, tmp=tmp_path)
    out = fs.replies[-1][1]
    assert tag == "replied" and "ACME COURT - Ceiling Repairs" in out and "pm@strata.example" in out
    assert not CC.approval_request(out) and CC.NOT_PENDING in out and ex.calls == []


def test_without_approval_cuts_only_the_ask():
    # Red check: any confirm phrase drops the whole text / over-deletion takes the facts of the first half
    out = CC.without_approval(FOUND)
    assert out.startswith("找到了") and "pm@strata.example" in out and "确认后我发" not in out
    assert CC.without_approval("好的,回「做」我就发。") == CC.PENDING_MISSING
    assert CC.without_approval("报修截止是 1 月 10 日,A、B 塔都算。") == "报修截止是 1 月 10 日,A、B 塔都算。"
    assert CC.without_approval(out) == out


def test_group_chat_never_searches_alexs_mailbox(reg, tmp_path):
    # Red check: gmail.search not blocked in groups → subject / sender land in a reply to the whole group
    llm = FakeLlm(call("gmail__search", {"topic": "ceiling"}), {"content": "群里查不了,私聊问我。"})
    tag, fs, ex = run(ev(ASK, chat_type="group", chat_id="oc_g"), reg, llm, tmp=tmp_path)
    assert not [c for c in ex.calls if c[0] == "gmail.search"]
    assert any(CB.SEARCH_REFUSE in str(m.get("content")) for m in llm.seen[-1])
    llm = FakeLlm(call("gmail__search", {"topic": "ceiling"}), {"content": "查到了。"})
    tag, fs, ex = run(ev(ASK, mid="om_2"), reg, llm, tmp=tmp_path)
    assert [c[1] for c in ex.calls if c[0] == "gmail.search"] == [{"topic": "ceiling"}]        # one-to-one chat unchanged


FW = "\uff0c"       # full-width comma: the norm in Chinese replies


def test_fullwidth_comma_keeps_the_fact_before_it():
    # Red check: clause split misses the full-width comma / threshold too high → the deadline is deleted with the confirm phrase
    assert CC.without_approval(f"报修截止是 1 月 10 日{FW}确认后我发。").startswith("报修截止是 1 月 10 日。")
    assert CC.without_approval("报修截止是 1 月 10 日。确认后我发。").startswith("报修截止是 1 月 10 日。")
    assert CC.without_approval(f"稿子在下面{FW}没问题回我一声再发。") == CC.PENDING_MISSING
    assert "没有等你确认的操作" not in CC.NOT_PENDING                  # an earlier confirm card in the thread may still be clickable


class R:
    def __init__(self, text, *read):
        self.text, self.calls = text, [{"status": "succeeded", "capability": c} for c in read]


def test_write_retry_never_overwrites_what_was_found():
    # Red check: the retry round asking for a write tool pended nothing yet still overrides the mail found in round one / round one found nothing yet is kept
    first = R(FOUND, "gmail.search")
    assert CC.keep_first_answer(first, R("好的。"), []) and CC.keep_first_answer(first, None, [])
    assert CC.keep_first_answer(first, R("好的。", "gideon_list_all_capabilities"), [])
    assert CC.keep_first_answer(R(FOUND), R("好的。"), [])
    assert not CC.keep_first_answer(R(FOUND), R("查到了。", "gmail.read_thread"), [])
    assert not CC.keep_first_answer(first, R("挂好了。"), [{"cap": "x"}])
    assert not CC.keep_first_answer(R("回「做」我就发。"), R("没法发。"), [])


def test_follow_on_clause_never_eats_the_next_sentence():
    # Red check: an independent fact after the period starting with 「我…发…」 is deleted too
    out = CC.without_approval("确认后我发。我查到发件人是负责发通知的物业经理。")
    assert "发件人是负责发通知的物业经理" in out


def test_retry_hitting_rate_limit_keeps_the_found_mail(reg, tmp_path):
    # Red check: the retry round hits a rate limit and degrades at once, losing the first answer and the found mail
    from gideon.gateway.llm import LLMUnavailable

    class Once(FakeLlm):
        def chat(self, msgs, tools, **kw):
            if not self.turns:
                raise LLMUnavailable("busy")
            return super().chat(msgs, tools, **kw)
    tag, fs, _ = run(ev(ASK), reg, Once({"content": FOUND}), tmp=tmp_path)
    assert tag == "replied" and "ACME COURT - Ceiling Repairs" in fs.replies[-1][1]


def test_facts_after_the_ask_survive():
    # Red check: deletes from the confirm phrase to the period, taking the deadline in the second half
    out = CC.without_approval(f"确认后我发{FW}报修截止是 1 月 10 日。")
    assert out.startswith("报修截止是 1 月 10 日。")
    assert CC.without_approval(f"回「做」{FW}我就发给他。") == CC.PENDING_MISSING


def test_group_wrapper_blocks_model_but_not_code(tmp_path):
    # Red check: blocked on one model path only (investigation tier missed) / the send-on-behalf flow is blocked in groups too
    ex = FakeEx(None)
    wrapped = CB.GroupExecutor(ex)
    assert wrapped.execute("gmail.search", {}, principal_kind="feishu", principal_id="x").status == "failed"
    assert ex.calls == [] and wrapped.code_side is ex
    env = B.mail_env(None, None, wrapped, tmp_path, lambda: 0, "cli", "alex")
    env.read("gmail.search", {"topic": "ceiling"})
    assert [c[0] for c in ex.calls] == ["gmail.search"]
