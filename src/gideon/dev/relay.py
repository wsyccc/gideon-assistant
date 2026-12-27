# -*- coding: utf-8 -*-
"""Rate-limit relay: watch one Claude Code session; when it hits a rate limit, sleep **once until the reset time**,
then `--resume` it automatically.

## Problem
Unattended dev sessions hit the 5-hour / weekly quota and then sit on a rate-limit message forever.
relay reads `resetsAt` from the transcript, sleeps until then (+buffer), and continues with
`claude -p --resume <session> <resume prompt>`.

## Design constraints
- **Zero requests while waiting**: the reset time comes from the transcript (`quota.session_state`); no probes,
  no blind retries.
- **Wall-clock sleep**: sleep at most 60 s per chunk, so a laptop waking from suspend does not oversleep.
- **One relay per session**: `relay.lock` is held with flock.
- **Yield to others**: if the session gets new records while waiting (someone resumed it by hand), skip this
  resume and go back to watching.
- **Always terminates**: the agent runs `gideon-dev relay done/block` to write a marker; repeated no-progress,
  auth failure, or the round limit also stop it. The reason goes to `events.jsonl`; never spin silently.
- **Clean child env**: strip `CLAUDECODE` / `CLAUDE_CODE_*` injected by the parent, keep only
  `CLAUDE_CONFIG_DIR`, or the child thinks it is a nested session.

## Engines
With `Relay.codex` (`codexdev.CodexSession`) it watches a Codex dev session: the session file is the rollout under
its CODEX_HOME, state comes from `codexdev.session_state` (same `quota.SessionState`), resume is
`codex exec resume <thread>` with the prompt on stdin; the account is `codexdev.CodexSessionAuth` (same interface
as Claude's `SessionAuth`; `after_run` deletes auth.json). Wait / backoff / account switch / end-marker logic is
shared. `before_run` is called before every round (dispatch uses it to renew Codex dev credentials).
See docs/design/codex-dev.md.
agy plugs into the same slot: `Relay.codex` gets an `agydev.AgySession` (`ENGINE = "agy"`), the session file is agy's
`conversations/<conversation>.db`, state comes from the round's `--output-format json` output, resume is `agy --conversation <id> … -p`; the account is
`agydev.AgySessionAuth` (an agy slot from the pool). `leg_switch_s` > 0 (dispatch's auto) = when a usage limit means waiting longer than this, **don't
sleep**: return a reason starting with `LEG` so dispatch switches to the next engine and continues the same backlog item (docs/design/agy-dev.md).
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from ..core.executor import DISPATCH_SESSION_ENV as DISPATCH_ENV
from .devmode import DEV_ENV            # dev-session marker: only for the dispatched session; children do not inherit it (extra_env re-adds it per session)
from ..agents import acctfault as AF
from . import quota as Q
from . import rebaserecovery as RR
from . import scratch as SC
from .relaystate import BLOCKED as BLOCKED, DONE as DONE, log_event as log_event, marker as marker
from .relaystate import now_utc as now_utc, session_dir as session_dir, state_root as state_root, write_marker as write_marker

BUFFER_SEC = 90                 # extra wait after the reset time (clock skew + server settling)
NO_RESET_WAIT_SEC = 1800       # first fallback wait when rate-limited but no reset time is readable
#: backoff ladder when the reset time has passed (or is unknown) but limits keep hitting: 5min→15→45→135→6h cap
ELAPSED_BACKOFF_SEC = (300, 900, 2700, 8100, 21600)
ACTIVE_NUDGE_FACTOR = 3           # ACTIVE (a tool may still be running) needs 3x the nudge idle threshold
ACTIVE_NUDGE_MIN_SEC = 3600       # and at least 1 hour
OWN_RUN_NUDGE_SEC = 120        # our own resume round ended normally without done/block -> nudge again after 2 minutes
TRANSIENT_WAIT_SEC = (120, 300, 900, 1800)
#: Cloudflare 403 block page: the egress IP is temporarily blocked; switching or cooling accounts is wrong. Back off
#: 5 / 15 min and resume once each; still blocked -> write blocked (reason carries `Q.CF_BLOCK_TAG`) and let dispatch
#: self-heal treat it as transient (persisting -> main session). Never push the owner.
CF_WAIT_SEC = (300, 900)
POLL_SEC = 30
MAX_SLEEP_CHUNK = 60
STALL_ROUNDS = 3
#: When FATAL meets an unreachable pool verdict, max consecutive re-judgements as transient (a long pool outage must not let a truly permanent error resume forever and burn quota): beyond it, park as FATAL
UNKNOWN_FATAL_MAX = 4
#: Session state unjudgeable (pool unreachable / bad reply / transcript can't be handed over) for this many ticks (POLL_SEC each) → write blocked for a human: 1 hour, no endless waiting
UNKNOWN_STATE_MAX = 120
#: agy sessions take a second lock keyed by the agy conversation id (dispatch / manual watch of one agy session are mutually exclusive)
AGY_CONV_LOCK = "agy-conv.lock"
ROUND_READ_LIMIT = 512_000
CODEX_FAILED_TOOL = re.compile(r"(?mi)^(?:Process exited with code|Exit code:)\s*[1-9]\d*\b|Gideon hook failed to load")
CODEX_OUTPUT = re.compile(r"(?mi)^(?:Output|Final output):[ \t]*$")
#: Fixed tag in the blocked reason when the account / engine is broken (auth failure, revoked, org restriction, no
#: account): blame the account, not the backlog item. dispatch reads `Relay.fault` (structured) to switch account /
#: engine and redispatch; never park, never push the owner once per item.
#: (Avoid words like "unavailable" here: self-heal's transient regex would match them.)
ACCOUNT_TAG = "account unusable"
ALREADY = "already running"
#: A usage limit needs too long a wait, hand to dispatch to switch engine (relay writes no end marker; dispatch recognizes this prefix)
LEG = "leg_switch"
#: Sessions started by dispatch (first run + resumes) carry this env var = session id: a `relay start` inside them is a
#: no-op (dispatch watches them itself); otherwise the session steals the relay lock and dispatch, unable to get it,
#: verifies early and misjudges "unverified". Source of truth is `core.executor.DISPATCH_SESSION_ENV` (shared with
#: `notify.owner_push`, so there is one literal, not two copies that drift); `DISPATCH_ENV` is the legacy public name.

DEFAULT_PROMPT = (
    "[gideon-dev relay auto-resume] The previous round stopped on a usage limit (or an interruption); quota is back. "
    "First quickly confirm where you are (git status, task list, last step done), then finish the unfinished work "
    "without repeating side effects that already happened. "
    "When everything is done, run: {done_cmd}\n"
    "If you hit a question only the user can decide and no reasonable default lets you continue, run: {block_cmd}"
)


def account_wait_reasons(auth) -> dict[str, str]:
    """The pool's per-account Wait reasons; only redacted text goes into logs."""
    from ..agents.high import scrub_for_cloud

    return {scrub_for_cloud(key): scrub_for_cloud(reason)
            for key, reason in (getattr(auth, "wait_reasons", None) or {}).items()}


