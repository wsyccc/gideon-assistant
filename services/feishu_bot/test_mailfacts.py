# -*- coding: utf-8 -*-
"""Leftovers of original-email follow-ups:
(1) amount / card / time questions answered confidently without reading the original email -> pushed back too (not only when "unsure");
(2) a reply calling a PAD bank debit a card (or vice versa) -> a correction line is appended at the exit;
(3) payment facts from the escalation tier's delegated email read are passed back to the bot, whose exit fills in / corrects as well.
Fixtures reuse test_deepmail (fake model / executor / Feishu, no network). Questions and replies are Chinese by design."""
from __future__ import annotations

import importlib
import json

import pytest

from feishu_bot import bot as B
from feishu_bot import deepanswer as DA
from feishu_bot import mailreply as MR
from gideon.gateway import exhaust as EXH

_td = importlib.import_module("feishu_bot.test_deepmail")
Llm, MailEx, FakeFs, ev, call, reg = _td.Llm, _td.MailEx, _td.FakeFs, _td.ev, _td.call, _td.reg
MID, Q, CTX, THREAD, GOOD, BAD = _td.MID, _td.Q, _td.CTX, _td.THREAD, _td.GOOD, _td.BAD
PAD = "扣款:157.00 加元,PAD 预授权银行扣款 尾号 0042(从银行账户直接扣,不是信用卡)"
VISA = "扣款:12.00 加元,Visa 卡 尾号 4242"
# The typical mistake: email not read, confidently guessing "credit card" from the notification summary
GUESS = "扣了 157.00 加元,是尾号 0042 的信用卡。"
# GOOD's amount 157.00 / GST 7.48 / tail 0042 each have quote support (numbers in answers must be in verified quotes / payline)
EV_GOOD = [{"cap": MR.CAP_READ, "quote": "Paid via PAD 0042"}, {"cap": MR.CAP_READ, "quote": "149.52 7.48 157.00"}]
PAY_THREAD = {**THREAD, "messages": [{**m, "payment": PAD} for m in THREAD["messages"]]}


def _run(tmp_path, reg, llm, thread=PAY_THREAD, q=Q):
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": CTX}))
    fs, ex = FakeFs(), MailEx(reg)
    ex.thread = thread
    B.handle_event(ev(q), fs=fs, reg=reg, executor=ex, llm_factory=lambda: llm, state=tmp_path)
    return fs, ex


# -------------------------------------------------------------- (1) confident answers also need the original email read

def test_mail_unread_only_for_fact_questions():
    # Red when: mail_unread ignores amount / card / time questions; still missing after reading the email; small talk also requires reading
    for q in (Q, "什么时候扣的", "多少钱", "用的哪个账户", "how much was it"):
        assert EXH.mail_unread(q, []) == ["原邮件(gmail__read_thread)"], q
    ok = {"capability": "gmail.read_thread", "status": "succeeded",
          "result": {"status": "succeeded", "receipt": {"result": {"found": True, "messages": THREAD["messages"][-1:]}}}}
    assert EXH.mail_unread(Q, [ok]) == []
    assert EXH.mail_unread("谢谢", []) == [] and EXH.mail_unread(Q, [], pre_covered=("mail",)) == []


def test_confident_guess_without_reading_mail_is_sent_back(reg, tmp_path):
    # Red when: agent.handle only checks the email when is_unsure -> GUESS (confident, unread) sent to the owner as is
    llm = Llm({"content": GUESS}, call("gmail__read_thread", {"message_id": MID}), {"content": GOOD})
    fs, ex = _run(tmp_path, reg, llm)
    assert "还没读原邮件" in str(llm.seen[1][-1]["content"]) and "不确定" not in str(llm.seen[1][-1]["content"])
    assert [c[1] for c in ex.calls if c[0] == MR.CAP_READ] == [{"message_id": MID}]
    assert fs.replies[-1][1].startswith("扣了 157.00") and "信用卡" not in fs.replies[-1][1].split("\n")[0]


