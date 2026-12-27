# -*- coding: utf-8 -*-
"""Elsa replies to email: in a Gmail notification thread the owner says "帮我回 / 选 X" ("reply for me / pick X") → code fetches the original mail,
prefetches the thread and past replies, pins the recipient / target mail; the model writes only the body; no draft →
bounce once; never ask for the address / vaguely claim Gmail isn't connected.
Replays a real case: card "Jamie confirms Mia's makeup lesson time", owner: "I pick Dec 6, 2:15 pm, reply for me in
my usual tone and wording".
Chinese strings are user inputs / user-facing replies (by design)."""
from __future__ import annotations

import importlib
import json

import pytest

from feishu_bot import bot as B
from feishu_bot import mailreply as MR
from gideon.core.executor import Outcome
from gideon.core.store import Receipt

_tb = importlib.import_module("feishu_bot.test_bot")
FakeLlm, ev, reg, call, FakeFs = _tb.FakeLlm, _tb.ev, _tb.reg, _tb.call, _tb.FakeFs

MEL = "teacher.jamie@example.org"
MID = "<CAexampcj@mail.gmail.com>"
SAY = "我选12月6号下午2点15的 你帮我回复吧 用我之前的语气和表达"
CTX = {"category": "gmail.course", "bot": "elsa", "title": "Jamie 确认 Mia 补课时间", "service": "gmail-watch",
       "body": "结论:Jamie 老师要调 Mia 的课,需要你定补课时间。",          # realistic case: no sender address in the body
       "mail": {"from_addr": MEL, "from_name": "Jamie Lee", "message_id": MID, "subject": "Re: Makeup lesson for Saturday, December 5th"}}
THREAD = {"found": True, "complete": True, "thread_id": "1", "messages": [
    {"from": MEL, "alex": False, "date": "Mon", "message_id": "<m1>", "subject": "Makeup lesson", "text": "Hi parents, I will need to reschedule"},
    {"from": "alex@example.com", "alex": True, "date": "Tue", "message_id": "<m2>", "subject": "Re: Makeup lesson",
     "text": "Hi Jamie \n\nThanks for the message and makeup class.\n\nThank you \nAlex Smith"},
    {"from": MEL, "alex": False, "date": "Wed", "message_id": MID, "subject": "Re: Makeup lesson",
     "text": "Would you be able to bring Mia on Thursday, December 3rd (between 4-7 PM) or Sunday, December 6th (at 2:15 PM)?"}],
    "style": [{"date": "Oct", "subject": "Re: Earlier lesson tomorrow?", "text": "Hi Jamie,\n\nYes, 2:15-2:45 PM tomorrow works great!\n\nBest,\nAlex"}],
    "reply": {"to": MEL, "in_reply_to": MID, "subject": "Re: Makeup lesson"}}
DRAFT = "Hi Jamie\n\nSunday, December 6th at 2:15 PM works for us.\n\nThank you\nAlex Smith"


def _receipt(cap, result):
    return Receipt(request_id="r", capability=cap, kind="read", params={}, actor="alex", principal="feishu:x",
                   status="succeeded", created_at="", updated_at="", result=result)


class MailEx(_tb.FakeEx):
    """read_thread returns THREAD (or raises / not found); write capabilities are recorded."""

    def __init__(self, reg, thread=THREAD, boom=None):
        super().__init__(reg)
        self.thread, self.boom = thread, boom

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, args, principal_kind, principal_id, request_id))
        if cid == MR.CAP_READ:
            if self.boom:
                return Outcome("failed", cid, self.boom)
            return Outcome("succeeded", cid, "ok", receipt=_receipt(cid, self.thread))
        return Outcome("succeeded", cid, "ok")


class Runner:
    """Fake runner (fallback drafting): returns the scripted body; records the chain."""

    def __init__(self, body=None):
        self.body, self.calls, self.tasks = body, [], []

    def __call__(self, task, chain=None, **kw):
        from gideon.agents.base import AgentResult
        self.calls.append((task.name, chain, task.prompt))
        self.tasks.append(task)
        if self.body is None:
            return AgentResult(ok=False)
        return AgentResult(ok=True, backend="codex", data={"body": self.body})


