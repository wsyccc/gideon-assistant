# -*- coding: utf-8 -*-
"""Gideon's single entry point for LLM / agent calls. Everything that uses a model or agent goes through here (machine gate: tests/test_agent_gate.py).

## Order (fixed in CHAIN; never pick a backend at the call site)
1. **qwen** -- local Qwen on Friday (OpenAI-compatible API, `~/.config/gideon/gateway.toml`); not deployed -> skipped with a reason.
   tools != none: `qwen_tools.run_tools` -> local_llm Pi loop (allowlist / sandbox / output caps enforced by the library; no successful tool call -> invalid_output, fall through).
2. **codex** -- `codex.CodexBackend`: throwaway CODEX_HOME + access_token from the NAS source of truth (never a refresh token); rotates accounts itself.
3. **claude** -- `claude.ClaudeBackend`: `claude -p` + setup-token from the NAS source of truth; switches accounts itself on rate limit / auth failure.

The account layer is Gideon's own (design decision: no dependency on dev-harness features): credentials are read-only from the single NAS source (`creds.py`),
cooldown state lives in Gideon's state dir (`cooldown.py`). Design doc: docs/design/agents.md.

## Consult when unsure
The tool-less Qwen tier gets a `consult` tool by default: when the local model meets unknown jargon, gets confused, cannot find something or is unsure, it consults
`consult.CONSULT_CHAIN` (Codex -> agy -> Claude, read-only web, scrubbed before sending) and the answer returns into its conversation; jargon is looked up first and learned terms are written back.
Too many consults in one task (`AgentTask.consults`, default consult.MAX_CONSULTS) -> this tier records `consult_limit` and the task moves up the chain. Rules live in consult.py.

If a tier is "unavailable / failed / rate limited / timed out / invalid output", fall to the next; every tier's result is recorded in `AgentResult.attempts`.
All fail -> `ok = False`, and the caller decides the fallback (e.g. a patrol still pushes, marked as not reviewed).

## Output contract
A task declares `expect`: `json` (the **last** parseable JSON object containing `required_keys` -> `AgentResult.data`),
`marker` (a line equal to `marker` in the output), `text` (non-empty).
## Tool permissions (`AgentTask.tools`, default none): none / read are read-only and cannot read outside cwd; write writes only inside cwd.
"""
from __future__ import annotations

import dataclasses
import tempfile
import time
from pathlib import Path

from .base import (AgentResult, AgentTask, Attempt, Run, agents_dir, clean_env, default_run,  # noqa: F401 -- re-exported
                   extract_json, judge, which)
from .claude import ClaudeBackend, classify_failure  # noqa: F401
from .codex import CodexBackend
from .cooldown import Cooldowns
from .creds import Creds, scrub
from ..gateway.llm import LLMRateLimited, LLMTruncated, LocalLLM
from ..gateway.thinking import BATCH as BATCH_EFFORT, WORK as THINK_EFFORT

CHAIN = ("qwen", "codex", "claude")
#: Strong-model review chain (code review / high-tier review): skips Qwen; models in base.REVIEW_*
REVIEW_CHAIN = ("codex", "claude")


