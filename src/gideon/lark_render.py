# -*- coding: utf-8 -*-
"""Lark reply rendering layer: the model writes Markdown -> code converts it to a format Lark can display; the model
never writes Lark JSON.

Selection rules (empirical basis: docs/design/lark-format-guide.md):
- no Markdown structure                         -> text (stray ** etc. removed)
- bold / lists / links / quotes / code          -> post (whole body in one md tag)
- tables / >= 2 headings / a "细节:" (details) line / very long / first line `# title`
                                                -> interactive card JSON 2.0 (markdown + table + details + header colour)
- Card title = the first-line `# title` (removed from the body, never repeated) or a summary cut from the first
  sentence, never "Elsa"; the details section is expanded if it fits (<= `lark_cards.FOLD_CHARS`), folded only if long.
- If sending fails, the Feishu connector walks down the fallback chain returned by `render`: interactive -> post ->
  text (no content lost).
`check` is the outlet validation: no leftover Markdown in text, card <= 30KB, post/text <= 150KB; failures are
removed from the chain.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

MAX_CARD = 30 * 1024
MAX_POST = 150 * 1024
LONG_CHARS = 900

_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__", re.S)
_ITALIC = re.compile(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")
_LIST = re.compile(r"^\s*(?:[-*+•]|\d{1,2}[.、)])\s+(.*)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_CODE_INLINE = re.compile(r"`([^`\n]+)`")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
# Content markers in Chinese model output ("details:" line, alert / warning words) - Chinese by design.
_DETAIL = re.compile(r"^\s*(细节|详情)\s*[::]\s*(.*)$")
_LEFTOVER = re.compile(r"\*\*|__|^\s{0,3}#{1,6}\s|^\s*\|?\s*:?-{3,}:?\s*\|", re.M)

ALERT_RE = re.compile(r"🔴|紧急|告警|急症|立刻|马上就医|120|911")
WARN_RE = re.compile(r"⚠️|注意|失败|异常|未能")


@dataclass
class Block:
    kind: str                       # para | list | quote | code | table | details
    text: str = ""
    rows: list = field(default_factory=list)      # table: [[cell,...],...] first row is the header


def _cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def parse(text: str) -> list[Block]:
    """Markdown -> structural blocks (paragraph / list / quote / code / table / folded details); classify picks the format from the structure."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    out: list[Block] = []
    i = 0

    def add(kind: str, line: str) -> None:
        if out and out[-1].kind == kind:
            out[-1].text += "\n" + line
        else:
            out.append(Block(kind, line))

    while i < len(lines):
        ln = lines[i]
        if ln.strip().startswith("```"):
            j = i + 1
            body = []
            while j < len(lines) and not lines[j].strip().startswith("```"):
                body.append(lines[j])
                j += 1
            out.append(Block("code", "\n".join(body)))
            i = j + 1
            continue
        if "|" in ln and i + 1 < len(lines) and "|" in lines[i + 1] and _TABLE_SEP.match(lines[i + 1]):
            rows = [_cells(ln)]
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                rows.append(_cells(lines[j]))
                j += 1
            out.append(Block("table", rows=rows))
            i = j
            continue
        m = _DETAIL.match(ln)
        if m:
            out.append(Block("details", (m.group(2) + "\n" + "\n".join(lines[i + 1:])).strip()))
            break                       # everything after the "细节:" (details) line is folded content
        if not ln.strip():
            i += 1
            if out and out[-1].kind in ("para", "list", "quote") and not out[-1].text.endswith("\n"):
                out[-1].text += "\n"               # blank line = paragraph break, kept when merging blocks of the same kind
            continue
        add("list" if _LIST.match(ln) else "quote" if _QUOTE.match(ln) else "para", ln.rstrip())
        i += 1
    for b in out:
        b.text = b.text.strip("\n") if b.kind != "code" else b.text
    return out


def strip_md(text: str) -> str:
    """Strip Markdown, keep text: bold / italics / heading hashes / inline code; links become "text (url)"; tables become "col1 | col2" lines."""
    t = text or ""
    t = _LINK.sub(lambda m: f"{m.group(1)} ({m.group(2)})", t)
    t = _BOLD.sub(lambda m: m.group(1) or m.group(2), t)
    t = _ITALIC.sub(r"\1", t)
    t = _CODE_INLINE.sub(r"\1", t)
    lines = []
    for ln in t.split("\n"):
        if ln.strip().startswith("```"):
            continue
        if _TABLE_SEP.match(ln) and "|" in ln:
            continue
        h = _HEADING.match(ln)
        ln = h.group(1) if h else ln
        ln = re.sub(r"^(\s*)[-*+](\s+)", r"\1•\2", ln)
        q = _QUOTE.match(ln)
        ln = q.group(1) if q else ln
        if ln.strip().startswith("|") and ln.strip().endswith("|"):
            ln = " | ".join(_cells(ln))
        lines.append(ln)
    return "\n".join(lines).strip()