@pytest.fixture
def runner(monkeypatch):
    r = Runner()
    monkeypatch.setattr(B, "RUN_AGENT", r)
    return r


@pytest.fixture
def pins(monkeypatch, runner):
    monkeypatch.setattr(B, "PIN_HOOKS", {MR.CAP_SEND: "feishu_bot.test_mailreply:fake_pin"})
    PINNED.clear()
    return PINNED


PINNED: list = []


def fake_pin(args):
    PINNED.append(dict(args))
    return {**args, "subject": "Re: Makeup lesson"}, ""


def _run(tmp_path, reg, llm, text=SAY, ex=None, ctx=CTX, sender=_tb.ALEX, mid="om_1", fs=None):
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": ctx} if ctx else {}))
    fs, ex = fs or FakeFs(), ex or MailEx(reg)
    tag = B.handle_event(ev(text, mid=mid, sender=sender), fs=fs, reg=reg, executor=ex, llm_factory=lambda: llm, state=tmp_path)
    return tag, fs, ex


def _pending(tmp_path):
    return json.loads((tmp_path / "pending.json").read_text()).get("om_root")


# ---------------------------------------------------------------- code decides intent / fetches the original mail
@pytest.mark.parametrize("request_text", ["帮我拟一封回信", "就说这个时间可以，谢谢她"])
def test_plain_mail_draft_becomes_first_reply_card(reg, tmp_path, pins, runner, request_text):
    # Red if: a plain-text draft without a tool call slips out, or the card keeps asking to reply 「做」.
    from feishu_bot.test_cardconfirm import CardFs

    runner.body = DRAFT
    draft = {"content": f"回信草稿如下：\n---\n{DRAFT}\n---\n确认的话回我一声做，我就发。"}
    llm = FakeLlm(draft, draft, draft)
    tag, fs, ex = _run(tmp_path, reg, llm, text=request_text, fs=CardFs())
    assert tag == "replied-pending" and fs.replies == [] and len(fs.cards) == 1
    card = fs.cards[0][1]
    assert [a["value"]["act"] for e in card["elements"] if e["tag"] == "action" for a in e["actions"]] == ["confirm", "cancel"]
    rendered = str(card["elements"])
    assert "Sunday, December 6th at 2:15 PM works for us." in rendered
    assert all(s not in rendered for s in ("回我一声做", "回「做」", "我就发"))
    assert [c[0] for c in ex.calls] == [MR.CAP_READ]
    assert _pending(tmp_path)["items"][0]["args"]["in_reply_to"] == MID


@pytest.mark.parametrize("status", ["succeeded", "unknown", "failed"])
def test_combined_card_click_sends_before_calendar_and_does_not_replay(reg, tmp_path, pins, status):
    # Red if: the calendar is written first by the chance order of tool calls, or written although the send was not read back, or a redelivered button runs again.
    from feishu_bot.test_cardconfirm import CardFs, click

    class Ex(MailEx):
        def execute(self, cap, args, **kw):
            out = super().execute(cap, args, **kw)
            if cap == MR.CAP_SEND:
                return Outcome(status, cap, "Sent", receipt=_receipt(cap, {"to": MEL}) if status == "succeeded" else None)
            return out

    args = {"title": "Makeup", "date": "2026-12-06", "start": "14:15:00", "duration_min": 30, "force_new": False}
    llm = FakeLlm(call("calendar__create_event", args), call("gmail__send_reply", {"to": MEL, "body": DRAFT}),
                 {"content": "确认的话回我一声做。我发完再写日历。"})
    tag, fs, ex = _run(tmp_path, reg, llm, text="帮我回她，发完信再建日历", ex=Ex(reg), fs=CardFs())
    assert tag == "replied-pending" and fs.replies == []
    assert [h["cap"] for h in _pending(tmp_path)["items"]] == [MR.CAP_SEND, "calendar.create_event"]
    value = next(e for e in fs.cards[0][1]["elements"] if e["tag"] == "action")["actions"][0]["value"]
    _, job = click(reg, fs, ex, tmp_path, value)
    assert [c[0] for c in ex.calls] == [MR.CAP_READ]
    job()
    expected = [MR.CAP_READ, MR.CAP_SEND] + (["calendar.create_event"] if status == "succeeded" else [])
    assert [c[0] for c in ex.calls] == expected
    assert click(reg, fs, ex, tmp_path, value)[1] is None
    assert [c[0] for c in ex.calls] == expected


