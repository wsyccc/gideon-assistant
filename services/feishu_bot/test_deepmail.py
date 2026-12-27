# -*- coding: utf-8 -*-
"""For follow-up questions in a Gmail-notification thread, Elsa must read the original email herself.
Replays a real case: Elsa pushed "dance tuition charged" (notify_ctx has mail.from_addr + message_id), the owner asked in the thread
"which card was charged and how much", and Elsa (Qwen only) answered "the sender address was not stored, send me the sender email or forward it" --
when one gmail.read_thread message_id=... call would have returned 157.00 / Paid via PAD 0042.
Fixtures reuse test_bot / test_mailreply (fake model / executor / Feishu, no network). Questions and replies are Chinese by design."""
from __future__ import annotations

import importlib
import json

from feishu_bot import bot as B
from feishu_bot import deepanswer as DA
from feishu_bot import mailreply as MR
from gideon.core.executor import Outcome
from gideon.gateway import exhaust as EXH

_tb = importlib.import_module("feishu_bot.test_bot")
_tm = importlib.import_module("feishu_bot.test_mailreply")
FakeLlm, ev, reg, call, FakeFs = _tb.FakeLlm, _tb.ev, _tb.reg, _tb.call, _tb.FakeFs

MID = "<00.00.00000.00000000@i-00000000000000000.mta.example.sparkpost>"
ADDR = "noreply@classportal.example"
Q = "扣了哪张卡多少钱"
CTX = {"category": "gmail.course", "bot": "elsa", "title": "Example Dance 11月学费已扣", "service": "gmail-watch", "ts": 1794778354,
       "body": "结论:Mia 周六舞蹈课的11月学费已成功扣款。\n发生了什么:舞蹈中心发来了扣款收据,扣款日期是11月15日。\n要你做什么:不用你做",
       "mail": {"from_addr": ADDR, "from_name": "The Example Dance Centre", "message_id": MID, "subject": "***PAYMENT RECEIVED***"}}
RECEIPT = ("Payment Summary\n Fee Date Type Student Activity Amount GST Amount Paid\n 11/15/2026\n Tuition Fee\n - Nov\n Mia Smith\n"
           " Pre-Primary Ballet/Tap Combo (Year 2)* (Sat)\n 149.52\n 7.48\n 157.00\n Payment:\n 157.00 \n Billing Information\n"
           " Paid via PAD 0042\n SUCCESS \n Transaction Date: 11/15/2026 01:29 PM")
OTHER = "Old private note to the dance centre about the recital"     # Other messages in the same thread / old replies: must never reach the cloud
THREAD = {"found": True, "complete": True, "thread_id": "1800000000000000003", "later": [],
          "style": [{"subject": "Re: recital", "text": OTHER}],
          "messages": [{"uid": 1, "from": "alex@example.com", "alex": True, "message_id": "<old@x>", "subject": "recital",
                        "date": "Mon, 2 Nov 2026 10:00:00 +0000", "text": OTHER, "read": True},
                       {"uid": 38247, "from": ADDR, "alex": False, "people": [ADDR], "subject": "***PAYMENT RECEIVED***",
                        "message_id": MID, "date": "Sun, 15 Nov 2026 21:29:35 +0000", "text": RECEIPT, "read": True}],
          "reply": {"to": ADDR, "in_reply_to": MID, "subject": "Re: ***PAYMENT RECEIVED***"}}
BAD = "这封通知里没存到发件人地址,要你把发件人邮箱发我或转发邮件给我,我才能查扣了哪张卡。"
GOOD = "扣了 157.00 加元(含 GST 7.48),是 PAD 预授权银行扣款,账户尾号 0042,Mia 11 月芭蕾 / 踢踏学费。"


class Llm(FakeLlm):
    def __init__(self, *turns):
        super().__init__(*turns)
        self.tools = []

    def chat(self, msgs, tools, **kw):
        self.tools.append([t["function"]["name"] for t in tools])
        return super().chat(msgs, tools, **kw)