def test_still_not_reading_escalates(reg, tmp_path, monkeypatch):
    # Red when: email still unread after pushbacks -> Reply.unsure not set, no escalation, GUESS sent
    seen = {}

    def deep(question, ctx, reply, calls, **k):
        seen.update(k, reply=reply)
        return GOOD
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    fs, _ = _run(tmp_path, reg, Llm({"content": GUESS}, {"content": GUESS}, {"content": GUESS}))
    assert seen["reply"] == GUESS and seen["mail"]["message_id"] == MID and fs.replies[-1][1] == GOOD


def test_reading_mail_first_is_not_sent_back(reg, tmp_path):
    # Red when: a confident answer after reading the email is still pushed back (extra round)
    llm = Llm(call("gmail__read_thread", {"message_id": MID}), {"content": GOOD})
    fs, _ = _run(tmp_path, reg, llm)
    assert len(llm.seen) == 2 and fs.replies[-1][1] == GOOD


# -------------------------------------------------------------- (2) payment-method check

def test_keep_payment_corrects_wrong_method():
    # Red when: keep_payment only checks amount / tail -> PAD called a card with the same tail passes; or "not a credit card" is wrongly corrected
    assert DA.keep_payment(GUESS, PAD).endswith("\n更正:原邮件" + PAD)
    assert DA.keep_payment("扣了 157.00 加元,尾号 0042 那张卡", PAD).endswith("更正:原邮件" + PAD)
    ok = "扣了 157.00 加元,从尾号 0042 的银行账户直接扣(PAD,不是信用卡)。"
    assert DA.keep_payment(ok, PAD) == ok
    assert DA.keep_payment("扣了 12.00 加元,从银行账户直扣,尾号 4242", VISA).endswith("更正:原邮件" + VISA)
    assert DA.keep_payment("扣了 12.00 加元,Visa 卡尾号 4242", VISA) == "扣了 12.00 加元,Visa 卡尾号 4242"
    assert DA.keep_payment("扣了 12.00 加元,刷的卡", "扣款:12.00 加元") == "扣了 12.00 加元,刷的卡"     # Method not recognized: not checked


def test_wrong_method_reply_gets_correction_end_to_end(reg, tmp_path):
    # Red when: email (PAD) read but the reply still says credit card -> no correction line
    llm = Llm(call("gmail__read_thread", {"message_id": MID}), {"content": GUESS})
    fs, _ = _run(tmp_path, reg, llm)
    assert fs.replies[-1][1].endswith("更正:原邮件" + PAD)


# -------------------------------------------------------------- (3) payment facts from escalation reads passed back

def test_escalate_reports_payment_it_read(reg):
    # Red when: escalate reads the email but does not write found["payment"] (bot exit cannot fill in a missing amount / tail)
    run = _td.Run({"codex": [{"answer": "", "reads": []},
                             {"answer": GOOD, "sure": True, "evidence": [{"source": "x", "quote": "Paid via PAD 0042"}]}]})
    found: dict = {}
    out = DA.escalate(Q, B.elsa_ctx_block(CTX), BAD, [], reg=reg, run=run, mail=MR.target(CTX), found=found,
                      read_fn=lambda c, p: PAY_THREAD if c == MR.CAP_READ else {"results": []})
    assert out and found == {"payment": PAD}


def test_bot_merges_escalated_payment_into_keep(reg, tmp_path, monkeypatch):
    # Red when: the bot exit only looks at Qwen's r.calls -> PAD facts read by escalation never reach keep_payment, "card" is not corrected
    def deep(question, ctx, reply, calls, *, found=None, **k):
        found["payment"] = PAD
        return "扣了 157 加元,是那张尾号 0042 的卡。"
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    fs, _ = _run(tmp_path, reg, Llm({"content": BAD}, {"content": BAD}, {"content": BAD}))
    assert fs.replies[-1][1].endswith("更正:原邮件" + PAD)


