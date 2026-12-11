# -*- coding: utf-8 -*-
"""Thinking-effort policy for the local model. Design decision: think in most cases, but not for short instant questions.
The decision lives entirely in code; the model never picks its own effort.

Levels off(None) / minimal / low / medium / high / xhigh (ascending, `VALID`). Which levels the server accepts comes from
its caps (`llm.thinking_for`): if the wanted level is unsupported, step down to the highest supported level not above it
and log a warning (never step up, never silently). The current model (Inkling 2 Mini) supports all five; the older Qwen
only had low / medium / xhigh, so high stepped down to medium.
- Follow-up / dissatisfaction (escalate.should_escalate gives a reason) or a system topic with level=high -> xhigh
- One-shot read-only instant query (current time / today's weather / indoor temperature / a device state) -> off
- Everything else (drafting / editing / translating / diagnosing / multi-step / school and family matters) -> `WORK`;
  when unsure also `WORK` (better slow than wrong)
"""
from __future__ import annotations

import logging
import re

OFF, MINIMAL, LOW, MEDIUM, HIGH, XHIGH = None, "minimal", "low", "medium", "high", "xhigh"
VALID = (MINIMAL, LOW, MEDIUM, HIGH, XHIGH)      # ascending; llm.thinking_for walks down this order to find a level the server accepts
WORK = MEDIUM            # working level (someone is waiting): Elsa default / drafting; also the THINK_EFFORT of runner interactive jobs and the Pi tool loop (single source of truth)
#: Default for background tool-less jobs (nobody waiting, one-shot: watch summaries / field extraction / transcription).
#: Rationale: prefer local models and the highest effort they allow. On Inkling, high is 1.5-3x slower than medium, but on
#: a real school notice medium invented a date the source didn't contain and high did not. An explicit think from the caller wins.
BATCH = HIGH
INSTANT_MAX_CHARS = 24
log = logging.getLogger("gideon.thinking")

# Instant read-only: short questions about current state. Any "do something / reasoning" word makes it non-instant
# (draft, why, how, help me...). Keyword lists match Chinese user messages (Chinese by design).
INSTANT_RE = re.compile(r"几点|什么时间|现在时间|天气|气温|几度|多少度|温度|湿度|开着吗|关着吗|开了吗|关了吗|在家吗|在不在家|状态|电量|还有电吗")
NOT_INSTANT_RE = re.compile(r"写|回复|回信|回邮件|改|翻译|润色|为什么|为啥|怎么|如何|原因|帮我|分析|排查|诊断|对比|总结|计划|安排|老师|学校|作业|邮件|告警|报警|失败|异常|开启|打开|关闭|调到|设置|设成")


# Drafting / editing / translating / replying: task type judged in code -> medium; repeated follow-ups don't push edits to xhigh
WRITING_RE = re.compile(r"写|回复|回.{0,6}信|回信|回邮件|草稿|文案|润色|翻译|改稿|不要说|别说|改成|改为|换成|去掉|删掉|改一下|改下|再改|重写")


def is_writing(text: str) -> bool:
    return bool(WRITING_RE.search(text or ""))


def normalize(effort: str | None) -> str | None:
    """External effort -> a level in `VALID` (case / whitespace normalized); unknown levels raise ValueError. Server
    support is decided by llm.thinking_for from caps."""
    if not effort:
        return None
    e = str(effort).strip().lower()
    if e not in VALID:
        raise ValueError(f"thinking effort must be one of {VALID} (or empty = off), got {effort!r}")
    return e


def fit(effort: str | None, have) -> str | None:
    """Wanted level -> a level the server caps (`have`) accept: as-is if supported; otherwise the highest supported level
    below it, with a warning (never up: higher levels are much slower); none found = thinking off."""
    e = normalize(effort)
    if not e:
        return None
    have = tuple(have or ())
    if e in have:
        return e
    lower = [x for x in reversed(VALID[:VALID.index(e)]) if x in have]
    got = lower[0] if lower else None
    log.warning("thinking effort %r not supported by server (caps=%s), stepping down to %s", e, ",".join(have) or "none", got or "off")
    return got


def is_instant(text: str) -> bool:
    t = re.sub(r"\s+", "", text or "")
    return 0 < len(t) <= INSTANT_MAX_CHARS and bool(INSTANT_RE.search(t)) and not NOT_INSTANT_RE.search(t)


def decide(text: str, *, escalate_why: str = "", level: str = "normal") -> tuple[str | None, str]:
    """-> (level, reason). Level None = thinking off. Every decision logs one line (level + reason)."""
    if is_writing(text) and escalate_why in ("", "repeat", "after-gap") and level != "high":
        effort, why = WORK, "drafting/editing/translating/reply (task type judged in code)"
    elif escalate_why:
        effort, why = XHIGH, f"repeated follow-up/dissatisfaction ({escalate_why})"
    elif level == "high":
        effort, why = XHIGH, "system topic level=high"
    elif is_instant(text):
        effort, why = OFF, "one-shot read-only instant query"
    else:
        effort, why = WORK, "default (drafting/diagnosis/multi-step/unsure)"
    log.info("thinking=%s reason=%s text=%.60s", effort or "off", why, (text or "").replace("\n", " "))
    return effort, why
