# -*- coding: utf-8 -*-
"""The two hooks in the bot process (feishu_bot.bot): run the code criteria and persist only. Never call a model, never
make extra Feishu reads; errors are logged and never block the reply.

- `observe`: each Alex message is first added to the thread's turn ring, then `trigger.classify` decides whether it
  looks unhappy -> file an intervention case (status=new) for the scheduled `doctor run`;
- `turn_done`: record what the bot replied this turn, which capabilities it called and whether thinking was on (shown
  to the expert when it intervenes).
"""
from __future__ import annotations

import secrets
import sys
import time

from . import store as S
from . import trigger as T

OWNER = "alex"


def observe(*, thread: str, mid: str, text: str, actor: str, bot: str, pkind: str, sender: str,
            thread_id: str = "", root_id: str = "", chat_type: str = "", now: float | None = None) -> dict | None:
    """-> the newly filed case (or the existing one for this message); not unhappy / not Alex -> None.
    chat_type=group: group thread, the scheduled step must not run capability reads for it."""
    if actor != OWNER or not (text or "").strip() or not mid:
        return None
    now = now if now is not None else time.time()
    text = S.mask(text)                     # mask before persisting / comparing (the turn ring stores masked text too)
    prior = S.user_said(thread, mid, text, now=now)
    sig = T.classify(text, prior)
    if sig is None:
        return None
    return S.new_case(kind="unhappy", mid=mid, thread=thread, thread_id=thread_id or "", root_id=root_id or "",
                      text=(text or "")[:S.TEXT_CAP], bot=bot, pkind=pkind, sender=sender, actor=actor, chat_type=chat_type or "",
                      level=sig.level, rule=sig.rule, hit=sig.hit, now=now)


def safe_observe(**kw) -> dict | None:
    try:
        return observe(**kw)
    except Exception as e:  # a hook error must never block the bot's reply
        print(f"doctor: observe failed {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
        return None


def turn_done(*, thread: str, mid: str, actor: str, reply: str, calls=(), effort: str = "", why: str = "", path: str = "") -> None:
    if actor != OWNER or not mid:
        return
    try:
        S.bot_replied(thread, mid, reply=reply, calls=calls, effort=effort, why=why, path=path)
    except Exception as e:  # same as above
        print(f"doctor: turn_done failed {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)


def replay(fs, principals, *, mid: str, thread_id: str, bot: str = "elsa", now: float | None = None) -> tuple[dict | None, str]:
    """File a case from an existing Alex message in a Feishu thread (live-test replay / events before the hook shipped):
    read the thread -> the same classify (Alex's earlier messages taken from the thread itself) -> new_case. Only Alex
    counts (by open_id in principals); nothing is filed if the criteria don't see dissatisfaction. -> (case, note)."""
    msgs = [m for m in (fs.thread_messages(thread_id) or []) if m]
    idx = next((i for i, m in enumerate(msgs) if m.get("id") == mid), None)
    if idx is None:
        return None, f"{mid} not found in thread {thread_id}"
    m = msgs[idx]
    if bot != "elsa":       # the system bot registers union_id but the message API returns open_id: system threads use the live hook only
        return None, "replay only supports Elsa threads (system-bot threads are filed by the live hook)"
    pkind = "feishu"
    actor = next((p.actor for p in principals if p.kind == pkind and p.id == m.get("sender")), "")
    if m.get("from_bot") or actor != OWNER:
        return None, "this message is not from Alex"
    prior = [S.mask(x.get("text") or "") for x in msgs[:idx]             # Alex's own messages only (others chiming in a group must not break "said it again")
             if not x.get("from_bot") and x.get("text") and x.get("sender") == m.get("sender")]
    text = S.mask(m.get("text") or "")
    sig = T.classify(text, prior)
    if sig is None:
        return None, "criteria do not consider this message unhappy"
    root = msgs[0].get("id") or thread_id
    case = S.new_case(kind="unhappy", mid=mid, thread=root, thread_id=thread_id, root_id=root, chat_type=_chat_type(fs, mid),
                      text=text[:S.TEXT_CAP], bot=bot, pkind=pkind, sender=m.get("sender") or "", actor=actor,
                      level=sig.level, rule=sig.rule, hit=sig.hit, now=now if now is not None else time.time())
    return case, f"{sig.level}/{sig.rule}「{sig.hit}」"


def _chat_type(fs, mid: str) -> str:
    """1:1 chat or group (decides whether capability reads may run); unreadable -> "" (treated as no reads)."""
    try:
        raw = fs.get_message_raw(mid) or {}
        return "p2p" if fs.chat_mode(raw.get("chat_id", "")) == "p2p" else "group"
    except Exception:  # undecidable -> no reads
        return ""


def trigger_error(*, source: str, text: str, mid: str = "", bot: str = "system", thread: str = "", now: float | None = None) -> dict:
    """Gideon failures (capability failure / alert / blocked dispatch) can be handed to doctor too: mid = the
    notification's message id (if given, reply in its thread). These cases don't need a prior bot reply; without a mid
    doctor only analyses and files an item, no thread reply."""
    key = mid or f"err:{source}:{int(now or time.time())}:{secrets.token_hex(3)}"   # no notification: unique key as thread (an empty key would share the per-thread cap; two in the same second must not merge)
    return S.new_case(kind="error", mid=key, thread=thread or key, thread_id="",
                      root_id=mid, reply_to=mid, text=S.mask(f"[{source}] {text}")[:S.TEXT_CAP], bot=bot, pkind="", sender="", actor=OWNER,
                      level=T.STRONG, rule=f"error:{source}", hit=source, now=now)