# -------------------------------------------------------------- review round 1

def _read(status="succeeded", result=None):
    return {"capability": "gmail.read_thread", "status": status, "result": {"status": status, "receipt": {"result": result}}}


def test_failed_or_empty_mail_read_does_not_count():
    # Red when: mail_unread treats a failed / not-found gmail.read_thread as read -> the model guesses confidently after a failed read
    assert EXH.mail_unread(Q, [_read("failed", None)]) and EXH.mail_unread(Q, [_read(result={"found": False, "messages": []})])
    assert EXH.mail_unread(Q, [_read(result={"found": True, "messages": THREAD["messages"][-1:]})]) == []


def test_unread_guess_not_sent_when_escalation_fails(reg, tmp_path):
    # Red when: email still unread after pushbacks and escalation failed too (conftest default DEEP_AGENT -> None) -> GUESS sent (+ what was searched)
    fs, _ = _run(tmp_path, reg, Llm({"content": GUESS}, {"content": GUESS}, {"content": GUESS}))
    assert fs.replies[-1][1].startswith(DA.MAIL_UNREAD_TEXT) and "0042 的信用卡" not in fs.replies[-1][1]


def test_card_brand_alone_counts_as_card():
    # Red when: _CARD_SAY misses a bare card brand -> PAD described as "paid with Visa" is not corrected
    assert DA.keep_payment("扣了 157.00 加元,尾号 0042,用 Visa 支付的。", PAD).endswith("更正:原邮件" + PAD)
    assert DA.keep_payment("扣了 157.00 加元,尾号 0042,不是 Visa,是银行账户直扣。", PAD).endswith("尾号 0042,不是 Visa,是银行账户直扣。")


# -------------------------------------------------------------- review round 2

def test_deep_answer_for_mail_fact_needs_mail_quote(reg):
    # Red when: an escalated answer to an original-email fact question has no email quote (only a best guess) and is still used
    acc = DA.mail_accept(None, True)
    assert not acc("x", DA.Deep("扣了信用卡", [], False, "没读到", "大概是信用卡", "codex"))
    assert acc("x", DA.Deep(GOOD, EV_GOOD, True, "", "", "codex"))
    assert DA.mail_accept(None, False) is None
    # End to end: the thread read by escalation lacks the email (found=False) -> model can only guess -> all three tiers fail -> guess not sent
    run = _td.Run({"codex": [{"answer": "", "reads": []}, {"answer": GUESS, "sure": False, "missing": "原邮件", "best_guess": GUESS}],
                   "agy": [{"answer": "", "reads": []}, {"answer": GUESS, "sure": False, "missing": "原邮件", "best_guess": GUESS}],
                   "claude": [{"answer": "", "reads": []}, {"answer": GUESS, "sure": False, "missing": "原邮件", "best_guess": GUESS}]})
    out = DA.escalate(Q, "", GUESS, [], reg=reg, run=run, mail=MR.target(CTX), accept=DA.mail_accept(None, True),
                      read_fn=lambda c, p: {"found": False, "messages": []})
    assert out is None


def test_held_write_does_not_carry_unread_guess(reg, tmp_path, monkeypatch):
    # Red when: a write pending confirmation this turn (held) -> escalation and fallback skipped, GUESS sent as card summary / reply
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: (_ for _ in ()).throw(AssertionError("pending confirmation: must not escalate")))
    from gideon.gateway import agent as AG
    real = AG.handle

    def handle(*a, **k):
        r = real(*a, **k)
        k["executor"].held.append({"cap": "calendar.create_event", "args": {"title": "x"}})     # Simulate a write held this turn
        return r
    monkeypatch.setattr(AG, "handle", handle)
    fs, _ = _run(tmp_path, reg, Llm({"content": GUESS}, {"content": GUESS}, {"content": GUESS}))
    assert all("0042 的信用卡" not in t for _, t in fs.replies)


# -------------------------------------------------------------- review round 3