class MailEx(_tm.MailEx):
    def __init__(self, reg):
        super().__init__(reg, thread=THREAD)

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        if cid != MR.CAP_READ:
            self.calls.append((cid, args, principal_kind, principal_id, request_id))
            return Outcome("succeeded", cid, "ok", receipt=_tm._receipt(cid, {"results": [], "events": []}))
        return super().execute(cid, args, principal_kind=principal_kind, principal_id=principal_id, request_id=request_id)


def _run(tmp_path, reg, llm, sender=_tb.ALEX):
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": CTX}))
    fs, ex = FakeFs(), MailEx(reg)
    tag = B.handle_event(ev(Q, sender=sender), fs=fs, reg=reg, executor=ex, llm_factory=lambda: llm, state=tmp_path)
    return tag, fs, ex


# -------------------------------------------------------------- criteria (exhaust)

def test_real_reply_counts_as_pushing_back():
    # Red when: ASK_RE misses "send me the sender email / forward the email" and NOINFO_RE ("not stored") is absent -> that reply is not unsure, no pushback, no escalation
    assert EXH.is_unsure(BAD) and EXH.pushes_back(BAD)
    assert EXH.is_unsure("通知里没存到发件人地址") and EXH.pushes_back("通知里没存到发件人地址") and EXH.pushes_back("麻烦把那封邮件转发给我")
    assert EXH.asks_material("你发我一下邮箱地址") and EXH.asks_material("请把发件人邮箱发我")
    # Normal statements are not flagged (the system bot uses is_unsure too): "no anomaly recorded" / "noted" are not push-backs
    assert not EXH.is_unsure("这次没有记录到异常") and not EXH.is_unsure(GOOD) and not EXH.is_unsure("已记下了")


def test_missing_demands_original_mail_when_thread_root_is_gmail():
    # Red when: missing ignores mail -> Qwen says "not stored" without calling any tool and is not pushed back; or pushed back after reading the email
    gaps = EXH.missing(Q, [], school=False, mail=True)
    assert gaps and gaps[0].startswith("原邮件") and EXH.tools_to_add(gaps) == ["gmail.read_thread"]
    read = [{"capability": "gmail.read_thread", "status": "succeeded", "args": "{}"}]
    assert EXH.missing(Q, read, school=False, mail=True) == []
    assert "gmail__read_thread" in EXH.retry_text(Q, gaps) and "没存到" in EXH.retry_text(Q, gaps)


# -------------------------------------------------------------- Elsa end to end

def test_real_case_qwen_gets_mail_tool_and_is_sent_back_to_read_it(reg, tmp_path, monkeypatch):
    # Red when: an Elsa thread with notify_ctx.mail lacks the gmail.read_thread tool (even if toolpick skipped it) / the prompt lacks sender, subject, Message-ID /
    # "not stored" is not pushed back -> sent to the owner as is
    from gideon.gateway import toolpick as TP
    monkeypatch.setattr(TP, "pick", lambda reg, text: ["calendar.events"])
    llm = Llm({"content": BAD}, call("gmail__read_thread", {"message_id": "<other@bank.com>"}), {"content": GOOD})
    tag, fs, ex = _run(tmp_path, reg, llm)
    assert tag == "replied" and fs.replies[-1][1].startswith("扣了 157.00")
    assert "gmail__read_thread" in llm.tools[0]
    prompt = json.dumps(llm.seen[0], ensure_ascii=False)
    assert ADDR in prompt and "***PAYMENT RECEIVED***" in prompt and f"message_id={MID}" in prompt
    assert "gmail__read_thread" in str(llm.seen[1][-1]["content"])          # Pushback names the original email
    assert [c[1] for c in ex.calls if c[0] == MR.CAP_READ] == [{"message_id": MID}]   # A different Message-ID written by the model is replaced by code with this email
    after = json.dumps(llm.seen[2], ensure_ascii=False)                    # The turn after reading: tool results keep only the pinned email
    assert "Paid via PAD 0042" in after and OTHER not in after


