# -*- coding: utf-8 -*-
"""`bin/gideon-dev ask <expert> --task-file F` -- the main session (or another expert session) asks a domain expert
to do something, instead of running write capabilities or SSHing to managed hosts itself. Design decision: the
owner talks to one session; the actual work is done by Gideon's domain experts. The domain coordination gate
(`domaingate.py`) points its block message at this command.

## How it runs

Synchronously starts `claude -p --agent <expert>` at the repo root (`C.REPO_ROOT`), with the expert md, knowledge
cards and feature cards -- the same technique `dispatch.py` uses for `gideon-dev` sessions. It starts an **expert
session**, not "use a model for one task", so it bypasses `gideon.agents.runner` and is listed in `ALLOW` of
`tests/test_agent_gate.py` together with `dispatch.py` / `relay.py`.

- `expert` must be an id registered in `config/experts.toml`; otherwise fail fast (no subprocess).
- Rate limit / auth failure: picking / switching / cooldown / disabling are all the pool flow's (same as `agents.claude.SessionAuth`, `AskAuth` only changes the config dir);
  ask only reports the outcome and the pool cools that account and returns a new ticket (⛔ no local cooldown / account order); detection is shared with `relay.py`
  (the pool's `classify_text`, via `quota.parse_banner_reset`). ask is a single synchronous Q&A, not a long watched
  session, so there is no idle-nudge loop; when switching fails it returns to the caller, which decides whether to retry.
- The result (the expert's final answer verbatim) is written to `<state dir>/ask/<id>.md` and printed; `id` is random by default (injectable in tests).
- `ask(..., tools="Read,Grep,Glob")`: overrides the tool permissions in the expert's own
  `.claude/agents/<expert>.md`, making this session read-only (used by `gateway.say`, which has no
  request_id / idempotency protection).

## Engines
`engine`: `claude` (Python default, old caller `gateway.say` unchanged) / `agy` / `auto` (CLI default, env `GIDEON_DEV_ENGINE`).
- agy: `agy --output-format json --agent <expert> --model <agy.dev> --dangerously-skip-permissions -p <task>`
  (same `agydev.AgySession` as dispatch); the pool's agy slot is picked / reported via `agydev.AgySessionAuth`.
- auto is split per `devengine.order_for(ops=True, now=now())` (the Claude-first window of `config/engine_prefs.toml`):
  before month end claude first (falls back to agy if it did no work and tools aren't restricted), after month end agy first again (falls back to claude only if it did no work);
  any other failure / timeout after real work ⛔ reruns on the other engine (side effects may exist). Non-empty `tools` (read-only / restricted) agy can't do → claude only.
- codex has no `--agent`; ask doesn't use it.
"""
from __future__ import annotations

import os
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .. import config as C
from ..agents.base import Run, agents_dir, clean_env, default_run, state_dir, which, write_private
from ..agents import poolclient as PC
from ..agents.claude import SessionAuth
from . import devengine as DE
from . import knowledgereceipt as KR
from . import quota as Q

TAIL = 2000
DEFAULT_TIMEOUT_SEC = 600
MAX_ATTEMPTS = 4
#: ask has its own Claude config dir (separate from runner tier 3 and dispatch's claude-home/<account>, so session state does not interfere)
HOME = "ask"
#: A real rate-limit / auth banner is the whole output: when `claude -p` hits one, the output **starts with it**.
#: A real expert answer that mentions similar wording (gideon-hosts / gideon-ha analyse SSH / auth logs for a
#: living) almost always has lead-in text first ("Analysis: in the sshd log ..."). Length alone (like
#: agents.claude.BANNER_MAX_CHARS) cannot separate them -- a banner with a timezone name reaches 70+ chars, longer
#: than many short answers. So judge "is the whole output the very banner line the pool recognizes" (the vocabulary
#: lives in the pool, which returns only the matched line, hence also "single line, no Chinese": the banner is English
#: from the CLI, a real expert answer is Chinese / multi-line), with a loose length cap as backup.
STANDALONE_BANNER_CHARS = 300


def _looks_like_bare_banner(text: str) -> bool:
    """The output *is* a rate-limit / auth banner (matches at the start), not a real answer mentioning similar words."""
    if len(text) > STANDALONE_BANNER_CHARS:
        return False
    one = text.strip()
    if not one or "\n" in one or any("\u3400" <= ch <= "\u9fff" for ch in one):
        # the banner is one English line printed by the CLI; multi-line / containing Chinese (our experts answer in Chinese) is a real answer, don't ask the pool (it returns whole matched lines, no position)
        return False
    v = PC.judge_text(one, "claude", "tail", org_as="limited")       # judged by the pool; unreachable = unknown → not a banner (treat as a real answer)
    return v.fault in ("limited", "auth") and any(h.strip()[:24] == one[:24] for h in v.lines)    # matched lines are redacted: compare the start only


