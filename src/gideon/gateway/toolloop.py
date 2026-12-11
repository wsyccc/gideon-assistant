# -*- coding: utf-8 -*-
"""Pure functions for the tool loop: loop detection, parsing text-form tool calls in the final round, and fallback wording. No I/O."""
from __future__ import annotations

import json
import re

# Prompt to the model and fallback text for the family stay Chinese (the assistant answers in Chinese by design).
ANSWER_NOW = "已拿到的结果都在上文。不要再调用任何工具,直接用中文白话回答;查不到的就明说查不到什么。"
TEXT_CALL_RE = re.compile(r"<function\s*=\s*([\w.\-]+)\s*>(.*?)(?:</function>|</tool_call>|$)", re.S)
PARAM_RE = re.compile(r"<parameter\s*=\s*([\w.\-]+)\s*>(.*?)</parameter>", re.S)


def call_key(tc: dict) -> str:
    """(tool name, normalized args): JSON keys sorted, strings whitespace-collapsed and lowercased, so near-identical calls match."""
    fn = tc.get("function") or {}
    try:
        a = json.loads(fn.get("arguments") or "{}")
    except json.JSONDecodeError:
        a = fn.get("arguments")

    def norm(v):
        if isinstance(v, str):
            return " ".join(v.lower().split())
        if isinstance(v, dict):
            return {k: norm(x) for k, x in v.items()}
        if isinstance(v, list):
            return [norm(x) for x in v]
        return v
    return f"{fn.get('name', '')}|{json.dumps(norm(a), sort_keys=True, ensure_ascii=False)}"


def parse_text_calls(text: str) -> list[dict]:
    """Parse Qwen tool-call text in the message body (<function=x><parameter=k>v</parameter></function> or
    {"name":..,"arguments":..} JSON) into standard tool_calls; unparseable = empty list (caller falls back)."""
    out: list[dict] = []
    for i, m in enumerate(TEXT_CALL_RE.finditer(text or "")):
        args = {k: v.strip() for k, v in PARAM_RE.findall(m.group(2))}
        out.append({"id": f"txt{i}", "type": "function", "function": {"name": m.group(1), "arguments": json.dumps(args, ensure_ascii=False)}})
    if out:
        return out
    for i, m in enumerate(re.finditer(r"\{[^{}]*\"name\"[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", text or "")):
        try:
            d = json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and isinstance(d.get("name"), str):
            a = d.get("arguments", d.get("parameters", {}))
            out.append({"id": f"txt{i}", "type": "function",
                        "function": {"name": d["name"], "arguments": a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)}})
    return out


def partial_text(question: str, calls: list[dict], seen: list[str]) -> str:
    """Fallback text: say what was found and what is still missing -- never a vague "please ask again later"."""
    ok = [c["capability"] for c in calls if c.get("status") in ("succeeded", "ok")]
    got = ("我查了「" + "」「".join(dict.fromkeys(ok)) + "」") if ok else "我这次没有查到任何结果"
    if seen:
        got += ",读到:" + seen[-1].strip().replace("\n", " ")[:80]
    return f"{got};但还没查到能直接回答「{question.strip()[:30]}」的信息,所以没法给你确切答复。换个说法再问一次,或我晚点再查。"
