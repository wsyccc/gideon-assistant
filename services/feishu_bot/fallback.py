# -*- coding: utf-8 -*-
"""Fallback when Qwen is rate-limited or unavailable (family topics use the same standard chain).

- Any topic (system / family): if Qwen is busy or unavailable, fall back in runner order to Codex -> Claude, answering from context only (the cloud tier has no Gideon read-only tools);
  `scrub_for_cloud` masks tokens / passwords / keys before sending; family content gets no special treatment beyond that (design decision).
- Never surface technical names like LLMRateLimited to people: failures are always plain language plus when to retry.
"""
from __future__ import annotations

CLOUD_CHAIN = ("codex", "claude")

# User-facing failure replies (Chinese by design).
GIVEUP = "本地模型和备用的云端模型这会儿都没回上。过十分钟左右再问一次就行。"
GENERIC_FAIL = "这条处理时出了点问题,没办成。过几分钟再发一次;如果还不行我会记下来让开发看。"


def cloud_answer(prompt: str, run_agent=None) -> str:
    """Qwen rate-limit fallback: answer via the shared runner Codex -> Claude (plain text, no tools); returns "" if all fail."""
    from gideon.agents.base import AgentTask
    from gideon.agents.high import scrub_for_cloud
    if run_agent is None:
        from gideon.agents.runner import run_agent
    task = AgentTask(name="elsa-system-fallback", prompt=scrub_for_cloud(prompt), expect="text", tools="none", timeout_sec=240)
    res = run_agent(task, chain=CLOUD_CHAIN)
    return (res.text or "").strip() if res.ok else ""