class AskError(ValueError):
    pass


@dataclass
class AskResult:
    ok: bool
    expert: str
    ask_id: str
    text: str = ""
    detail: str = ""
    path: Path | None = None
    knowledge_problem: str = ""    # non-empty = the expert answered without a valid knowledge receipt (checked only for writable sessions)
    before_work: bool = False      # True = failed before doing real work (no account / limit / auth / not installed); auto may safely fall back

    @property
    def complete(self) -> bool:
        """Got an answer AND knowledge was recorded / declared none; the CLI derives its exit code from this."""
        return self.ok and not self.knowledge_problem


def ask_dir() -> Path:
    """Tasks / answers may contain household / host details (calendar, HA, network...) -- dir is 0700, like `agents_dir()`."""
    d = state_dir() / "ask"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def known_experts(reg: C.Registry | None = None) -> frozenset[str]:
    reg = reg or C.load(check_handlers=False)
    return frozenset(e.id for e in reg.experts)


def argv_for(claude_exe: str, expert: str, prompt: str, *, permission_mode: str = "auto",
             tools: str = "", allowed_tools: str = "") -> list[str]:
    # No ISOLATION: this is an expert **session** (like dispatch.py) and must load .claude/agents/<expert>.md and
    # the rules-gate hooks; tool permissions default to that expert definition's frontmatter.
    # A non-empty `tools` overrides the frontmatter (verified live: `--tools "Read,Grep,Glob"` with
    # `--agent gideon-hosts` really makes the session read-only). Callers without request_id / idempotency
    # protection (gateway.say) use it to pin the session read-only instead of trusting the expert.
    # `allowed_tools` is the Claude CLI pattern allowlist (e.g. `"Bash(bin/gideon run:*)"`): with `Bash` in
    # `tools` but no `allowed_tools`, `--permission-mode dontAsk` denies every Bash call (verified live); with a
    # matching pattern only that command is allowed -- the expert can call registered capabilities via
    # `bin/gideon run` (idempotent, read back) but cannot run arbitrary ssh / edit files.
    # Never put `--allowedTools` last, right before `prompt`: it is variadic (`<tools...>`) and the CLI swallows
    # the prompt as another tool name ("no prompt received", observed live). It must precede another `--flag`.
    # `--tools` only controls built-in tools and cannot disable MCP tools from account / project config (knowledge
    # card `claude-tools-empty-keeps-mcp`); since `say` relies on this as a read-only boundary, the override branch
    # also adds `--strict-mcp-config --mcp-config '{}'`. Do not also add `--setting-sources ""` (the heavier
    # isolation of runner's bare mode): verified live, it stops `--agent <expert>` from resolving at all.
    argv = [claude_exe, "-p", "--agent", expert]
    if tools:
        argv += ["--tools", tools, "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
        if allowed_tools:
            argv += ["--allowedTools", allowed_tools]
        argv += ["--permission-mode", "dontAsk", "--permission-prompts", "none"]
    else:
        argv += ["--permission-mode", permission_mode]
    argv.append(prompt)
    return argv


class AskAuth(SessionAuth):
    """Account for ask's expert session: the same pool flow as dispatch sessions (site `gideon/dispatch`, category claude), own config dir `claude-home/ask`."""
    HOME = HOME


def _env_for(account: str, env_add: dict) -> dict:
    """Child env: clean base + the pool's auth env (the token is only here) + ask's own config dir (separate from runner / dispatch)."""
    cfg = agents_dir() / "claude-home" / HOME / account
    cfg.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = clean_env()
    env["CLAUDE_CONFIG_DIR"] = str(cfg)
    env.update({k: v for k, v in env_add.items() if v})
    return env


#: engines ask knows (codex has no --agent)
ENGINES = (DE.AUTO, DE.AGY, DE.CLAUDE)


def ask(expert: str, task: str, *, cwd: Path | None = None, run: Run = default_run, flow: object | None = None,
        now: Callable[[], float] = time.time, claude_bin: str = "claude",
        timeout_sec: int = DEFAULT_TIMEOUT_SEC, max_attempts: int = MAX_ATTEMPTS,
        new_id: Callable[[], str] = lambda: uuid.uuid4().hex[:12], reg: C.Registry | None = None,
        tools: str = "", allowed_tools: str = "", engine: str = DE.CLAUDE, agy_bin: str = "agy",
        agy_auth: object | None = None, agy_tier: Callable[[], tuple[str, str]] | None = None,
        agy_fallback: str | None = None) -> AskResult:
    """Start the expert session per `engine` (module docstring, "Engines"): agy / claude / auto (split by the Claude-first window)."""
    engine = engine if engine in ENGINES else DE.AUTO
    ask_id = new_id()
    reg = reg or C.load(check_handlers=False)
    if expert not in known_experts(reg):
        return AskResult(False, expert, ask_id, detail=f"unregistered expert {expert!r} (no such id in config/experts.toml)")
    full = task if tools else task + KR.task_suffix(expert)   # writable session: append "recall first, write a card at the end" (read-only can't write cards)
    order = DE.order_for(ops=True, now=now()) if engine == DE.AUTO else ()   # read once; fall back only to what is in the order
    if order and order[0] == DE.CLAUDE:
        out = _ask_claude(expert, task, cwd=cwd, run=run, flow=flow, now=now, claude_bin=claude_bin,
                          timeout_sec=timeout_sec, max_attempts=max_attempts, ask_id=ask_id, reg=reg, tools=tools,
                          allowed_tools=allowed_tools, retry_after_spawn=bool(tools))
        if out.ok or tools or not out.before_work or DE.AGY not in order:
            return out
        res, why_not_agy = _ask_agy(expert, full, ask_id, cwd=cwd, run=run, agy_bin=agy_bin, auth=agy_auth,
                                    tier=agy_tier, timeout_sec=timeout_sec, tools=tools, fallback=agy_fallback)
        if res is not None:
            res.detail = f"claude not used ({out.detail[:200]}) → agy; " + res.detail
            return res
        return AskResult(False, expert, ask_id, detail=f"claude not used ({out.detail[:200]}); agy not used either ({why_not_agy[:200]})")
    why_not_agy = ""
    if engine == DE.AGY or (engine == DE.AUTO and not tools and DE.AGY in order):
        res, why_not_agy = _ask_agy(expert, full, ask_id, cwd=cwd, run=run, agy_bin=agy_bin, auth=agy_auth,
                                    tier=agy_tier, timeout_sec=timeout_sec, tools=tools, fallback=agy_fallback)
        if res is not None or engine == DE.AGY or DE.CLAUDE not in order:
            return res if res is not None else AskResult(False, expert, ask_id, detail=f"agy: {why_not_agy}")
    elif engine == DE.AUTO and tools:
        why_not_agy = "a restricted tool set (tools) was requested, agy can't do that"
    out = _ask_claude(expert, task, cwd=cwd, run=run, flow=flow, now=now, claude_bin=claude_bin,
                      timeout_sec=timeout_sec, max_attempts=max_attempts, ask_id=ask_id, reg=reg, tools=tools,
                      allowed_tools=allowed_tools)
    if why_not_agy:
        out.detail = f"agy not used ({why_not_agy[:200]}) → claude; " + out.detail
    return out


def _ask_agy(expert: str, task: str, ask_id: str, *, cwd: Path | None, run: Run, agy_bin: str, auth, tier,
             timeout_sec: int, tools: str, fallback: str | None = None) -> tuple[AskResult | None, str]:
    """→ (result, why agy wasn't used). Result None = agy failed before doing work (fallback allowed); else success or a failure after running (⛔ rerun)."""
    from . import agydev as AD
    from . import devcred as DC
    from .relay import apply_env
    if tools:
        return None, "a restricted tool set (tools) was requested, agy can't do that"
    exe = which(agy_bin, "GIDEON_AGY_BIN")
    if not exe:
        return None, f"{agy_bin} not found"
    if why := AD.hooks_problem(cwd or C.REPO_ROOT):
        return None, why
    auth = auth if auth is not None else AD.AgySessionAuth(task=f"ask/{expert}")
    add = auth.pick()
    if add is None:
        return None, f"the pool has no usable slot ({str(getattr(auth, 'wait_reason', ''))[:160]})"
    try:
        if tier is None:
            from .dispatch import agy_session_tier as tier
        model, effort = tier()
        if not model:                      # NAS unreadable and no local snapshot: ⛔ letting agy use its own default model
            return None, "can't read the model for agy dev sessions"
        if fallback is None:
            from ..agents.modeltiers import ModelTierError, resolve
            try:
                fallback = resolve("agy", "default").model
            except ModelTierError:
                fallback = ""
        sess = AD.AgySession(worktree=Path(cwd or C.REPO_ROOT), agent=expert, model=model, effort=effort, agy_bin=exe,
                             fallback_model=fallback)
        env = apply_env(sess.env(clean_env()), add)
        # ⛔ pass the outer dispatch's one-time dev credential into a consult session: the hook would take the same expert's ask for a dev session
        env.pop(DC.CRED_ENV, None)
        # default subprocess.run timeout kills only agy; tool subprocesses it started would keep writing / running ops → kill descendants too
        runner = AD.run_tree if run is default_run else run
        while True:
            t0 = time.time()
            if hasattr(auth, "note_started"):
                auth.note_started()               # record before the process starts: timeout / kill may still have spent quota, ⛔ returning it as unused at 0 cost
            try:
                p = runner(sess.first_argv(task), capture_output=True, text=True, env=env, timeout=timeout_sec,
                        cwd=str(cwd or C.REPO_ROOT), stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                return AskResult(False, expert, ask_id, detail=f"agy exceeded {timeout_sec}s, outcome unknown, no automatic retry"), ""
            except OSError as e:                   # didn't start: no side effects, fallback is fine
                return None, f"can't start agy: {type(e).__name__}"
            # "Resets in" counts from the moment of the error (from start time it would unfreeze early)
            st, answer = AD.outcome(p.stdout or "", p.stderr or "", p.returncode, started=time.time())
            worked = AD.did_work(p.stdout or "")
            # only this model group in agy (Claude / GPT) is used up and no work yet: ask again with gemini (agy.default), ⛔ cooling the pool slot
            if not (st.state == Q.LIMITED and st.limit_type == AD.MODEL_GROUP and not worked and sess.switch_model()):
                break
        acct = getattr(auth, "account", "")
        if st.state == Q.ENDED:
            auth.succeeded()
            answer = AD.scrub(answer)          # the key slot's key is in the tool env: even if the answer echoes it, ⛔ write / print it
            path = _write_result(ask_id, expert, task, answer)
            kp = KR.receipt_problem(answer, expert, cwd or C.REPO_ROOT)
            return AskResult(True, expert, ask_id, text=answer, detail=f"engine=agy account={acct}", path=path,
                             knowledge_problem=kp), ""
        if st.state == Q.LIMITED:
            until = st.resets_at.timestamp() if st.resets_at else None      # unreadable → report no time (the pool decides)
            # only agy's Claude/GPT group is used up (gemini may remain): ⛔ cooling the whole slot (without a readable /usage it would block gemini too)
            if not (st.limit_type == AD.MODEL_GROUP and sess.model != fallback):
                auth.limited(until, st.detail[-160:])
            if not worked:
                return None, f"agy hit its quota ({st.detail[-120:]})"
        elif st.state == Q.AUTH:
            auth.auth_failed()
            if not worked:
                return None, f"agy auth failed ({st.detail[-120:]})"
        # failed after doing work (called tools): rerunning elsewhere may repeat side effects → report failure, ⛔ fall back
        return AskResult(False, expert, ask_id, detail=f"engine=agy account={acct} {st.state}: {st.detail[-200:]}"), ""
    finally:
        if (release := getattr(auth, "release", None)) is not None:
            release()                       # close the pool ticket: if not succeeded (failure / fallback / exception) return it as unsuccessful, ⛔ keeping it in flight


def _ask_claude(expert: str, task: str, *, cwd: Path | None, run: Run, flow: object | None,
                now: Callable[[], float], claude_bin: str, timeout_sec: int, max_attempts: int, ask_id: str,
                reg: C.Registry, tools: str, allowed_tools: str, retry_after_spawn: bool = True) -> AskResult:
    """Run `claude -p --agent <expert>` synchronously, switching accounts until success / none left; save + return.
    Non-empty `tools` (e.g. `"Read,Grep,Glob,Bash"`) restricts the session regardless of the expert's frontmatter;
    `allowed_tools` further limits `Bash` to command patterns (e.g. `"Bash(bin/gideon run:*)"`; otherwise `Bash` is
    denied wholesale by `--permission-mode dontAsk`, see `argv_for`). Callers without idempotency / request_id
    protection (`gateway.say`) should pass both: read files only, call registered capabilities only via `bin/gideon`.
    Picking / switching / cooldown are the pool's (`AskAuth`): a limit / auth failure is only reported, the pool cools that account and returns a new ticket; no account = the pool's reason."""
    if not tools:      # writable session: append "recall first, write a card at the end" (read-only sessions cannot write cards)
        task += KR.task_suffix(expert)
    claude_exe = which(claude_bin, "CLAUDE_BIN")
    if not claude_exe:
        return AskResult(False, expert, ask_id, detail=f"executable not found: {claude_bin}", before_work=True)
    auth = AskAuth(now=now, category="claude", task_id=f"ask/{expert}", flow=flow, allow_paid=False)   # ask doesn't read cost, no paid key slot
    notes, last_out, tries, spawned = [], "", 0, False
    try:
        while tries < max_attempts:
            env_add = auth.pick()
            if env_add is None:
                why = "; ".join(f"{k}:{v}" for k, v in (auth.wait_reasons or {}).items())[:200]
                detail = ("; ".join(notes) or "the pool has no usable Claude account") + (f" ({why})" if why else "")
                return AskResult(False, expert, ask_id, detail=detail + (f" | {last_out}" if last_out else ""),
                                 before_work=not spawned)
            acct = auth.account
            tries += 1
            try:
                p = auth.run_cli(run, argv_for(claude_exe, expert, task, tools=tools, allowed_tools=allowed_tools),
                                 capture_output=True, text=True, env=_env_for(acct, env_add), timeout=timeout_sec,
                                 cwd=str(cwd or C.REPO_ROOT), stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                # a timeout means the process really ran (the expert may already be acting): outcome unknown. Never treat
                # it as a bad account and rerun the whole task elsewhere -- that could repeat side effects. Report it.
                auth.note_started()
                detail = "; ".join(notes + [f"{acct}: timeout"]) + f" | account={acct} exceeded {timeout_sec}s, outcome unknown, no automatic retry"
                return AskResult(False, expert, ask_id, detail=detail)
            except OSError as e:               # the child really didn't start (executable gone / permissions): no side effects, switching / falling back is safe
                last_out = f"account={acct} {type(e).__name__}: {e}"
                notes.append(f"{acct}:{type(e).__name__}")
                break
            except Exception as e:  # e.g. UnicodeDecodeError: the process ran and produced output, outcome unknown, ⛔ switching accounts or rerunning on agy
                auth.note_started()
                spawned = True
                last_out = f"account={acct} {type(e).__name__}: {e}"
                notes.append(f"{acct}:{type(e).__name__}")
                break
            spawned = True                                     # the process really ran: even a later limit / auth failure may follow tool calls, ⛔ rerun on another engine
            auth.note_started()
            stdout_s = (p.stdout or "").strip()
            out = stdout_s + (p.stderr or "")
            if p.returncode == 0 and stdout_s and not _looks_like_bare_banner(stdout_s):
                # a real answer: rc=0, non-empty, and not essentially a rate-limit/auth banner -- success regardless of
                # length (expert answers are not JSON like runner tasks; short answers are normal).
                auth.complete_ok()
                path = _write_result(ask_id, expert, task, stdout_s)
                kp = "" if tools else KR.receipt_problem(stdout_s, expert, cwd or C.REPO_ROOT)
                return AskResult(True, expert, ask_id, text=stdout_s, detail=f"account={acct} attempt {tries}", path=path,
                                 knowledge_problem=kp)
            verdict = PC.judge_text(out[-TAIL:], "claude", "tail", org_as="limited")
            last_out = f"account={acct} " + out.strip()[-200:]
            # writable session not allowed to resend after a spawn (auto's before-month-end path), or stdout already has non-banner text: report to the pool but ⛔ resend the whole write task
            may_have_acted = (not retry_after_spawn) or (not tools and bool(stdout_s) and not _looks_like_bare_banner(stdout_s))
            if verdict.fault == "limited":
                reset = verdict.resets_at or Q.parse_banner_reset(out[-TAIL:], now=datetime.fromtimestamp(now(), timezone.utc))
                until = reset.timestamp() if hasattr(reset, "timestamp") else reset
                auth.limited(until)
                notes.append(f"{acct}: rate limited")
                if may_have_acted:
                    break
                continue
            if verdict.fault == "auth":
                auth.auth_failed()
                notes.append(f"{acct}: auth failed")
                if may_have_acted:
                    break
                continue
            notes.append(f"{acct}:{'transient' if verdict.fault == 'transient' else verdict.fault or 'failed'}")
            break                              # failure unrelated to the account (empty output / other): switching will not help
    finally:
        auth.release()                          # close a ticket still in hand as failed; unsendable goes to the pending queue
    detail = ("; ".join(notes) or "no usable account") + (f" | {last_out}" if last_out else "")
    return AskResult(False, expert, ask_id, detail=detail, before_work=not spawned)


def _write_result(ask_id: str, expert: str, task: str, text: str) -> Path:
    path = ask_dir() / f"{ask_id}.md"
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    write_private(path, f"# ask {ask_id}\n\n- expert: {expert}\n- at: {at}\n\n## Task\n\n{task}\n\n## Answer\n\n{text}\n")
    return path