def test_mail_accept_needs_fact_quote_and_no_contradiction():
    # Red when: quoting the subject line counts as support; wrong method / wrong tail in the answer still passes
    ev_ok = EV_GOOD
    acc = DA.mail_accept(None, True, {"payment": PAD})
    assert not acc(GOOD, DA.Deep(GOOD, [{"cap": MR.CAP_READ, "quote": "***PAYMENT RECEIVED***"}], True, "", "", "codex"))
    assert acc(GOOD, DA.Deep(GOOD, ev_ok, True, "", "", "codex"))
    assert not acc(GUESS, DA.Deep(GUESS, ev_ok, True, "", "", "codex"))
    assert not acc("扣了 157.00 加元,银行账户尾号 1234", DA.Deep("x", ev_ok, True, "", "", "codex"))


def test_keep_payment_adds_method_when_reply_omits_it():
    # Red when: original has a method but no tail (Paid by Visa), reply has the amount without a method -> not appended
    line = "扣款:12.00 加元,Visa 卡"
    assert DA.keep_payment("扣了 12.00 加元。", line).endswith("细节:原邮件" + line)
    assert DA.keep_payment("扣了 12.00 加元,刷的 Visa。", line) == "扣了 12.00 加元,刷的 Visa。"
    assert DA.keep_payment("扣了 12.00 加元。", "扣款:12.00 加元") == "扣了 12.00 加元。"


def test_escalation_read_mail_but_failed_reports_code_facts(reg, tmp_path, monkeypatch):
    # Red when: escalation read the email (found has payment) but the answer failed the gate -> still says "could not read" then appends facts, contradicting itself
    def deep(question, ctx, reply, calls, *, found=None, **k):
        found["payment"] = PAD
        return None
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    fs, _ = _run(tmp_path, reg, Llm({"content": GUESS}, {"content": GUESS}, {"content": GUESS}))
    out = fs.replies[-1][1]
    assert "没读到" not in out and "0042 的信用卡" not in out and "157.00" in out and "尾号 0042" in out


# -------------------------------------------------------------- amounts / dates / card tails in answers need quote support

def test_mail_accept_amount_must_match_quote_or_payline():
    # Red when: quoting "Amount paid $157.00" (fact-bearing) but answering "charged $999" passes the gate
    q = [{"cap": MR.CAP_READ, "quote": "Amount paid $157.00"}]
    acc = DA.mail_accept(None, True)
    assert not acc("x", DA.Deep("扣了 $999。", q, True, "", "", "codex"))
    assert not acc("x", DA.Deep("扣了 999 加元。", q, True, "", "", "codex"))
    assert not acc("x", DA.Deep("扣了 157.99。", q, True, "", "", "codex"))       # Compared by value: 157.99 does not count as 157.00
    assert acc("x", DA.Deep("扣了 $157,PAD 扣的。", q, True, "", "", "codex"))
    assert acc("x", DA.Deep("扣了 157.00 加元。", q, True, "", "", "codex"))
    # When unsure, best_guess is a claim too; evidence lines (quotes in render) are not claims
    assert not acc("x", DA.Deep("没找到明确原话", q, False, "金额", "大概 $999", "codex"))
    # Not in the quote but in the code-computed payline facts -> supported; quotes from other capabilities do not count
    pad_only = [{"cap": MR.CAP_READ, "quote": "Paid via PAD 0042"}]
    assert DA.mail_accept(None, True, {"payment": PAD})("x", DA.Deep("扣了 157.00 加元。", pad_only, True, "", "", "codex"))
    assert not acc("x", DA.Deep("扣了 999 加元。", q + [{"cap": "web.search", "quote": "fee 999 dollars"}], True, "", "", "codex"))