def _lead_title(text: str) -> str:
    """First non-empty line is a level-1 `# title` -> the title text; else ""."""
    from .plainout import GENERIC_TITLE_RE, TITLE_RE
    first = next((ln for ln in (text or "").split("\n") if ln.strip()), "")
    m = TITLE_RE.match(first)
    return strip_md(m.group(1)) if m and not GENERIC_TITLE_RE.match(strip_md(m.group(1))) else ""


def classify(text: str) -> str:
    """-> "text" | "post" | "card". Replies whose first line is `# title` (answers to questions) are always cards: title = summary."""
    t = text or ""
    kinds = {b.kind for b in parse(t)}
    headings = sum(1 for ln in t.split("\n") if _HEADING.match(ln))
    if "table" in kinds or "details" in kinds or headings >= 2 or len(t) > LONG_CHARS or _lead_title(t):
        return "card"
    inline = bool(_LINK.search(t)) or (any(r.search(t) for r in (_BOLD, _CODE_INLINE, _ITALIC)) and ("\n" in t.strip() or len(t) > 80))
    if kinds & {"list", "quote", "code"} or headings or inline:
        return "post"
    return "text"


def tone_for(text: str, style: str = "elsa") -> str:
    """Card header colour: urgent red, warning orange, Elsa teal, system blue."""
    if ALERT_RE.search(text or ""):
        return "red"
    if WARN_RE.search(text or ""):
        return "orange"
    return "turquoise" if style == "elsa" else "blue"


def _md(s: str) -> str:
    """Text for the card markdown component: # headings become bold lines (headings are too large in cards), rest unchanged."""
    return "\n".join(f"**{h.group(1)}**" if (h := _HEADING.match(ln)) else ln for ln in s.split("\n"))


def title_of(text: str, style: str) -> str:
    """Card title (design decision: never "Elsa", but a one-line summary of what the card says): a heading (any level)
    on the first non-empty line -> that; otherwise a summary cut from the first sentence (`plainout.title_from`);
    the bot name only when there is no content at all."""
    from .plainout import title_from
    first = next((ln for ln in (text or "").split("\n") if ln.strip()), "")
    h = _HEADING.match(first)
    if h and strip_md(h.group(1)).strip():
        return strip_md(h.group(1))[:60]
    return strip_md(title_from(text))[:60] or ("Elsa" if style == "elsa" else "Gideon")


def _drop_lead_title(text: str) -> str:
    """A level-1 `# title` already used as the card title is removed from the body (never show it twice). The title
    bar only takes 60 chars of plain text: longer titles or titles with links are not removed (the tail / clickable
    link would be lost)."""
    lines = (text or "").split("\n")
    for i, ln in enumerate(lines):
        if ln.strip():
            t = _lead_title(ln)
            keep = not t or len(t) > 60 or _LINK.search(ln) or "http" in ln
            return text if keep else "\n".join(lines[i + 1:])
    return text


def system_card_paragraphs(text: str) -> list[str]:
    """Purely explanatory system cards use the plain text component with visible bullet lists. Content needing rich-text syntax renders as usual."""
    structure = "\n".join(match.group(2) if (match := _DETAIL.match(line)) else line
                          for line in text.splitlines())
    if (any(pattern.search(text) for pattern in (_BOLD, _ITALIC, _CODE_INLINE, _LINK))
            or re.search(r"(?m)^\s*#|https?://|<[a-zA-Z]|:[A-Z][A-Z0-9_]*:", structure)
            or any(b.kind in ("table", "code", "quote") for b in parse(structure))):
        return []
    return [p.strip() for p in re.split(r"\n[ \t]*\n", strip_md(text.replace("\r\n", "\n"))) if p.strip()]


def build_card(text: str, style: str = "elsa") -> dict:
    paragraphs = system_card_paragraphs(text) if style == "system" else []
    if paragraphs:
        elements = [{"tag": "div", "text": {"tag": "plain_text", "content": p}} for p in paragraphs]
    else:
        elements = _rich_card_elements(text)
    return {"schema": "2.0", "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title_of(text, style)}, "template": tone_for(text, style)},
            "body": {"elements": elements}}