def test_still_pushing_back_escalates_with_pinned_mail(reg, tmp_path, monkeypatch):
    # Red when: Qwen still says "not stored" after pushback and does not escalate to Codex -> Claude, or escalation lacks the thread's original email (the cloud cannot read email)
    seen = {}

    def deep(question, ctx, reply, calls, *, reg, read_fn, exclude, accept, mail=None, seed=None, found=None):
        seen.update(mail=mail, reply=reply, seed=seed)
        return GOOD
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    tag, fs, _ = _run(tmp_path, reg, Llm({"content": BAD}, {"content": BAD}, {"content": BAD}))
    assert fs.replies[-1][1] == GOOD and seen["reply"] == BAD
    assert seen["mail"]["message_id"] == MID and seen["mail"]["from_addr"] == ADDR
    assert seen["seed"] == ()          # A payment follow-up maps to no other domain: the escalation tier never seeds a Klasso search with the question


def test_sam_gets_no_mail_tool(reg, tmp_path, monkeypatch):
    # Red when: gmail.read_thread (owner only) is offered for the spouse's questions (the executor would refuse, misleading); the escalation tier must not carry the email either
    import dataclasses
    from gideon.config import Principal
    reg = dataclasses.replace(reg, principals=reg.principals + (Principal("feishu", "ou_sam", "sam"),))
    seen = {}
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: seen.update(k) or None)
    llm = Llm({"content": GOOD})
    _run(tmp_path, reg, llm, sender="ou_sam")
    prompt = json.dumps(llm.seen[0], ensure_ascii=False)
    assert ADDR in prompt and f"gmail__read_thread(message_id={MID})" not in prompt and "mail" not in seen


# -------------------------------------------------------------- escalation tier (deepanswer)

class Run:
    """Fake runner: returns scripted JSON per tier; records prompts."""

    def __init__(self, script):
        self.script, self.prompts, self.tasks = script, [], []

    def __call__(self, task, chain=None, **kw):
        from gideon.agents.base import AgentResult
        be = chain[0]
        self.prompts.append((be, task.prompt))
        self.tasks.append(task)
        return AgentResult(ok=True, backend=be, data=self.script[be].pop(0))


def test_escalate_pins_mail_read_and_rejects_asking_for_material(reg):
    # Red when: the escalation tier cannot read the original email (DENY blocks gmail and mail is not given) / another message_id from the model is run (any email readable) /
    # Codex's "send me the sender email" is accepted / original-email quotes fail to verify
    reads = []

    def read_fn(cap, params):
        reads.append((cap, dict(params)))
        return THREAD if cap == MR.CAP_READ else {"results": []}
    evil = {"cap": "gmail.read_thread", "params": {"message_id": "<other@x>", "address": "bank@x.com"}}
    qwen_calls = [{"capability": "gmail.read_thread", "args": "{}", "status": "succeeded",
                   "result": {"status": "succeeded", "receipt": {"result": THREAD}}}]
    run = Run({"codex": [{"answer": "", "reads": [evil]}, {"answer": "通知里没存到发件人,请把发件人邮箱发给我", "sure": False,
                                                         "missing": "原邮件", "best_guess": "请把邮件转发给我"}],
               "agy": [{"answer": "", "reads": []},
                       {"answer": GOOD, "sure": True, "evidence": [{"source": "x", "quote": "Paid via PAD 0042"}]}]})
    out = DA.escalate(Q, B.elsa_ctx_block(CTX), BAD, qwen_calls, reg=reg, read_fn=read_fn, run=run, mail=MR.target(CTX))
    assert out and out.startswith("扣了 157.00") and "依据:原邮件" in out and "Paid via PAD 0042" in out
    mail_reads = [p for c, p in reads if c == MR.CAP_READ]
    assert mail_reads and all(p == {"message_id": MID} for p in mail_reads)       # Only this thread's email is read
    assert not [c for c, _ in reads if c.startswith("school.")]                  # Original-email thread: never search Klasso / EXS for "which card was charged"
    assert "依据:原邮件 2026-11-15「Paid via PAD 0042」" in out                   # Email header date converted to the family-timezone date
    assert "gmail.read_thread" in run.prompts[0][1] and "不许向家长要发件人" in run.prompts[0][1]
    assert run.tasks and all(t.no_search for t in run.tasks)      # with the original mail, never give agy its un-disableable search
    # Other messages in the thread Qwen read / delegated reads, and the owner's old replies, never enter the cloud prompt; only the pinned email
    assert all(OTHER not in p and "recital" not in p for _, p in run.prompts) and all("Paid via PAD 0042" in p for _, p in run.prompts)