def test_mail_accept_date_and_tail_must_match_quote():
    # Red when: answer date / tail differs from the quote and still passes (tail unchecked without payline)
    q = [{"cap": MR.CAP_READ, "quote": "Transaction Date: 11/15/2026 01:29 PM"}, {"cap": MR.CAP_READ, "quote": "Paid via PAD 0042"}]
    acc = DA.mail_accept(None, True)
    assert acc("x", DA.Deep("11 月 15 日从尾号 0042 的账户扣的。", q, True, "", "", "codex"))
    assert acc("x", DA.Deep("Nov 15 扣的。", q, True, "", "", "codex"))
    assert not acc("x", DA.Deep("11 月 16 日扣的。", q, True, "", "", "codex"))
    assert not acc("x", DA.Deep("2026-12-15 扣的。", q, True, "", "", "codex"))
    assert not acc("x", DA.Deep("尾号 1234 的账户扣的。", q, True, "", "", "codex"))
    # The email's sent date (item metadata) never supports a charge date; answers with no amount / date are not blocked
    assert not acc("x", DA.Deep("11 月 15 日扣的。", [{"cap": MR.CAP_READ, "quote": "Paid via PAD 0042", "date": "2026-11-15"}], True, "", "", "codex"))
    assert acc("x", DA.Deep("是 PAD 银行扣款。", q[1:], True, "", "", "codex"))


def test_mail_accept_money_currency_and_year():
    # Red when: any number in the original (card tail) counts as an amount; currencies not compared; year dropped from dates
    acc = DA.mail_accept(None, True)
    pad = [{"cap": MR.CAP_READ, "quote": "Paid via PAD 1234"}]
    assert not acc("x", DA.Deep("扣了 $1234。", pad, True, "", "", "codex"))
    usd = [{"cap": MR.CAP_READ, "quote": "Amount charged: USD 100"}]
    assert not acc("x", DA.Deep("扣了 100 加元。", usd, True, "", "", "codex"))
    assert acc("x", DA.Deep("扣了 100 美元。", usd, True, "", "", "codex"))
    assert acc("x", DA.Deep("扣了 $100。", usd, True, "", "", "codex"))          # Answer currency unclear = compare value only
    day = [{"cap": MR.CAP_READ, "quote": "Transaction Date: 2025-11-15"}]
    assert not acc("x", DA.Deep("2026-11-15 扣的。", day, True, "", "", "codex"))
    assert not acc("x", DA.Deep("2026 年 11 月 15 日扣的。", day, True, "", "", "codex"))
    assert acc("x", DA.Deep("2025 年 11 月 15 日扣的。", day, True, "", "", "codex"))
    assert acc("x", DA.Deep("11 月 15 日扣的。", day, True, "", "", "codex"))
    assert not acc("x", DA.Deep("Nov 15, 2026 扣的。", day, True, "", "", "codex"))


def test_mail_accept_bare_amount_due_lines_year_and_tail_context():
    # Red when: "扣了999" ("charged 999") is not recognized as an amount; Balance due supports "charged"; month/day-only quotes support any year;
    # any 4-digit number in a quote counts as a tail; "$100 CAD" loses its currency
    acc = DA.mail_accept(None, True)
    paid = [{"cap": MR.CAP_READ, "quote": "Amount paid $157.00"}]
    assert not acc("x", DA.Deep("扣了999", paid, True, "", "", "codex"))
    assert acc("x", DA.Deep("扣了157,一共刷了 2 次", paid, True, "", "", "codex"))   # "2 次" (2 times) is not an amount
    both = [{"cap": MR.CAP_READ, "quote": "Amount paid $157.00"}, {"cap": MR.CAP_READ, "quote": "Balance due $999.00"}]
    assert not acc("x", DA.Deep("扣了 $999。", both, True, "", "", "codex"))
    assert acc("x", DA.Deep("还欠 $999,已扣 $157。", both, True, "", "", "codex"))
    due = [{"cap": MR.CAP_READ, "quote": "Due Date: Nov 20, 2026"}, {"cap": MR.CAP_READ, "quote": "Amount paid $157.00"}]
    assert not acc("x", DA.Deep("11 月 20 日扣的 $157。", due, True, "", "", "codex"))
    assert acc("x", DA.Deep("到期日 11 月 20 日。", due, True, "", "", "codex"))
    md = [{"cap": MR.CAP_READ, "quote": "Paid on Nov 15"}]
    assert not acc("x", DA.Deep("2026 年 11 月 15 日扣的。", md, True, "", "", "codex"))
    assert acc("x", DA.Deep("11 月 15 日扣的。", md, True, "", "", "codex"))
    yr = [{"cap": MR.CAP_READ, "quote": "Paid in 2026 via account"}]
    assert not acc("x", DA.Deep("尾号 2026 的账户扣的。", yr, True, "", "", "codex"))
    cad = [{"cap": MR.CAP_READ, "quote": "Amount paid $100 CAD"}]
    assert not acc("x", DA.Deep("扣了 100 美元。", cad, True, "", "", "codex"))
    assert acc("x", DA.Deep("扣了 100 加元。", cad, True, "", "", "codex"))


