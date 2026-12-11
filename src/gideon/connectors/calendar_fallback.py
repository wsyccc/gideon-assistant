# -*- coding: utf-8 -*-
"""Shared agent fallback for calendar capabilities (design: docs/design/calendar-agent-fallback.md).

When code in `calendar.events`, `school.day_status` / `school.calendar_snapshot` or the `school-calendar-watch`
reminder builder detects one of four situations it cannot handle itself (source unreachable / parse failure /
unrecognized entry / implausible read-back time), it hands the case to `gideon.agents.runner` here. The verdict is
labelled `LABEL_JUDGED` ("agent verdict + basis") and is never trusted silently: `judge()` returns `attempts`
(each tier's summary) unchanged so the caller / owner can see who produced the verdict.
If all three tiers fail: report "cannot judge" honestly and send one Bark push (once per situation per day, no spam).

The "should an agent be used here" registration lives in `config/agent_uses.toml` (id = `calendar-fallback`). This
file is the only place that calls `run_agent`; `calendar.py` / `school.py` / `services/school_watch/watch.py` only
call `judge()` (the gate `tests/test_agent_uses.py` checks call-site files, not every indirect use).
"""
from __future__ import annotations

import functools
import hashlib
from datetime import date

from ..agents.runner import AgentTask, run_agent

# Labels, verdicts, prompt and push text below are read by the Chinese-speaking owner (Chinese by design).
LABEL_JUDGED = "agent 判读+依据"
LABEL_UNJUDGED = "agent 三档全失败,如实未判"


def _prompt(situation: str, evidence: str) -> str:
    return (
        "Gideon 的日历功能遇到一个代码自己判不了的情况,需要你帮忙判断:\n"
        f"情况:{situation}\n\n证据(原始数据,⛔ 不要假设证据之外的事实):\n{evidence}\n\n"
        "请用一段简短的中文回答:可能发生了什么、最可能的原因是什么,并说明你的依据(证据里的哪一点,"
        "或者已知的常识 / 规则)。没有把握就直说「不确定」,⛔ 不要编造证据里没有的内容。"
    )


def _request_id(name: str, situation: str, today: date) -> str:
    key = f"{name}|{situation}|{today.isoformat()}"
    return "calendar-fallback-" + hashlib.sha256(key.encode()).hexdigest()[:16]


def _push_cant_judge(*, name: str, situation: str, attempts: str, today: date, push) -> None:
    from ..dev.svchealth import executor_push
    pusher = push or functools.partial(executor_push, category="calendar.issue")
    title = f"Gideon 日历兜底判不了:{name}"
    body = (f"{situation};agent 三档都没给出判断({attempts})。需要 Alex 看一下:"
            f"bin/gideon run {name}")
    pusher(title, body, _request_id(name, situation, today))


def judge(*, name: str, situation: str, evidence: str, today: date, push=None,
          run_agent_fn=run_agent) -> dict:
    """Code found a `situation` it cannot handle; ask the agent chain (Qwen -> Codex -> Claude) to judge it. If all
    three tiers fail, say "cannot judge" honestly and send one Bark push (`push` is injectable, default
    `svchealth.executor_push`; test fakes use the signature `(title, body, request_id) -> status`).

    Returns `{"situation", "judged", "verdict", "label", "attempts"}`; callers embed this structure as-is in their
    output / error message and must not rework or cherry-pick the agent's verdict.

    This function never raises: the fallback must not be more dangerous than the problem it covers. A bug in
    `run_agent_fn` / an environment error (same stance as `runner.run_agent` per tier), or a failure of the final
    owner push, still degrades to an honest "cannot judge" instead of masking the caller's real problem (the
    drift branch of `calendar.events` calls this after a successful read; raising here would turn a good read
    into a failure)."""
    try:
        task = AgentTask(name=f"calendar-fallback:{name}", prompt=_prompt(situation, evidence),
                          expect="text", tools="none")
        res = run_agent_fn(task)
        verdict_text = (res.text or "").strip()
        if res.ok and verdict_text:
            return {"situation": situation, "judged": True, "verdict": verdict_text,
                    "label": LABEL_JUDGED, "attempts": res.summary()}
        attempts = res.summary()
    except Exception as e:  # noqa: BLE001 -- see the docstring: never raise
        attempts = f"judge() internal error: {type(e).__name__}: {e}"[:200]
    try:
        _push_cant_judge(name=name, situation=situation, attempts=attempts, today=today, push=push)
    except Exception:  # noqa: BLE001 -- a failing push must not mask the "cannot judge" verdict
        pass
    return {"situation": situation, "judged": False,
            "verdict": f"判不了:{situation}(agent 三档全失败:{attempts});已提醒 Alex",
            "label": LABEL_UNJUDGED, "attempts": attempts}
