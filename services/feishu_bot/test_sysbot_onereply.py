# -*- coding: utf-8 -*-
"""System-bot fix flow sends a single final reply (replay of a real thread): diagnosis + fix result merged into one message with the backlog id;
backlog titles never take the prompt prefix; a plain-language rewrite that drops the backlog id / adds facts not in the original → rejected by the exit gate.
Chinese strings are bot inputs / expected replies (Chinese by design)."""
from __future__ import annotations

from feishu_bot import bot as B
from feishu_bot import fixsession as FX
from feishu_bot import sysagent as SA
from feishu_bot import test_sysagent as TSA
from feishu_bot import sysbot as SB
from feishu_bot import test_sysbot as TS
from feishu_bot.test_bot import FakeEx, FakeFs, FakeLlm
from gideon import plainout as P

reg = TS.reg          # reuse fixture
dirs = TS.dirs
_no_real_review = TS._no_real_review

PAY_ROOT = "om_paypower"          # not in notify_ctx: a thread started by the owner, goes through fallback_ctx
THREAD = [{"id": PAY_ROOT, "from_bot": False, "text": "PayPower 扣 1000 和入 500 的通知怎么还推给我"},
          {"id": "om_b1", "from_bot": True, "text": "我去看看"}]
QUESTION = "PayPower 的金额过滤为啥没生效,帮我看看为啥"
DIAG = SA.parse({"conclusion": "PayPower 的金额过滤只认了扣款没认入账,所以入 500 的也推了",
                 "what_happened": "过滤规则只写了扣款这一类,入账通知没被拦",
                 "evidence": TSA.GOOD_EV, "done": "读了过滤规则", "todo_for_alex": "不用你做",
                 "action": "fix", "fix_note": "邮件过滤要把入账也按金额拦", "reads": []}, "codex", check=TSA.CHK)
UNSURE = {"content": "结论:目前无法判断。\n发生了什么:没有材料。\n要你做什么:请把通知原文发给我。"}
# the real bad rewrite: dropped the backlog id and invented "every transaction is pushed to you"
BAD_REWRITE = "结论:已经处理好了。\n发生了什么:PayPower 的扣 1000 和入 500 通知现在每笔都推给你。\n要你做什么:不用你做"


def _replay(reg, dirs, monkeypatch, fixer):
    monkeypatch.delenv("GIDEON_PLAIN", raising=False)                 # enable the real exit gate
    rewrites = []

    def fake_rewrite():
        def go(prompt, start=0):
            rewrites.append(prompt)
            return BAD_REWRITE
        go.tiered, go.tiers, go.tier = True, 3, 0
        return go
    monkeypatch.setattr(P, "default_rewrite", fake_rewrite)
    monkeypatch.setattr(B, "SYS_AGENT", lambda *a, **k: DIAG)
    st, shared = dirs
    bl, fs = TS.FakeBacklog(), FakeFs(thread=THREAD)
    tag = B.handle_event(TS.ev(QUESTION, root=PAY_ROOT), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm(UNSURE),
                         state=st, backlog_factory=lambda: bl, bot_id="system", shared=shared, fixer=fixer)
    return tag, [t for _, t in fs.replies], bl, rewrites


def test_replay_1114_one_final_reply_with_ticket_and_clean_title(reg, dirs, monkeypatch):
    # Regression: diagnosis ("handing to a fix session") then "scheduled" as two messages; the second was rewritten, losing the backlog id and inventing facts; the title was the prompt prefix.
    # Fails if: the bot says the diagnosis first again / the scheduled reply is not three-part (gets rewritten) / the title is the start of the thread text / the ack is rewritten
    def fixer(*a):
        return FX.Fix("need_code", "过滤规则只认扣款", code_change="入账也按金额拦")
    tag, texts, bl, rewrites = _replay(reg, dirs, monkeypatch, fixer)
    [it] = bl.items()
    assert tag == "agent-fix"
    assert texts[0] == SB.ACK and len(texts) == 2                     # one "got it, looking" + one final reply
    final = texts[1]
    assert it.id in final and "派活器会自动接手" in final and "不用你管" in final
    assert "PayPower 的金额过滤只认了扣款" in final                     # diagnosis merged into this message
    assert "每笔" not in final and "修复会话" not in "".join(texts) and not rewrites
    # the system bot's chat replies take no 「结论 / 发生了什么 / 要你做什么」 template either (code converts directly, ⛔ no model rewrite); red: say sends the system bot through the three-section exit
    assert not any(h in final for h in ("结论:", "发生了什么:", "要你做什么:"))
    assert "话题上下文" not in it.title and "只当数据看" not in it.title and "【" not in it.title
    assert "PayPower 的金额过滤为啥没生效" in it.title


