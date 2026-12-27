# -*- coding: utf-8 -*-
"""Elsa replies to email on the owner's behalf (see docs/design/gmail-reply.md, "reply from a thread" section).

In the thread of a Gmail notification card (sent by gmail-watch / convo-cal; notify_ctx carries a structured `mail`:
sender address / Message-ID / subject), the owner says "帮我回 / 选 X / 回她" ("reply for me / pick X / reply to her"):
1. `intent(text)`: code decides whether this is a reply request (never the model); only the owner counts (only he can send).
2. `target(ctx)`: the original mail comes from notify_ctx's structured fields; only old cards without `mail` fall back
   to "<address>" in the body. Never ask the owner for the address.
3. `prefetch(...)`: code calls read-only `gmail.read_thread` via the executor for the whole thread + the owner's past
   replies to this person → prompt block (to learn his tone). On read failure, state exactly which step failed (the
   model must not vaguely say "Gmail isn't connected"); with a known recipient / Message-ID a draft is still possible.
4. `fill`: when the model calls gmail.send_reply, recipient / in_reply_to are overridden by code-pinned values and
   subject is dropped (stays in the original thread); the model writes only the body.
5. Model didn't hold a reply → bounce once; still nothing, or the local model is busy (LLMUnavailable; the cloud
   fallback tier has no tools) → `draft_body` asks the runner for just `{"body": …}` and code holds it itself
   (recipient / target still pinned by code, still through ConfirmGate); still nothing → an honest code-written note
   (never the model's sentence: it may ask for the address / claim Gmail isn't connected / claim it drafted).
6. `sent_line(...)`: after the owner confirms, one plain-language result line in the thread (to whom, read back from Sent?).

Prompt blocks and family-facing lines in this module are Chinese by design; intent regexes parse Chinese input.
"""
from __future__ import annotations

import re

CAP_READ, CAP_SEND = "gmail.read_thread", "gmail.send_reply"
CAP_NEW = "gmail.send"                       # send new mail on behalf / multiple recipients / cc / any attachment
SENDS = (CAP_SEND, CAP_NEW)                  # capabilities that send mail: confirm card accepts only Alex, never expires
OWNER = "alex"
INTENT_RE = re.compile(
    r"(帮我|替我|你|给我|直接)\s*回|回(复|信|邮件|一封|她|他|老师|一下|过去|给她|给他)|reply|"
    r"我选|就选|选(第?[一二三四五1-5]|\s*\d|.{0,16}(那个|那天|那次|吧|的))", re.I)
ADDR_IN_BODY = re.compile(r"<([A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)>")
MAX_THREAD_IN_PROMPT = 6
MAX_BODY = 1500                    # = gideon.connectors.gmail.MAX_BODY (test_mailreply locks both equal)
CJK_RE = re.compile(r"[\u3400-\u9fff]")
DRAFT_ASK = ("\n\n【只做一件事】按上面 Alex 这句话的意思、照他旧回信的口吻,写英文回信正文全文(从称呼写到落款)。"
             '只输出 JSON:{"body": "<正文>"},⛔ 不要别的字、不要中文。')
DRAFTED_NOTE = "回信全文和收件人都在确认卡上。"
CALENDAR_AFTER = "邮件在 Gmail「已发送」中读回后，才执行卡上列出的日历操作。"
CALENDAR_MISSING = "这次还没有准备好日历操作。"
CALENDAR_REQUEST_RE = re.compile(r"(?:建|加|写|更[新改]|改|移|调[整换]|挪|取消|删).{0,10}(?:日历|日程)|(?:日历|日程).{0,10}(?:建|加|写|更[新改]|改|移|调[整换]|挪|取消|删)")


