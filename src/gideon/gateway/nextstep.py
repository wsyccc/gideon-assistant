# -*- coding: utf-8 -*-
"""What happens after a reply version is produced: reply result types + the single decision point.

Degraded / unsure / pending-write all go through here; callers must not re-decide in their own branches (that is how a degraded branch misses escalation).
Pure code, no model; the Feishu bot's `turnanswer.deep_escalate` dispatches on it.
"""
from __future__ import annotations

from typing import Callable

#: Bad calls / tool leaks / max rounds from the local tier: first rerun with higher local thinking; timeout also counts as degraded needing the cloud
DEGRADED_LOCAL_UPGRADE = frozenset({"malformed_tool", "tool_leak", "max_rounds"})
DEGRADED_ESCALATE = DEGRADED_LOCAL_UPGRADE | frozenset({"deadline"})

# Reply result types
ANSWERED, UNSURE, DEGRADED, PENDING_WRITE = "answered", "unsure", "degraded", "pending_write"
# Next step
SEND = "send"                    # send as is
CONFIRM = "confirm"              # pending write: send reply + confirm card
ESCALATE = "escalate"            # escalate to Codex → Claude to investigate again
DEALS_CODE = "deals_code"        # degraded deals question: code answers from the knowledge base (the cloud lacks it and would invent offers)
UNREAD = "unread"                # say honestly the original mail was not read (never send unchecked guesses)


def result_kind(reply, pending_writes: bool) -> str:
    """Which kind this reply is. Degraded first (partial result), then pending writes, unsure last."""
    if getattr(reply, "degraded", "") in DEGRADED_ESCALATE:
        return DEGRADED
    if pending_writes:
        return PENDING_WRITE
    return UNSURE if getattr(reply, "unsure", False) else ANSWERED


def next_step(reply, *, system: bool, pending_writes: bool, mail_pinned: bool = False, deals_asked: bool = False,
              superseded: Callable[[], bool] = lambda: False) -> str:
    """→ SEND / CONFIRM / ESCALATE / DEALS_CODE / UNREAD。
    system: system topics have their own escalation gate (`sysagent`), so only send / confirm here. mail_pinned: replying to a mail (recipient pinned),
    which has its own reject and draft fallback, no further escalation. superseded: a later message replaced this one (remote read, asked only when about to escalate)."""
    done = CONFIRM if pending_writes else SEND
    if system:
        return done
    kind = result_kind(reply, pending_writes)
    if kind == DEGRADED and deals_asked:
        return DEALS_CODE
    if kind in (DEGRADED, UNSURE) and not mail_pinned and not superseded():
        return ESCALATE
    return UNREAD if getattr(reply, "mail_unread", False) else done