def test_calendar_is_queued_before_card_when_first_turn_only_promises_it(reg, tmp_path, pins):
    # Red if: the model says "I will write the calendar after sending" without calling the calendar tool, and the card holds only the reply.
    from feishu_bot.test_cardconfirm import CardFs

    cal = {"title": "Makeup", "date": "2026-12-06", "start": "14:15:00", "duration_min": 30, "force_new": False}
    llm = FakeLlm(call("gmail__send_reply", {"to": MEL, "body": DRAFT}), {"content": "发完再写日历。"},
                  call("calendar__create_event", cal), {"content": "日历参数就绪。"})
    tag, fs, ex = _run(tmp_path, reg, llm, text="帮我回她，发完信再建日历", fs=CardFs())
    assert tag == "replied-pending" and fs.replies == []
    assert [h["cap"] for h in _pending(tmp_path)["items"]] == [MR.CAP_SEND, "calendar.create_event"]
    assert all(c[0] in (MR.CAP_READ, "calendar.events") for c in ex.calls)


def test_uncertain_card_delivery_does_not_release_mail_draft_as_text(reg, tmp_path, pins):
    # Red if: with an unknown card-send outcome, another confirmation with the draft and the 「做」 instruction is sent.
    class MissingCard(FakeFs):
        def reply_card(self, *a, **k):
            return {"message_id": ""}

    llm = FakeLlm(call("gmail__send_reply", {"to": MEL, "body": DRAFT}), {"content": "回我一声做。"})
    tag, fs, ex = _run(tmp_path, reg, llm, fs=MissingCard())
    assert tag == "replied" and _pending(tmp_path) is None
    assert len(fs.replies) == 1 and DRAFT not in fs.replies[0][1] and "回信未发送" in fs.replies[0][1]
    assert [c[0] for c in ex.calls] == [MR.CAP_READ]


# ---------------------------------------------------------------- code decides intent / fetches the original mail

@pytest.mark.parametrize("text", [SAY, "帮我回她", "回一下 Jamie", "选第二个", "就选周日那个吧", "reply her please", "你回她说可以"])
def test_reply_intent_recognized(text):
    # red if: intent is left to the model / regex misses phrasings like "选 X" or "帮我回" → back to asking for the address
    assert MR.intent(text, "alex")


@pytest.mark.parametrize("text,actor", [("这个补课是哪天", "alex"), ("我回家路上看看", "alex"), (SAY, "sam")])
def test_reply_intent_not_misfired(text, actor):
    # red if: any sentence triggers a Gmail read; the spouse saying "帮我回" also prefetches the owner's mailbox (only the owner can send)
    assert not MR.intent(text, actor)


def test_target_prefers_structured_mail_then_legacy_body():
    # red if: ignores notify_ctx's structured mail (only body text, which the model often rewrites without the address) / ignores an address in an old card's body
    assert MR.target(CTX)["message_id"] == MID
    assert MR.target({"body": "来自:Example Music(Jamie Lee <Jamie@X.com>)"}) == {"from_addr": "jamie@x.com"}
    assert MR.target({"body": "没有地址"}) == {} and MR.target(None) == {}


# ---------------------------------------------------------------- end to end: reply from a thread