class QwenBackend:
    name = "qwen"

    def __init__(self, llm=None):
        self._llm = llm

    def _client(self):
        if self._llm is not None:
            return self._llm, ""
        from ..gateway.llm import LLMConfig, LLMUnavailable
        try:
            return LocalLLM(LLMConfig.load()), ""
        except LLMUnavailable as e:
            return None, str(e)

    def run(self, task: AgentTask, cwd: Path | None = None, consult_backends: dict | None = None,
            **_) -> Attempt | tuple[Attempt, str]:
        llm, why = self._client()
        if llm is None:
            return Attempt(self.name, "unavailable", why or "Qwen not deployed yet (waiting on Friday)")
        if task.tools != "none":                          # local agent loop: tools enforced per tier on Gideon's side
            from .qwen_tools import run_tools
            return run_tools(llm, task, cwd or task.cwd or Path.cwd(), self.name)
        from .consult import can_consult
        if (task.consults is None or task.consults > 0) and can_consult(qwen_call_kw(task)["budget_s"]):
            return self._run_consult(llm, task, consult_backends)   # consult when unsure; no tool if the time limit cannot fit even one consult (interactive tier 90s)
        try:
            from ..gateway.capcatalog import inject      # capability catalog injection: every Qwen call via runner (sysbot / gapwatch / watch summaries ...) carries it
            msg = llm.chat(inject([{"role": "user", "content": user_content(task)}], tools=False), [], effort=think_for(task),
                           **qwen_call_kw(task))
        except LLMRateLimited as e:                       # shared service at max concurrency: drop to the next tier immediately
            return Attempt(self.name, "rate_limited", str(e)[:300])
        except Exception as e:  # noqa: BLE001
            return Attempt(self.name, "failed", f"{type(e).__name__}: {scrub(str(e))}"[:300])
        return Attempt(self.name, "ok"), str(msg.get("content") or "")

    def _run_consult(self, llm, task: AgentTask, backends: dict | None, clock=time.monotonic):
        """Tool-less task + consult tool: the local model calls consult -> the result of `consult.Session.handle` is fed back as the tool result until it answers.
        Total time for this tier = budget_s from qwen_call_kw (interactive capped at INTERACTIVE_BUDGET_S), each step gets only what is left; too many consults ->
        `consult_limit` (runner moves up the chain); out of rounds without an answer -> invalid_output. Design doc: docs/design/agents-consult.md."""
        from . import consult as CS
        kw = qwen_call_kw(task)
        t0 = clock()
        sess = CS.Session(task, deadline=t0 + kw["budget_s"], backends=backends, clock=clock)
        msgs = CS.messages(task, user_content(task), sess.max_consults)
        first = ""                                       # first draft before the unsure nudge: submitted if the follow-up does not finish
        steps, effort, nudged_at, last_grace = sess.max_steps, think_for(task), 0, False
        try:
            i = 0
            while i < steps:
                i += 1
                left = kw["budget_s"] - (clock() - t0)
                if left < 5:
                    return self._consult_end(first, "timeout", "tier time limit used up without an answer", sess)
                try:
                    msg = llm.chat(msgs, [CS.SPEC], effort=effort, **{**kw, "budget_s": left})
                except LLMTruncated:
                    if sess.retried or sess.used or first:
                        raise
                    # local model looping in its reasoning (guessing meanings) got truncated without consulting -> say "don't guess, consult", drop thinking to WORK and retry once
                    sess.retried, effort, steps = True, THINK_EFFORT, steps + 1
                    msgs = msgs + [{"role": "user", "content": CS.TRUNCATED_RETRY}]
                    continue
                content = str(msg.get("content") or "")
                calls = msg.get("tool_calls") or CS.text_calls(content, task)
                if not calls:
                    if first and not judge(task, content)[0]:      # the post-nudge answer is invalid: submit the first draft
                        return self._consult_end(first, "invalid_output", "post-nudge answer invalid", sess)
                    if first and not sess.informed_since(nudged_at):    # revised (cleared unsure) without learning anything new: submit the first draft
                        return self._consult_end(first, "no_new_info", "nothing learned from consults after the nudge", sess)
                    ask = "" if first else CS.unsure_nudge(task, content, sess)
                    if not ask:
                        return Attempt(self.name, "ok", sess.summary()), content
                    first, steps, nudged_at = content, steps + 1, len(sess.rows)   # nudge once: consult before writing anything into unsure
                    sess.nudged = True
                    msgs += [{"role": "assistant", "content": content}, {"role": "user", "content": ask}]
                    continue
                msgs.append({"role": "assistant", "content": content or None, "tool_calls": calls})
                for tc in calls:
                    msgs.append({"role": "tool", "tool_call_id": str((tc or {}).get("id") or ""), "content": sess.handle(tc)})
                if sess.over_limit:
                    return self._consult_end(first, "consult_limit", "", sess)
                if i >= steps and not last_grace:       # just consulted on the last step: give one more chance to answer, so the consult is not wasted
                    steps, last_grace = steps + 1, True
        except LLMRateLimited as e:
            return self._consult_end(first, "rate_limited", str(e)[:300], sess)
        except (RuntimeError, OSError, ValueError) as e:     # LLMUnavailable is a RuntimeError; unexpected errors go to run_agent's outer handler
            return self._consult_end(first, "failed", f"{type(e).__name__}: {scrub(str(e))}"[:300], sess)
        return self._consult_end(first, "invalid_output", "consult rounds used up without an answer", sess)

    def _consult_end(self, first: str, status: str, why: str, sess):
        """Consult loop did not end normally: a first draft from before the nudge exists -> submit it (never worse than not nudging); otherwise record this tier's failure as is."""
        note = ";".join(x for x in (why, sess.summary()) if x)
        if first and status != "consult_limit":      # over the consult cap: the task moves up as the rule says (never substitute the first draft)
            return Attempt(self.name, "ok", f"follow-up consult did not finish ({status}), submitted the first draft; {note}"[:600]), first
        return Attempt(self.name, status, note)


def user_content(task: AgentTask):
    """No images = plain text; with images = text part + one image_url part per image (local_llm data URL; unknown format / unreadable = raise = this tier failed)."""
    if not task.images:
        return task.prompt
    from local_llm.client.core import image_part, text_part
    return [text_part(task.prompt)] + [image_part(Path(p).read_bytes()) for p in task.images]


