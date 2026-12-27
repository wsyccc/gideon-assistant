# -*- coding: utf-8 -*-
"""The "structured result" use of the unified call (conclusion of evaluating whether Pydantic AI was worth using):

Only the structured-output validation is taken, placed under the runner; model calls still go only through `run_agent` (Qwen → Codex → agy → Claude), ⛔ agent frameworks / their model clients.

    res = run_structured(AgentTask(name="x", prompt=...), MyModel)       # MyModel is a pydantic BaseModel
    if res.ok: use(res.value)                                           # validated object
    else: fall_back(res.kind, res.errors)                               # explicit failure, ⛔ no partial data / defaults

Flow: caller gives a pydantic model (fields + types) → runner takes the last JSON object with the required keys → `model_validate` (optionally the caller's semantic `check`)
→ if rejected, "field: reason" goes back into the prompt and it **re-asks once** (`retries`, default 1) → still rejected: `ok=False, value=None`.
No JSON object (wrong reply format) counts as rejected and is re-asked too; whole chain unavailable / rate-limited / timed out = infrastructure failure, no re-ask (`kind="agent_failed"`).
Tasks with write / device tools are never re-asked (round one may have changed things; re-asking replays side effects). run_agent semantics unchanged: the first tier that returns JSON with the required keys ends the downgrade;
wrong types / values are corrected by re-asking (whole chain from the top), ⛔ no tier-by-tier downgrade on validation failure (for that, loop with `chain=(one tier,)` as deal extraction does).

This file doesn't import runner (runner re-exports these names at module top); `run_fn` defaults to `runner.run_agent` fetched at call time (injectable by tests / call sites).
Design: docs/design/structured-output.md.
"""
from __future__ import annotations

import dataclasses
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import AliasChoices, AliasPath, BaseModel, ValidationError

from .base import AgentResult, AgentTask, Attempt

#: max number of reasons written back into the prompt on failure (more drowns the point) / max chars of each bad value echoed
MAX_REASONS = 8
ECHO_CHARS = 40


@dataclass
class StructuredResult:
    """`value` only when `ok`; on failure `value` / `data` are None — ⛔ partial data or defaults."""
    ok: bool
    value: Any = None                 # validated pydantic object
    data: dict | None = None          # the raw JSON object that passed (not rewritten by pydantic; use it to keep it as is)
    backend: str = ""
    text: str = ""
    kind: str = ""                    # "" (success) / agent_failed (whole chain gave nothing, no re-ask) / invalid (still rejected after re-asks)
    errors: list[str] = field(default_factory=list)   # reasons of the last rejection (empty on success)
    rounds: list[list[str]] = field(default_factory=list)   # rejection reasons per round (successful round excluded; for call-site messages)
    asks: int = 0                     # run_agent rounds (1 = passed first time; failures count)
    seconds: float = 0.0
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def retries(self) -> int:
        return max(0, self.asks - 1)

    def summary(self) -> str:
        head = f"{self.backend or '-'} ask #{self.asks}" if self.ok else f"failed: {self.kind} ({'; '.join(self.errors)[:160]})"
        return head + (f";{' → '.join(f'{a.backend}:{a.status}' for a in self.attempts)}" if self.attempts else "")


def required_keys(model: type[BaseModel]) -> tuple[str, ...]:
    """JSON keys of the model's fields without default (alias first): the runner only accepts JSON objects containing them."""
    def key(n: str, f) -> str | None:
        va = f.validation_alias                      # AliasChoices / AliasPath: several valid spellings, can't force one as required (pydantic decides)
        if isinstance(va, (AliasChoices, AliasPath)):
            return None
        return va if isinstance(va, str) else (f.alias or n)
    return tuple(k for k in (key(n, f) for n, f in model.model_fields.items() if f.is_required()) if k)


def schema_of(model: type[BaseModel]) -> dict:
    return model.model_json_schema(by_alias=True)


# Chinese by design: rejection reasons and the re-ask text are fed back into Chinese model prompts (tests match on them)
def format_errors(e: ValidationError) -> list[str]:
    """"field path: reason (got: start of bad value)" for the model, ⛔ echoing long text (bad value cut at ECHO_CHARS)."""
    out = []
    for x in e.errors(include_url=False)[:MAX_REASONS]:
        loc = ".".join(str(p) for p in x.get("loc") or ()) or "(整个对象)"
        got = ""
        if x.get("type") != "missing" and "input" in x:
            s = json.dumps(x["input"], ensure_ascii=False, default=str).encode("utf-8", "ignore").decode()   # drop lone surrogates (else byte counting / logging raises UnicodeEncodeError)
            got = f"(收到:{s[:ECHO_CHARS]}{'…' if len(s) > ECHO_CHARS else ''})"
        out.append(f"{loc}:{x.get('msg', '')}{got}")
    return out