def test_real_case_prefetches_thread_and_pins_recipient(reg, tmp_path, pins):
    # replay of a real case. red if: no thread prefetch / no past replies for tone; model's to / subject not overridden by code (wrong recipient, broken thread);
    # Gmail read doesn't use the Message-ID recorded on the card
    llm = FakeLlm(call("gmail__send_reply", {"to": "wrong@x.com", "body": DRAFT, "subject": "Makeup"}), {"content": "草稿如下,你确认我就发"})
    tag, fs, ex = _run(tmp_path, reg, llm)
    assert tag == "replied-pending"
    assert ex.calls[0][:2] == (MR.CAP_READ, {"message_id": MID, "address": MEL})       # replies to the sender the notification refers to
    prompt = llm.seen[0][1]["content"]
    assert "Sunday, December 6th (at 2:15 PM)" in prompt and "Yes, 2:15-2:45 PM tomorrow works great" in prompt
    assert "Thanks for the message and makeup class" in prompt and "不要向 Alex 要邮箱" in prompt
    held = _pending(tmp_path)["items"]
    assert held == [{"cap": MR.CAP_SEND, "args": {"to": MEL, "body": DRAFT, "in_reply_to": MID, "subject": "Re: Makeup lesson"}}]
    assert pins == [{"to": MEL, "body": DRAFT, "in_reply_to": MID}]          # to overridden and model's subject dropped before pinning
    assert not [c for c in ex.calls if c[0] == MR.CAP_SEND]                  # not confirmed = not sent


def test_model_asks_for_email_is_nudged_then_drafts(reg, tmp_path, pins):
    # in the real case Elsa asked for the address first. red if: remove the 'bounce once if no draft' → reply asks for the address, no draft
    llm = FakeLlm({"content": "请把 Jamie 的邮箱发我"}, call("gmail__send_reply", {"to": MEL, "body": DRAFT}), {"content": "草稿好了"})
    tag, fs, ex = _run(tmp_path, reg, llm)
    assert tag == "replied-pending" and _pending(tmp_path)["items"][0]["args"]["body"] == DRAFT
    assert "上一次你没有调用 gmail__send_reply" in llm.seen[1][1]["content"]


def test_still_no_draft_and_blames_gmail_is_replaced_by_honest_text(reg, tmp_path, pins):
    # in the real case Elsa said Gmail wasn't connected. red if: after the bounce, a reply asking for the address / claiming no Gmail is sent to the owner verbatim
    llm = FakeLlm({"content": "这次会话没接上 Gmail"}, {"content": "Gmail 没连上,把她邮箱给我"})
    tag, fs, ex = _run(tmp_path, reg, llm)
    out = fs.replies[-1][1]
    assert tag == "replied" and "没起草出来" in out and MEL in out and "没连上" not in out and "邮箱给我" not in out
    assert not (tmp_path / "pending.json").exists() or not _pending(tmp_path)


def test_read_failure_is_reported_and_never_drafts(reg, tmp_path, pins, runner):
    # thread read failed, original unseen ("pick the second one" would be invented) → prompt states which step failed, never draft;
    # a disobedient model calling gmail__send_reply anyway is refused by code (red if: draft still held after read failure / prompt doesn't name the step)
    runner.body = DRAFT
    llm = FakeLlm(call("gmail__send_reply", {"to": MEL, "body": DRAFT}), {"content": "读 Gmail 线程这一步失败了,过会儿再试"})
    tag, fs, ex = _run(tmp_path, reg, llm, ex=MailEx(reg, boom="Gmail IMAP 登录被拒(应用专用密码失效或被改)"))
    prompt = llm.seen[0][1]["content"]
    assert "读 Gmail 线程这一步失败" in prompt and "不要笼统说" in prompt and "不要起草" in prompt
    assert tag == "replied" and (not (tmp_path / "pending.json").exists() or not _pending(tmp_path)) and runner.calls == []
    assert "这次没读到原邮件" in llm.seen[1][-1]["content"]                                   # refusal reason returned to the model


