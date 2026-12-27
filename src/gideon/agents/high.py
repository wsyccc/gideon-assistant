# -*- coding: utf-8 -*-
"""level=high tier: Qwen (thinking=xhigh) drafts a plan -> Codex/agy/Claude review -> comments go back to Qwen -> re-review.
Only an explicit review pass counts as "reviewed". The existing path is level=normal (run_agent unchanged).

- Draft / revise: `DRAFT_CHAIN` = runner.CHAIN (Qwen (think=xhigh) -> Codex -> agy -> Claude); all unavailable = no plan (drafter_unavailable).
- Review: only `REVIEW_CHAIN` = runner.REVIEW_CHAIN (codex -> agy -> claude, each switches accounts / slots itself; claude before agy until month end); the reviewer only comments (JSON verdict + comments),
  tools=none, takes no action. **Only verdict exactly `pass` counts as approved**; all reviewers failing = `reviewer_unavailable`, never treated as a pass.
- Comments -> the **verbatim** review goes back to Qwen to revise -> re-review; at most `MAX_ROUNDS` rounds; not converging = `unconverged`, returning the last plan + the reviewer's words to the caller as-is.
- Code-level scrub before anything goes to the cloud (`scrub_for_cloud`: creds.scrub + token / password / Bearer / sk- patterns).
  Family / child content is reviewed the same way (design decision: every model call uses Qwen -> Codex -> Claude; there is no local_only).
- Each draft / review / revise / final step appends one (redacted) line to `<state dir>/agents/high.jsonl`.
The caller (Feishu system bot) uses `HighResult.approved` to decide whether to present the plan to Alex as "reviewed"; actually executing it is gated by caller code.
"""
from __future__ import annotations

import dataclasses
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict

from .base import AgentResult, AgentTask, agents_dir
from .creds import scrub
from .modelprefs import Chain
# Chains are defined only in runner: review = REVIEW_CHAIN; drafting uses the standard chain too: Qwen xhigh first, busy / unavailable -> cloud
from .runner import CHAIN as DRAFT_CHAIN, REVIEW_CHAIN

MAX_ROUNDS = 2                      # review -> revise round-trip limit (including the first review): review once, revise at most once, review again
XHIGH = "xhigh"
#: the two tiers using the codex.<tier> model: if codex drafted and the review tier is the same model, don't let them review first
SAME_MODEL = ("codex", "openai_api")
CLIP = 12000                        # per-segment text cap for review / revise

#: A Markdown code block (``` / ~~~) starting on a new line after a credential label: mask the whole block up to the matching closing fence (or to EOF if unclosed). Per CommonMark:
#: a backtick fence info string has no backticks, a tilde fence's may; a closing fence is indented at most 3 spaces (4 spaces is block content, not a close).
#: Inline "```value```" is not a block and is masked by line. Only used after a credential label; never mask arbitrary code blocks (reviews / investigations need code)
_FENCE_OPEN = r"(?:`{3,}|~{3,})"
#: Leading quote / patch prefixes (`> ` quote, `+` diff added line, may stack): a fence after them still counts as a fence.
#: The opening fence prefix is captured in `pfx`; the closing fence needs the same prefix (a "> ```" line inside an unprefixed block is not a close); block content is consumed lazily
_LINE_PREFIX = r"(?:[>+][ ]{0,3}){0,3}"
#: The closing fence must use the same character as the opening one (```~~~ in a ``` block, ~~~``` in a ~~~ block are not closes)
_FENCE_BLOCK = (rf"(?P<pfx>{_LINE_PREFIX})(?:(?P<bt>`{{3,}})(?=[^\n`]*\r?\n)[^\n]*\n(?s:.*?)"
                r"(?:(?<=\n)[ ]{0,3}(?P=pfx)(?P=bt)`*[ \t]*(?=\r?\n|\Z)|\Z)"
                r"|(?P<tl>~{3,})(?=[^\n]*\r?\n)[^\n]*\n(?s:.*?)"
                r"(?:(?<=\n)[ ]{0,3}(?P=pfx)(?P=tl)~*[ \t]*(?=\r?\n|\Z)|\Z))")