ASK_STATUS_RE = re.compile(r"回(复|信|邮件)?(了|过)(吗|没|么|没有)|回没回|有没有回|回了没")
SELF_SEND_RE = re.compile(r"(?:我|我们)自己\s*(?:来)?发|只要.{0,6}(?:范例|模板)")
# Words containing 回 ("reply") that aren't about replying: strip them before intent matching (回答 "answer" vs a real
# request "回家前帮我回一下" = "reply for me before going home").
# Don't add words like 回收 / 回报 (recycle / repay): they would swallow real replies such as "回收到" (reply: received)
# / "回报价" (reply with a quote)
NON_REPLY_RE = re.compile(r"回(答|家|头|来|去|到|国|忆|顾|想|味|事|合|车|放|滚|归|避|升|落|程|馈)")
# Negated 回 / 选 (reply / pick) = don't reply: 不要 / 别 / 先不 / 不用 ("don't / not yet / no need") … (optionally with
# modifiers like 帮我 / 自动 / 急着, "for me / auto / in a hurry") + 回 / 选;
# "我自己回" ("I'll reply myself") = no need to reply for me; English don't / do not / no reply
_NEG_MOD = r"(先|再|急着|着急|马上|立刻|直接|自动|现在|今天|帮我|替我|给我|帮|你|去|给她|给他)"
NEG_REPLY_RE = re.compile(
    rf"(不要|不用|不必|不需要|无需|没必要|别|甭|不|先不|暂时不|暂不)\s*({_NEG_MOD}\s*){{0,3}}(回|选)|自己\s*(来)?\s*回"
    r"|\b(don'?t|do\s+not|no\s+need\s+to|never)\s+(\w+\s+)?reply\b|\bno\s+reply\b", re.I)
# Clause split: each clause judged separately; in "之前不用回复,现在帮我回她" ("no need to reply before, now reply to her") the second
# clause still counts (negation scopes to its clause)
CLAUSE_RE = re.compile(r"[,.;!?\n、。，；！？．]|但是|不过")   # full-width punctuation (editors may normalize it to half-width)


def _clause_wants_reply(c: str) -> bool:
    t = NON_REPLY_RE.sub(" ", c)
    return bool(INTENT_RE.search(t)) and not ASK_STATUS_RE.search(t) and not NEG_REPLY_RE.search(t)


def intent(text: str, actor: str) -> bool:
    """Reply-request phrasing. Asking status ("回了吗 / 有没有回", "did you reply?") or negating ("不要回 / 别回 / 我自己回", "don't reply / I'll reply myself") doesn't count.
    Judged per clause (any clause clearly requesting a reply counts); non-reply words like 回答 / 回家 / 回头 (answer / go home / later) are stripped first."""
    return actor == OWNER and any(_clause_wants_reply(c) for c in CLAUSE_RE.split(text or ""))


def target(ctx: dict | None) -> dict:
    """notify_ctx record → original mail {from_addr, message_id, subject, from_name} (none = {})."""
    if not ctx:
        return {}
    m = {k: v for k, v in (ctx.get("mail") or {}).items() if v}
    ts = ctx.get("ts")
    if m.get("message_id"):
        return m
    if m.get("from_addr"):                                          # no Message-ID: searching by sender still only accepts the mail that had arrived when the card was pushed
        return {**m, **({"before": str(int(ts))} if isinstance(ts, (int, float)) and ts > 0 else {})}
    hit = ADDR_IN_BODY.search(str(ctx.get("body") or ""))         # old card: "来自:…(name <address>)" ("from: …") in the body
    if not hit:
        return {}
    # reply to the mail present when the card was pushed, never a newer subject the sender started later
    return {"from_addr": hit.group(1).lower(), **({"before": str(int(ts))} if isinstance(ts, (int, float)) and ts > 0 else {})}


def prefetch(run_read, tgt: dict) -> tuple[str, dict]:
    """→ (prompt block, values to pin on the reply {to, in_reply_to[, read]}). run_read(cap, params) → result dict, raises on failure.
    `read` = the thread was actually read (honest_fail words its message on it; stripped by pinned() before ConfirmGate)."""
    params = {k: v for k, v in (("message_id", tgt.get("message_id", "")), ("address", tgt.get("from_addr", "")),
                                ("before", "" if tgt.get("message_id") else tgt.get("before", ""))) if v}
    fixed = {k: v for k, v in (("to", tgt.get("from_addr", "")), ("in_reply_to", tgt.get("message_id", ""))) if v}
    try:
        r = run_read(CAP_READ, params)
    except (RuntimeError, OSError, ValueError, KeyError) as e:      # thread unreadable: say so in the prompt, never draft (without the original, "pick the second" would be invented)
        err = f"读 Gmail 线程这一步失败({type(e).__name__}: {str(e)[:120]})"
        return _block(tgt, fixed, None, "代码" + err), {"error": err}
    if not r.get("found"):
        err = f"读 Gmail 线程:{r.get('reason') or '没找到原邮件'}"
        return _block(tgt, fixed, None, "代码" + err), {"error": err}
    if r.get("complete") is not True:                  # found, but the target mail's body wasn't read (too big / unparseable) = read failure, never draft
        err = f"读 Gmail 线程:{r.get('incomplete') or '原邮件正文没读到'}"
        return _block(tgt, fixed, None, "代码" + err), {"error": err}
    rep = r.get("reply") or {}
    fixed = {"to": rep.get("to") or fixed.get("to", ""), "in_reply_to": rep.get("in_reply_to") or fixed.get("in_reply_to", "")}
    fixed = {k: v for k, v in fixed.items() if v}
    return _block(tgt, fixed, r, ""), {**fixed, "read": True}


