# -*- coding: utf-8 -*-
"""System bot "fix session": Gideon investigates and fixes problems itself instead of only filing a backlog item.

The owner replies "修" (fix) in a system thread → start an agent session with main-session-level tools (via the runner;
strong Claude model first, auto account switch on rate limit → agy → Codex; once Claude stops at month end its empty slot
is skipped = agy → Codex, the same order as dev-session ops): ssh to machines, `bin/gideon-dev backlog / dispatch`,
the ego browser (`feishu_bot.egotool`), logs; find the root cause, fix it, read it back.
**Code** validates the result into four fixed states before replying in the thread (three-part reply): fixed (fixed and
read back) / need_code (code change needed → code files a backlog item for gideon-dev) / need_alex (only the owner can do
it: login / spending money / public exposure / vehicle control) / unresolved. Model output never becomes a backlog item
or a reply directly.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from gideon.config import REPO_ROOT

STATES = ("fixed", "need_code", "need_alex", "unresolved")
CHAIN = ("claude", "agy", "codex")   # Strong Claude model first → agy → Codex; no Qwen (it lacks the ssh / browser tool set)
TIMEOUT_S = 1800

# Prompt for the fix session (Chinese by design: its JSON fields are shown verbatim to the family owner).
INTRO = "你是 Gideon 系统机器人的「修复会话」,权限与 Alex 的主会话同级。Alex(非技术人员)在下面这个系统话题里回了「修」,请你**自己查根因、动手修、读回确认**。"

PROMPT = """{intro}
工具:Bash(你可以 ssh 到 server / friday / nas / ubuntu4 / 路由器;`{repo}/bin/gideon-dev backlog|dispatch|knowledge ...`;`{repo}/bin/gideon run <能力> k=v`)、Read、Grep。
ego 浏览器(Lark 开发者后台等已登录页面):`cd {repo} && PYTHONPATH=services bin/gideon-python -m feishu_bot.egotool '<步骤JSON数组>'`,步骤 {{"open":url}} {{"text":true}} {{"eval":js}} {{"click":"返回元素的JS表达式"}} {{"wait":秒}};一次调用一个页签、用完自动关(task.finish)。
先 text 读页面,按读到的文字定位控件再 click,改完必须再读一遍页面确认已生效。页面要求登录 = 需要 Alex 登一次(need_alex),⛔ 不要自己找密码。
护栏:⛔ --no-verify / 强推 / 删库;⛔ 秘密(token、密码、cookie)不打印不进回复;写操作先读现状、改后读回,结果不明记 unresolved、⛔ 不重跑副作用;
公网暴露 / 控车 / 花钱 / 要 Alex 登录授权的 → need_alex,先不做;要改仓内代码的 → need_code(写清要改什么),⛔ 你不改代码,由 gideon-dev 会话改。
卡点如果是你(主会话能做的事:切换配置、重启服务、补页面开关、解除 blocked 等)能做的,就自己做,⛔ 别把它推给 Alex。
{ctx}

【话题里到现在为止】
{thread}

【Alex 说】{alex}

做完只输出一个 JSON 对象,不要别的字:
{{"status": "fixed|need_code|need_alex|unresolved",
  "conclusion": "一句话结论(白话,修没修好)",
  "what_happened": "发生了什么 / 你做了什么(白话,≤3 句)",
  "todo_for_alex": "要 Alex 做什么(没有就写 不用你做)",
  "evidence": "读回证据(命令 / 页面文字 / 编号,一行,不含秘密)",
  "code_change": "status=need_code 时:要改什么(一两句),其余留空"}}
status=fixed 必须是你已经读回确认过的;没读回确认就别写 fixed。"""


@dataclass
class Fix:
    status: str
    conclusion: str
    what_happened: str = ""
    todo: str = "不用你做"
    evidence: str = ""
    code_change: str = ""


def parse(data) -> Fix | None:
    """Validate the model JSON: status must be in the enum, conclusion non-empty, fixed needs read-back evidence; invalid = None (treated as not fixed)."""
    if not isinstance(data, dict):
        return None
    s = lambda k, d="": re.sub(r"\s+", " ", str(data.get(k) or d)).strip()  # noqa: E731
    st, concl = s("status"), s("conclusion")
    if st not in STATES or not concl:
        return None
    if st == "fixed" and not s("evidence"):
        return None
    if st == "need_code" and not s("code_change"):
        return None
    return Fix(st, concl, s("what_happened"), s("todo_for_alex", "不用你做"), s("evidence"), s("code_change"))


#: The model sometimes writes "修复会话" (fix session), which the owner mistakes for the main session → code rewrites it in plain words
SESSION_WORD_RE = re.compile(r"「?修复会话」?")


def wording(text: str) -> str:
    """In owner-facing text, replace "修复会话" ("fix session") with "修复程序" ("fixer program"; Gideon's own fixer, not the main session)."""
    return SESSION_WORD_RE.sub("修复程序", text or "")


def render(fx: Fix) -> str:
    return wording(_render(fx))


def _render(fx: Fix) -> str:
    # User-facing reply labels (Chinese by design).
    lines = [f"结论:{fx.conclusion}"]
    if fx.what_happened:
        lines.append(f"发生了什么:{fx.what_happened}")
    lines.append(f"要你做什么:{fx.todo}")
    if fx.evidence:
        lines.append(f"细节:{fx.evidence}")
    return "\n".join(lines)


def fix(ctx_text: str, thread_text: str, alex_text: str, *, run=None, intro: str = "") -> Fix | None:
    """Start a fix session → Fix; no usable result from all three tiers = None (the caller says honestly that it was
    not fixed and falls back to the backlog; never invent). `run` is injectable (tests).
    intro = replaces the opening line (used by the dispatcher for main-session-side blockers); empty = owner replied "修"
    in a system thread."""
    from gideon.agents.runner import AgentTask, run_agent
    task = AgentTask(name="fix-session", expect="json", required_keys=("status", "conclusion"), tools="device",
                     timeout_sec=TIMEOUT_S, tier="review", max_claude_attempts=4,
                     prompt=PROMPT.format(intro=intro or INTRO, repo=REPO_ROOT, ctx=ctx_text[:8000], thread=thread_text[:8000], alex=alex_text[:2000]))   # the passage approved on the button card (1500) must arrive whole
    res = (run or run_agent)(task, chain=CHAIN)
    return parse(res.data or {}) if res.ok else None