#: Markdown closer after the separator (colon inside bold: `**密码：**` (password:) / `**Password:**`); skip it before matching the value
_MD_CLOSE = r"[*_]{0,3}"
#: English label separator to value: a code block on a new line (optionally quote / patch prefixed), else skip whitespace as before
_EN_GAP = rf"(?:\s*\n[ \t]*(?={_LINE_PREFIX}{_FENCE_OPEN})|\s*)"
#: Cookie / Set-Cookie header: the value has several ;-separated parts (sessionid later), mask the whole line; a code block on the next line is masked whole;
#: the label may carry Markdown (**Cookie**: / **Cookie:**)
_COOKIE_RE = re.compile(rf"(?im)\b((?:set-)?cookie)\b([\"'*`_]{{0,4}}\s*[:=：]{_MD_CLOSE}{_EN_GAP})(?:{_FENCE_BLOCK}|[^\n]+)")
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
#: Newline between label and value: at most one blank line before a code block (optionally prefixed); other values only on the immediately next line
_VALUE_GAP = (rf"(?:(?:\r?\n[ \t　]*{_LINE_PREFIX}(?=\r?\n))?\r?\n[ \t　]*(?={_LINE_PREFIX}{_FENCE_OPEN})"
              r"|(?:\r?\n[ \t　]*)?)")
#: English one-time codes: "Your one-time sign-in code is 123456", "Verification code: 4829", "OTP is 7731".
#: Requires a qualifier (one-time / verification / sign-in / login / security / 2FA ...) or OTP; never match a bare "code" (exit / status code)
_OTP_RE = re.compile(
    r"(?i)\b((?:(?:one[- ]?time|verification|verify|sign[- ]?in|log[- ]?in|security|confirmation|authentication|auth|"
    r"access|2fa|mfa|two[- ]factor)\b[\w -]{0,20}?\b(?:code|pin|passcode)|otp(?:[ -]?code)?))\b"
    r"(\s*(?:is|was|[:：=])\s*[:：]?\s*[*_`]{0,3})"     # value may be bold / inline code (**123456**)
    r"(\d[\d -]{2,10}\d|(?=[A-Za-z]*\d)[A-Za-z0-9]{4,12})\b")
_CN_CREDENTIAL_RE = re.compile(
    r"((?:密码|口令|密钥|令牌|验证码|凭据)[\"'”’」』`*_]{0,4}[ \t　]*"
    rf"(?:(?:就?是|为)[ \t　]*[:=：＝]?|[:=：＝]){_MD_CLOSE}[ \t　]*{_VALUE_GAP})"
    rf"(?:{_FENCE_BLOCK}|[^\r\n]+)"
)
_SECRET_RES = (
    # Key may be quoted (JSON "password": ...); value: a quoted string whole, unquoted up to EOL / comma / semicolon (a password with spaces is masked fully, not just the first word)
    # Any key containing these words counts (access_token / client_secret / x-api-key ...); quoted strings honor escapes (\" does not end them)
    # English passphrase fields passphrase / pass phrase / passcode; key may carry a Markdown closer **password**: / `password`:,
    # also after the colon (**Password:**); a value that is a code block on the next line is masked whole
    re.compile(r"(?i)\b([\w.-]*(?:password|passwd|pwd|pass[ _-]?phrase|pass[ _-]?code|secret|token|api[_-]?key|authorization|cookie)"
               rf"[\w.-]*)\b([\"'*`]{{0,4}}\s*[:=：]{_MD_CLOSE}{_EN_GAP})"
               rf"({_FENCE_BLOCK}|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|[^\s,;，；]+(?:[ \t]+[^\s,;，；]+)*)"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),
)