def dispatch_owned(session_arg: str | None) -> str:
    """`relay start|run` inside a dispatch-started session (DISPATCH_ENV set, targeting this session) -> no-op notice; else ""."""
    dsid = os.environ.get(DISPATCH_ENV, "")
    if not dsid or (session_arg and session_arg != dsid):
        return ""
    return (f"This session ({dsid[:8]}) is watched by gideon-dev dispatch for rate limits and resumes; do not start "
            "relay (it would steal the watch lock). When finished, run relay done / block as the dispatch prompt says.")


def child_env() -> dict:
    # GIDEON_DEV_CRED (Codex dev credential) like DEV_ENV: only for the dispatched session, re-added per session via extra_env
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("CLAUDE_CODE_") or k in ("CLAUDECODE", "CLAUDE_PID", "AI_AGENT", "CLAUDE_EFFORT",
                                                         "PYTHONPATH", DISPATCH_ENV, DEV_ENV, "GIDEON_DEV_CRED"))}
    # PYTHONPATH: bin/gideon-dev points it at the **main checkout** src; the session lives in a dispatch worktree,
    # so inheriting it would make python in the session import main-checkout code instead of what it is editing.
    # bin/* entry points set their own.
    env.setdefault("USER", os.environ.get("LOGNAME", ""))   # without USER the keychain lookup fails -> Not logged in
    return SC.child_env(env)      # friday: TMPDIR / caches on the external disk (main disk holds software only); unchanged elsewhere


def last_activity(session_file: Path) -> float:
    """Newest mtime of the session file and its subdirectory (subagent transcripts): how long it has been idle."""
    latest = 0.0
    try:
        latest = session_file.stat().st_mtime
    except OSError:
        pass
    sub = session_file.with_suffix("")
    if sub.is_dir():
        for p in sub.rglob("*"):
            try:
                latest = max(latest, p.stat().st_mtime)
            except OSError:
                continue
    return latest


def _transcript_position(path: Path | None) -> tuple[int, int, int] | None:
    try:
        st = path.stat() if path else None
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size) if st else None


def _tool_progress(path: Path, before: tuple[int, int, int]) -> bool | None:
    """Only consider completed tools written after this round started. Unreadable data is unknown."""
    try:
        with path.open("rb") as f:
            st = os.fstat(f.fileno())
            if (st.st_dev, st.st_ino) != before[:2] or not 0 < st.st_size - before[2] <= ROUND_READ_LIMIT:
                return None
            f.seek(before[2])
            data = f.read(ROUND_READ_LIMIT + 1)
        if len(data) > ROUND_READ_LIMIT or not data.endswith(b"\n"):
            return None
        for raw in data.splitlines():
            rec = json.loads(raw)
            message = rec.get("message") or {}
            content = message.get("content")
            if rec.get("type") == "user" and not rec.get("isSidechain") and isinstance(content, list):
                if any(x.get("type") == "tool_result" and not x.get("is_error") for x in content if isinstance(x, dict)):
                    return True
            payload = rec.get("payload") or {}
            if rec.get("type") == "response_item" and payload.get("type") in ("function_call_output", "custom_tool_call_output"):
                output = payload.get("output")
                if isinstance(output, list):
                    output = "\n".join(str(item.get("text", "")) for item in output if isinstance(item, dict))
                if (isinstance(output, str) and not payload.get("is_error")
                        and not CODEX_FAILED_TOOL.search(CODEX_OUTPUT.split(output, maxsplit=1)[0])):
                    return True
    except (OSError, ValueError, AttributeError):
        return None
    return False