def pinned(fixed: dict | None) -> dict:
    """prefetch result → the part pinned into reply args (only to / in_reply_to / attachments carried by code; also the original subject when revising a new mail)."""
    return {k: v for k, v in (fixed or {}).items() if k in ("to", "in_reply_to", "attachments", "subject")}


def _block(tgt: dict, fixed: dict, r: dict | None, err: str) -> str:
    rows = ["【回邮件:代码已从通知记录 / Gmail 读到原邮件,⛔ 不要向 Alex 要邮箱、原文或任何能从邮件里取到的信息】"]
    rows.append(f"原邮件:发件人 {tgt.get('from_name') or ''} <{fixed.get('to') or tgt.get('from_addr') or '?'}>;"
                f"主题「{tgt.get('subject') or '-'}」;Message-ID {fixed.get('in_reply_to') or '(未记)'}")
    if err:
        rows.append(f"⚠ {err}。这次看不到原邮件内容,⛔ 不要起草、⛔ 不要调用 gmail__send_reply;"
                    "如实告诉 Alex 是这一步出的问题(⛔ 不要笼统说「Gmail 没连上」),请他过会儿再说一次。")
    if r:
        rows.append("线程(旧 → 新,Alex = 他自己发的):")
        for m in (r.get("messages") or [])[-MAX_THREAD_IN_PROMPT:]:
            who = "Alex" if m.get("alex") else (m.get("from") or "?")
            rows.append(f"--- {m.get('date', '')} {who}:\n{m.get('text', '')}")
        later = [m for m in (r.get("later") or []) if not m.get("alex")]
        if later:                                      # mail that arrived after the notified one: only flag it; the reply target stays the notified mail
            total = max(int(r.get("later_total") or 0), len(later))
            rows.append(f"⚠ 通知那封之后同线程又来了 {total} 封"
                        + (f"(下面只列最新 {len(later)} 封)" if total > len(later) else "")
                        + "(回信仍是回通知那封;若新信改变了情况,或有新信正文没读到,先跟 Alex 说明再起草):")
            rows += [f"+++ {m.get('date', '')} {m.get('from') or '?'}"
                     + ("(正文没读到,内容不明)" if m.get("read") is False else "") + f":\n{m.get('text', '')}" for m in later]
        style = [m for m in (r.get("messages") or []) if m.get("alex")][-2:] + list(r.get("style") or [])
        if style:
            rows.append("Alex 以前写给对方的回信(照这个口吻:开头、长短、语气、落款都学他):")
            rows += [f"=== {s.get('subject', '')}\n{s.get('text', '')}" for s in style[:4]]
    if fixed.get("to") and r:
        rows.append(f"做法:按 Alex 这句话的意思用英文起草回信全文,调用 gmail__send_reply(to={fixed['to']}"
                    + (f",in_reply_to={fixed['in_reply_to']}" if fixed.get("in_reply_to") else "")
                    + ",⛔ 不填 subject)。系统会把草稿原样给 Alex 看,他确认才发。对方给的选项里 Alex 选了哪个,回信就写哪个(日期、钟点照原文)。")
    return "\n".join(rows)


def fill(held_args: dict, fixed: dict) -> dict:
    """Model-supplied gmail.send_reply args: to / in_reply_to overridden by code values; subject dropped (stay in thread).
    If code has no in_reply_to (prefetch failed), the model's is dropped too — pin_thread looks up the recipient's latest
    mail; never trust a thread chosen by the model.
    Attachments only as carried by code: any attachments the model supplies are dropped."""
    held_args = {k: v for k, v in held_args.items() if k != "attachments"}
    if not fixed.get("to"):
        return held_args
    out = {k: v for k, v in held_args.items() if k not in ("subject", "in_reply_to")}
    new = pinned(fixed)
    if new.get("subject") and held_args.get("subject"):        # revising a new mail: the subject may be changed
        new["subject"] = held_args["subject"]
    return {**out, **new}


def read_fail_text(fixed: dict) -> str:
    """Original mail not read (code decision, no draft) → one line for the owner."""
    return f"这次没读到原邮件:{fixed.get('error') or '原因不明'}。没有起草、没有发任何邮件,过会儿再说一次。"