# `<打码>` ("redacted") is the shared mask marker other modules and tests match on; kept as-is.
def scrub_cn_credentials(text: str) -> str:
    """Mask the whole value after a Chinese credential label (including punctuation in unquoted values); a Markdown code block on the next
    line is masked whole up to the closing fence. Private key blocks are masked first. Used before compressing Feishu history."""
    return _CN_CREDENTIAL_RE.sub(r"\g<1><打码>", _PRIVATE_KEY_RE.sub("<打码>", text))


def scrub_credential_labels(text: str) -> str:
    """Labelled credentials: Chinese labels, English keys (password / passphrase / passcode / token / secret ..., Markdown allowed), Cookie headers;
    the value or the code block after the label is masked whole. Used by runner cloud tiers (normal tasks falling back to Codex / Claude);
    only labelled values, not shapes like long hex strings (commit hashes in review diffs must stay)."""
    out = scrub_cn_credentials(text)
    out = _COOKIE_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<打码>", out)
    out = _OTP_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<打码>", out)
    return _SECRET_RES[0].sub(lambda m: f"{m.group(1)}{m.group(2)}<打码>", out)


def scrub_for_cloud(text: str) -> str:
    """Code-level masking before sending to Codex / Claude: known account-layer shapes + labelled credentials + Bearer / sk- / long hex strings."""
    out = scrub_credential_labels(scrub(text or ""))
    for r in _SECRET_RES[1:]:
        out = r.sub("<打码>", out)
    return out


@dataclass
class HighResult:
    verdict: str                     # approved / unconverged / revise_failed / reviewer_unavailable / drafter_unavailable
    plan: str = ""
    review: str = ""                 # reviewer's last words verbatim (pass = reason; unconverged = unresolved comments)
    reviewer: str = ""               # codex / claude
    rounds: list[dict] = field(default_factory=list)
    minor: int = 0                   # number of non-blocking minor comments in the last review (one line only, does not affect pass)

    @property
    def approved(self) -> bool:
        return self.verdict == "approved"

    def as_agent_result(self) -> AgentResult:
        return AgentResult(ok=self.approved, backend=self.reviewer or ("qwen" if self.plan else ""), text=self.plan,
                           data={"verdict": self.verdict, "review": self.review, "rounds": len(self.rounds)})


def _log(path: Path | None, row: dict) -> None:
    p = path or (agents_dir() / "high.jsonl")
    row = {"ts": int(time.time()), **row}
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(scrub_values(row), ensure_ascii=False) + "\n")   # scrub per field before serializing: scrubbing the whole line would eat JSON quotes


