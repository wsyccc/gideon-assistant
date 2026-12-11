# -*- coding: utf-8 -*-
"""Elsa "ask an expert": when a question exceeds Elsa's own tools, dispatch a registered domain expert to investigate **read-only**; the result goes back to the original thread.

- Code part: the expert must be mode=specialist in the `Registry` (gideon-dev / gideon don't qualify: they write); expert names are normalized by `resolve_expert`;
  prompt = expert definition (generated .claude/agents/<id>.md) + original question + context + hard read-only constraints; time-limited; output goes through `check_answer`.
- Agent part: via gideon.agents.runner.run_agent (Qwen->Codex->Claude, tools=read) the expert investigates with its own knowledge / read-only capabilities.
- Writes: experts are read-only; a needed change can only be reported as "needs owner confirmation"; real writes go through ConfirmGate capability tools, not here.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..config import REPO_ROOT, Registry

TOOL = "ask_expert"
TIMEOUT_S = 240
MAX_ANSWER = 3000
# Tool description, expert prompts and the write-claim regex below are Chinese by design: Qwen answers the family in Chinese.
SPEC_DESC = ("[gideon/read] 问领域专家(只读):问题超出你现有工具时(如 HA 告警 / 群晖 / 路由器 / 机器 / 容器类),"
             "派对应专家去只读查,带回结论。⛔ 不要让用户截图或自己去查;专家不会改任何东西。")
_WRITE_HINT = re.compile(r"(已(经)?(重启|修改|删除|写入|执行了)|我(已)?(帮你)?(重启|改了|删了))")


def spec(reg: Registry) -> dict:
    ids = [e.id for e in reg.experts if e.mode == "specialist"]
    return {"type": "function", "function": {
        "name": TOOL, "description": SPEC_DESC + " 可选专家:" + "、".join(ids),
        "parameters": {"type": "object", "properties": {
            "expert": {"type": "string", "description": "专家名(登记表 id,或 ha / 群晖 / 路由器 这类说法)"},
            "question": {"type": "string", "description": "要专家查什么(带上用户原话里的关键信息)"}},
            "required": ["expert", "question"], "additionalProperties": False}}}


MAX_CALLS = 4
EVIDENCE_CAP = 3500


def read_caps(reg: Registry, expert_id: str) -> dict:
    return {c.id: c for c in reg.capabilities if c.expert == expert_id and c.kind == "read" and c.status == "enabled"}


def plan_prompt(expert_id: str, question: str, context: str, caps: dict) -> str:
    menu = "\n".join(f"- {c.id}({', '.join(p.name + ('' if p.required else '?') for p in c.params) or '无参数'}):{c.title.split('(')[0][:60]}"
                     for c in caps.values())
    return (f"你是 {expert_id},要回答 Elsa 转来的问题:{question}\n" + (f"上下文:{context[-1000:]}\n" if context else "") +
            f"你只能让代码替你跑下面这些**只读**能力(最多 {MAX_CALLS} 次,参数值都是字符串),先决定要查哪些以取到证据:\n{menu}\n"
            '只输出 JSON:{"calls":[{"cap":"能力id","args":{"参数":"值"}}]};不需要查就 {"calls":[]}。')


def plan_calls(reg: Registry, exp_id: str, question: str, context: str, run) -> list[dict]:
    """Stage 1 (agent picks read capabilities, code validates): keep only that expert's enabled read capabilities, <=MAX_CALLS, args must be objects."""
    from ..agents.runner import AgentTask, run_agent
    caps = read_caps(reg, exp_id)
    if not caps:
        return []
    res = (run or run_agent)(AgentTask(name=f"ask-{exp_id}-plan", prompt=plan_prompt(exp_id, question, context, caps),
                                       expect="json", required_keys=("calls",), tools="none", timeout_sec=90, priority="interactive"))
    if not res.ok or not isinstance(res.data, dict) or not isinstance(res.data.get("calls"), list):
        return []
    out = []
    for c in res.data["calls"]:
        if isinstance(c, dict) and c.get("cap") in caps and isinstance(c.get("args", {}), dict) and len(out) < MAX_CALLS:
            out.append({"cap": c["cap"], "args": {str(k): str(v) for k, v in (c.get("args") or {}).items()}})
    return out


def gather(calls: list[dict], run_cap) -> str:
    """Stage 2a (pure code): fetch evidence via run_cap (executor, read-only); failures are labelled honestly, never invented."""
    parts = []
    for c in calls:
        try:
            body = json.dumps(run_cap(c["cap"], c["args"]), ensure_ascii=False, default=str)
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as e:     # one failed read doesn't sink the whole round
            body = f"(没取到:{type(e).__name__})"
        parts.append(f"## {c['cap']} {json.dumps(c['args'], ensure_ascii=False)}\n{body[:EVIDENCE_CAP]}")
    return "\n\n".join(parts)


def build_prompt(expert_id: str, question: str, context: str, root: Path = REPO_ROOT, evidence: str = "") -> str:
    p = root / ".claude" / "agents" / f"{expert_id}.md"
    persona = p.read_text(encoding="utf-8") if p.exists() else f"你是 {expert_id}。"
    return (f"{persona}\n\n---\n现在 Elsa(家庭管家机器人)转来一个问题,请你以 {expert_id} 的身份**只读**调查。\n"
            "硬约束:⛔ 不修改 / 重启 / 删除任何东西,不发通知;只用只读命令(`bin/gideon run <read 能力>`、读文件、查日志)。"
            "只报真读到的:读不到就说读不到,⛔ 别编。要改东西就说「需要 Alex 确认」并写清建议步骤。\n"
            f"【原话】{question}\n" + (f"【上下文】{context[-1500:]}\n" if context else "") +
            (f"【只读取到的证据(代码刚查的,原文)】\n{evidence}\n" if evidence else "") +
            f"用中文白话作答(≤{MAX_ANSWER // 10} 字):先结论,再给告警 / 状态原文关键行。")


def check_answer(text: str) -> str:
    """-> problem description (empty = acceptable)."""
    t = (text or "").strip()
    if len(t) < 6:
        return "answer too short"
    if _WRITE_HINT.search(t):
        return "answer claims a write action, but experts are read-only"
    return ""


def ask_expert(reg: Registry, expert: str, question: str, context: str = "", *, run=None, run_cap=None) -> dict:
    exp, hint = reg.resolve_expert(expert)
    if exp is None:
        return {"status": "rejected", "message": hint}
    if exp.mode != "specialist":
        return {"status": "rejected", "message": f"{exp.id} is not a domain expert and cannot be asked this way; choose from: "
                + ", ".join(e.id for e in reg.experts if e.mode == "specialist")}
    if not (question or "").strip():
        return {"status": "rejected", "message": "question must not be empty"}
    from ..agents.runner import AgentTask, run_agent
    evidence = gather(plan_calls(reg, exp.id, question, context, run), run_cap) if run_cap else ""
    task = AgentTask(name=f"ask-{exp.id}", prompt=build_prompt(exp.id, question, context, evidence=evidence), expect="text",
                     tools="read", timeout_sec=TIMEOUT_S, priority="interactive")
    res = (run or run_agent)(task)
    if not res.ok:
        return {"status": "failed", "expert": exp.id, "message": f"expert investigation failed ({res.summary()}); tell the user honestly nothing was found, do not invent"}
    bad = check_answer(res.text)
    if bad:
        return {"status": "failed", "expert": exp.id, "message": f"expert answer rejected: {bad}; say honestly nothing was found"}
    return {"status": "ok", "expert": exp.id, "backend": res.backend, "content": res.text.strip()[:MAX_ANSWER]}
