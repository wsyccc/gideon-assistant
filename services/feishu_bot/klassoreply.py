# -*- coding: utf-8 -*-
"""Elsa replies to a Klasso teacher on the owner's behalf (see docs/design/klasso-reply.md, "Feishu thread" section).

- `target(ctx)`: which conversation / teacher to reply to comes only from the structured `klasso` record in notify_ctx
  (written by klasso-watch when it pushed the message); never trust model-supplied values.
- Before `ConfirmGate` (bot.py) holds school.klasso_reply: if the thread root isn't a Klasso teacher-message
  notification, don't hold; return `REFUSE` (Elsa then tells the owner to send it in Klasso and gives copyable text,
  never promising to send); otherwise `fill` overrides the model's conv_id / teacher with the pinned ones.
- `sent_line(d)`: plain-language line posted to the thread after the owner confirms (who it went to, whether read-back matched).
"""
from __future__ import annotations

import re

CAP = "school.klasso_reply"
CONV_RE = re.compile(r"conv\.[A-Za-z0-9]{10,40}")
PERSON_RE = re.compile(r"person\.[0-9a-f-]{36}")
# Instruction relayed to Elsa, which answers the family in Chinese (Chinese by design).
REFUSE = ("这个话题不是 Klasso 老师消息的通知,代码认不准该回哪个会话,没有挂起发送。"
          "⛔ 不要说「你说发我就发」:请 Alex 自己在 Klasso 里发,把要发的原文完整写出来(上下各一行 --- 隔开)给他复制。")


def target(ctx: dict | None) -> dict:
    """notify_ctx record → {conv_id[, teacher, teacher_id]}; not a Klasso conversation-message notification = {}."""
    s = (ctx or {}).get("klasso")
    if not isinstance(s, dict) or not CONV_RE.fullmatch(str(s.get("conv_id") or "")):
        return {}
    out = {"conv_id": s["conv_id"]}
    t = re.sub(r"\s+", " ", str(s.get("teacher") or "")).strip()[:80]
    if t:
        out["teacher"] = t
    if PERSON_RE.fullmatch(str(s.get("teacher_id") or "")):
        out["teacher_id"] = s["teacher_id"]
    return out


def fill(held_args: dict, pinned: dict) -> dict:
    """Model args: conv_id / teacher / teacher_id are always replaced by the pinned values (dropped if not pinned); only the body is kept."""
    out = {k: v for k, v in held_args.items() if k not in ("conv_id", "teacher", "teacher_id")}
    return {**out, **pinned}


def sent_line(d: dict) -> str:
    """Execution result → one plain-language line (user-facing, Chinese by design)."""
    res = d.get("result") or {}
    who = res.get("teacher") or "老师"
    where = "(公告不能直接回,发在你们的一对一会话里)" if res.get("via_direct") else ""
    st = d.get("status")
    if st == "succeeded":
        if res.get("already_sent"):
            return f"Klasso:这段话之前已经发给 {who} 了{where},这次没有重发。"
        return f"Klasso:已发给 {who}{where},回读会话里最新一条和原文一致。"
    if st == "unknown":
        return f"Klasso:已经点了发送,但回读没对上原文,不确定 {who} 收到的是不是这段 —— ⛔ 我不会再发一次,请你在 Klasso 里看一眼。"
    if st == "failed":
        return f"Klasso:没发出去 —— {d.get('message') or d.get('error') or '原因没记下'}"
    return f"Klasso:{st} {d.get('message') or ''}".rstrip()