def test_escalate_without_mail_never_offers_gmail(reg):
    # Red when: threads without an original email still give gmail.read_thread to the cloud / run the gmail read the model asked for
    reads = []
    run = Run({"codex": [{"answer": "", "reads": [{"cap": "gmail.read_thread", "params": {"address": "bank@x.com"}}]},
                         {"answer": "不强制", "sure": False, "missing": "x", "best_guess": "大概不强制"}]})
    DA.escalate(Q, "", BAD, [], reg=reg, read_fn=lambda c, p: reads.append(c) or {"results": []}, run=run)
    assert MR.CAP_READ not in reads and "gmail.read_thread" not in run.prompts[0][1]


def test_valid_reads_pin_replaces_model_params():
    # Red when: pinned params are overridden by the model's / gmail allowed when nothing is pinned
    caps = {"gmail.read_thread": object()}
    pin = {"gmail.read_thread": {"message_id": MID}}
    raw = [{"cap": "gmail.read_thread", "params": {"message_id": "<x>"}}]
    assert DA.valid_reads(raw, caps, pin=pin) == [("gmail.read_thread", {"message_id": MID})]
    assert DA.valid_reads(raw, caps) == []
    assert DA.mail_params({"from_addr": ADDR, "before": "17"}) == {}


def test_code_payment_line_is_not_evidence(reg):
    # read_thread's payment is a code-computed conclusion and never verifies as an original-email quote; quotes from the body still count
    thread = {**THREAD, "messages": [{**THREAD["messages"][-1], "payment": "扣款:157.00 加元,PAD 预授权银行扣款 尾号 0042"}]}
    pool = DA.items_of(MR.CAP_READ, DA.mail_only(thread, {"message_id": MID}))
    data = {"answer": GOOD, "sure": True, "evidence": [{"quote": "PAD 预授权银行扣款 尾号 0042"}]}
    assert DA.parse(data, pool) is None or not DA.parse(data, pool).sure
    ok = DA.parse({**data, "evidence": [{"quote": "Paid via PAD 0042"}]}, pool)
    assert ok and ok.sure and ok.evidence[0]["source"] == "原邮件"


def test_tried_text_without_pin_hides_mail_content():
    # Red when: in a thread without a pinned email, email content Qwen read is still stuffed into the cloud prompt
    calls = [{"capability": "gmail.read_thread", "args": "{}", "status": "succeeded",
              "result": {"status": "succeeded", "receipt": {"result": THREAD}}}]
    assert OTHER not in DA.tried_text(calls) and "Paid via" not in DA.tried_text(calls)
    assert "Paid via PAD 0042" in DA.tried_text(calls, {"message_id": MID}) and OTHER not in DA.tried_text(calls, {"message_id": MID})


def test_reply_missing_amount_gets_payment_detail_line(reg, tmp_path):
    # Real case: Qwen read the email, and the plain-language rewrite kept only "149.52 plus tax 7.48", dropping the 157 total.
    # Red when: code does not check the reply for the email's payment amount / card tail -> silently lost
    pay = {**THREAD, "messages": [{**m, "payment": "扣款:157.00 加元,PAD 预授权银行扣款 尾号 0042(从银行账户直接扣,不是信用卡)"}
                                  for m in THREAD["messages"]]}
    llm = Llm(call("gmail__read_thread", {"message_id": MID}), {"content": "从尾号 0042 的银行账户扣了学费 149.52 和税 7.48。"})
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": CTX}))
    fs, ex = FakeFs(), MailEx(reg)
    ex.thread = pay
    B.handle_event(ev(Q), fs=fs, reg=reg, executor=ex, llm_factory=lambda: llm, state=tmp_path)
    assert fs.replies[-1][1].endswith("细节:原邮件扣款:157.00 加元,PAD 预授权银行扣款 尾号 0042(从银行账户直接扣,不是信用卡)")
    assert DA.keep_payment("扣了 157 加元,尾号 0042 的银行账户", "扣款:157.00 加元,PAD 预授权银行扣款 尾号 0042") == "扣了 157 加元,尾号 0042 的银行账户"
    assert DA.keep_payment("好的", "") == "好的"


