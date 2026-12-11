# -*- coding: utf-8 -*-
"""Follow-up / pushback escalation: when, within one thread, the user repeats or rephrases the same question, pushes back,
or replies right after an "I can't do this yet" answer, escalate to the thinking tier (Qwen xhigh). The decision is made in
code, never left to the model. Shared by system threads and normal Elsa conversations.
"""
from __future__ import annotations

import re

# Chinese phrases below match family messages / the fixed bot reply (Chinese by design).
NOT_YET = "这个我还不会"
PUSHBACK_RE = re.compile(r"不是吧|不对|不是这样|你应该|应该直接|直接去|你没(看|查|读)|怎么还|还是不行|我说的是|搞错|没看懂|答非所问|再(查|看|想)一?下|重新(查|看|想)|为什么不")
XHIGH = "xhigh"


def _grams(s: str) -> set[str]:
    s = re.sub(r"[\s\W_]+", "", s or "").lower()
    return {s[i:i + 2] for i in range(len(s) - 1)} or ({s} if s else set())


def similar(a: str, b: str) -> float:
    ga, gb = _grams(a), _grams(b)
    if min(len(ga), len(gb)) < 4:      # too short ("ok", "thanks") never counts as a repeat
        return 0.0
    return len(ga & gb) / min(len(ga), len(gb))


def should_escalate(text: str, prior_user: list[str], prior_bot: list[str]) -> str:
    """-> escalation reason (empty = no escalation). prior_* are earlier user / bot messages in the thread (excluding this one)."""
    if PUSHBACK_RE.search(text or ""):
        return "pushback"
    if any(similar(text, p) >= 0.5 for p in prior_user):
        return "repeat"
    if prior_bot and NOT_YET in prior_bot[-1]:
        return "after-gap"
    return ""


class EffortLLM:
    """Wrapper: every chat call carries the given thinking tier (default xhigh); xhigh gets a larger time budget."""

    def __init__(self, llm, effort: str = XHIGH, budget_s: float | None = None):
        budget_s = (600 if effort == XHIGH else None) if budget_s is None else budget_s
        self.llm, self.effort, self.budget_s = llm, effort, budget_s

    def chat(self, msgs, tools, **kw):
        kw.setdefault("effort", self.effort)
        if self.budget_s:
            kw.setdefault("budget_s", self.budget_s)
        return self.llm.chat(msgs, tools, **kw)
