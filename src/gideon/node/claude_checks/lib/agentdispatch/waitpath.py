# -*- coding: utf-8 -*-
"""waitpath — which way to stop **this session** gets when blocked: if its card limits tools and lacks `TaskStop`, only the one it can call.
Taken over from dev-harness, rules unchanged; cards are now looked up in this session's directory and `~/.claude/agents` (was only the dev-harness repo).
"""
from __future__ import annotations

import os
import re
from typing import Any, List, Mapping, Optional

MODE_FULL = "full"
MODE_BGWAIT = "bg-wait"
MODE_UNKNOWN = "unknown"

AGENT_ENV = "CLAUDE_CODE_AGENT"
PAYLOAD_AGENT_KEY = "agent_type"
#: A card name must have this shape: ⛔ never build a path from an arbitrary payload string.
_CARD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TOOLS_RE = re.compile(r"(?m)^tools:[ \t]*(.*)$")
_CARD_HEAD_BYTES = 16 * 1024


def session_agent(payload: Any, env: Optional[Mapping[str, str]]) -> str:
    """Who this session / subagent is; an ordinary main session → "". The payload's `agent_type` wins (inside a subagent the env holds the main session's name)."""
    if isinstance(payload, Mapping):
        v = payload.get(PAYLOAD_AGENT_KEY)
        if isinstance(v, str) and v.strip():
            return v.strip()
    v = (env or {}).get(AGENT_ENV)
    return v.strip() if isinstance(v, str) else ""


def card_tools(card_text: str) -> Optional[List[str]]:
    """The `tools:` line of the frontmatter; absent → None (= inherits all tools)."""
    if not isinstance(card_text, str) or not card_text.startswith("---"):
        return None
    end = card_text.find("\n---", 3)
    m = _TOOLS_RE.search(card_text[: end if end > 0 else len(card_text)])
    if not m:
        return None
    return [t.strip() for t in m.group(1).split(",") if t.strip()]


def mode_for(agent: str, card_text: Optional[str]) -> str:
    if not agent:
        return MODE_FULL
    if card_text is None:
        return MODE_UNKNOWN
    tools = card_tools(card_text)
    if tools is None or "TaskStop" in tools:
        return MODE_FULL
    return MODE_BGWAIT if "Bash" in tools else MODE_UNKNOWN


def _card(payload: Any, agent: str) -> Optional[str]:
    if not _CARD_NAME_RE.match(agent):
        return None
    cwd = payload.get("cwd") if isinstance(payload, Mapping) else None
    bases = [os.path.join(cwd, ".claude"), os.path.join(cwd, "claude")] if isinstance(cwd, str) and cwd else []
    bases.append(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))
    for base in bases:
        try:
            with open(os.path.join(base, "agents", agent + ".md"), encoding="utf-8", errors="replace") as fh:
                return fh.read(_CARD_HEAD_BYTES)
        except OSError:
            continue
    return None


def resolve(payload: Any, env: Optional[Mapping[str, str]]) -> str:
    """Anything unexpected → `MODE_UNKNOWN` (offer both ways to stop)."""
    try:
        agent = session_agent(payload, env)
        return mode_for(agent, _card(payload, agent)) if agent else MODE_FULL
    except Exception:  # ⛔ a failure choosing text must not make the gate raise
        return MODE_UNKNOWN
