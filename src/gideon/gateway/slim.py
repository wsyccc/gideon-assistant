"""Elsa context slimming: pure code, no model calls.

- slim_tool_result: a serialized tool result over `limit` -> for a dict, a per-key view (budget split evenly across
  top-level keys so every key shows up); other types are head-truncated with a "truncated, N chars total" note. Never
  hard-cut JSON (a cut drops every later key and is not valid JSON anyway).
- compress_history: topic lines over budget -> the latest keep_recent lines stay verbatim, older lines become one-line
  gists (first `gist` chars); still over budget -> drop from the oldest and note "N earlier lines omitted".
"""
from __future__ import annotations

import json

TOOL_LIMIT = 12000


def slim_tool_result(result, limit: int = TOOL_LIMIT) -> str:
    full = json.dumps(result, ensure_ascii=False, default=str)
    if len(full) <= limit:
        return full
    if isinstance(result, dict) and result:
        per = max(200, (limit - 200) // len(result) - 20)
        parts = []
        for k, v in result.items():
            s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
            parts.append(f"## {k}: " + (s if len(s) <= per else s[:per] + f"... (key has {len(s)} chars, truncated)"))
        return (f"(per-key view of an oversized result: {len(full)} chars total, first {per} chars of each top-level key)\n" + "\n".join(parts))[:limit]
    return full[:limit - 60] + f"... (truncated, {len(full)} chars total)"


def compress_history(rows: list[str], *, budget: int = 6000, keep_recent: int = 4, gist: int = 80) -> str:
    if len("\n".join(rows)) <= budget:
        return "\n".join(rows)
    recent = rows[-keep_recent:] if keep_recent > 0 else []
    old = rows[:len(rows) - len(recent)]
    tail = "\n".join(recent)
    if len(tail) > budget:
        return tail[-budget:]
    olds = [(r if len(r) <= gist else r[:gist].replace("\n", " ") + "…") for r in old]
    dropped = 0
    while olds and len("\n".join(olds + recent)) + 60 > budget:
        olds.pop(0)
        dropped += 1
    head = [f"({dropped} earlier lines omitted)"] if dropped else []
    if olds:
        head.append("(earlier messages compressed to gists)")
    return "\n".join(head + olds + recent)