def test_read_failure_with_busy_model_says_which_step(reg, tmp_path, pins, runner):
    # red if: read failure plus busy Qwen → cloud text-only fallback that may vaguely say Gmail isn't connected
    tag, fs, ex = _run(tmp_path, reg, BusyLlm(), ex=MailEx(reg, boom="Gmail IMAP 登录被拒"))
    assert fs.replies[-1][1].startswith("这次没读到原邮件:读 Gmail 线程这一步失败") and runner.calls == []


def test_incomplete_read_is_a_read_failure(reg, tmp_path, pins, runner):
    # thread found but the target mail's body unread (too big / unparseable) → treat as read failure: prompt states the reason, never draft, refuse a forced tool call;
    # red if: only checks `found` and puts the thread in the prompt for drafting (would invent the date the owner chose)
    runner.body = DRAFT
    bad = {**THREAD, "complete": False, "incomplete": f"要回的那封 {MID} 邮件太大,正文没读"}
    llm = FakeLlm(call("gmail__send_reply", {"to": MEL, "body": DRAFT}), {"content": "没读到原邮件"})
    tag, fs, ex = _run(tmp_path, reg, llm, ex=MailEx(reg, thread=bad))
    prompt = llm.seen[0][1]["content"]
    assert "邮件太大,正文没读" in prompt and "不要起草" in prompt and "Sunday, December 6th" not in prompt
    assert (not (tmp_path / "pending.json").exists() or not _pending(tmp_path)) and runner.calls == []
    noflag = {k: v for k, v in THREAD.items() if k != "complete"}           # a missing `complete` field also doesn't count as fully read
    assert MR.prefetch(lambda cap, p: noflag, {"message_id": MID, "from_addr": MEL})[1].get("error")


def test_later_mail_only_reminded_in_prompt(reg, tmp_path, pins):
    # new mail in the thread after the notified one → separate warning in the prompt, reply still pinned to the notified mail; red if: no warning / pinned to the newer mail
    later = {**THREAD, "later": [{"from": MEL, "alex": False, "date": "Thu", "message_id": "<m9>", "text": "Dec 3 is now full"}]}
    block, fixed = MR.prefetch(lambda cap, p: later, {"message_id": MID, "from_addr": MEL})
    assert "通知那封之后同线程又来了 1 封" in block and "Dec 3 is now full" in block and fixed["in_reply_to"] == MID
    # when only the newest few are listed, state the total; new mail with unread body must be marked as unknown content
    more = {**later, "later_total": 5, "later": [{**later["later"][0], "read": False, "text": "(邮件太大,正文没读)"}]}
    block = MR.prefetch(lambda cap, p: more, {"message_id": MID, "from_addr": MEL})[0]
    assert "又来了 5 封(下面只列最新 1 封)" in block and "正文没读到,内容不明" in block


def test_legacy_card_reads_only_mail_before_the_card(reg, tmp_path, pins):
    # old card recorded only the address → searching by address only accepts mail from before the card (never a newer subject the sender started later)
    assert MR.target({"body": "来自:X(M <m@x.com>)", "ts": 1794380085}) == {"from_addr": "m@x.com", "before": "1794380085"}
    llm = FakeLlm({"content": "好"}, {"content": "好"})
    _, _, ex = _run(tmp_path, reg, llm, ctx={"body": "来自:X(M <m@x.com>)", "ts": 1794380085})
    assert ex.calls[0][:2] == (MR.CAP_READ, {"address": "m@x.com", "before": "1794380085"})


@pytest.mark.parametrize("text", ["你回复了吗", "她回了没", "我有没有回她", "回信了吗"])
def test_asking_status_is_not_reply_intent(text):
    # asking "回了吗" ("did you reply?") is a status question and must never trigger drafting
    assert not MR.intent(text, "alex")


@pytest.mark.parametrize("text", [
    "不要帮我回", "别回她", "先不回,我自己回", "不用回了", "暂时不回复", "先别帮我回邮件", "don't reply", "do not reply yet",
    "你回答一下这个补课是哪天", "我回家再说", "回头再看", "她什么时候回来", "回到上一封看看",
    "不要自动回复", "先别急着直接回她", "不要帮我回,我自己回她", "我自己回",
    "不要回复,也不要选第二个", "别选那个"])
