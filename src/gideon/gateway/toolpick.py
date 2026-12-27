# -*- coding: utf-8 -*-
"""Per-question tool picking (RAG-MCP style): the capability catalog stays in the prompt (capcatalog), while tool
schemas are narrowed to the top N for the question before being handed to the local model.

- `pick(reg, text)`: domain keywords in `config/toolpick.toml` match -> enabled capabilities with that domain's
  prefixes, ranked by hit count, top `TOP_N` (8). Pure code rules; no model call. No match -> empty set, and the caller
  offers only the fallback tool.
- Fallback `gideon_list_all_capabilities`: lists every enabled capability (id + title + params). Once the model calls
  it, the agent offers the full tool set next round, so a missed pick never becomes "can't do it".
- Domain prefixes gate candidacy: a school question gets school.*, never tesla / wifi write capabilities.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from ..config import REPO_ROOT, Registry

TOP_N = 8
LIST_ALL_TOOL = "gideon_list_all_capabilities"
LIST_ALL_SPEC = {"type": "function", "function": {
    "name": LIST_ALL_TOOL,
    "description": "[gideon/read] List all enabled Gideon capabilities (id / title / params). Call this first when no current tool fits or you are unsure which to use; afterwards all tools become available. Read-only.",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}


@dataclass(frozen=True)
class Domain:
    id: str
    prefixes: tuple[str, ...]
    keywords: tuple[str, ...]


def load_domains(config_dir: Path | None = None) -> tuple[Domain, ...]:
    p = (config_dir or REPO_ROOT / "config") / "toolpick.toml"
    raw = tomllib.loads(p.read_text(encoding="utf-8")).get("domain", [])
    return tuple(Domain(r["id"], tuple(r["prefixes"]), tuple(r["keywords"])) for r in raw)


def pick(reg: Registry, text: str, domains: tuple[Domain, ...] | None = None, top_n: int = TOP_N) -> list[str]:
    """-> capability ids (<= top_n, highest domain score first). No match = []."""
    domains = load_domains() if domains is None else domains
    blob = (text or "").lower()
    caps = [c.id for c in reg.capabilities if c.status == "enabled"]
    score: dict[str, int] = {}
    for d in domains:
        hits = sum(1 for k in d.keywords if k.lower() in blob)
        if not hits:
            continue
        for cid in caps:
            if cid.startswith(d.prefixes):
                score[cid] = score.get(cid, 0) + hits
    for cid in caps:                                     # the question names a capability id directly
        if cid.lower() in blob:
            score[cid] = score.get(cid, 0) + 5
    order = {cid: i for i, cid in enumerate(caps)}
    return sorted(score, key=lambda c: (-score[c], order[c]))[:top_n]


def list_all(reg: Registry, hidden: tuple[str, ...] = ()) -> str:
    out = []
    for c in reg.capabilities:
        if c.status != "enabled" or c.id in hidden:
            continue
        ps = ", ".join(f"{p.name}{'' if p.required else '?'}:{p.type}" for p in c.params) or "none"
        out.append(f"{c.id}[{c.kind}] {c.title.split('(')[0][:40]}; params: {ps}")
    return "\n".join(out)
