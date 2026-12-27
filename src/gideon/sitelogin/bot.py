# -*- coding: utf-8 -*-
"""Elsa / system bot understanding "I logged in to X" (doc docs/design/site-login.md; `services/feishu_bot/bot.py` only calls `handle`).

After routing (`modelturn` picks `site_login`, only Alex's own private chat / topic replies, identified by account) comes here:
local Qwen (`sitelogin.intent`) picks the registered source → executor `login.capture` (write capability, with request_id and readback) has friday fetch, store and test the credential
→ the reply is built by **code** from the result (⛔ no model-written reply, ⛔ no credential values / cookie names / secret names).
"""
from __future__ import annotations

import hashlib

from . import intent as INTENT
from . import sources as SRC

CAP = "login.capture"
OWNER_ACTOR = "alex"
# Chinese by design: replies to Alex.
NOT_SURE = "没听出你说的是哪个网站的登录。我现在只会取:" + "、".join(s.name for s in SRC.REGISTRY.values()) + "。请说清是哪个。"


def rid(mid: str, source: str) -> str:
    """Same message + same source = same request_id (redelivery does not fetch again)."""
    return "sl-" + hashlib.sha256(f"{mid}|{source}".encode()).hexdigest()[:28]


def reply_for(out, src: SRC.Source) -> str:
    """Executor result → plain reply to Alex. ⛔ No values; failure reasons come from the remote plain text (no credentials)."""
    st = getattr(out, "status", "")
    res = (getattr(getattr(out, "receipt", None), "result", None) or {}) if st == "succeeded" else {}
    if st == "succeeded":
        return str(res.get("message") or f"{src.name}的登录凭证存好了")
    if st == "failed":
        return f"没取成:{out.message}。{src.relogin_hint}后再跟我说一声。"
    if st == "unknown":
        if getattr(out, "pending", False):
            return f"{src.name}的登录凭证已经动手取了,但结果没确认下来,我没有重跑;后台会再读回核对,有结论会回你。"
        return (f"{src.name}的登录凭证已经动手取了,但结果没确认下来,我没有自动重跑。你确认已经登录的话再说一声,我重新取一遍"
                "(取的是同一个登录,重复无害)。")
    return f"没办成:{getattr(out, 'message', '')}"


def handle(text: str, context: str, *, ex, kind: str, sender: str, mid: str, actor_id: str,
           which=None, superseded=lambda: False) -> str | None:
    """→ reply; None = while identifying the source this batch was superseded by a newer message in the topic (nothing touched yet; the new batch handles it)."""
    if actor_id != OWNER_ACTOR:         # routing only sends Alex; checked again here (by account, ⛔ not by form of address)
        return "取登录凭证只认 Alex 本人说的,这次没有动。"
    sid = (which or INTENT.which_source)(text, context)
    src = SRC.get(sid or "")
    if src is None:
        return NOT_SURE
    if superseded():
        return None
    out = ex.execute(CAP, {"source": src.id}, principal_kind=kind, principal_id=sender, request_id=rid(mid, src.id))
    return reply_for(out, src)
