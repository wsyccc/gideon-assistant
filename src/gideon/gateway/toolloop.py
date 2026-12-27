# -*- coding: utf-8 -*-
"""Pure functions for the tool loop: loop detection, parsing text-form tool calls in the final round, and fallback wording. No I/O."""
from __future__ import annotations

import json
import re

# Prompt to the model and fallback text for the family stay Chinese (the assistant answers in Chinese by design).
ANSWER_NOW = "已拿到的结果都在上文。不要再调用任何工具,直接用中文白话回答;查不到的就明说查不到什么。"
TEXT_CALL_RE = re.compile(r"<function\s*=\s*([\w.\-]+)\s*>(.*?)(?:</function>|</tool_call>|$)", re.S)
PARAM_RE = re.compile(r"<parameter\s*=\s*([\w.\-]+)\s*>(.*?)</parameter>", re.S)
VALID_TOOL_RE = re.compile(r"[A-Za-z](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
LATEST_RE = re.compile(r"【[^】\n]{1,30}的最新一句】\s*")
TRAILING_BLOCK_RE = re.compile(
    r"\n\n【(?:系统提示|可只读的数据文件|学校|今日|今天|明天|原邮件|设备|高优先级|已预取|已读|改稿|代回|注意|请按|本话题)[^】\n]*】[\s\S]*$"
)
CARD_PREFIX_RE = re.compile(r"^\[[^\]]+\]\([^)]+\)\s*")
INTERNAL_TOOLS = frozenset({"gideon_list_all_capabilities", "gideon_capability_detail", "report_capability_gap"})
TOOL_LABELS = {
    "knowledge_search": "知识库",
    "read_evidence_file": "证据文件",
    "run_readonly": "系统只读检查",
    "probe_upstream": "上游版本核对",
    "ask_expert": "领域专家",
}
PREFIX_LABELS = (
    ("calendar.", "家庭日历"),
    ("school.", "学校信息"),
    ("feishu.", "飞书消息"),
    ("gmail.", "邮件"),
    ("backlog.", "排期"),
    ("queue.", "派活队列"),
    ("dispatch.", "派活状态"),
    ("ha.", "家居状态"),
    ("hosts.", "主机网络"),
    ("netsec.", "网络安全"),
    ("nas.", "群晖"),
    ("ubuntu.", "服务器容器"),
    ("deals.", "优惠信息"),
    ("idle.", "闲置物品"),
    ("invest.", "定投记录"),
    ("android.", "手机状态"),
    ("muse.", "Muse"),
    ("web.", "网页搜索"),
    ("notify.", "通知"),
    ("home.", "家里概览"),
)


def malformed_tool_name(name: str) -> bool:
    """Empty, starting/ending with a dot or underscore, truncated prefix (feishu. / calendar. / feishu__), or whitespace / illegal characters → True."""
    s = (name or "").strip()
    if not s or s.startswith((".", "_", "-")) or s.endswith((".", "_", "-")):
        return True
    if ".." in s or "___" in s or "._" in s or "_." in s:
        return True
    return VALID_TOOL_RE.fullmatch(s) is None


def has_bad_tool_call(tcs: list[dict]) -> str:
    """Check one round of tool calls for empty/truncated capability names or bad structure; → reason string, or "" if all valid."""
    for tc in tcs or ():
        if not isinstance(tc, dict) or not isinstance(tc.get("function"), dict):
            return "missing_function"
        fn = tc["function"]
        name = str(fn.get("name") or "")
        if malformed_tool_name(name):
            return f"malformed_name:{name!r}"
        args = fn.get("arguments")
        if args is not None and not isinstance(args, (str, dict)):
            return f"malformed_args:{type(args).__name__}"
    return ""


def latest_question(text: str) -> str:
    """Extract only the user's latest sentence from the prompt bot.build_context assembled; never echo GUARD / thread context / system tail notes."""
    s = (text or "").strip()
    if not s:
        return ""
    hits = list(LATEST_RE.finditer(s))
    if hits:
        body = s[hits[-1].end():].strip()
        return TRAILING_BLOCK_RE.sub("", body).strip()
    if s.startswith("以下「话题上下文」"):
        parts = [p.strip() for p in re.split(r"\n{2,}", s) if p.strip()]
        for p in reversed(parts):
            if not p.startswith(("以下「话题上下文」", "【")):
                return p
        return ""
    return s


def tool_label(cap: str, reg=None) -> str:
    """Internal capability / tool name → plain name (⛔ exposing internal ids with underscores/dots to the user). Meta tools and bad names return "".
    Chinese by design: these labels appear in family-facing replies."""
    c = (cap or "").strip()
    if not c or c in INTERNAL_TOOLS or malformed_tool_name(c):
        return ""
    if c in TOOL_LABELS:
        return TOOL_LABELS[c]
    from . import exhaust as EXH
    named = EXH.source_name(c)
    if named and named != c and "_" not in named:
        return named
    if reg is not None:
        obj = reg.capability(c)
        if obj is not None and getattr(obj, "title", ""):
            title = re.split(r"[(（]", str(obj.title), maxsplit=1)[0].strip()
            if title and not re.search(r"[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9]+", title):
                return title[:20]
    for pfx, label in PREFIX_LABELS:
        if c.startswith(pfx):
            return label
    return "相关工具"


def call_key(tc: dict) -> str:
    """(tool name, normalized args): JSON keys sorted, strings whitespace-collapsed and lowercased, so near-identical calls match."""
    fn = tc.get("function") if isinstance(tc, dict) and isinstance(tc.get("function"), dict) else {}
    raw_args = fn.get("arguments")
    if isinstance(raw_args, dict):
        a = raw_args
    else:
        try:
            a = json.loads(raw_args or "{}")
        except (json.JSONDecodeError, TypeError):
            a = raw_args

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
    {"name":..,"arguments":..} JSON) into standard tool_calls; unparseable or empty/truncated name = dropped (caller falls back)."""
    out: list[dict] = []
    for i, m in enumerate(TEXT_CALL_RE.finditer(text or "")):
        name = m.group(1).strip()
        if malformed_tool_name(name):
            continue
        args = {k: v.strip() for k, v in PARAM_RE.findall(m.group(2))}
        out.append({"id": f"txt{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}})
    if out:
        return out
    for i, m in enumerate(re.finditer(r"\{[^{}]*\"name\"[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", text or "")):
        try:
            d = json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and isinstance(d.get("name"), str) and not malformed_tool_name(d["name"]):
            a = d.get("arguments", d.get("parameters", {}))
            out.append({"id": f"txt{i}", "type": "function",
                        "function": {"name": d["name"].strip(), "arguments": a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)}})
    return out


def partial_text(question: str, calls: list[dict], seen: list[str], *, reg=None) -> str:
    """Fallback text: say what was found and what is still missing, using only plain capability names and echoing only the user's
    latest sentence; ⛔ echoing GUARD / empty capability names. Chinese by design (family-facing)."""
    ok = [lbl for c in calls if c.get("status") in ("succeeded", "ok")
          and (lbl := tool_label(str(c.get("capability") or ""), reg))]
    got = ("我查了「" + "」「".join(dict.fromkeys(ok)) + "」") if ok else "我这次没有查到任何结果"
    if seen:
        snip = CARD_PREFIX_RE.sub("", seen[-1].strip().replace("\n", " "))[:80].strip()
        if snip:
            got += ",读到:" + snip
    from ..agents.high import scrub_for_cloud
    q = scrub_for_cloud(latest_question(question)).replace("\n", " ").strip()[:30]
    ask_part = f"「{q}」" if q else "你这个问题"
    return f"{got};但还没查到能直接回答{ask_part}的信息,所以没法给你确切答复。换个说法再问一次,或我晚点再查。"