def reask_prompt(prompt: str, errors: list[str], model: type[BaseModel] | None = None) -> str:
    """Default re-ask: original prompt + last rejection reasons (+ wanted JSON schema); call sites with their own layout pass `reask=`."""
    shape = ""
    if model is not None:
        shape = f"\n要的 JSON 结构(JSON Schema):{json.dumps(schema_of(model), ensure_ascii=False, separators=(',', ':'))}"
    from .high import scrub_for_cloud       # reasons echo the model's bad values: redact before cloud tiers too (labelled passwords / codes etc.)
    why = scrub_for_cloud("\n".join(f"- {x}" for x in errors[:MAX_REASONS])).encode("utf-8", "ignore").decode()
    return f"{prompt}\n\n【上一次交回的没通过校验:\n{why}\n】照上面的原因改,只回一个 JSON 对象。{shape}"


def run_structured(task: AgentTask, model: type[BaseModel], *, backends: dict | None = None, chain: tuple[str, ...] | None = None,
                   retries: int = 1, check: Callable[[Any], str | None] | None = None,
                   reask: Callable[[str, str], str] | None = None, run_fn: Callable | None = None) -> StructuredResult:
    """See module docstring. `check(value)`: caller's semantic check (returns reasons, empty / None = pass), re-asked with reasons like pydantic errors;
    `reask(prompt, reasons_text)`: custom re-ask layout (default `reask_prompt`; empty return = can't ask again, fail); `run_fn`: default `runner.run_agent` (tests inject).
    `retries` = max extra asks after rejection (default 1; 0 = none); still rejected → `ok=False, kind="invalid"`."""
    if retries < 0:
        raise ValueError("retries must not be negative")
    if not task.read_only:        # write / device: round one may have changed things, re-asking replays side effects (⛔ safety.write-needs-readback)
        retries = 0
    if run_fn is None:
        from . import runner
        run_fn = runner.run_agent
    keys = tuple(dict.fromkeys((*task.required_keys, *required_keys(model))))
    if not keys:                  # all-default / multi-alias models: the runner can't tell which JSON object is the answer (would pick an inner one and pydantic "succeeds" with defaults), ⛔
        raise ValueError(f"{model.__name__} needs at least one single-name required field (or set required_keys on the task)")
    base = dataclasses.replace(task, expect="json", required_keys=keys,
                               json_schema=task.json_schema or schema_of(model))
    out = StructuredResult(ok=False)
    prompt, errors = task.prompt, []
    t0 = time.monotonic()
    for k in range(retries + 1):
        if k:
            prompt = (reask(task.prompt, "\n".join(errors)) if reask else reask_prompt(task.prompt, errors, model))
            if not prompt:                                    # custom re-ask says it can't ask again (e.g. prompt over a tier's limit): fail
                break
        kw: dict = {} if chain is None else {"chain": chain}
        if backends is not None:
            kw["backends"] = backends
        res: AgentResult = run_fn(dataclasses.replace(base, prompt=prompt), **kw)
        out.asks, out.attempts = k + 1, out.attempts + list(res.attempts)
        errors, value = _problems(res, model, keys, check)
        if not errors:
            out.ok, out.value, out.data, out.backend, out.text, out.kind, out.errors = True, value, res.data, res.backend, res.text, "", []
            break
        out.errors = errors
        out.rounds.append(errors)
        if not res.ok and not _format_miss(res):          # whole chain gave nothing (unavailable / limited / timeout / no account): re-asking won't help
            out.kind = "agent_failed"
            break
        out.kind = "invalid"
    out.seconds = round(time.monotonic() - t0, 1)
    return out


def _format_miss(res: AgentResult) -> bool:
    """Is this no-result because "some tier replied but without JSON containing the required keys" (invalid_output)? Yes → worth re-asking with reasons;
    all unavailable / limited / timeout / disabled = infrastructure failure."""
    return any(a.status == "invalid_output" for a in getattr(res, "attempts", None) or [])


def _problems(res: AgentResult, model: type[BaseModel], keys: tuple[str, ...], check) -> tuple[list[str], Any]:
    """→ (rejection reasons (empty = pass), validated object). Validated once: check sees the very object returned."""
    if not res.ok:
        if _format_miss(res):
            bad = next(a for a in res.attempts if a.status == "invalid_output")
            return [bad.detail or f"要一个 JSON 对象,键:{'、'.join(keys)}"], None
        return [res.summary() or "没有可用的模型档"], None
    try:
        value = model.model_validate(res.data)
    except ValidationError as e:
        return format_errors(e), None
    why = check(value) if check else None
    return ([str(why)] if why else []), (None if why else value)