def test_negated_or_non_reply_hui_is_not_intent(text):
    # "不要帮我回" / "你回答一下" ("don't reply for me" / "you answer this") were taken as reply requests → forced drafting, bounce, fallback, finally "no draft".
    # red if: negation check removed (不要 / 别 / 先不 + 回 / 选: don't / not yet + reply / pick) or non-reply words (回答 / 回家 / 回头 / 回来 / 回到:
    # answer / go home / later / come back / return) not stripped first
    assert not MR.intent(text, "alex")


@pytest.mark.parametrize("text", ["回答完问题后帮我回她", "回家前帮我回一下", "回过去说可以", "别担心,帮我回她说可以",
                                  "帮我回收到", "之前不用回复,现在帮我回她", "先别管那封,选第二个",
                                  "之前不用回复\uff0c现在帮我回复", "先不回。帮我回她吧"])
def test_reply_intent_survives_non_reply_words_nearby(text):
    # red if: seeing 回答 / 回家 rejects the whole sentence, or negations not modifying 回 (e.g. 别担心, "don't worry") cancel the intent;
    # "回收到" ("reply: received") stripped as 回收 ("recycle"); a negation in an earlier clause blocks a clear request in a later one; full-width commas / periods don't split clauses
    assert MR.intent(text, "alex")


def test_retry_keeps_first_round_writes_and_takes_only_the_reply(reg, tmp_path, pins, runner):
    # on a bounce, other writes held in the first round must be kept (never silently dropped); repeats in the second round aren't held again (never run twice)
    cal = {"title": "钢琴补课", "date": "2026-12-06", "start": "14:15:00", "duration_min": 30, "force_new": False}
    llm = FakeLlm(call("calendar__create_event", cal), {"content": "日历先挂上了"},
                  call("calendar__create_event", cal), {"content": "还是没写信"})
    _run(tmp_path, reg, llm, text="帮我回她,顺便建日历")
    caps = [h["cap"] for h in _pending(tmp_path)["items"]]
    assert caps == ["calendar.create_event"]                                                  # fallback didn't draft either (runner failed)


class ThenBusyLlm(FakeLlm):
    """Return per scripted round; raise if the script entry is an exception (simulates a bounce round that holds a write and then hits busy)."""

    def chat(self, msgs, tools, **kw):
        out = super().chat(msgs, tools, **kw)
        if isinstance(out, Exception):
            raise out
        return out


def test_retry_busy_after_holding_still_drops_duplicate_writes(reg, tmp_path, pins, runner):
    # bounce round re-holds the calendar write then raises LLMUnavailable; the exception branch's fallback draft holds the reply.
    # red if: second-round filtering happens only on normal return (not in finally) → calendar held twice, created twice after confirm
    from gideon.gateway.llm import LLMUnavailable
    runner.body = DRAFT
    cal = {"title": "钢琴补课", "date": "2026-12-06", "start": "14:15:00", "duration_min": 30, "force_new": False}
    llm = ThenBusyLlm(call("calendar__create_event", cal), {"content": "日历先挂上了"},
                      call("calendar__create_event", cal), LLMUnavailable("HTTP 503 overloaded"))
    tag, fs, ex = _run(tmp_path, reg, llm, text="帮我回她,顺便建日历")
    caps = [h["cap"] for h in _pending(tmp_path)["items"]]
    assert tag == "replied-pending" and caps == [MR.CAP_SEND, "calendar.create_event"]


def test_sam_saying_reply_does_not_read_alex_mail(reg, tmp_path, pins):
    # red if: a non-owner saying "帮我回" also reads Gmail / bounces
    llm = FakeLlm({"content": "好的"})
    reg2 = _tb.dataclasses.replace(reg, principals=reg.principals + (_tb.Principal("feishu", "ou_sam", "sam"),))
    tag, fs, ex = _run(tmp_path, reg2, llm, sender="ou_sam")
    assert not [c for c in ex.calls if c[0] == MR.CAP_READ] and len(llm.seen) == 1