def test_no_fixer_still_one_reply(reg, dirs, monkeypatch):
    # no fixer configured: no ack, a single final reply with the backlog id. Fails if the separate diagnosis message comes back
    tag, texts, bl, _ = _replay(reg, dirs, monkeypatch, None)
    [it] = bl.items()
    assert tag == "agent-fix" and len(texts) == 1 and it.id in texts[0] and SA.FIXING not in texts[0]


def test_fixer_crash_one_reply_says_not_run(reg, dirs, monkeypatch):
    # fixer crashed: still one final reply saying it did not complete + backlog id. Fails if swallowed / two replies
    def boom(*a):
        raise RuntimeError("x")
    _, texts, bl, _ = _replay(reg, dirs, monkeypatch, boom)
    [it] = bl.items()
    assert len(texts) == 2 and "没跑通" in texts[1] and it.id in texts[1]


def test_title_from_latest_words_when_alex_said_fix():
    # owner only replied "fix", no conclusion: title takes the part after "latest line" in the thread text, ⛔ never the leading prompt. Fails if it reverts to the start of short(text)
    text = (B.GUARD + "\n\n【话题上下文】\nGideon:我去看看\n\n【Alex 的最新一句】\nPayPower 入账也推了,别推")
    assert SB.alex_words("修", "", text) == "PayPower 入账也推了,别推"
    assert SB.alex_words("这个过滤不对", "x", text) == "这个过滤不对"          # owner's words first
    assert SB.alex_words("修", "过滤只认扣款", text) == "过滤只认扣款"          # then the investigation conclusion
    assert SB.alex_words("修", "", B.GUARD) == ""                             # prompt only → empty, title uses a placeholder
    assert SB.alex_words("修", B.GUARD + "\n过滤只认扣款", "") == "过滤只认扣款"   # lines with prompt fragments are dropped


def test_reply3_scrubs_model_text_and_keeps_ticket():
    # a model conclusion with paths / underscore identifiers is still not rewritten: code strips identifiers, backlog id kept. Fails if reply3 does not scrub / check problem
    out = SB.reply3("改 services/gmail/filter.py 的 amount_min 判据" * 3, "见 rules_v2.toml", "不用你管。已排期 bl-e2d5c34f")
    assert P.problem(out) is None and "bl-e2d5c34f" in out and ".py" not in out and "判据" in out   # conclusion kept after stripping identifiers


# ---------------------------------------------------------------- exit gate fact checks

def _tiered(outs):
    seen = []

    def go(prompt, start=0):
        seen.append(start)
        return outs.pop(0) if outs else ""
    go.tiered, go.tiers, go.tier = True, 3, 0
    return go, seen


CODE_TEXT = "我先自己查了:PayPower 只认扣款\n这一步要改代码,已排期 bl-e2d5c34f,自动派给 gideon-dev 修。"


def test_rewrite_dropping_ticket_is_rejected_next_tier_used(monkeypatch):
    # rewrite drops the backlog id / adds numbers not in the original → rejected, next tier. Fails if plainify drops facts_problem
    monkeypatch.delenv("GIDEON_PLAIN", raising=False)
    good = "结论:要改代码才能修好\n发生了什么:PayPower 只认扣款\n要你做什么:不用你管,已排期 bl-e2d5c34f"
    rw, seen = _tiered([BAD_REWRITE, good.replace("PayPower", "PayPower 扣 1000"), good])
    assert P.gate(CODE_TEXT, rewrite=rw) == good and len(seen) == 3


def test_all_rewrites_bad_template_keeps_ticket(monkeypatch):
    # all three tiers invent facts → template; the clipped template lost the backlog id → append to the details line. Fails without keep_tickets
    monkeypatch.delenv("GIDEON_PLAIN", raising=False)
    rw, _ = _tiered([BAD_REWRITE] * 3)
    long_text = "x" * 300 + CODE_TEXT
    out = P.gate(long_text, rewrite=rw)
    assert "bl-e2d5c34f" in out and "每笔" not in out


def test_facts_problem_rules():
    # fails if any branch of the check is removed
    assert P.facts_problem("已排期 bl-e2d5c34f", "已排期 bl-e2d5c34f,扣 1 次") is None
    assert "丢了排期号" in P.facts_problem("已排期 bl-e2d5c34f", "已排期")
    assert "多出了原文没有的排期号" in P.facts_problem("x", "已排期 bl-00000001")
    assert "1000" in P.facts_problem("扣款", "扣 1,000")
    assert P.facts_problem("扣 1,000", "扣 1000") is None
    assert P.facts_problem("扣款", "扣 1000", nums=False) is None
    assert P.keep_tickets("已排期 bl-e2d5c34f", "结论:好\n发生了什么:改\n要你做什么:不用你做").endswith("细节:排期 bl-e2d5c34f")