@dataclass
class Relay:
    session_id: str
    cwd: Path
    config_dir: Path
    prompt: str = ""
    permission_mode: str = "auto"
    nudge_idle_min: float = 0.0       # >0: nudge after the session idles (ended / stuck) this long; 0 = rate limits only
    max_rounds: int = 40
    notify: bool = False              # push a Bark notice on exit (real watches only; off in tests)
    run_timeout_sec: int = 6 * 3600
    claude_bin: str = "claude"
    agent: str = ""                   # non-empty = pass `--agent` on resume too (dispatch-started gideon-dev sessions)
    agents_json: str = ""             # non-empty = pass `--agents <json>` on first run / resume (external-repo sessions: experts are not in the repo's .claude/agents)
    model: str = ""                   # non-empty = pass `--model` on first run / resume (dispatch: tier claude.dev)
    effort: str = ""                  # non-empty = pass `--effort` on first run / resume (dispatch: claude.dev reasoning effort)
    extra_env: dict = field(default_factory=dict)   # extra env for resume children (dispatch: DISPATCH_ENV)
    kick: str = ""                    # non-empty = run() resumes one round right after taking the lock (dispatch repair round); reason goes to events
    #: managed accounts (agents.claude.SessionAuth, used by dispatch on the server): pick a non-cooling account before
    #: each resume (token via env); on a limit cool the current one and switch immediately if another is free, else
    #: sleep until the earliest thaw. None = the account logged in under config_dir (legacy behaviour)
    auth: object | None = None
    sleep: Callable[[float], None] = time.sleep       # injected in tests
    clock: Callable[[], datetime] = now_utc            # injected in tests
    wallclock: Callable[[], float] = time.time         # injected in tests (pairs with session file mtime)
    rounds: int = 0
    no_progress: int = 0
    no_tool_progress: int = 0
    rebase_streak: int = 0
    rebase_stalled: RR.Conflict | None = field(default=None, repr=False)
    _rebase_conflict: RR.Conflict | None = field(default=None, repr=False)
    limit_misses: int = 0
    pool_reported_uuid: str = ""     # session record whose limit was already reported to the pool (never re-report the same one)
    transient_n: int = 0
    unknown_fatal_n: int = 0
    unknown_state_n: int = 0
    cf_n: int = 0                     # consecutive Cloudflare block pages (reset when the state moves on)
    own_last_uuid: str = ""           # record the session stopped on after our own resume
    #: the last child is confirmed gone (killed by signal / -9 on run_timeout, rc<0): a trailing tool call cannot still
    #: be running, so ACTIVE uses the short ENDED threshold (otherwise a 6h-timeout kill wasted another hour)
    proc_gone: bool = False
    #: callback(rc, round) when a round is killed on run_timeout; dispatch records progress / unpushed commits and pushes Bark
    on_timeout: Callable[[int, int], None] | None = field(default=None, repr=False)
    #: non-None = Codex dev session (`codexdev.CodexSession`); None = Claude (legacy behaviour)
    codex: object | None = field(default=None, repr=False)
    #: called before each (resume) round; dispatch renews Codex dev credentials with it
    before_run: Callable[[], None] | None = field(default=None, repr=False)
    #: structured reason when this watch ended on a broken account / engine: {engine, account, kind(auth/limited/no_account/broken),
    #: detail}; dispatch uses it to switch account / engine, redispatch and trip the breaker -- not to treat the item as stuck (broken = the local binary crashed, SIGILL)
    fault: dict | None = None
    #: self-heal when the local codex binary crashes (SIGILL): roll back to a version that runs (`agents.codexbin.heal_quietly`; tests inject a fake)
    heal_binary: Callable[[], object] | None = field(default=None, repr=False)
    #: >0 = if a usage limit (or no pool slot) means waiting more than this many seconds, return `LEG…` so dispatch switches engine (set only under auto); 0 = sleep as before
    leg_switch_s: float = 0.0
    _session_file: Path | None = field(default=None, repr=False)

    @property
    def sdir(self) -> Path:
        return session_dir(self.session_id)

    @property
    def engine(self) -> str:
        """claude / codex / agy: non-Claude session objects self-report (`AgySession.ENGINE`); one that doesn't is a CodexSession."""
        return getattr(self.codex, "ENGINE", "codex") if self.codex is not None else "claude"

    def session_file(self) -> Path | None:
        if self._session_file is None or not self._session_file.exists():
            self._session_file = (self.codex.rollout() if self.codex is not None
                                  else Q.find_session_file(self.session_id, self.config_dir))
        return self._session_file

    def last_run_output(self) -> Path | None:
        """Output file of the latest round (first run-000 / resume run-NNN); Codex failure classification reads it."""
        return latest_run(self.sdir)

    def state_of(self, sf: Path) -> Q.SessionState:
        """Session state (same SessionState for both): Claude reads the JSONL transcript, Codex the rollout + latest output."""
        if self.codex is not None:
            return self.codex.state(sf, self.last_run_output())
        return Q.session_state(sf)

    def _no_account_note(self) -> str:
        self.fault = {"engine": self.engine, "account": "", "kind": "no_account", "detail": "no usable account"}
        if self.engine == "agy":
            return f"{ACCOUNT_TAG}: the pool has no usable agy slot and gave no recovery time (not logged in / pool error); needs a human"
        if self.codex is not None:
            return f"{ACCOUNT_TAG}: the pool gave no usable Codex account and no recovery time (pool unreachable / not logged in); needs a human"
        if getattr(self.auth, "pool_flow", False):
            return f"{ACCOUNT_TAG}: the pool gave no usable Claude account and no recovery time ({str(account_wait_reasons(self.auth))[:160]}); needs a human"
        return f"{ACCOUNT_TAG}: no usable Claude account in the source of truth (setup-token); needs a human"

    def binary_fault(self, rc: int | None) -> bool:
        """Did this Codex round exit because the local binary can't run on this CPU (SIGILL)? If so: roll back to a working version, record `fault`
        (kind=broken, no account: not the account's fault, no pool cooldown / account switch), return True; the caller has dispatch switch engine."""
        from ..agents import codexbin as CB
        if self.engine != "codex" or not CB.is_sigill(rc):      # an agy crash must not touch the local codex version
            return False
        fixed = (self.heal_binary or CB.heal_quietly)()
        how = fixed.line() if fixed is not None and hasattr(fixed, "line") else "self-heal did not run"
        log_event(self.sdir, "codex_binary_broken", rc=rc, heal=how[:300])
        self.fault = {"engine": self.engine, "account": "", "account_id": "", "kind": CB.BROKEN,
                      "detail": f"local codex binary crashed rc={rc} (Illegal instruction); {how}"[:300]}
        return True

    def _account_blocked(self, account: str, kind: str, detail: str, account_id: str = "") -> str:
        """Account / engine broken and no other account for this session: write blocked with `ACCOUNT_TAG` and record a structured `fault` (dispatch switches engine)."""
        self.fault = {"engine": self.engine, "account": account, "account_id": account_id or account, "kind": kind,
                      "detail": detail[-300:]}
        log_event(self.sdir, "account_fault", engine=self.engine, account=account, cause=kind)
        write_marker(self.session_id, BLOCKED, f"{ACCOUNT_TAG} ({self.engine}:{account or 'local account'}): {detail}")
        return "blocked: auth"

    def model_args(self) -> list[str]:
        """Shared by first run (dispatch._first_run) and resume: --model / --effort args; empty ones omitted."""
        return [*(["--model", self.model] if self.model else []), *(["--effort", self.effort] if self.effort else [])]

    def gideon_dev_cmd(self, verb: str) -> str:
        exe = Path(__file__).resolve().parents[3] / "bin" / "gideon-dev"
        arg = "--note '<one-line summary>'" if verb == "done" else "--reason '<what the user must decide>'"
        return f"{exe} relay {verb} --session {self.session_id} {arg}"

    def continue_prompt(self) -> str:
        tmpl = self.prompt or DEFAULT_PROMPT
        # replace, not format: custom prompts may contain braces (JSON etc.)
        return tmpl.replace("{done_cmd}", self.gideon_dev_cmd("done")).replace("{block_cmd}", self.gideon_dev_cmd("block"))

    # ---- waiting ----
    def sleep_until(self, target: datetime, baseline_uuid: str) -> str:
        """Sleep until target. Returns 'ok' / 'marker' / 'progress' (someone else resumed the session)."""
        while True:
            if marker(self.sdir):
                return "marker"
            sf = self.session_file()
            if sf is not None:
                now_st = self.state_of(sf)
                if now_st.state != Q.UNKNOWN and now_st.uuid != baseline_uuid:     # UNKNOWN = the pool can't judge; not progress
                    return "progress"
            remaining = (target - self.clock()).total_seconds()
            if remaining <= 0:
                return "ok"
            self.sleep(min(MAX_SLEEP_CHUNK, remaining))

    # ---- resuming ----
    def resume(self, reason: str) -> int:
        if marker(self.sdir):         # safety net: from any entry point, never resume once an end marker exists
            return 0
        self.rounds += 1
        if self.rounds > self.max_rounds:
            write_marker(self.session_id, BLOCKED, f"relay resume rounds exceeded the limit {self.max_rounds}")
            return -1
        if self.engine == "agy":          # recheck the gate before each resume: with --dangerously-skip-permissions, hooks removed / disabled between rounds = no gate
            from .agydev import hooks_problem
            if bad := hooks_problem(self.cwd):
                log_event(self.sdir, "agy_hooks_missing", detail=bad[:300])
                write_marker(self.session_id, BLOCKED, f"gate recheck before agy resume failed: {bad}")
                return -1
        if self.engine == "codex" and hasattr(self.codex, "trust_hooks"):
            # re-trust and read back before resuming: new hooks pulled by the main clone change the hash, rewrite it; failed readback = no gate (silently skipped)
            try:
                bad = self.codex.trust_hooks()
            except OSError as e:
                bad = f"writing the Codex session dir failed: {type(e).__name__}: {str(e)[:120]}"
            if bad:
                log_event(self.sdir, "codex_hooks_untrusted", detail=bad[:300])
                write_marker(self.session_id, BLOCKED, f"hook-trust recheck before codex resume failed: {bad}")
                return -1
        if self.codex is not None:
            cmd = self.codex.resume_argv(self.continue_prompt())
        else:
            cmd = [self.claude_bin, "-p", "--resume", self.session_id,
                   *(["--agent", self.agent] if self.agent else []),
                   *(["--agents", self.agents_json] if self.agents_json else []),
                   *self.model_args(),
                   "--permission-mode", self.permission_mode, "--output-format", "json",
                   self.continue_prompt()]
        log_event(self.sdir, "resume_start", round=self.rounds, reason=reason, engine=self.engine)
        # a restarted watch counts rounds from 0: don't overwrite old run-NNN (latest_run would still judge state by the higher-numbered old file)
        out_path = self.sdir / f"run-{max(self.rounds, run_number(latest_run(self.sdir)) + 1):03d}.json"
        env = child_env()
        env.update(self.extra_env)
        env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        if self.codex is not None:
            env = self.codex.env(env)
        if self.before_run is not None:   # Codex: renew the dev credential; if that fails the coordination gate would block every write, so skip the round
            try:
                ok = self.before_run()
            except (OSError, ValueError) as e:
                ok, why = False, str(e)[:200]
            else:
                why = "credential could not be renewed (missing / broken)"
            if ok is False:               # a lost credential is persistent: block now; never cool the newly picked account over an old limit / auth error
                log_event(self.sdir, "before_run_failed", error=why)
                write_marker(self.session_id, BLOCKED, f"dev credential renewal failed ({why}); a Codex session would be blocked by the coordination gate anyway")
                return -4
        if self.auth is not None:
            add = self.auth.pick()
            if add is None:               # _resume_and_check already waited for an account; none now = just cooled by someone else, skip this round
                log_event(self.sdir, "resume_no_account")
                return -3
            env = apply_env(env, add)
            log_event(self.sdir, "resume_account", account=self.auth.account)
        rc = None
        started = True
        try:
            if self.auth is not None and hasattr(self.auth, "materialize"):
                self.auth.materialize()   # Codex: write the account to CODEX_HOME/auth.json only right before spawning (deleted in finally)
            if self.codex is not None:
                rc = self.codex.run_round(cmd, self.continue_prompt(), env, self.cwd, out_path, self.run_timeout_sec)
                if rc == -2:
                    log_event(self.sdir, "resume_spawn_failed", error=f"cannot start {cmd[0]}")
            else:
                with out_path.open("w", encoding="utf-8") as out:
                    proc = run_claude(self.auth, cmd, cwd=str(self.cwd), env=env, stdin=subprocess.DEVNULL,
                                      stdout=out, stderr=subprocess.STDOUT, timeout=self.run_timeout_sec)
                rc = proc.returncode
        except subprocess.TimeoutExpired:
            rc = -9
        except OSError as e:
            log_event(self.sdir, "resume_spawn_failed", error=str(e))
            rc, started = -2, False
        finally:
            if self.auth is not None and hasattr(self.auth, "after_run"):
                self.auth.after_run()     # Codex: delete CODEX_HOME/auth.json after the run (no token left on disk overnight)
            if finish_round := getattr(self.auth, "finish_round", None):
                finish_round(out_path, rc, model=self.model, effort=self.effort, started=started,
                             complete=marker(self.sdir) is not None)
        log_event(self.sdir, "resume_end", round=self.rounds, rc=rc, output=str(out_path))
        self.proc_gone = rc < 0
        if rc == -9 and self.on_timeout is not None:
            try:
                self.on_timeout(rc, self.rounds)
            except (OSError, RuntimeError, ValueError) as e:     # logging / push failures never stop the resume
                log_event(self.sdir, "on_timeout_failed", error=str(e)[:200])
        return rc

    # ---- main loop ----
    def step(self) -> str | None:
        """One tick. None = keep looping; a string = exit reason."""
        mk = marker(self.sdir)
        if mk:
            return f"{mk[0]}: {mk[1]}"
        sf = self.session_file()
        if sf is None:
            self.sleep(POLL_SEC)
            return None
        st = self.state_of(sf)
        if st.state == Q.UNKNOWN:
            # the pool can't judge the session state (unreachable / bad reply): no local rules, don't treat as progress or stall and resume; re-judge next tick;
            # still unjudgeable after UNKNOWN_STATE_MAX ticks → blocked for a human (no endless waiting; log only the first and every 20th)
            self.unknown_state_n += 1
            if self.unknown_state_n == 1 or self.unknown_state_n % 20 == 0:
                log_event(self.sdir, "state_unknown", engine=self.engine, why=st.detail, n=self.unknown_state_n)
            if self.unknown_state_n >= UNKNOWN_STATE_MAX:
                note = f"could not judge the session state {self.unknown_state_n} times in a row ({st.detail[:120]}): pool connection error / bad reply / transcript too large to hand over; needs a human"
                write_marker(self.session_id, BLOCKED, note)
                return f"blocked: {note}"
            self.sleep(POLL_SEC)
            return None
        self.unknown_state_n = 0
        af = AF.account_fault(st.detail) if st.state == Q.FATAL else ""
        if af in AF.FAULTS:
            # a "permanent error" carrying account-level words (revoked / org restriction / 401 / out of credit): blame the account, switch as auth / limited
            st = replace(st, state=Q.AUTH if af == AF.AUTH else Q.LIMITED)
        elif af == AF.UNKNOWN and self.unknown_fatal_n < UNKNOWN_FATAL_MAX:
            # pool verdict unreachable: can't tell whether the account is broken; don't park as permanent, treat as transient and re-judge (no local word list);
            # still unjudged after UNKNOWN_FATAL_MAX times → long pool outage, keep FATAL (don't let a truly permanent error resume forever and burn quota)
            self.unknown_fatal_n += 1
            log_event(self.sdir, "account_fault_unknown", engine=self.engine, n=self.unknown_fatal_n, note="pool verdict unreachable, treating FATAL as transient for now")
            st = replace(st, state=Q.TRANSIENT)
        elif st.state == Q.FATAL and st.pool_unknown and af != AF.UNKNOWN:
            # codex / agy "pool unreachable" FATAL candidate, pool reachable this tick with no account fault: local FATAL_RE hit = really permanent, else transient
            self.unknown_fatal_n = 0
            if not st.fatal_hint:
                st = replace(st, state=Q.TRANSIENT)
        elif st.state != Q.FATAL:
            self.unknown_fatal_n = 0
        now = self.clock()
        if not (st.state == Q.TRANSIENT and st.cloudflare):
            self.cf_n = 0                 # session (even if advanced externally) is no longer on a Cloudflare block: reset the count

        if st.state == Q.LIMITED and st.limit_type == "agy-model" and hasattr(self.codex, "switch_model") \
                and self.codex.switch_model():
            # in agy only this model group (Claude / GPT) is used up while Gemini works: switch model and continue, no cooling the pool slot / leg switch
            log_event(self.sdir, "agy_model_switch", to=getattr(self.codex, "model", ""), detail=st.detail)
            return self._resume_and_check("agy_model_switch", st.uuid)

        if st.state == Q.LIMITED and getattr(self.auth, "pool_flow", False):
            self.transient_n = 0
            return self._limited_via_pool(st, now)

        if st.state == Q.LIMITED:
            self.transient_n = 0
            ahead = st.resets_at + timedelta(seconds=BUFFER_SEC) if st.resets_at else None
            if ahead is not None and ahead > now:
                target = ahead                      # reset time in the future: sleep once until then
            elif self.limit_misses == 0:
                # first time: reset passed -> resume now; no reset time -> fallback wait 30 min
                target = now if ahead is not None else now + timedelta(seconds=NO_RESET_WAIT_SEC)
            else:
                # hit again after resuming and reset not in the future -> back off, never hammer
                back = ELAPSED_BACKOFF_SEC[min(self.limit_misses - 1, len(ELAPSED_BACKOFF_SEC) - 1)]
                target = now + timedelta(seconds=back)
            switched = False
            if self.auth is not None:     # cool the limited account; if another frees up sooner, wake early and switch (a switch is not a repeat hit)
                self.auth.limited(target.timestamp(), f"{st.limit_type} {st.detail}"[:160])
                free = self.auth.next_free_at()
                if free is None and self.leg_switch_s > 0:      # auto: no slot and unknown when → dispatch switches leg (as on the first run)
                    return f"{LEG}: {self.engine} hit a usage limit and has no usable slot ({str(getattr(self.auth, 'wait_reason', ''))[:160]})"
                if free is None:
                    write_marker(self.session_id, BLOCKED, self._no_account_note())
                    return "blocked: no account"
                free_dt = datetime.fromtimestamp(free, timezone.utc)
                if free_dt < target:
                    target, switched = max(free_dt, now), True
            if self.leg_switch_s > 0 and (target - now).total_seconds() > self.leg_switch_s:
                log_event(self.sdir, "leg_switch", engine=self.engine, until=target.isoformat(timespec="minutes"),
                          limit_type=st.limit_type, detail=st.detail)
                return f"{LEG}: {self.engine} hit a usage limit, earliest recovery {target.isoformat(timespec='minutes')} ({st.detail[:120]})"
            if not switched:
                self.limit_misses += 1
            log_event(self.sdir, "limited_wait", until_local=target.astimezone().isoformat(timespec="minutes"),
                      limit_type=st.limit_type, from_banner=st.resets_at is None, detail=st.detail)
            how = self.sleep_until(target, st.uuid)
            if how != "ok":
                log_event(self.sdir, "wait_interrupted", by=how)
                return None
            return self._resume_and_check("rate_limit_reset", st.uuid)

        if st.state == Q.TRANSIENT and st.cloudflare:
            if self.cf_n >= len(CF_WAIT_SEC):
                # fixed wording only (never embed the block page: words like captcha would make self-heal think a human is needed)
                note = f"{Q.CF_BLOCK_TAG}: still blocked after {self.cf_n} backoff retries ({Q.CF_BLOCK_WHY})"
                write_marker(self.session_id, BLOCKED, note)
                return f"blocked: {note}"
            wait = CF_WAIT_SEC[self.cf_n]
            self.cf_n += 1
            log_event(self.sdir, "cloudflare_wait", seconds=wait, n=self.cf_n, detail=st.detail)
            if self.sleep_until(now + timedelta(seconds=wait), st.uuid) != "ok":
                self.cf_n -= 1            # did not actually resume (someone advanced the session): do not count it; re-judge next tick
                return None
            return self._resume_and_check("cloudflare_block", st.uuid)

        if st.state == Q.TRANSIENT:
            wait = TRANSIENT_WAIT_SEC[min(self.transient_n, len(TRANSIENT_WAIT_SEC) - 1)]
            self.transient_n += 1
            log_event(self.sdir, "transient_wait", seconds=wait, detail=st.detail)
            if self.sleep_until(now + timedelta(seconds=wait), st.uuid) != "ok":
                return None
            return self._resume_and_check("transient_error", st.uuid)

        bad_account = getattr(self.auth, "account", "") if self.auth is not None else ""
        bad_id = account_id(self.auth)
        if st.state == Q.AUTH and self.auth is not None and self.auth.account:
            bad = (self.auth.account, getattr(self.auth, "_fp", ""))
            self.auth.auth_failed()       # re-read the source of truth; cool this account if its token did not change
            # a different account, or the same account with a refreshed token (fingerprint changed), deserves one more resume (comparing names alone would kill refreshed accounts)
            if self.auth.pick() is not None and (self.auth.account, getattr(self.auth, "_fp", "")) != bad:
                log_event(self.sdir, "auth_switch", bad=bad, to=self.auth.account)
                return self._resume_and_check("auth_switch_account", st.uuid)
        if st.state == Q.AUTH:            # no other account: blame the account, not the item; dispatch switches engine / trips the breaker
            return self._account_blocked(bad_account, "auth", st.detail, bad_id)

        if st.state == Q.FATAL:
            write_marker(self.session_id, BLOCKED, f"permanent error (resuming would only make it worse); needs a human: {st.detail}")
            return "blocked: fatal api error"

        if st.state in (Q.ENDED, Q.ACTIVE) and self.nudge_idle_min > 0:
            idle = self.wallclock() - (self.codex.last_activity(sf) if hasattr(self.codex, "last_activity")
                                        else last_activity(sf))
            own = st.state == Q.ENDED and st.uuid and st.uuid == self.own_last_uuid
            if st.state == Q.ACTIVE and self.proc_gone and st.uuid and st.uuid == self.own_last_uuid:
                # process confirmed dead (rc<0): a trailing tool call cannot still be running -> treat as our own round ended
                threshold = OWN_RUN_NUDGE_SEC
            elif st.state == Q.ACTIVE:
                # last record is a tool call / result: the original process may still run a long tool. Nudging would put
                # two processes on one session, so ACTIVE must be idle much longer before it counts as stuck.
                threshold = max(self.nudge_idle_min * 60 * ACTIVE_NUDGE_FACTOR, ACTIVE_NUDGE_MIN_SEC)
            else:
                threshold = OWN_RUN_NUDGE_SEC if own else self.nudge_idle_min * 60
            if idle >= threshold:
                return self._resume_and_check(f"idle_{st.state}_{int(idle // 60)}min", st.uuid)
        self.sleep(POLL_SEC)
        return None

    def _limited_via_pool(self, st: Q.SessionState, now: datetime) -> str | None:
        """Usage limit hit with the account on the pool flow (`auth.pool_flow`): no local sleeping until the session's resetsAt, no local cooldown.
        Only report to the pool (with the structured reset time read from the session as evidence, if any); a new ticket = switch and resume at once; wait only
        for the time it gives when all are full; no account and no recovery time = dispatch switches engine / block."""
        resets = st.resets_at.timestamp() if st.resets_at else None
        if getattr(self.auth, "ticket", None) is None:
            self.auth.pick()           # watch restarted / no ticket in hand: nothing to report as limited, just ask the pool for one (resume, or it gives a recovery time)
        elif st.uuid and st.uuid == self.pool_reported_uuid:
            pass                       # this limit was reported and the pool's new ticket hasn't really run (resume failed): re-reporting would cool an unused account
        else:
            self.pool_reported_uuid = st.uuid
            self.auth.limited(resets, f"{st.limit_type} {st.detail}"[:160])
        free = self.auth.next_free_at()
        if free is None:
            if self.leg_switch_s > 0:                      # auto: no slot and unknown when → dispatch switches leg (as on the first run)
                return f"{LEG}: {self.engine} hit a usage limit and the pool has no usable account ({str(getattr(self.auth, 'wait_reason', '') or account_wait_reasons(self.auth))[:160]})"
            write_marker(self.session_id, BLOCKED, self._no_account_note())
            return "blocked: no account"
        free_dt = datetime.fromtimestamp(free, timezone.utc)
        if getattr(self.auth, "ticket", None) is not None or free_dt <= self.clock():   # the pool switched accounts (ticket in hand): resume without sleeping
            log_event(self.sdir, "pool_swap", engine=self.engine, account=getattr(self.auth, "account", ""),
                      limit_type=st.limit_type, detail=st.detail)
            self.limit_misses = 0
            return self._resume_and_check("pool_swap", st.uuid)
        target = free_dt + timedelta(seconds=BUFFER_SEC)   # pool says all full: wait for the recovery time it gives
        if self.leg_switch_s > 0 and (target - self.clock()).total_seconds() > self.leg_switch_s:
            log_event(self.sdir, "leg_switch", engine=self.engine, until=target.isoformat(timespec="minutes"),
                      limit_type=st.limit_type, detail=st.detail)
            return f"{LEG}: {self.engine} hit a usage limit, pool says earliest recovery {target.isoformat(timespec='minutes')} ({st.detail[:120]})"
        log_event(self.sdir, "limited_wait", until_local=target.astimezone().isoformat(timespec="minutes"),
                  limit_type=st.limit_type, from_banner=False, from_pool=True, detail=st.detail,
                  wait_reasons=account_wait_reasons(self.auth))
        if self.sleep_until(target, st.uuid) != "ok":
            log_event(self.sdir, "wait_interrupted", by="marker/progress")
            return None
        return self._resume_and_check("rate_limit_reset", st.uuid)

    def wait_for_account(self, baseline_uuid: str = "") -> str:
        """Managed accounts: none free -> sleep until the earliest thaw (zero requests, wall-clock chunks). Returns 'ok' /
        'marker' / 'progress' / 'no account' (the source of truth has none). No managed accounts -> 'ok'."""
        retry_contention = True
        while self.auth is not None and self.auth.pick() is None:
            free = self.auth.next_free_at()
            target = datetime.fromtimestamp(free, timezone.utc) if free is not None else None
            reasons = account_wait_reasons(self.auth)
            if retry_contention and any("刚被别的任务挑走" in reason for reason in reasons.values()):   # Chinese: matches the pool's reason text ("just picked by another task")
                retry_contention = False
                retry_at = self.clock() + timedelta(seconds=POLL_SEC)
                target = min(target, retry_at) if target is not None else retry_at
            if target is not None or reasons:
                log_event(self.sdir, "accounts_cooling",
                          until_local=target.astimezone().isoformat(timespec="minutes") if target else None,
                          wait_reasons=reasons)
            if target is None:
                return "no account"
            if self.leg_switch_s > 0 and (target - self.clock()).total_seconds() > self.leg_switch_s:
                log_event(self.sdir, "leg_switch", engine=self.engine, until=target.isoformat(timespec="minutes"),
                          detail=str(getattr(self.auth, "wait_reason", ""))[:200])
                return "leg"
            how = self.sleep_until(target, baseline_uuid) if baseline_uuid else self._sleep_plain(target)
            if how != "ok":
                return how
        return "ok"

    def _sleep_plain(self, target: datetime) -> str:
        while (left := (target - self.clock()).total_seconds()) > 0:
            self.sleep(min(MAX_SLEEP_CHUNK, left))
        return "ok"

    def _resume_and_check(self, reason: str, before_uuid: str) -> str | None:
        how = self.wait_for_account(before_uuid)
        if how == "no account" and self.leg_switch_s > 0:
            how = "leg"                     # auto: no slot = switch to the next engine, don't get stuck (same as dispatch's first-run LEG_RC)
        if how == "no account":
            write_marker(self.session_id, BLOCKED, self._no_account_note())
            return "blocked: no account"
        if how == "leg":
            return f"{LEG}: {self.engine} has no usable slot right now ({str(getattr(self.auth, 'wait_reason', ''))[:160]})"
        if how != "ok":
            log_event(self.sdir, "wait_interrupted", by=how)
            return None
        if mk := marker(self.sdir):   # marker landed after step() checked but before claude starts: do not send another nudge
            log_event(self.sdir, "resume_skipped_marker", marker=mk[0], reason=reason)
            return f"{mk[0]}: {mk[1]}"
        before_file = self.session_file()
        before_pos = _transcript_position(before_file) if self.extra_env.get(DISPATCH_ENV) else None
        rc = self.resume(reason)
        if rc == -1:
            return "blocked: max rounds"
        if rc == -4:
            return "blocked: dev cred"
        if self.binary_fault(rc):         # local codex crashed: switching accounts crashes too, dispatch switches engine (don't report to the pool)
            if mk := marker(self.sdir):   # end marker written before the crash: close by the marker, don't overwrite with blocked
                return f"{mk[0]}: {mk[1]}"
            return self._account_blocked("", self.fault["kind"], self.fault["detail"])
        if mk := marker(self.sdir):
            return f"{mk[0]}: {mk[1]}"
        if rc != -3 and (why := self.check_rebase_progress()):
            return why
        sf = self.session_file()
        after = self.state_of(sf) if sf else Q.SessionState(Q.EMPTY)
        if after.state == Q.UNKNOWN:      # pool can't judge this round: neither progress nor none, step() re-judges next tick
            log_event(self.sdir, "state_unknown", engine=self.engine, why=after.detail, after_resume=True)
            self.sleep(POLL_SEC)
            return None
        silent = (rc == 0 and after.state == Q.ENDED and sf is not None and sf == before_file
                  and before_pos is not None and _tool_progress(sf, before_pos) is False)
        self.no_tool_progress = self.no_tool_progress + 1 if silent else 0
        if self.no_tool_progress >= STALL_ROUNDS:
            write_marker(self.session_id, BLOCKED, f"{STALL_ROUNDS} consecutive resumes made no tool progress")
            return "blocked: no tool progress"
        if after.uuid == before_uuid or after.state == Q.EMPTY:
            self.no_progress += 1
            log_event(self.sdir, "no_progress", count=self.no_progress, rc=rc)
            if self.no_progress >= STALL_ROUNDS:
                af = AF.AUTH if after.state == Q.AUTH else AF.account_fault(after.detail) if after.state == Q.FATAL else ""
                if af in AF.FAULTS:                    # every switched resume hit an account fault before writing anything: report the last account, let dispatch switch engine
                    bad = getattr(self.auth, "account", "") if self.auth is not None else ""
                    bad_id = account_id(self.auth)
                    if self.auth is not None and bad:
                        if af == AF.AUTH:
                            self.auth.auth_failed()
                        else:
                            self.auth.limited(None if getattr(self.auth, "pool_flow", False)
                                              else (self.clock() + timedelta(seconds=NO_RESET_WAIT_SEC)).timestamp(),
                                              after.detail[-160:])
                    return self._account_blocked(bad, af, after.detail, bad_id)
                write_marker(self.session_id, BLOCKED, f"{self.no_progress} consecutive resumes made no progress (rc={rc})")
                return "blocked: no progress"
            self.sleep(POLL_SEC)
        else:
            self.no_progress = 0
            self.own_last_uuid = after.uuid
            if after.state != Q.TRANSIENT:
                self.transient_n = 0
            if not (after.state == Q.TRANSIENT and after.cloudflare):
                self.cf_n = 0
            if after.state != Q.LIMITED:
                self.limit_misses = 0
        return None

    def check_rebase_progress(self) -> str | None:
        if not self.extra_env.get(DEV_ENV):       # only standalone dispatch dev worktrees
            return None
        conflict = RR.inspect(self.cwd)
        if conflict != self._rebase_conflict:
            self._rebase_conflict = conflict
            self.rebase_streak = 0
        if conflict is None:
            return None
        self.rebase_streak += 1
        if self.rebase_streak < STALL_ROUNDS:
            return None
        note = f"{RR.BLOCK_NOTE}; no progress for {STALL_ROUNDS} rounds, handed to dispatch self-heal"
        write_marker(self.session_id, BLOCKED, note)
        self.rebase_stalled = conflict
        return f"{BLOCKED}: {note}"

    @contextmanager
    def guard(self):
        """Take the watch lock + register relay.pid / config.json (so `relay stop` / `status` see it) -> yield whether it was taken.
        Shared by run() and dispatch's first run (otherwise `relay stop` reports "not running" during the first run)."""
        self.sdir.mkdir(parents=True, exist_ok=True)
        lock = (self.sdir / "relay.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            yield False
            return
        conv = self._conv_lock()
        if conv is False:                 # the same agy conversation already has another watcher (dispatch keys by dispatch uuid, manual by agy id): yield
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
            yield False
            return
        try:
            lock.write(str(os.getpid()))
            lock.flush()
            (self.sdir / "relay.pid").write_text(str(os.getpid()))
            self._pgid = os.getpgid(0)
            (self.sdir / "config.json").write_text(json.dumps({
                "session_id": self.session_id, "cwd": str(self.cwd), "config_dir": str(self.config_dir),
                "permission_mode": self.permission_mode, "nudge_idle_min": self.nudge_idle_min, "agent": self.agent,
                "max_rounds": self.max_rounds, "pid": os.getpid(), "pgid": os.getpgid(0), "engine": self.engine,
                **({"codex_home": str(self.codex.home)} if self.engine == "codex" else {}),
                **({"agent_engine_session": getattr(self.codex, "conversation_id", "")} if self.engine == "agy" else {})},
                ensure_ascii=False, indent=1))
            yield True
        finally:
            (self.sdir / "relay.pid").unlink(missing_ok=True)
            if conv is not None:
                fcntl.flock(conv, fcntl.LOCK_UN)
                conv.close()
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()

    def conv_busy(self) -> bool:
        """The conversation-id lock of this agy session is held by another watcher (dispatch waits for it instead of spinning on the lock)."""
        if self.engine != "agy":
            return False
        from .agydev import CID_RE
        cid = str(getattr(self.codex, "conversation_id", "") or "")
        return bool(CID_RE.match(cid)) and lock_held(session_dir(cid), AGY_CONV_LOCK)

    def _conv_lock(self):
        """Second lock for agy sessions, keyed by agy conversation id (`<state>/relay/<id>/agy-conv.lock`). Dispatch's watch dir uses the dispatch uuid and
        manual `relay --engine agy` uses the agy id; locking only relay.lock would let both resume the same conversation.
        → the locked file / None (not agy, or the id isn't known yet) / False (held)."""
        if self.engine != "agy":
            return None
        from .agydev import CID_RE
        cid = str(getattr(self.codex, "conversation_id", "") or "")
        if not CID_RE.match(cid):
            return None
        d = session_dir(cid)
        d.mkdir(parents=True, exist_ok=True)
        fh = (d / AGY_CONV_LOCK).open("w")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            log_event(self.sdir, "agy_conv_locked", conversation=cid)
            return False
        return fh

    def run(self) -> str:
        with self.guard() as got:
            if not got:
                return ALREADY
            log_event(self.sdir, "relay_start", pid=os.getpid(), cwd=str(self.cwd))
            if self.kick:                 # resume inside the lock so no other watcher races on the session
                reason, self.kick = self.kick, ""
                sf = self.session_file()
                why = self._resume_and_check(reason, self.state_of(sf).uuid if sf else "")
                if why:
                    log_event(self.sdir, "relay_exit", reason=why)
                    return why
            while True:
                why = self.step()
                if why:
                    log_event(self.sdir, "relay_exit", reason=why)
                    self.notify_exit(why)
                    return why

    def notify_exit(self, why: str) -> None:
        """On exit (done / needs a human) push a quiet notice to the owner. Best effort; failures are only logged."""
        if not self.notify:
            return
        title = "Gideon dev: " + ("done" if why.startswith("done") else "needs your attention")
        err = push_passive(title, f"session {self.session_id[:8]}: {why}")
        if err:
            log_event(self.sdir, "notify_failed", error=err)
        else:
            log_event(self.sdir, "notified", title=title)


def run_number(p: Path | None) -> int:
    """run-NNN.json → NNN; None / unrecognized → -1."""
    try:
        return int(p.stem.split("-", 1)[1]) if p is not None else -1
    except (IndexError, ValueError):
        return -1


def latest_run(sdir: Path) -> Path | None:
    """Highest-numbered run-NNN.json in the session dir (numeric compare: max_rounds may exceed 999)."""
    best: tuple[int, Path] | None = None
    for p in sdir.glob("run-*.json"):
        try:
            n = int(p.stem.split("-", 1)[1])
        except (IndexError, ValueError):
            continue
        if best is None or n > best[0]:
            best = (n, p)
    return best[1] if best else None


def account_id(auth) -> str:
    """Account-pool id (`codex-api:codex_a` / `codex:codex_b`); falls back to the name. Paid keys and same-named subscriptions count separately."""
    if auth is None:
        return ""
    held = getattr(auth, "_choice", None) or getattr(auth, "_pick", None)      # agy's _choice, codex's _pick (both carry the pool's account id)
    return str(getattr(held, "account", "") or getattr(auth, "account", "") or "")


def push_passive(title: str, body: str, category: str = "dev.session") -> str:
    """Push a notice to the owner (dev tooling) via the executor's notify.owner_push (never notify.send directly).
    Best effort: success (or unknown) returns "", failure returns a summary. Level / route come from category in config/notify.toml."""
    try:
        from .. import notifyclient
        st = notifyclient.push(title, body[:900], category)
        return "" if st in ("succeeded", "unknown") else f"push failed: {st}"
    except Exception as e:  # noqa: BLE001
        return str(e)[:200]


def start_detached(argv: list[str], session_id: str) -> int:
    """Start `relay run` in the background, detached; on macOS wrap with caffeinate -i to prevent idle sleep."""
    sdir = session_dir(session_id)
    sdir.mkdir(parents=True, exist_ok=True)
    return spawn_detached(["relay", "run", *argv], sdir / "relay.log")


def run_claude(auth, cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    if run_cli := getattr(auth, "run_cli", None):
        return run_cli(subprocess.run, cmd, **kwargs)
    return subprocess.run(cmd, **kwargs)


def spawn_detached(cli_args: list[str], log_path: Path) -> int:
    """Start `gideon-dev <cli_args>` in the background (new process group, detached, output to log_path); caffeinate -i on macOS."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path.open("a")
    cmd = [sys.executable, "-m", "gideon.dev.cli", *cli_args]
    if sys.platform == "darwin" and os.path.exists("/usr/bin/caffeinate"):
        cmd = ["/usr/bin/caffeinate", "-i", *cmd]
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            start_new_session=True, env=env)
    return proc.pid


def lock_held(sdir: Path, name: str = "relay.lock") -> bool:
    p = sdir / name
    if not p.exists():
        return False
    with p.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


def stop(session_id: str) -> str:
    sdir = session_dir(session_id)
    if not lock_held(sdir):
        return "relay is not running"
    pid = int((sdir / "relay.pid").read_text().strip())
    cfg = json.loads((sdir / "config.json").read_text())
    pgid = cfg.get("pgid")
    import signal
    if pgid and pgid == pid or (pgid and pgid != os.getpgrp() and pgid == os.getpgid(pid)):
        if cfg.get("engine") in TREE_ENGINES:  # codex / agy tool children may be in other process groups: kill the process tree first
            from . import codexdev as CXD
            CXD.kill_tree(pid)
        try:
            os.killpg(pgid, signal.SIGTERM)   # started by background start: group = caffeinate + relay + claude children
        except ProcessLookupError:
            pass                              # the codex branch was already killed via the process tree
        _codex_cleanup(cfg)
        return f"stopped relay process group {pgid}"
    if cfg.get("engine") in TREE_ENGINES:      # foreground run (in-process watch by dispatch): stop codex / agy and descendants so they stop editing the worktree
        from . import codexdev as CXD
        CXD.kill_tree(pid)
        _codex_cleanup(cfg)
        return f"stopped relay pid={pid} and its {cfg.get('engine')} children"
    os.kill(pid, signal.SIGTERM)               # started by foreground run: stop only itself, not the caller's process group
    return f"stopped relay pid={pid}"


#: engines stopped by process tree (tool children may escape the process group)
TREE_ENGINES = ("codex", "agy")


def apply_env(env: dict, add: dict) -> dict:
    """Overlay the account's env on the child env: empty value = remove the key (agy login slots must drop GEMINI_API_KEY, not set it to "")."""
    out = dict(env)
    for k, v in (add or {}).items():
        if v:
            out[k] = v
        else:
            out.pop(k, None)
    return out


def _codex_cleanup(cfg: dict) -> None:
    """When stopping a Codex watch, delete CODEX_HOME/auth.json (on SIGTERM resume's finally may not run; it holds an access_token)."""
    home = cfg.get("codex_home")
    if cfg.get("engine") == "codex" and home:
        Path(home, "auth.json").unlink(missing_ok=True)


def status(session_id: str) -> dict:
    sdir = session_dir(session_id)
    out: dict = {"session_id": session_id, "state_dir": str(sdir)}
    pid_s = (sdir / "relay.pid").read_text().strip() if (sdir / "relay.pid").exists() else ""
    alive = lock_held(sdir)              # liveness via the lock: pids get reused, locks do not
    out["relay_pid"], out["relay_alive"] = pid_s or None, alive
    mk = marker(sdir)
    out["marker"] = {"kind": mk[0], "note": mk[1]} if mk else None
    ev = sdir / "events.jsonl"
    if ev.exists():
        lines = ev.read_text(encoding="utf-8").splitlines()
        out["last_events"] = [json.loads(x) for x in lines[-5:]]
    cfg = sdir / "config.json"
    if cfg.exists():
        c = json.loads(cfg.read_text())
        out["engine"] = c.get("engine") or "claude"
        if out["engine"] == "codex":
            from . import codexdev as CXD
            cs = CXD.CodexSession(home=Path(c.get("codex_home") or ""), worktree=Path(c["cwd"]), model="", sdir=sdir)
            sf = cs.rollout()
            st = cs.state(sf, latest_run(sdir)) if sf else None
        elif out["engine"] == "agy":
            from . import agydev as AD
            ag = AD.AgySession(worktree=Path(c["cwd"]), agent=str(c.get("agent") or ""), sdir=sdir)
            sf = ag.rollout()
            st = ag.state(sf, latest_run(sdir))
            out["agy_conversation"] = ag.conversation_id or None
        else:
            sf = Q.find_session_file(session_id, Path(c["config_dir"]))
            st = Q.session_state(sf) if sf else None
        if st is not None:
            out["session_state"] = {"state": st.state, "resets_at": st.resets_at.isoformat() if st.resets_at else None,
                                    "limit_type": st.limit_type, "detail": st.detail[:160]}
    return out