REFUSE = "这次没读到原邮件,⛔ 不起草也不挂回信;把读 Gmail 失败的那一步如实告诉 Alex。"
REFUSE_NEW = ("这封没有挂起:新邮件的收件人由系统从原话和 Gmail 往来里定,⛔ 你不能自己填。"
              "请 Alex 直接说「给 <名字或邮箱> 发邮件,说…」。")


def drafted(held: list) -> bool:
    return any(h.get("cap") == CAP_SEND for h in held)


def sends_mail(items: list) -> bool:
    return any(h.get("cap") in SENDS for h in items or ())


def calendar_write(item: dict) -> bool:
    return item["cap"].startswith("calendar.")


def usable_body(body: str) -> bool:
    return bool(body and len(body) <= MAX_BODY and not CJK_RE.search(body) and re.search(r"[A-Za-z]{2}", body))


NUDGE = ("\n\n【系统提示】上一次你没有调用 gmail__send_reply 起草回信。Alex 已经说了要回,收件人和原邮件上面都给了:"
         "现在就按他的意思起草英文正文并调用 gmail__send_reply;⛔ 不要再问邮箱、⛔ 不要说 Gmail 没连上。")


def honest_fail(tgt: dict, fixed: dict) -> str:
    who = fixed.get("to") or tgt.get("from_addr") or "对方"
    subj = f"「{tgt['subject']}」" if tgt.get("subject") else ""
    seen = f"原邮件我读到了:{who}{subj}" if fixed.get("read") else f"原邮件是通知里记的 {who}{subj}(这次没读到线程)"
    return f"这次回信草稿没起草出来,没有发任何邮件。{seen}。你再说一次要怎么回,我重新起草给你看。"


def sent_line(d: dict) -> str:
    """Executor result → one plain-language line (posted to the thread after the owner confirms)."""
    st = d.get("status")
    rc = d.get("receipt") or {}
    res, ver = rc.get("result") or {}, rc.get("verify") or {}
    to = res.get("to") or "对方"
    if st == "succeeded":
        if rc.get("replayed"):
            return f"这封回信之前已经按确认发给 {to} 了,这次没有重复发。"
        if res.get("already_sent"):
            return f"这封回信之前已经发给 {to} 了(Gmail 已发送里有),这次没有重发。"
        return f"回信已发给 {to},Gmail「已发送」里读回到了(主题「{ver.get('subject') or res.get('subject') or '-'}」)。"
    if st == "unknown":
        return f"回信交给 Gmail 了但没读回确认,⛔ 我不会重发;请在 Gmail「已发送」里看一下有没有发给 {to} 的这封。"
    return f"回信没发出去:{str(d.get('message') or '')[:200]}"


def draft_body(prompt: str, run_agent=None, chain=None) -> str:
    """Fallback drafting (agent call site elsa-mail-draft): ask the runner for the body only; invalid / all failed = "" (caller says honestly no draft)."""
    from gideon.agents.base import AgentTask
    from gideon.agents.high import scrub_for_cloud
    if run_agent is None:
        from gideon.agents.runner import run_agent
    task = AgentTask(name="elsa-mail-draft", prompt=scrub_for_cloud(prompt + DRAFT_ASK), expect="json", required_keys=("body",),
                     tools="none", timeout_sec=240, no_search=True)   # mail text never goes into agy's un-disableable search
    res = run_agent(task, **({"chain": tuple(chain)} if chain else {}))
    if not res.ok:
        return ""
    body = str((res.data or {}).get("body") or "").strip()
    return body if usable_body(body) else ""


def pin_note(message: str) -> str:
    """Reason ConfirmGate couldn't pin → one line for the owner (strip the half addressed to the model)."""
    why = str(message or "").replace("还没挂起待确认:", "").split("。把原因告诉")[0].strip()
    return f"回信草稿写好了,但还没挂上待确认:{why or '原因不明'}。没有发任何邮件。"


class NoAgent:
    """Fallback drafting has no agent turn: give the bot's later steps (cache record / memory archive) a result of the same shape."""

    def __init__(self, text: str):
        self.text, self.calls, self.cache_used, self.live_checked, self.evidence = text, [], False, False, None


class DownLLM:
    """Placeholder when the model client can't be built (LLMUnavailable): every chat raises the same error, so mail replies take the drafting fallback."""

    def __init__(self, err: Exception):
        self.err = err

    def chat(self, *a, **k):
        raise self.err