def scrub_values(x):
    """Pass every string in a dict / list through scrub_for_cloud (keys untouched)."""
    if isinstance(x, str):
        return scrub_for_cloud(x)
    if isinstance(x, dict):
        return {k: scrub_values(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [scrub_values(v) for v in x]
    return x


def _draft_task(task: AgentTask, prompt: str) -> AgentTask:
    return dataclasses.replace(task, level="normal", prompt=prompt, expect="text", required_keys=(), tools="none",
                               think=XHIGH, images=(), priority="background")   # xhigh thinking is slow: the interactive 90s budget would time out, use background (budget = task.timeout_sec)


# Review / revise prompts stay Chinese by design: the plan text they produce is shown to Alex in Chinese.
REVIEW_PROMPT = """你是方案审稿人。下面是【任务】与 Qwen 给出的【方案】。只出意见,⛔ 不要执行任何操作、不要改文件、不要自己重写方案。
**只在这三种情况拦(verdict=concerns)**:① 结论事实上错了;② 操作有破坏性 / 不安全(写操作没经确认、会丢数据、影响家人使用);③ 违反硬规则(dev-harness 隔离、秘密外泄、--no-verify 等);④ 面向 Alex 的方案 Alex 一眼看不懂(满是术语 / 编号 / 路径、没有「结论 / 发生了什么 / 要你做什么」)——按拦处理,comments 里写哪里看不懂。
其余意见(措辞、流程细节、可更优的做法、没绑定解释器之类与结论无关的点)一律**不拦**:verdict 写 pass,把它们逐条放进 minor。
只输出一个 JSON 对象:{{"verdict": "pass" 或 "concerns", "comments": "拦的理由(只写上面三种);pass 时写一句通过理由", "minor": ["不拦的小意见,没有就给空数组"]}}。

【任务】
{task}

【方案】
{plan}
"""
REVISE_PROMPT = """{task}

—— 你上一版方案收到审稿意见(原文如下),请逐条处理后给出完整的新方案(只输出方案正文,控制在 700 字内,别展开长篇分支、别在正文开头复述「意见怎么处理」;思考太长会被截断)。意见不对就在方案里写明你不采纳的理由。

【你上一版方案】
{plan}

【审稿意见原文】
{review}
"""


class HighState(TypedDict, total=False):
    """State of the draft → review → revise graph (⛔ checkpoint: one run_high takes minutes, no external writes; if it dies the caller just asks again)."""
    max_rounds: int         # review → revise round-trip limit (including the first review)
    verdict: str            # previous node's conclusion (routing reads only this)
    status: str             # HighResult.verdict:approved / unconverged / revise_failed / reviewer_unavailable / drafter_unavailable
    plan: str               # current plan
    drafter: str            # which tier produced the current plan (caller-provided draft = empty)
    initial: str            # first draft (the mistake book records Qwen's raw output)
    rnd: int                # reviews done
    review: str             # last reviewer text verbatim (all reviewers failed = summary of attempts)
    reviewer: str           # backend of the last successful review
    rounds: list            # per round {round, reviewer, verdict, comments}
    minor: int              # non-blocking minor comments in the last review


class HighFlow:
    """Graph of the level=high tier (design: docs/design/agents-high-graph.md): draft (or use the caller's) → review
    → comments and under the limit: revise (from the verbatim words) → review again; pass / reviewers down / limit / revise failed / no plan all go to finish.
    Each node does one step and puts the conclusion in verdict / status; routes are named static methods (one test per edge: tests/test_agents_high_graph.py).
    Models only via runner.run_agent (fetched at call time, replaceable in tests); only local high.jsonl and the mistake book are written, no external writes → no checkpoint."""

    def __init__(self, task: AgentTask, backends: dict | None, review_task: AgentTask, *, draft: str | None = None,
                 log: Path | None = None):
        self.task, self.backends, self.review_task, self.draft, self.log = task, backends, review_task, draft, log
        self.name = task.name

    def _qwen(self, prompt: str, stage: str, rnd: int) -> tuple[str, str] | None:
        """Draft / revise: standard chain (Qwen xhigh first), may land on a cloud tier → redact first; one log line per call."""
        from .runner import active_chain, run_agent
        # drafting skips the direct-call tier: review uses it, so with drafting on it too one model would review itself when local is up; `fixed` = use the current order as is, no added tiers
        chain = Chain((x for x in active_chain(DRAFT_CHAIN) if x != "openai_api"), fixed=True)
        r = run_agent(_draft_task(self.task, scrub_for_cloud(prompt)), self.backends, chain=chain)
        _log(self.log, {"task": self.name, "round": rnd, "stage": stage, "ok": r.ok, "attempts": r.summary(),
                        "detail": "; ".join(a.detail for a in r.attempts if a.detail)[:400], "text": (r.text or "")[:CLIP]})
        return (r.text.strip(), r.backend) if r.ok else None

    def _same_model(self, drafter: str) -> bool:
        """Is this draft from the same model as the codex review tier? Unreadable tier table = assume yes."""
        if drafter not in SAME_MODEL:
            return False
        from . import modeltiers as MT
        try:
            drafted = self.task.codex_model or MT.resolve("codex", self.task.tier).model
            return drafted == MT.resolve("codex", self.review_task.tier).model
        except MT.ModelTierError:
            return True

    def _review_chain(self, drafter: str) -> tuple[str, ...]:
        """Same model: no direct-call review, codex moves last (reviews itself only if all others fail). Otherwise REVIEW_CHAIN."""
        if not self._same_model(drafter):
            return REVIEW_CHAIN
        from .runner import active_chain
        now = tuple(active_chain(REVIEW_CHAIN))
        return Chain((*(x for x in now if x not in SAME_MODEL), *(x for x in now if x == "codex")), fixed=True)

    # ---------------- nodes
    def draft_node(self, s: HighState) -> HighState:
        """① Use the caller's draft (non-empty after strip) and log it as provided, else Qwen drafts at xhigh; neither = no plan."""
        given = (self.draft or "").strip()
        if given:
            _log(self.log, {"task": self.name, "round": 0, "stage": "draft", "ok": True, "attempts": "provided",
                            "text": given[:CLIP]})
        got = (given, "") if given else self._qwen(self.task.prompt, "draft", 0)
        if not got or not got[0]:
            return {"verdict": "no_plan", "status": "drafter_unavailable"}
        plan, drafter = got
        return {"verdict": "drafted", "status": "unconverged", "plan": plan, "drafter": drafter, "initial": plan,
                "rnd": 0, "rounds": []}

    def review(self, s: HighState) -> HighState:
        """② The review chain (codex → agy → claude) only comments; only verdict exactly pass approves; all reviewers failing ⛔ a pass."""
        from .runner import run_agent
        rnd, plan = s["rnd"] + 1, s["plan"]
        rv = run_agent(dataclasses.replace(self.review_task, prompt=REVIEW_PROMPT.format(
            task=scrub_for_cloud(self.task.prompt)[:CLIP], plan=scrub_for_cloud(plan)[:CLIP])), self.backends, chain=self._review_chain(s.get("drafter", "")))
        data = rv.data or {}
        verdict, comments = str(data.get("verdict", "")).strip().lower(), str(data.get("comments", "")).strip()
        _log(self.log, {"task": self.name, "round": rnd, "stage": "review", "ok": rv.ok, "reviewer": rv.backend,
                        "attempts": rv.summary(), "verdict": verdict, "text": comments[:CLIP]})
        rounds = [*s["rounds"], {"round": rnd, "reviewer": rv.backend, "verdict": verdict or "none", "comments": comments}]
        if not rv.ok:
            return {"verdict": "down", "status": "reviewer_unavailable", "review": rv.summary(), "rnd": rnd, "rounds": rounds}
        mn = data.get("minor")
        out: HighState = {"rnd": rnd, "rounds": rounds, "reviewer": rv.backend, "review": comments,
                          "minor": len([x for x in mn if str(x).strip()]) if isinstance(mn, list) else 0}
        if verdict == "pass":
            return {**out, "verdict": "pass", "status": "approved"}
        return {**out, "verdict": "concerns"}

    def revise(self, s: HighState) -> HighState:
        """③ Feed the verbatim review back to Qwen; if revising fails (e.g. xhigh truncated) keep the last plan + review, ⛔ treating it as no plan."""
        new = self._qwen(REVISE_PROMPT.format(task=self.task.prompt, plan=s["plan"],
                                              review=s.get("review") or "(审稿未给出具体意见)"), "revise", s["rnd"])
        if not new or not new[0]:
            return {"verdict": "failed", "status": "revise_failed"}
        return {"verdict": "revised", "plan": new[0], "drafter": new[1]}

    def finish(self, s: HighState) -> HighState:
        """④ Write the verdict line; plans approved only after revision (a concerns round) go into the mistake book."""
        status = s["status"]
        if status == "drafter_unavailable":
            _log(self.log, {"task": self.name, "stage": "final", "verdict": status})
            return {"verdict": "done"}
        rounds = s.get("rounds") or []
        _log(self.log, {"task": self.name, "stage": "final", "verdict": status, "reviewer": s.get("reviewer", ""),
                        "rounds": len(rounds)})
        if status == "approved" and any(r.get("verdict") == "concerns" for r in rounds):
            from . import mistakebook as MB
            concerns = "; ".join(str(r.get("comments") or "")[:200] for r in rounds if r.get("verdict") == "concerns")
            MB.safe_record(
                signal=MB.SIGNAL_HIGH_REVISE,
                source=f"high:{self.name}",
                messages=[{"role": "user", "content": self.task.prompt}],
                qwen_output=s.get("initial", ""),
                final_answer=s["plan"],
                reason=concerns or "high review: draft had concerns, approved after revision",
                meta={"task": self.name, "reviewer": s.get("reviewer", ""), "rounds": len(rounds)},
            )
        return {"verdict": "done"}

    # ---------------- routing (one test per edge)
    @staticmethod
    def after_draft(s: HighState) -> str:
        if s.get("verdict") != "drafted":
            return "no_plan"
        return "drafted" if s.get("max_rounds", MAX_ROUNDS) >= 1 else "no_rounds"   # limit < 1: no review at all, unconverged as before

    @staticmethod
    def after_review(s: HighState) -> str:
        v = s.get("verdict")
        if v in ("pass", "down"):
            return v
        return "capped" if s.get("rnd", 0) >= s.get("max_rounds", MAX_ROUNDS) else "concerns"   # limit reached without converging: hand over as is

    @staticmethod
    def after_revise(s: HighState) -> str:
        return "revised" if s.get("verdict") == "revised" else "failed"

    def build(self):
        from ..adapters import flowgraph as FG     # imported on demand: this module's redaction helpers are used in dozens of places, ⛔ making them all pay langgraph import
        nodes = {"draft": self.draft_node, "review": self.review, "revise": self.revise, "finish": self.finish}
        return FG.build(HighState, nodes, entry="draft", name=FLOW, edges=[("finish", FG.END)],
                        branches={
                            "draft": (self.after_draft, {"drafted": "review", "no_plan": "finish", "no_rounds": "finish"}),
                            "review": (self.after_review, {"pass": "finish", "down": "finish", "capped": "finish",
                                                           "concerns": "revise"}),
                            "revise": (self.after_revise, {"revised": "review", "failed": "finish"}),
                        })

    @staticmethod
    def result(s: HighState) -> HighResult:
        if not s.get("status"):          # graph ended without a conclusion (a new edge bypassed draft): ⛔ silently assuming one
            raise RuntimeError(f"high graph ended without a conclusion: {s.get('verdict')!r}")
        return HighResult(s["status"], plan=s.get("plan", ""), review=s.get("review", ""), reviewer=s.get("reviewer", ""),
                          rounds=list(s.get("rounds") or []), minor=s.get("minor", 0))


FLOW = "agents-high"


def run_high(task: AgentTask, backends: dict | None = None, *, draft: str | None = None, max_rounds: int = MAX_ROUNDS,
             log: Path | None = None) -> HighResult:
    """task.prompt = the problem to solve; draft = the caller's existing draft (otherwise Qwen drafts at xhigh). -> HighResult.
    Runs the graph `HighFlow` (draft → review → revise, at most max_rounds reviews). Review uses the strong review-tier model, ⛔ inheriting the caller's thinking level."""
    review_task = dataclasses.replace(task, level="normal", expect="json", required_keys=("verdict",), tools="none",
                                      think="", images=(), name=f"{task.name}-review",
                                      tier="review", claude_model="", claude_effort="", codex_model="",
                                      codex_effort="")
    flow = HighFlow(task, backends, review_task, draft=draft, log=log)
    # Hard cap on the revise loop: review + revise are two steps per round, plus draft / finish; without a cap a routing bug ends in GraphRecursionError,
    # ⛔ only after langgraph's default ten thousand steps (= thousands of model calls)
    final = flow.build().invoke({"max_rounds": max_rounds}, {"recursion_limit": 2 * max(max_rounds, 0) + 10})
    return flow.result(final)