# -------------------------------------------------------------- Qwen unavailable: original-email fact questions never go to the tool-less cloud_answer

class _DownLlm:
    """ask raises LLMUnavailable immediately (Qwen busy / down)."""

    def chat(self, msgs, tools, **kw):
        from gideon.gateway.llm import LLMUnavailable
        raise LLMUnavailable("HTTP 503 overloaded")


def _down(tmp_path, reg, monkeypatch, *, factory=False, q=Q, deep=None):
    from gideon.gateway.llm import LLMUnavailable
    clouds = []
    monkeypatch.setattr(B.fallback, "cloud_answer", lambda p, r=None: clouds.append(p) or GUESS)    # Tool-less cloud tier: can only guess from the summary
    seen: dict = {}
    tmp_path = tmp_path / f"s{len(list(tmp_path.iterdir()))}"      # One state dir per call (same message_id would be deduplicated)
    tmp_path.mkdir()
    if deep is not None:
        def spy(question, ctx, reply, calls, **k):
            seen.update(k, question=question, ctx=ctx)
            return deep(question, ctx, reply, calls, **k)
        monkeypatch.setattr(B, "DEEP_AGENT", spy)
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": CTX}))
    fs, ex = FakeFs(), MailEx(reg)
    ex.thread = PAY_THREAD

    def boom():
        raise LLMUnavailable("down")
    tag = B.handle_event(ev(q), fs=fs, reg=reg, executor=ex, llm_factory=boom if factory else (lambda: _DownLlm()), state=tmp_path)
    return tag, fs, clouds, seen


def test_llm_down_mail_fact_goes_through_pinned_mail_read(reg, tmp_path, monkeypatch):
    # Red when: ask raises LLMUnavailable / client creation raises, and the fact question still goes to the tool-less cloud_answer -> summary guess (GUESS) sent as fact;
    # or the escalation tier does not pin the email / lacks the exit gate
    for factory in (False, True):
        tag, fs, clouds, seen = _down(tmp_path, reg, monkeypatch, factory=factory, deep=lambda *a, **k: GOOD)
        assert clouds == [] and fs.replies[-1][1] == GOOD and tag == "fallback-cloud", factory
        assert seen["mail"]["message_id"] == MID and seen["accept"] is not None and "found" in seen
        assert "message_id" in seen["ctx"] or MID in seen["ctx"] or "PAYMENT RECEIVED" in seen["ctx"], factory


def test_llm_down_mail_fact_unverified_not_sent(reg, tmp_path, monkeypatch):
    # Red when: escalation also fails -> falls back to cloud_answer's guess / says "not read" after reading the email / drops the code-extracted payment facts
    _, fs, clouds, _ = _down(tmp_path, reg, monkeypatch, deep=lambda *a, **k: None)
    assert clouds == [] and fs.replies[-1][1].startswith(DA.MAIL_UNREAD_TEXT) and "0042 的信用卡" not in fs.replies[-1][1]

    def read_but_reject(q, ctx, reply, calls, *, found=None, **k):
        found["payment"] = PAD
        return None
    _, fs, clouds, _ = _down(tmp_path, reg, monkeypatch, factory=True, deep=read_but_reject)
    assert clouds == [] and fs.replies[-1][1].startswith("原邮件我读到了") and PAD in fs.replies[-1][1]