def test_sender_only_card_gets_no_mail_read(reg, tmp_path, monkeypatch):
    # With only a sender and no Message-ID the email cannot be identified reliably: never offer the mail-read tool / delegated read
    from gideon.gateway import toolpick as TP
    monkeypatch.setattr(TP, "pick", lambda reg, text: ["calendar.events"])
    seen = {}
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: seen.update(k) or None)
    ctx = {**CTX, "mail": {"from_addr": ADDR, "subject": "x"}}
    assert MR.target(ctx)["before"] == "1794778354" and DA.mail_params(MR.target(ctx)) == {}
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": ctx}))
    llm = Llm({"content": BAD}, {"content": BAD}, {"content": BAD})
    B.handle_event(ev(Q), fs=FakeFs(), reg=reg, executor=MailEx(reg), llm_factory=lambda: llm, state=tmp_path)
    assert "gmail__read_thread" not in llm.tools[0] and "mail" not in seen
    # Even if toolpick chose gmail.read_thread, reading by sender is not allowed
    monkeypatch.setattr(TP, "pick", lambda reg, text: ["gmail.read_thread"])
    ex = MailEx(reg)
    llm = Llm(call("gmail__read_thread", {"address": ADDR}), {"content": "据通知正文:11 月学费已扣。"})
    B.handle_event(ev(Q, mid="om_2"), fs=FakeFs(), reg=reg, executor=ex, llm_factory=lambda: llm, state=tmp_path)
    assert not [c for c in ex.calls if c[0] == MR.CAP_READ]


def test_mail_only_twice_keeps_target():
    # mail_only applied again (after ConfirmGate filtering, mail_payment / escalation pass again) must not lose the email
    once = DA.mail_only(THREAD, {})
    assert once["messages"] and DA.mail_only(once, {})["messages"] == once["messages"]


def test_keep_payment_compares_whole_numbers():
    # 157.99 / 1157 / tail 00421 must not count as the reply already containing 157.00 / tail 0042
    line = "扣款:157.00 加元,PAD 预授权银行扣款 尾号 0042"
    for bad in ("扣了 157.99 加元,尾号 0042", "扣了 1157 加元,尾号 0042", "扣了 157 加元,尾号 00421"):
        assert DA.keep_payment(bad, line).endswith("细节:原邮件" + line), bad
    # A reply mentioning no payment method gets the line too (the original has one), so the "all present" example includes a method
    assert DA.keep_payment("扣了 157.00 加元,银行账户尾号 0042。", line) == "扣了 157.00 加元,银行账户尾号 0042。"


def test_reply_flow_does_not_force_mail_tool(reg, tmp_path, monkeypatch):
    # Mail replies ("reply for me") already pre-read the thread in code; never force gmail.read_thread onto the model too (it could read other email)
    from gideon.gateway import toolpick as TP
    monkeypatch.setattr(TP, "pick", lambda reg, text: ["calendar.events"])
    monkeypatch.setattr(B, "RUN_AGENT", _tm.Runner())                       # Drafting fallback: fake runner (drafts nothing)
    # sender with a replyable address: "reply for me" on a noreply notice goes to the send-on-behalf path to find a recipient first (covered by test_mailcompose)
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": {**CTX, "mail": {**CTX["mail"], "from_addr": "office@classportal.example"}}}))
    llm = Llm({"content": "好的"}, {"content": "好的"})
    B.handle_event(ev("帮我回她说收到了"), fs=FakeFs(), reg=reg, executor=MailEx(reg), llm_factory=lambda: llm, state=tmp_path)
    assert llm.tools and "gmail__read_thread" not in llm.tools[0]
