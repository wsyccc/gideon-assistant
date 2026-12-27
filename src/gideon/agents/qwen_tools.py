# -*- coding: utf-8 -*-
"""Tool calls on the Qwen tier: **no home-grown loop any more**; everything is delegated to local_llm v0.5.1.

- read / write / device tiers → `local_llm.agent.pi.loop.run`: each call passes a tool allowlist (`PL.TIERS[tier]`), a cwd + add_dirs sandbox, output caps,
  wall-clock and request caps; failures carry the library's failure class verbatim, `text` empty, ⛔ never invent an answer.
- search tier → `local_llm.agent.websearch.run` (library's built-in web_search + citation check).
- Arithmetic / counting: ask for `local_llm.agent.sandbox` (v0.3.0) in the prompt; Gideon does not build its own.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from .base import AgentTask, Attempt
from .creds import scrub

MAX_STEPS = 16            # default request cap (incl. Pi auto-retries)
TOOL_OUT = 8000           # cap (chars) on one tool result fed back to the model
TOTAL_OUT = 48000         # cap on all tool results in this run
SEARCH_MAX_TOKENS = 2048        # answer cap; with thinking add llm.THINK_TOKENS[level] (thinking tokens count against max_tokens)


def _search_max_tokens(llm, prompt: str, think: str) -> int:
    """max_tokens for the search tier = answer cap + thinking budget (thinking tokens count against max_tokens), shrunk to what is left of the window, never below the answer cap (`LocalLLM.max_tokens_for`)."""
    fn = getattr(llm, "max_tokens_for", None)
    return fn([{"role": "user", "content": prompt}], None, think, base=SEARCH_MAX_TOKENS) if fn else SEARCH_MAX_TOKENS


def _status(failure: str) -> str:
    return {"deadline": "timeout", "no_tool_success": "invalid_output", "empty_answer": "invalid_output",
            "truncated": "invalid_output", "invalid_output": "invalid_output"}.get(failure, "failed")


def _calls_note(calls: list) -> str:
    return "; ".join(f"{c.get('name')}{'✓' if c.get('ok') else '✗' + str(c.get('error') or '')}" for c in calls)[-1500:]


def run_tools(llm, task: AgentTask, cwd: Path, name: str = "qwen") -> Attempt | tuple[Attempt, str]:
    """Return (ok Attempt, text) or a non-ok Attempt (detail carries failure class and reason)."""
    from ..gateway.capcatalog import catalog_text
    from .runner import qwen_call_kw
    kw = qwen_call_kw(task)
    try:
        cat = catalog_text()
    except Exception:  # noqa: BLE001 — a missing catalog must not block the call
        cat = ""
    prompt = (cat + "\n\n" + task.prompt) if cat else task.prompt
    client = llm.client
    from .runner import THINK_EFFORT
    want = task.think or THINK_EFFORT        # same as tool-less tier: the call site's think wins (was hard-coded medium, swallowing task.think)
    if task.tools != "search":
        from local_llm.agent.pi import loop as PL
        if task.tools not in PL.TIERS:
            return Attempt(name, "failed", f"unknown tool tier {task.tools!r}")
    try:        # thinking is never turned off: the library default thinking=None would, so always pass a level; a server accepting no level ≥ medium = this tier fails (no raise)
        think = llm.thinking_for(want) if hasattr(llm, "thinking_for") else want
    except (ValueError, RuntimeError) as e:        # ValueError = unknown level; RuntimeError = LLMUnavailable (server accepts no level ≥ medium)
        return Attempt(name, "failed", f"thinking level negotiation failed: {type(e).__name__}: {scrub(str(e))}"[:300])
    if task.tools == "search":
        from local_llm.agent import websearch as WS
        from ..connectors.web import SEARCH_BUDGET_S
        try:
            ans = WS.run(client, [{"role": "user", "content": prompt}], purpose="gideon.agent-search", thinking=think,
                         max_tokens=_search_max_tokens(llm, prompt, think), budget_s=kw["budget_s"], priority=task.priority,
                         max_steps=max(2, task.max_steps or MAX_STEPS), search_budget_s=SEARCH_BUDGET_S)
        except Exception as e:  # noqa: BLE001
            return Attempt(name, "failed", f"{type(e).__name__}: {scrub(str(e))}"[:300])
        if not ans.ok:
            return Attempt(name, _status(ans.failure), scrub(f"search tier failed {ans.failure}: {ans.why}")[:300])
        return Attempt(name, "ok", f"searches={ans.searches}"), ans.text
    from local_llm.agent.pi import loop as PL
    if task.tools not in PL.TIERS:
        return Attempt(name, "failed", f"unknown tool tier {task.tools!r}")
    with tempfile.TemporaryDirectory(prefix="pi-run-") as wd:
        try:
            out = PL.run(client, prompt=prompt, tools=PL.TIERS[task.tools], cwd=str(cwd),
                         add_dirs=[str(d) for d in task.add_dirs],
                         limits=PL.Limits(tool_output_chars=TOOL_OUT, total_output_chars=TOTAL_OUT),
                         priority=task.priority, thinking=think, deadline_s=float(task.timeout_sec),
                         max_requests=task.max_steps or MAX_STEPS, workdir=wd, require_tool_success=True, scrub=scrub)
        except Exception as e:  # noqa: BLE001
            return Attempt(name, "failed", f"{type(e).__name__}: {scrub(str(e))}"[:300])
    if not out.ok:
        return Attempt(name, _status(out.failure), scrub(f"{out.failure}:{out.why} 〔{_calls_note(out.calls)}〕")[:1600])
    return Attempt(name, "ok", _calls_note(out.calls)), out.text