def test_no_mail_card_no_prefetch(reg, tmp_path, pins):
    # red if: a thread that isn't a mail notification (no mail, no address in body) also reads Gmail
    llm = FakeLlm({"content": "好"})
    _run(tmp_path, reg, llm, ctx={"category": "school", "body": "明天停课"})
    assert len(llm.seen) == 1


# ---------------------------------------------------------------- one plain-language line after confirmation

def _send_out(status, result=None, replayed=False, msg=""):
    rc = Receipt(request_id="r", capability=MR.CAP_SEND, kind="write", params={}, actor="alex", principal="feishu:x",
                 status=status, created_at="", updated_at="", result=result, verify={"subject": "Re: Makeup lesson", "sent_uid": 9},
                 replayed=replayed)
    return Outcome(status, MR.CAP_SEND, msg, receipt=rc).as_dict()


def test_sent_line_plain_for_each_outcome():
    # red if: after confirm only a code like "gmail.send_reply:succeeded"; unknown doesn't say to check Sent and claims it was sent
    res = {"to": MEL, "subject": "Re: Makeup lesson"}
    assert MR.sent_line(_send_out("succeeded", res)).startswith(f"回信已发给 {MEL},Gmail「已发送」里读回到了")
    assert "没有重复发" in MR.sent_line(_send_out("succeeded", res, replayed=True))
    assert "没有重发" in MR.sent_line(_send_out("succeeded", {**res, "already_sent": True}))
    assert "⛔ 我不会重发" in MR.sent_line(_send_out("unknown", res))
    assert MR.sent_line(_send_out("failed", None, msg="Gmail 拒收收件人")) == "回信没发出去:Gmail 拒收收件人"


def test_confirmed_reply_uses_plain_line(reg):
    # red if: run_confirmed_status gives no plain-language result for replies
    class Ex:
        def execute(self, cid, args, **k):
            return Outcome("succeeded", cid, "ok", receipt=Receipt(request_id="r", capability=cid, kind="write", params={}, actor="alex",
                                                                   principal="p", status="succeeded", created_at="", updated_at="",
                                                                   result={"to": MEL}, verify={"subject": "Re: X"}))
    text, st = B.run_confirmed_status(Ex(), {"src": "om_1", "items": [{"cap": MR.CAP_SEND, "args": {"to": MEL, "body": "b"}}]},
                                      kind="feishu", pid="ou")
    assert f"回信已发给 {MEL}" in text and "gmail.send_reply:" not in text and st == "done"


# ---------------------------------------------------------------- fallback drafting (local model busy / still no tool call after bounce)

class BusyLlm:
    def chat(self, *a, **k):
        from gideon.gateway.llm import LLMUnavailable
        raise LLMUnavailable("HTTP 503 overloaded")


def test_local_model_busy_drafts_via_cloud_and_holds(reg, tmp_path, pins, runner):
    # replay: Qwen 503 → old code dropped to the cloud text-only tier, which could only say it can't use the mail tool.
    # red if: LLMUnavailable doesn't take the drafting fallback / fallback recipient isn't code-pinned / cloud chain not used
    runner.body = DRAFT
    tag, fs, ex = _run(tmp_path, reg, BusyLlm())
    assert tag == "replied-pending" and runner.calls[0][0] == "elsa-mail-draft" and runner.calls[0][1] == ("codex", "agy", "claude")
    assert runner.tasks[0].no_search                       # mail text ⛔ must not enter agy's search, which cannot be turned off
    assert "Sunday, December 6th (at 2:15 PM)" in runner.calls[0][2]                      # thread visible while drafting
    held = _pending(tmp_path)["items"]
    assert held == [{"cap": MR.CAP_SEND, "args": {"to": MEL, "body": DRAFT, "in_reply_to": MID, "subject": "Re: Makeup lesson"}}]
    assert MR.DRAFTED_NOTE in fs.replies[-1][1] and DRAFT.splitlines()[2] in fs.replies[-1][1]   # full draft echoed back
    assert not [c for c in ex.calls if c[0] == MR.CAP_SEND]


