# -*- coding: utf-8 -*-
"""One assistant turn: LLM picks tools → executor runs them → results fed back → LLM answers in Chinese. This file is the entry point and public names; the flow is the graph
`handleflow.py` (nodes) + `turntools.py` (running tools) + `turngates.py` (exit gates) + `turnstate.py` (request / state / result types).

All decisions live in code:
- The speaker comes from the authenticated principal and goes into the system prompt; "I am Sam" in the message body is never trusted;
- Tools are enabled capabilities only; execution always goes through the Executor (arg validation, idempotency, read-back);
- A write's request_id = source message id + capability + args hash, so a phone resending the same sentence never changes the calendar twice;
- At most MAX_ROUNDS rounds of tool calls; beyond that, honestly say the job wasn't finished;
- Executor needs_clarification / rejected / unknown is passed to the model verbatim so it asks the human or reports honestly; it never retries side effects itself.
"""
from __future__ import annotations

from datetime import datetime

from .. import lark_render as LR
from ..core.executor import Executor
from . import handleflow as HF
from .handleflow import shrink_tool_results
from .sysprompt import WEEKDAYS, system_prompt
from .toolloop import call_key, parse_text_calls
from .turngates import BYPASS_FORCE, BYPASS_NO_LIVE, LEAK_RE, LINK_SEARCH_CAP, NOT_YET, leaks_tool_call
from .turnstate import Persona, Reply, Request, Turn
from .turntools import (
    CACHE_BYPASS_MESSAGE, CALENDAR_READ_FAILED_HINT, CARD_FIRST, CARD_FIRST_MESSAGE, GAP_SPEC, GAP_TOOL, HIGH_CAPS,
    OWNER_CONFIRM_CAPS, OWNER_CONFIRM_MESSAGE, SCHOOL_CACHE_CAP, SCHOOL_LIVE_CAPS, calendar_read_hint, live_ok,
    request_id_for,
)

#: public names (callers / tests import them from here; most are defined in the split-out modules)
__all__ = [
    "handle", "LR", "shrink_tool_results", "WEEKDAYS", "system_prompt", "call_key", "parse_text_calls",
    "BYPASS_FORCE", "BYPASS_NO_LIVE", "LEAK_RE", "LINK_SEARCH_CAP", "NOT_YET", "leaks_tool_call", "Persona",
    "Reply", "Request", "Turn", "CACHE_BYPASS_MESSAGE", "CALENDAR_READ_FAILED_HINT", "CARD_FIRST",
    "CARD_FIRST_MESSAGE", "GAP_SPEC", "GAP_TOOL", "HIGH_CAPS", "OWNER_CONFIRM_CAPS", "OWNER_CONFIRM_MESSAGE",
    "SCHOOL_CACHE_CAP", "SCHOOL_LIVE_CAPS", "calendar_read_hint", "live_ok", "request_id_for", "MAX_ROUNDS",
    "DEADLINE_S", "LEAK_FALLBACK",
]

def _loop_limits() -> tuple[int, float]:
    """Round / wall-clock limits from config/agent_loop.toml; conservative defaults if unreadable."""
    import tomllib
    from ..config import REPO_ROOT
    try:
        raw = tomllib.loads((REPO_ROOT / "config" / "agent_loop.toml").read_text(encoding="utf-8"))
        return max(2, int(raw.get("max_rounds", 10))), float(raw.get("deadline_s", 540))
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return 10, 540.0


MAX_ROUNDS, DEADLINE_S = _loop_limits()   # multi-step incl. read-only checks (read files, then answer); writes stay bound by confirmation / idempotency
# Chinese by design: fallback reply the family reads.
LEAK_FALLBACK = "我刚才没把回复整理好,请稍后再问一次(或换个说法),我会重新查。"


def handle(text: str, *, principal_kind: str, principal_id: str, message_id: str, llm, executor: Executor,
           now: datetime | None = None, gap_reporter=None, read_tools: dict | None = None,
           cache_bypass: bool = False, source_guard: dict | None = None, lark_style: str = "", expert_asker=None,
           exhaust: dict | None = None, extra_tools: tuple[str, ...] = (), deals_question: str | None = None,
           persona: Persona | None = None, hidden_caps: tuple[str, ...] = ()) -> Reply:
    """gap_reporter(question, missing) -> dict: when given, adds the report_capability_gap tool; the model calling it, calling a nonexistent
    tool, or replying "这个我还不会" (I can't do this yet) without calling it all make code record a gap.
    source_guard: school-schedule questions {"high_evidence": code prefetched a high-priority source}; replies go through srcprio.check_reply;
    a conclusion without a source, or "no class" without evidence → bounce once, then replace with "unsure, checking".
    cache_bypass: the parent said the cached answer is wrong / stale (bot-level semantic check) → code blocks school.cache_search, forcing a live query.
    exhaust = {"question": original question, "school": school question?, "pre": source keys the bot already checked, "mail": root is a Gmail
    notification (email must be read), "category": root notification category (resolves domains via config/answer_sources.toml), "files": root
    evidence files}: reply says "unsure / ask the school / send materials" while the domain sources weren't exhausted → bounce (at most
    EXH.MAX_RETRIES, adding missing tools); still unsure → Reply.unsure = True and the bot escalates.
    extra_tools: capability ids given to the model regardless of toolpick (system threads always get web.search); unregistered / disabled ones just don't appear.
    deals_question: the original question; for deal questions or when deals.search was called this turn, the reply goes through the deals exit gate
    (deals.gate: KB not searched / offers outside the KB or expired / deadline mismatch → bounce once, then use the code-built answer); never escalated.
    None = only enforced when deals.search was called (system threads pass None).
    hidden_caps: capability ids the model may not use this turn (removed from the tool list / full list, hard calls rejected).
    persona: read-only family member profile; without it, read-only people cannot get in (identity rejection)."""
    return HF.run(Turn(Request(
        prompt=text, principal_kind=principal_kind, principal_id=principal_id, message_id=message_id, llm=llm,
        executor=executor, now=now, gap_reporter=gap_reporter, read_tools=read_tools, cache_bypass=cache_bypass,
        source_guard=source_guard, lark_style=lark_style, expert_asker=expert_asker, exhaust=exhaust,
        extra_tools=tuple(extra_tools), deals_question=deals_question, persona=persona, hidden_caps=tuple(hidden_caps),
        max_rounds=MAX_ROUNDS, deadline_s=DEADLINE_S, owner_confirm=OWNER_CONFIRM_CAPS)))