def _rich_card_elements(text: str) -> list[dict]:
    from .lark_cards import panel

    els: list[dict] = []
    for b in parse(_drop_lead_title(text)):
        if b.kind == "table":
            body = b.rows[1:]
            width = max(len(r) for r in b.rows)      # data rows wider than the header: pad the header with empty columns, ⛔ never drop extra cells
            head = b.rows[0] + [""] * (width - len(b.rows[0]))
            cols = [{"name": f"c{n}", "display_name": h or " ", "data_type": "lark_md", "width": "auto"} for n, h in enumerate(head)]
            rows = [{f"c{n}": (r[n] if n < len(r) else "") for n in range(len(head))} for r in body]
            els.append({"tag": "table", "page_size": 10, "row_height": "auto", "header_style": {"bold": True},
                        "columns": cols, "rows": rows})
        elif b.kind == "details":          # expanded if it fits (no extra tap for the reader), folded only when too long
            els.append(panel("详情", _md(b.text)))   # panel label shown to the family
        elif b.kind == "code":
            els.append({"tag": "markdown", "content": "```\n" + b.text + "\n```"})
        elif b.text.strip():
            els.append({"tag": "markdown", "content": _md(b.text)})
    if not els:
        els.append({"tag": "markdown", "content": " "})
    return els


def build_post(text: str, title: str = "") -> dict:
    return {"zh_cn": {"title": title[:100], "content": [[{"tag": "md", "text": text}]]}}


def check(msg_type: str, content: str) -> str | None:
    """Outlet validation: OK -> None, otherwise a plain reason (removed from the fallback chain)."""
    size = len(content.encode())
    if msg_type == "interactive" and size > MAX_CARD:
        return f"card {size}B exceeds 30KB"
    if size > MAX_POST:
        return f"message {size}B exceeds 150KB"
    if msg_type == "text":
        m = _LEFTOVER.search(json.loads(content).get("text", ""))
        if m:
            return f"leftover Markdown in plain text: {m.group(0).strip()!r}"
    return None


def render(text: str, style: str = "elsa", *, force_text: bool = False) -> list[tuple[str, str]]:
    """-> [(msg_type, content_json), ...] ordered by priority: first is preferred, the rest is the fallback chain (all pass check)."""
    kind = "text" if force_text else classify(text)
    cands: list[tuple[str, str]] = []
    if kind == "card":
        cands.append(("interactive", json.dumps(build_card(text, style), ensure_ascii=False)))
    if kind in ("card", "post"):
        cands.append(("post", json.dumps(build_post(text, title_of(text, style) if kind == "card" else ""), ensure_ascii=False)))
    cands.append(("text", json.dumps({"text": strip_md(text)}, ensure_ascii=False)))   # never truncated: over-long text is split by the connector first
    good = [(t, c) for t, c in cands if check(t, c) is None]
    return good or cands[-1:]


# Prompt blocks injected before generation; the model replies to the family in Chinese, so they stay Chinese.
GUIDE = (
    "【Lark 回复格式(代码会自动转格式,你只写 Markdown,⛔ 不要写 JSON / HTML)】\n"
    "- 短聊天直接写口语,不加符号。\n"
    "- 要点用「- 」列表;重点用 **加粗**;链接写 [文字](https://…);可用 > 引用、``` 代码块。\n"
    "- 有对比 / 排期 / 多项数据 → 写 Markdown 表格(| 列 | 列 |),系统会渲染成卡片表格。\n"
    "- 多段结构用 ## 小标题分段。\n"
    "- 表情:直接用 Unicode emoji(😊🤒💧🛌🎹📅✅⚠️),每条 1~3 个;⛔ 不要写 :SMILE: 这类冒号写法。\n"
    "- 严肃 / 紧急内容(安全告警、健康急症)语气收敛,少用甚至不用 emoji。\n"
)
PERSONA = {
    "elsa": ("你是 Elsa,家里的一员:温暖、可爱俏皮、会关心人;称呼 Alex / Sam,记得 Mia;"
             "说话像家人聊天,不油腻、不堆表情。\n"),
    "system": "你是 Gideon 系统机器人:简洁白话,可用少量状态 emoji(✅⚠️🔴),不卖萌。\n",
}


ANSWER_GUIDE = (
    "【回答问题的格式(会发成一张卡片,出口代码会核)】\n"
    "- 第一行写 `# 标题`:几个字到一句话,概括这条回答说的事(如「# 给 EXS 捐款的两种办法」),⛔ 写 Elsa / 回复 / 结论。\n"
    "- 接着一段话总结答案;复杂的再用 ## 小标题分段写细节,全部写出来,⛔ 写「细节:」行(会被折叠)。\n"
    "- 这是回答问题,不是告警:⛔ 用「结论 / 发生了什么 / 要你做什么」三段;没故障就不提故障(⛔ 「不是故障 / 一切正常」)。\n"
    "- 提到网站 / 页面 / 表单 / 按钮,就给可点的链接 [文字](https://…)(用搜索 / 学校工具查到真实地址),⛔ 只说「去官网点 X」;"
    "真查不到就明说没查到链接,⛔ 编造。\n"
)


def prompt_block(style: str = "elsa") -> str:
    """Prompt text injected by code before every generation (never relies on the model reading the docs)."""
    return PERSONA.get(style, "") + GUIDE + (ANSWER_GUIDE if style == "elsa" else "")
