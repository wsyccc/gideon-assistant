# -*- coding: utf-8 -*-
"""Thinking-effort policy for the local model. Design decision: thinking off / low is practically unusable on the local model (all kinds of errors), so the minimum is medium.
The decision lives entirely in code; the model never picks its own effort.

Levels medium / high / xhigh (ascending, `VALID`); ⛔ no off / minimal / low: `normalize` rejects them (ValueError), no level given = `WORK`
(medium). Which levels the server accepts comes from its caps (`llm.thinking_for`): if the wanted level is unsupported, step down to the highest supported
level not below medium, else up to the nearest one, and log a warning (⛔ never silently; the current model, Inkling 2 Mini, supports all five; the older Qwen
only had low / medium / xhigh, so high stepped down to medium); no level ≥ medium supported = `LookupError` (⛔ no falling back to thinking off).
- Follow-up / dissatisfaction (escalate.should_escalate gives a reason) or a system topic with level=high -> xhigh
- Everything else (one-shot instant query / drafting / editing / translating / diagnosing / multi-step / school and family matters) -> `WORK`;
  when unsure also `WORK` (better slow than wrong)
"""
from __future__ import annotations

import logging
import re

MEDIUM, HIGH, XHIGH = "medium", "high", "xhigh"
VALID = (MEDIUM, HIGH, XHIGH)      # ascending; the local model's minimum is medium; `fit` searches this order for a level the server accepts
REJECTED = ("minimal", "low")      # low levels rejected explicitly (old code / outside callers still pass them: raise instead of silently raising the level)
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


# Drafting / editing / translating / replying: task type judged in code -> medium; repeated follow-ups don't push edits to xhigh ("写排期", filing a backlog item, is not drafting)
WRITING_RE = re.compile(r"写(?!个?排期|条?排期|排期|bug)|回复|回.{0,6}信|回信|回邮件|草稿|文案|润色|翻译|改稿|不要说|别说|改成|改为|换成|去掉|删掉|改一下|改下|再改|重写", re.I)
# Multi-intent (action + backlog / standing rule): one sentence has a concrete write action (cancel / update calendar / delete / change) and asks to file a backlog item or set a rule -> high
ACTION_INTENT_RE = re.compile(r"取消|删掉|删除|改到|改一下|更新日历|改日历|新建|建个|加到日历|回信|回老师|发给")
RULE_BACKLOG_RE = re.compile(r"排期|bug ?单|以后(得|要|都|收到|遇到|碰到)|定个?规矩|记个?规矩|记(一?条|下)?规则|唯一真源|作为.{0,6}真源", re.I)


def is_writing(text: str) -> bool:
    return bool(WRITING_RE.search(text or ""))


def is_multi_intent(text: str) -> bool:
    return bool(ACTION_INTENT_RE.search(text or "") and RULE_BACKLOG_RE.search(text or ""))


def normalize(effort: str | None) -> str | None:
    """External effort -> a level in `VALID` (case / whitespace normalized); empty = None (not given, the caller fills in `WORK`);
    minimal / low / off / unknown levels raise ValueError (the local model's minimum is medium). Server support is decided by llm.thinking_for from caps."""
    if not effort:
        return None
    e = str(effort).strip().lower()
    if e not in VALID:
        why = "the local model's minimum is medium (no thinking off, no low / minimal)" if e in REJECTED + ("off",) else "unknown level"
        raise ValueError(f"thinking effort must be one of {VALID} (empty = {WORK}), got {effort!r}: {why}")
    return e


def fit(effort: str | None, have) -> str:
    """Wanted level (not given = `WORK`) -> a level the server caps (`have`) accept: as-is if supported; otherwise the highest supported level
    below it (not below medium), else the nearest above, with a warning; no level ≥ medium raises LookupError (⛔ no falling back to thinking off)."""
    e = normalize(effort) or WORK
    have = tuple(have or ())
    if e in have:
        return e
    i = VALID.index(e)
    cands = [x for x in (*reversed(VALID[:i]), *VALID[i + 1:]) if x in have]
    if not cands:
        raise LookupError(f"server accepts no thinking level ≥ {WORK} (caps={','.join(have) or 'none'}), ⛔ not falling back to thinking off")
    log.warning("thinking effort %r not supported by server (caps=%s), using %s", e, ",".join(have) or "none", cands[0])
    return cands[0]


def is_instant(text: str) -> bool:
    t = re.sub(r"\s+", "", text or "")
    return 0 < len(t) <= INSTANT_MAX_CHARS and bool(INSTANT_RE.search(t)) and not NOT_INSTANT_RE.search(t)


def decide(text: str, *, escalate_why: str = "", level: str = "normal") -> tuple[str, str]:
    """-> (level, reason). The level is only ever medium / high / xhigh (no thinking off). Every decision logs one line (level + reason)."""
    if escalate_why and not (is_writing(text) and escalate_why in ("repeat", "after-gap") and level != "high"):
        effort, why = XHIGH, f"repeated follow-up/dissatisfaction ({escalate_why})"
    elif level == "high":
        effort, why = XHIGH, "system topic level=high"
    elif is_multi_intent(text):
        effort, why = HIGH, "multi-intent (action + backlog / rule)"
    elif is_writing(text):
        effort, why = WORK, "drafting/editing/translating/reply (task type judged in code)"
    elif is_instant(text):
        effort, why = WORK, "one-shot read-only instant query (⛔ thinking stays on: off / low is practically unusable on the local model)"
    else:
        effort, why = WORK, "default (drafting/diagnosis/multi-step/unsure)"
    log.info("thinking=%s reason=%s text=%.60s", effort, why, (text or "").replace("\n", " "))
    return effort, why