def test_llm_down_real_escalate_reads_mail_and_gates_guess(reg, tmp_path, monkeypatch):
    # Red when: fallback gives the cloud no delegated email read (round 1 reads lack the pinned gmail.read_thread) / exit gate does not verify quotes -> cloud's summary guess accepted
    run = _td.Run({"codex": [{"answer": GUESS, "sure": True, "reads": []}, {"answer": GUESS, "sure": True, "evidence": []}],
                   "claude": [{"answer": GUESS, "sure": True, "reads": []}, {"answer": GUESS, "sure": True, "evidence": []}]})
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: DA.escalate(*a, **{**k, "run": run}))
    _, fs, clouds, _ = _down(tmp_path, reg, monkeypatch)
    assert clouds == [] and any("Paid via PAD 0042" in p for _, p in run.prompts)     # Email text read by code reached the cloud prompt
    assert fs.replies[-1][1].startswith("原邮件我读到了") and "0042 的信用卡" not in fs.replies[-1][1]


def test_llm_down_non_fact_question_keeps_cloud_answer(reg, tmp_path, monkeypatch):
    # Red when: small talk / non amount-method-time questions are blocked as "email not read" (over-blocking) instead of the cloud fallback
    _, fs, clouds, seen = _down(tmp_path, reg, monkeypatch, q="谢谢,知道了", deep=lambda *a, **k: GOOD)
    assert len(clouds) == 1 and seen == {}


# ---------------------------------------------------------------- the original mail was read but no payment facts extracted

NO_PAY_THREAD = {**THREAD, "messages": [{k: v for k, v in m.items() if k != "payment"} for m in THREAD["messages"]]}


# : mail too large / body unparsable: the connector still returns it but marked read=False (does not count as read)
UNREADABLE_THREAD = {**THREAD, "messages": [{**m, "read": False} for m in NO_PAY_THREAD["messages"]]}


@pytest.mark.parametrize("thread,want", [(NO_PAY_THREAD, {"read": True}), ({"found": False, "messages": []}, {}), (UNREADABLE_THREAD, {})])
def test_escalate_marks_mail_read_without_payment(reg, thread, want):
    # Red if: nothing recorded when the pinned mail is read without payment (the bot can only say "not read"); not reading it also recorded as read
    run = _td.Run({be: [{"answer": GUESS, "sure": True, "evidence": []}] * 2 for be in ("codex", "agy", "claude")})
    found: dict = {}
    DA.escalate(Q, B.elsa_ctx_block(CTX), BAD, [], reg=reg, run=run, mail=MR.target(CTX), found=found,
                read_fn=lambda c, p: thread if c == MR.CAP_READ else {"results": []}, accept=DA.mail_accept(None, True, found))
    assert found == want


def test_mail_read_but_unverified_is_not_reported_unread(reg, tmp_path, monkeypatch):
    # Red if: escalation read the mail (no payment facts) and the answer failed the gate -> still replies "not read this time" (both exits: normal / Qwen unavailable)
    def deep(question, ctx, reply, calls, *, found=None, **k):
        found["read"] = True
        return None
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    fs, _ = _run(tmp_path / "a", reg, Llm({"content": GUESS}, {"content": GUESS}, {"content": GUESS}))
    _, down, clouds, _ = _down(tmp_path / "b", reg, monkeypatch, deep=deep)
    for out in (fs.replies[-1][1], down.replies[-1][1]):
        assert out.startswith("原邮件我读到了") and "没读到" not in out and "0042 的信用卡" not in out
    assert clouds == []