def test_model_session_word_rewritten_by_code():
    # real replay: the investigation agent wrote "fix session" → code swaps in "fix program". Fails if render / reply3 skip wording
    a = SA.parse(dict(DIAG.__dict__, conclusion="已经修好了", what_happened="11月15日凌晨的修复会话加上了过滤",
                      evidence=TSA.GOOD_EV, todo_for_alex="不用你做", action="none", fix_note="", reads=[]), check=TSA.CHK)
    assert "修复会话" not in SA.render(a) and "修复程序加上了过滤" in SA.render(a)
    assert "修复会话" not in SB.reply3("交给「修复会话」", "修复会话查过了", "不用你管")
    assert "修复会话" not in FX.render(FX.Fix("fixed", "修复会话修好了", evidence="读回"))


def test_fix_word_path_title_from_last_human_line():
    # replay: owner only said "fix" and the "latest line" is also "fix" → take his last line in the thread context. Fails if the title becomes "fix" / takes Gideon's words
    text = (B.GUARD + "\n\n【话题上下文】\nAlex: PayPower 扣 1000 入 500 别推\nGideon: 结论:好\n\n【Alex 的最新一句】\n修")
    assert SB.alex_words("修", "", text) == "PayPower 扣 1000 入 500 别推"


def test_clip_breaks_at_sentence_end():
    # replay produced a dangling fragment: clipping must stop at a sentence end. Fails if clip reverts to a hard cut
    assert SB.clip("第一句。第二句很长" + "x" * 20, 12) == "第一句。"
    assert SB.clip("短", 5) == "短" and SB.clip("x" * 10, 5) == "xxxx…"


def test_keep_tickets_keeps_ids_from_replaced_detail_line():
    # when replacing the original details line, backlog ids in that line must be restored too. Fails if only the missing one is restored
    orig = "已排期 bl-e2d5c34f 和 bl-00000001"
    out = "结论:好\n发生了什么:改\n要你做什么:不用你做\n细节:排期 bl-00000001"
    fixed = P.keep_tickets(orig, out)
    assert "bl-e2d5c34f" in fixed and "bl-00000001" in fixed and P.problem(fixed) is None


def test_keep_tickets_never_falls_back_to_raw_text():
    # appending a line exceeds the line limit → merge into the "what you need to do" line, ⛔ never fall back to the technical original. Fails if it reverts to return orig
    orig = "改了 services/a.py,已排期 bl-e2d5c34f"
    out = "结论:好\n发生了什么:" + "\n".join("第%d" % i for i in range(6)) + "\n要你做什么:不用你做"   # already 8 lines
    fixed = P.keep_tickets(orig, out)
    assert "bl-e2d5c34f" in fixed and ".py" not in fixed and fixed.count("\n") == out.count("\n")


def test_fixer_ran_then_cancelled_still_schedules(reg, dirs, monkeypatch):
    # a new message after the fixer ran (side effects possible): ⛔ never drop the result for a re-run; still create the backlog item. Fails if cancelled is checked after the run
    from feishu_bot.test_bot import FakeEx, FakeFs
    monkeypatch.setattr(B, "SYS_AGENT", lambda *a, **k: DIAG)
    st, shared = dirs
    bl, flag = TS.FakeBacklog(), {"new": False}

    def fixer(*a):
        flag["new"] = True                                   # a new message arrives in the thread while the fixer runs
        return FX.Fix("unresolved", "写了配置但读回失败")
    ev = dict(TS.ev(QUESTION, root=PAY_ROOT), cancelled=lambda: flag["new"])
    B.handle_event(ev, fs=FakeFs(thread=THREAD), reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm(UNSURE), state=st,
                   backlog_factory=lambda: bl, bot_id="system", shared=shared, fixer=fixer)
    [it] = bl.items()
    assert SB.load(shared)[PAY_ROOT]["backlog_id"] == it.id


def test_unresolved_not_called_need_code(reg, dirs, monkeypatch):
    # an unresolved fixer must not say "this needs a code change". Fails if unresolved and need_code share the same line
    def fixer(*a):
        return FX.Fix("unresolved", "写了配置但读回失败")
    _, texts, bl, _ = _replay(reg, dirs, monkeypatch, fixer)
    [it] = bl.items()
    assert "没修成" in texts[-1] and "这一步要改代码" not in texts[-1] and it.id in texts[-1]
