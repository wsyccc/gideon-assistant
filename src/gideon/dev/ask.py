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
- Rate limit / auth failure: the account layer shares the source of truth and cooldowns with tier 3 of
  `gideon.agents.runner` (`agents.claude.ClaudeBackend`: `account_order` / `Creds` / `Cooldowns`) and retries on
  another account; detection is shared with `relay.py` (`gideon.dev.quota.BANNER_RE` / `parse_banner_reset`).
  ask is a single synchronous Q&A, not a long watched session, so there is no idle-nudge loop; when no account
  works it returns to the caller, which decides whether to retry.
- The result (the expert's final answer verbatim) is written to `<state dir>/ask/<id>.md` and printed; `id` is random by default (injectable in tests).
- `ask(..., tools="Read,Grep,Glob")`: overrides the tool permissions in the expert's own
  `.claude/agents/<expert>.md`, making this session read-only (used by `gateway.say`, which has no
  request_id / idempotency protection).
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
from ..agents.claude import account_order, classify_failure
from ..agents.cooldown import AUTH_COOLDOWN_S, DEFAULT_LIMIT_S, Cooldowns
from ..agents.creds import Creds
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
#: than many short answers. "Does the match start at the very beginning" is robust; a loose length cap backs it up.
STANDALONE_BANNER_CHARS = 300


def _looks_like_bare_banner(text: str) -> bool:
    """The output *is* a rate-limit / auth banner (matches at the start), not a real answer mentioning similar words."""
    if len(text) > STANDALONE_BANNER_CHARS:
        return False
    for rx in (Q.BANNER_RE, Q.AUTH_RE):
        m = rx.search(text)
        if m and m.start() <= 1:
            return True
    return False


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


def _env_for(account: str, token: str) -> dict:
    cfg = agents_dir() / "claude-home" / HOME / account
    cfg.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = clean_env()
    env["CLAUDE_CONFIG_DIR"], env["CLAUDE_CODE_OAUTH_TOKEN"] = str(cfg), token
    return env


def _limit_until(out: str, now: float) -> float:
    reset = Q.parse_banner_reset(out[-TAIL:], now=datetime.fromtimestamp(now, timezone.utc))
    ts = reset.timestamp() if reset else 0.0
    return ts if ts > now else now + DEFAULT_LIMIT_S


def ask(expert: str, task: str, *, cwd: Path | None = None, run: Run = default_run, creds: Creds | None = None,
        cooldowns: Cooldowns | None = None, now: Callable[[], float] = time.time, claude_bin: str = "claude",
        timeout_sec: int = DEFAULT_TIMEOUT_SEC, max_attempts: int = MAX_ATTEMPTS,
        new_id: Callable[[], str] = lambda: uuid.uuid4().hex[:12], reg: C.Registry | None = None,
        tools: str = "", allowed_tools: str = "") -> AskResult:
    """Run `claude -p --agent <expert>` synchronously, switching accounts until success / none left; save + return.
    Non-empty `tools` (e.g. `"Read,Grep,Glob,Bash"`) restricts the session regardless of the expert's frontmatter;
    `allowed_tools` further limits `Bash` to command patterns (e.g. `"Bash(bin/gideon run:*)"`; otherwise `Bash` is
    denied wholesale by `--permission-mode dontAsk`, see `argv_for`). Callers without idempotency / request_id
    protection (`gateway.say`) should pass both: read files only, call registered capabilities only via `bin/gideon`."""
    ask_id = new_id()
    if not tools:      # writable session: append "recall first, write a card at the end" (read-only sessions cannot write cards)
        task += KR.task_suffix(expert)
    reg = reg or C.load(check_handlers=False)
    if expert not in known_experts(reg):
        return AskResult(False, expert, ask_id, detail=f"unregistered expert {expert!r} (no such id in config/experts.toml)")
    claude_exe = which(claude_bin, "CLAUDE_BIN")
    if not claude_exe:
        return AskResult(False, expert, ask_id, detail=f"executable not found: {claude_bin}")
    creds = creds or Creds(run=run, now=now)
    cool = cooldowns or Cooldowns(now=now)
    toks = creds.get().get("claude") or {}
    queue = account_order(toks)
    if not queue:
        return AskResult(False, expert, ask_id,
                         detail="no usable Claude setup-token in the source of truth" + (f" ({creds.note})" if creds.note else ""))
    notes, last_out, tries, refreshed = [], "", 0, False
    while queue and tries < max_attempts:
        acct = queue.pop(0)
        tok = toks.get(acct)
        if not tok:
            continue
        if cool.active("claude", acct, tok["fp"]):
            notes.append(f"{acct}: cooling down")
            continue
        tries += 1
        try:
            p = run(argv_for(claude_exe, expert, task, tools=tools, allowed_tools=allowed_tools),
                   capture_output=True, text=True,
                   env=_env_for(acct, tok["token"]), timeout=timeout_sec, cwd=str(cwd or C.REPO_ROOT),
                   stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            # a timeout means the process really ran (the expert may already be acting): outcome unknown. Never treat
            # it as a bad account and rerun the whole task elsewhere -- that could repeat side effects. Report it.
            detail = "; ".join(notes + [f"{acct}: timeout"]) + f" | account={acct} exceeded {timeout_sec}s, outcome unknown, no automatic retry"
            return AskResult(False, expert, ask_id, detail=detail)
        except Exception as e:  # noqa: BLE001 -- the child never started (executable vanished...), no side effects, safe to switch
            last_out = f"account={acct} {type(e).__name__}: {e}"
            notes.append(f"{acct}:{type(e).__name__}")
            continue
        stdout_s = (p.stdout or "").strip()
        out = stdout_s + (p.stderr or "")
        if p.returncode == 0 and stdout_s and not _looks_like_bare_banner(stdout_s):
            # a real answer: rc=0, non-empty, and not essentially a rate-limit/auth banner -- success regardless of
            # length (expert answers are not JSON like runner tasks; short answers are normal).
            path = _write_result(ask_id, expert, task, stdout_s)
            kp = "" if tools else KR.receipt_problem(stdout_s, expert, cwd or C.REPO_ROOT)
            return AskResult(True, expert, ask_id, text=stdout_s, detail=f"account={acct} attempt {tries}", path=path,
                             knowledge_problem=kp)
        kind = classify_failure(out)
        last_out = f"account={acct} " + out.strip()[-200:]
        if kind == "rate_limited":
            cool.set("claude", acct, _limit_until(out, now()), out.strip()[-160:], tok["fp"])
            notes.append(f"{acct}: rate limited")
            continue
        if kind == "auth":
            if not refreshed:
                refreshed = True
                toks = creds.get(force=True).get("claude") or {}
                new = toks.get(acct)
                if new and new["fp"] != tok["fp"]:
                    queue.insert(0, acct)
                    continue
            cool.set("claude", acct, now() + AUTH_COOLDOWN_S, "auth failed", tok["fp"])
            notes.append(f"{acct}: auth failed")
            continue
        notes.append(f"{acct}:{kind}")
        break                              # failure unrelated to the account (empty output / other): switching will not help
    detail = ("; ".join(notes) or "no usable account") + (f" | {last_out}" if last_out else "")
    return AskResult(False, expert, ask_id, detail=detail)


def _write_result(ask_id: str, expert: str, task: str, text: str) -> Path:
    path = ask_dir() / f"{ask_id}.md"
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    write_private(path, f"# ask {ask_id}\n\n- expert: {expert}\n- at: {at}\n\n## Task\n\n{task}\n\n## Answer\n\n{text}\n")
    return path