def test_nudged_twice_then_runner_drafts(reg, tmp_path, pins, runner):
    # red if: model still makes no tool call after the bounce and we give up (no fallback draft attempted)
    runner.body = DRAFT
    llm = FakeLlm({"content": "你想怎么回?"}, {"content": "要我写什么?"})
    tag, fs, ex = _run(tmp_path, reg, llm)
    assert tag == "replied-pending" and _pending(tmp_path)["items"][0]["args"]["body"] == DRAFT
    assert runner.calls[0][1] is None                                                     # Qwen available: runner default chain


@pytest.mark.parametrize("body", ["你好 Jamie", "", "x" * 1600])
def test_bad_runner_draft_is_rejected(reg, tmp_path, pins, runner, body):
    # red if: fallback draft held with Chinese / empty / oversized body (would fail after confirm or send a bad mail)
    runner.body = body
    tag, fs, ex = _run(tmp_path, reg, BusyLlm())
    assert not (tmp_path / "pending.json").exists() or not _pending(tmp_path)


def test_busy_and_cloud_blames_gmail_gets_honest_text(reg, tmp_path, pins, runner, monkeypatch):
    # red if: when fallback drafting also fails, the cloud reply's "Gmail not connected" is sent to the owner verbatim
    monkeypatch.setattr(B.fallback, "cloud_answer", lambda p, r=None: "目前无法使用邮件回复工具,Gmail 没连上")
    tag, fs, ex = _run(tmp_path, reg, BusyLlm())
    assert "没起草出来" in fs.replies[-1][1] and "没连上" not in fs.replies[-1][1]


def test_max_body_matches_connector():
    # red if: limits differ → fallback draft rejected by send_reply after confirmation
    from gideon.connectors import gmail as G
    assert MR.MAX_BODY == G.MAX_BODY


def test_fill_never_keeps_model_chosen_thread():
    # prefetch failed and only the recipient is pinned: the model's in_reply_to must not survive (it would attach to a thread the model picked)
    assert MR.fill({"to": "x@y.com", "body": "b", "in_reply_to": "<other@x>", "subject": "s"}, {"to": MEL, "read": True}) == {"to": MEL, "body": "b"}


def test_honest_fail_does_not_claim_read_when_read_failed():
    # on thread read failure, say honestly the thread wasn't read; never claim it was
    assert "原邮件我读到了" in MR.honest_fail({"subject": "S"}, {"to": MEL, "read": True})
    out = MR.honest_fail({"subject": "S"}, {"to": MEL})
    assert "读到了" not in out and "这次没读到线程" in out


def test_llm_client_unavailable_still_drafts(reg, tmp_path, pins, runner):
    # building the model client raises LLMUnavailable → old code went straight to the text-only cloud fallback, no prefetch, no hold
    from gideon.gateway.llm import LLMUnavailable
    runner.body = DRAFT
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": CTX}))

    def factory():
        raise LLMUnavailable("down")
    fs, ex = FakeFs(), MailEx(reg)
    tag = B.handle_event(ev(SAY), fs=fs, reg=reg, executor=ex, llm_factory=factory, state=tmp_path)
    assert tag == "replied-pending" and _pending(tmp_path)["items"][0]["args"]["to"] == MEL
    assert ex.calls[0][0] == MR.CAP_READ


def test_no_draft_never_forwards_model_claim(reg, tmp_path, pins, runner):
    # neither round called the tool and fallback can't draft → a model claim of 'drafted, awaiting your confirmation' must not be sent verbatim (nothing is pending)
    llm = FakeLlm({"content": "已经起草好了,等你确认"}, {"content": "草稿在上面,回做就发"})
    tag, fs, ex = _run(tmp_path, reg, llm)
    assert "没起草出来" in fs.replies[-1][1] and "等你确认" not in fs.replies[-1][1]
