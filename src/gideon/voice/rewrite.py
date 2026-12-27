# -*- coding: utf-8 -*-
"""Colloquial rewrite + per-sentence mood: written by the local model, checked by code with `samecontent`; check fails / no model -> None, the caller reads the original."""
from __future__ import annotations

import dataclasses
import math
import time

from pydantic import BaseModel

from ..agents.base import AgentResult, AgentTask, Attempt
from ..agents.runner import run_agent, run_structured
from . import director, samecontent

PROMPT = """把下面要在家里音箱播报的话改成家常口语,并给每句定语气。
只许做这几种改动:删掉播音腔套话(提醒一下、请注意、温馨提示、请);书面词换成口语(携带→带、请勿→别、前往→去、您→你);\
句末加语气词(哦、啦、呀);加「一下」;「记得」只能加在句首或「要」后面。
⛔ 别的字一个都不许增、删、换、挪:时间、数字、人名、地点、活动、东西、否定词照原样。
语气只能是 warm(平常)、cheerful(开心)、curious(提问)、reminder(提醒)、notice(通知)、calm_poised(郑重平静)。
只回 JSON:{"sentences":[{"text":"一句话","mood":"warm"}]}
原话:"""


class Sentence(BaseModel):
    text: str
    mood: str = "warm"


class Draft(BaseModel):
    sentences: list[Sentence]


def cleaned(text: str) -> str:
    """What will actually be read aloud (control chars, made-up markers and native markers removed). Checks look only at this, so nothing hidden in markers slips through."""
    return director.strip_tags(director.clean_text(text, []))


def rewrite(text: str, *, timeout_s: float, run_fn=None, clock=time.monotonic) -> list[dict] | None:
    """-> [{"text", "mood"}] (text cleaned); the rewrite changed the content (still after one re-ask) or the model is unavailable -> None. timeout_s includes the re-ask."""
    original, deadline = cleaned(text), clock() + timeout_s

    def check(draft: Draft) -> str:
        return samecontent.difference(original, "，".join(cleaned(s.text) for s in draft.sentences))

    def run(task: AgentTask, **kw) -> AgentResult:
        left = deadline - clock()
        if left < 3:
            return AgentResult(ok=False, attempts=[Attempt("qwen", "timeout", "rewrite time limit used up")])
        return (run_fn or run_agent)(dataclasses.replace(task, timeout_sec=math.ceil(left)), **kw)

    # consults=0 + local tier only: someone is waiting to hear it, the rewrite is a nice-to-have; on failure read the original, not worth waiting for the cloud
    task = AgentTask(name="voice-rewrite", prompt=PROMPT + text, timeout_sec=int(timeout_s), priority="interactive",
                     consults=0, think="medium")
    res = run_structured(task, Draft, chain=("qwen",), check=check, run_fn=run)
    return [{"text": cleaned(s.text), "mood": s.mood} for s in res.value.sentences] if res.ok else None
