# -*- coding: utf-8 -*-
"""Entry for an in-session doctor (gideon-doctor / main-session review) to post into the original topic: `doctor post`.

Code checks before sending: don't ask them to redo it; send via the bot that received the original message; `--corrects` may only correct a message doctor itself posted in this topic.
The same content is sent once (`posts.json`: sending → sent / unknown, never resend) and read back. Without real = only print the draft.
"""
from __future__ import annotations

import hashlib

from . import advice as A
from . import facts as FX
from . import run as R
from . import store as S

CORRECT_HEADER = "🩺 纠错更正"                # reply header shown to Alex (Chinese by design)


def _own(corrects: str, bot: str, facts: FX.Facts, deps: R.Deps) -> bool:
    """The message being corrected: in this topic, sent by our bot, with a doctor header. Only the latest few dozen topic messages are read; older ones by id."""
    m = next((m for m in facts.thread if m.get("id") == corrects), None)
    if m is None:
        try:
            fs = deps.fs_for(bot)
            if not facts.thread_id or (fs.get_message_raw(corrects) or {}).get("thread_id") != facts.thread_id:
                return False
            m = fs.get_message(corrects)
        except Exception:  # broad catch on purpose: if the message to correct can't be read, never post a correction on the id alone
            return False
    ours = {getattr(deps.fs_for(b), "app_id", None) for b in FX.BOTS} - {None}
    return bool(m and m.get("from_bot") and m.get("sender") in ours
                and str(m.get("text", "")).startswith((R.HEADER, CORRECT_HEADER)))


def post(mid: str, text: str, deps: R.Deps, *, corrects: str = "", bot: str = "", real: bool = False) -> tuple[int, str]:
    """mid = the asker's message. -> (exit code, one-line result)."""
    text = (text or "").strip()
    if not text:
        return 1, "body is empty"
    if hit := A.unverified_redo(text):
        return 1, f"not sent: '{hit}' asks them to redo / resend elsewhere, and this path cannot verify that works; only give damage control (e.g. don't tap the card yet) and the filed ticket"
    facts = FX.collect(mid, fs_for=deps.fs_for, feishu_dir=deps.feishu_dir, log_dir=deps.log_dir)
    if bot and facts.receiver and bot not in facts.receiver:
        return 1, f"not sent: the receiver of this message is '{FX.names(facts.receiver)}', never reply with another bot"
    if not bot:
        if len(facts.receiver) != 1:
            return 1, f"not sent: receiving bot is '{FX.names(facts.receiver)}', cannot tell which should reply ({facts.why}); verify, then pass --bot"
        bot = facts.receiver[0]
    can = FX._access(deps.fs_for, mid)[0]
    if can.get(bot) is False:
        return 1, f"not sent: {FX.names([bot])} is not in the chat of this message"
    if corrects and not _own(corrects, bot, facts, deps):
        return 1, f"not sent: {corrects} is not a message doctor posted in this topic (only correct its own messages)"
    header = CORRECT_HEADER if corrects else R.HEADER
    text = R.safe(text)
    full = f"{header}\n{text}"
    key = hashlib.sha1(f"{mid}|{corrects}|{text}".encode()).hexdigest()[:16]
    if not real:
        return 0, f"[dry-run] reply to {mid} via {FX.names([bot])}:\n{full}"
    with S.txn("posts.json", {}) as data:
        if (old := data.get(key)) and old["state"] != "failed":
            return 1, f"this text was already sent (state {old['state']} {old.get('message_id', '')}), never resend"
        data[key] = {"state": "sending", "mid": mid, "corrects": corrects}
    try:
        sent = R.reply({"id": f"post-{key}", "mid": mid, "bot": bot}, full, deps, header=header)
    except R.NotSent as e:
        with S.txn("posts.json", {}) as data:
            data[key]["state"] = "failed"
        return 1, f"not sent (API explicitly rejected: {str(e)[:200]}); fix the cause and run again"
    except Exception as e:  # sent but not read back = outcome unknown: record unknown, never resend
        with S.txn("posts.json", {}) as data:
            data[key]["state"] = "unknown"
        return 1, f"send outcome unknown ({type(e).__name__}: {str(e)[:200]}), never resend; check the topic"
    with S.txn("posts.json", {}) as data:
        data[key].update(state="sent", message_id=sent)
    for c in S.cases().values():
        if corrects and c.get("reply_mid") == corrects:
            S.update(c["id"], log=f"corrected: {sent}")
    return 0, f"sent {sent} and read back ({FX.names([bot])})"