INTERACTIVE_BUDGET_S = 90        # max wait for interactive Qwen (the library retries within it); beyond that drop to the next tier


def qwen_call_kw(task: AgentTask, budget_s: float | None = None) -> dict:
    """priority / purpose / budget_s required on every Qwen call (local_llm has no defaults)."""
    import re
    purpose = ("agent." + re.sub(r"[^a-z0-9_.:-]+", "-", task.name.lower()).strip("-"))[:48].rstrip(".-:")
    cap = float(task.timeout_sec) if task.priority == "background" else min(float(task.timeout_sec), INTERACTIVE_BUDGET_S)
    return {"priority": task.priority, "purpose": purpose, "budget_s": max(5.0, min(budget_s, cap) if budget_s else cap)}


# THINK_EFFORT (imported from thinking.WORK at the top): agent tasks are mostly multi-step, so thinking is on; thinking.WORK is the single source for the level


def think_for(task: AgentTask) -> str:
    """Thinking level for the tool-less Qwen tier: use `think` if the caller gave one; otherwise background = `thinking.BATCH` (nobody waiting, accuracy first),
    everything else (someone waiting, interactive budget capped at INTERACTIVE_BUDGET_S) = THINK_EFFORT. The tool loop (qwen_tools) thinks every step and does not use this."""
    if task.think:
        return task.think
    return BATCH_EFFORT if task.priority == "background" else THINK_EFFORT


def default_backends(run: Run = default_run) -> dict:
    creds, cool = Creds(run=run), Cooldowns()
    from .agy import AgyBackend
    return {"qwen": QwenBackend(), "codex": CodexBackend(run, creds, cool), "agy": AgyBackend(run, cool),
            "claude": ClaudeBackend(run, creds, cool)}


def _work_dir(name: str) -> tempfile.TemporaryDirectory:
    """Default cwd: a temp empty dir under the state dir (not /tmp: codex's read-only tier denies the temp dir, so cwd cannot live under it)."""
    base = agents_dir() / "work"
    base.mkdir(parents=True, exist_ok=True)
    base.chmod(0o700)
    return tempfile.TemporaryDirectory(prefix=f"{name}-", dir=base)


def run_agent(task: AgentTask, backends: dict | None = None, chain: tuple[str, ...] = CHAIN) -> AgentResult:
    """Try each tier in CHAIN order and return the first valid output."""
    if task.tools == "search" and task.level == "high":   # the high path would turn tools into none and send to cloud review, bypassing search and cloud limits: reject
        return AgentResult(ok=False, attempts=[Attempt("high", "failed", "tools=search does not support level=high")])
    if task.level == "high":                          # level high: draft -> review -> revise; logic in high.py (which only calls the normal run_agent internally)
        from .high import run_high
        return run_high(task, backends).as_agent_result()
    from .high import scrub_credential_labels

    backends = backends or default_backends()
    res = AgentResult(ok=False)
    tmp = None
    cwd = task.cwd
    if cwd is None:
        tmp = _work_dir(task.name)
        cwd = Path(tmp.name)
    try:
        qwen_text = ""
        for name in chain:
            t0 = time.monotonic()
            try:
                outbound = (task if name == "qwen" else
                            dataclasses.replace(task, prompt=scrub_credential_labels(task.prompt)))
                if task.tools == "search" and name != "qwen":   # search tier only uses Qwen + local_llm web_search; cloud tiers never swap in their own search
                    out = Attempt(name, "skipped", "tools=search is Qwen-only (via local_llm web_search)")
                elif task.images and name != "qwen":        # images falling to a cloud tier: copied into a throwaway dir, deleted after use
                    out = _run_with_images(backends[name], outbound)
                elif name == "qwen":                        # the local tier consults the same set of cloud tiers
                    out = backends[name].run(task, cwd=cwd, consult_backends=backends)
                else:
                    out = backends[name].run(outbound, cwd=cwd)
            except Exception as e:  # noqa: BLE001 -- a bug / env error in one tier must not break the whole chain or the caller's fallback
                out = Attempt(name, "failed", f"{type(e).__name__}: {scrub(str(e))}"[:300])
            att, text = (out if isinstance(out, tuple) else (out, ""))
            if name == "qwen" and text:
                qwen_text = text
            att.seconds = round(time.monotonic() - t0, 1)
            if att.status == "ok":
                good, data, why = judge(task, text)
                if not good:
                    att.status, att.detail = "invalid_output", why
                else:
                    res.attempts.append(att)
                    res.ok, res.backend, res.text, res.data = True, name, text, data
                    _record_mistakebook(task, res, qwen_text)
                    return res
            res.attempts.append(att)
        _record_mistakebook(task, res, qwen_text)
        return res
    finally:
        if tmp is not None:
            tmp.cleanup()


