# -*- coding: utf-8 -*-
"""Capability registry -> OpenAI-compatible tool definitions (understood by Qwen / vLLM / Ollama). Only enabled capabilities are exposed."""
from __future__ import annotations

from ..config import Capability, Param, Registry

SEP = "__"          # function names allow only [a-zA-Z0-9_-], so replace the . in capability ids


def tool_name(cap_id: str) -> str:
    return cap_id.replace(".", SEP)


def cap_id(tool: str) -> str:
    return tool.replace(SEP, ".")


def _schema(p: Param) -> dict:
    if p.type == "int":
        s: dict = {"type": "integer"}
        if p.min is not None:
            s["minimum"] = p.min
        if p.max is not None:
            s["maximum"] = p.max
    elif p.type == "bool":
        s = {"type": "boolean"}
    elif p.type == "enum":
        s = {"type": "string", "enum": list(p.values)}
    elif p.type == "date":
        s = {"type": "string", "description": "YYYY-MM-DD, or today / tomorrow"}
    elif p.type == "time":
        s = {"type": "string", "description": "HH:MM (24-hour, household time zone)"}
    elif p.type == "datetime":
        s = {"type": "string", "description": "ISO 8601 with UTC offset, e.g. 2026-10-24T17:15:00-07:00"}
    else:
        s = {"type": "string"}
    if p.help:
        s["description"] = (s.get("description", "") + " " + p.help).strip()
    if p.default is not None:
        s["default"] = p.default
    return s


def tool_spec(c: Capability) -> dict:
    props = {p.name: _schema(p) for p in c.params}
    return {"type": "function", "function": {
        "name": tool_name(c.id),
        "description": f"[{c.expert}/{c.kind}] {c.title}",
        "parameters": {"type": "object", "properties": props,
                       "required": [p.name for p in c.params if p.required], "additionalProperties": False}}}


def tools_for(reg: Registry, *, include_disabled: bool = False) -> list[dict]:
    ok = ("enabled", "disabled") if include_disabled else ("enabled",)
    return [tool_spec(c) for c in reg.capabilities if c.status in ok]