def _record_mistakebook(task: AgentTask, res: AgentResult, qwen_text: str) -> None:
    """Side-channel mistakebook capture: redacted and persisted only when signal 1/5 fires or a positive sample is drawn; zero cost otherwise."""
    from . import mistakebook as MB
    if not MB.enabled() or task.name == "mistakebook-audit":
        return
    qwen_att = next((a for a in res.attempts if a.backend == "qwen"), None)
    if qwen_att is None:
        return
    msgs = [{"role": "user", "content": task.prompt}]
    meta = {"task": task.name, "priority": task.priority, "expect": task.expect,
            "tools": task.tools, "backend": res.backend, "attempts": res.summary()}
    if qwen_att.status != "ok":
        if task.priority == "background" and qwen_att.status in ("failed", "timeout", "invalid_output", "rate_limited", "consult_limit"):
            MB.safe_record(
                signal=MB.SIGNAL_BG_DEGRADED,
                source=f"runner:{task.name}",
                messages=msgs,
                qwen_output=qwen_text,
                final_answer=res.text if res.ok else "",
                reason=f"qwen {qwen_att.status}: {qwen_att.detail[:200]}",
                meta=meta,
            )
        elif res.ok and res.backend in ("codex", "claude") and qwen_att.status == "invalid_output":
            MB.safe_record(
                signal=MB.SIGNAL_EXIT_GATE,
                source=f"runner:{task.name}",
                messages=msgs,
                qwen_output=qwen_text,
                final_answer=res.text,
                reason=f"qwen invalid_output → {res.backend} ok: {qwen_att.detail[:200]}",
                meta=meta,
            )
    elif res.ok and res.backend == "qwen":
        MB.maybe_sample_positive(
            seed_key=f"runner:{task.name}:{task.prompt[:200]}:{res.text[:200]}",
            source=f"runner:{task.name}",
            messages=msgs,
            answer=res.text,
            meta=meta,
        )


def _run_with_images(backend, task: AgentTask):
    """Cloud tiers viewing images: images copied into a throwaway stage dir (also the cwd); codex uses `-i`, claude uses Read; the stage dir is deleted afterwards,
    so images never persist in a cloud session (codex --ephemeral, claude --no-session-persistence)."""
    import shutil
    stage = _work_dir(task.name + "-img")
    try:
        sd = Path(stage.name)
        paths = []
        for i, src in enumerate(task.images):
            dst = sd / f"img{i + 1}{Path(src).suffix.lower() or '.jpg'}"
            shutil.copyfile(src, dst)
            paths.append(str(dst))
        return backend.run(dataclasses.replace(task, images=tuple(paths), cwd=sd), cwd=sd)
    finally:
        stage.cleanup()


def status(backends: dict | None = None) -> dict:
    """Whether each tier / account is usable right now (no model calls, no token values; only the first 8 chars of fingerprints)."""
    from ..gateway.llm import CONFIG
    bs = backends or default_backends()
    # "可用" / "未部署" / "找不到 X" (usable / not deployed / X not found) stay Chinese: a data contract parsed by services/android_checkin (alex_agent.chain_usable).
    out: dict = {"chain": list(CHAIN), "qwen": "可用" if CONFIG.exists() else f"未部署(没有 {CONFIG})"}
    out["codex"] = {"bin": which("codex", "GIDEON_CODEX_BIN") or "找不到 codex", "accounts": bs["codex"].status()}
    out["claude"] = {"bin": which("claude", "CLAUDE_BIN") or "找不到 claude", "accounts": bs["claude"].status()}
    if "agy" in bs:                                   # read-only consult backend; slot picking / fallback ledger belong to the pool
        from .consult import CONSULT_CHAIN
        out["consult_chain"] = list(CONSULT_CHAIN)
        out["agy"] = {"hosts": bs["agy"].status(), **bs["agy"].pool_view()}
    creds = getattr(bs["claude"], "creds", None)
    if creds is not None:
        cache = creds.load() or {}
        out["credentials"] = {"source": "NAS dev_harness_secret (read-only)", "local_copy": str(creds.path),
                              "fetched_at": cache.get("fetched_at", 0), "note": creds.note}
    return out


def sync() -> dict:
    """Refetch the local copy from the source now -> account count and fingerprints per tier (no token values)."""
    c = Creds()
    data = c.get(force=True)
    return {"ok": not c.note, "note": c.note, "local_copy": str(c.path),
            "claude": {a: v["fp"][:8] for a, v in (data.get("claude") or {}).items()},
            "codex": {a: v["fp"][:8] for a, v in (data.get("codex") or {}).items()}}
