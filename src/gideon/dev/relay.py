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
"""
from __future__ import annotations

import fcntl
import json
import os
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
DONE, BLOCKED = "done", "blocked"
#: Fixed tag in the blocked reason when the account / engine is broken (auth failure, revoked, org restriction, no
#: account): blame the account, not the backlog item. dispatch reads `Relay.fault` (structured) to switch account /
#: engine and redispatch; never park, never push the owner once per item.
#: (Avoid words like "unavailable" here: self-heal's transient regex would match them.)
ACCOUNT_TAG = "account unusable"
ALREADY = "already running"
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


def state_root() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "relay"


def session_dir(session_id: str) -> Path:
    return state_root() / session_id


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def log_event(sdir: Path, kind: str, **fields) -> None:
    sdir.mkdir(parents=True, exist_ok=True)
    rec = {"at": now_utc().isoformat(timespec="seconds"), "event": kind, **fields}
    with (sdir / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{local}] {kind} {json.dumps(fields, ensure_ascii=False, default=str)}", flush=True)


def marker(sdir: Path) -> tuple[str, str] | None:
    for name in (DONE, BLOCKED):
        p = sdir / name
        if p.exists():
            try:
                return name, p.read_text(encoding="utf-8").strip()
            except OSError:
                return name, ""
    return None


def write_marker(session_id: str, kind: str, note: str = "") -> Path:
    sdir = session_dir(session_id)
    sdir.mkdir(parents=True, exist_ok=True)
    p = sdir / kind
    p.write_text(f"{now_utc().isoformat(timespec='seconds')} {note}".strip() + "\n", encoding="utf-8")
    log_event(sdir, f"marker_{kind}", note=note)
    return p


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
    return env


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
    limit_misses: int = 0
    transient_n: int = 0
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
    #: structured reason when this watch ended on a broken account / engine: {engine, account, kind(auth/limited/no_account),
    #: detail}; dispatch uses it to switch account / engine, redispatch and trip the breaker -- not to treat the item as stuck
    fault: dict | None = None
    _session_file: Path | None = field(default=None, repr=False)

    @property
    def sdir(self) -> Path:
        return session_dir(self.session_id)

    @property
    def engine(self) -> str:
        return "codex" if self.codex is not None else "claude"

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
        if self.codex is not None:
            return f"{ACCOUNT_TAG}: no usable Codex account in the source of truth (dev_harness_secret.codex_auth); needs a human"
        return f"{ACCOUNT_TAG}: no usable Claude account in the source of truth (setup-token); needs a human"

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
            if sf is not None and self.state_of(sf).uuid != baseline_uuid:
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
        if self.codex is not None:
            cmd = self.codex.resume_argv()
        else:
            cmd = [self.claude_bin, "-p", "--resume", self.session_id,
                   *(["--agent", self.agent] if self.agent else []),
                   *self.model_args(),
                   "--permission-mode", self.permission_mode, "--output-format", "json",
                   self.continue_prompt()]
        log_event(self.sdir, "resume_start", round=self.rounds, reason=reason, engine=self.engine)
        out_path = self.sdir / f"run-{self.rounds:03d}.json"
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
            env.update(add)
            log_event(self.sdir, "resume_account", account=self.auth.account)
        try:
            if self.auth is not None and hasattr(self.auth, "materialize"):
                self.auth.materialize()   # Codex: write the account to CODEX_HOME/auth.json only right before spawning (deleted in finally)
            if self.codex is not None:
                from . import codexdev as CXD
                rc = CXD.run_round(cmd, self.continue_prompt(), env, self.cwd, out_path, self.run_timeout_sec)
                if rc == -2:
                    log_event(self.sdir, "resume_spawn_failed", error=f"cannot start {cmd[0]}")
            else:
                with out_path.open("w", encoding="utf-8") as out:
                    proc = subprocess.run(cmd, cwd=str(self.cwd), env=env, stdin=subprocess.DEVNULL,
                                          stdout=out, stderr=subprocess.STDOUT, timeout=self.run_timeout_sec)
                rc = proc.returncode
        except subprocess.TimeoutExpired:
            rc = -9
        except OSError as e:
            log_event(self.sdir, "resume_spawn_failed", error=str(e))
            rc = -2
        finally:
            if self.auth is not None and hasattr(self.auth, "after_run"):
                self.auth.after_run()     # Codex: delete CODEX_HOME/auth.json after the run (no token left on disk overnight)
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
        if st.state == Q.FATAL and (af := AF.account_fault(st.detail)):
            # a "permanent error" carrying account-level words (revoked / org restriction / 401 / out of credit): blame the account, switch as auth / limited
            st = replace(st, state=Q.AUTH if af == AF.AUTH else Q.LIMITED)
        now = self.clock()
        if not (st.state == Q.TRANSIENT and Q.is_cloudflare(st.detail)):
            self.cf_n = 0                 # session (even if advanced externally) is no longer on a Cloudflare block: reset the count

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
                if free is None:
                    write_marker(self.session_id, BLOCKED, self._no_account_note())
                    return "blocked: no account"
                free_dt = datetime.fromtimestamp(free, timezone.utc)
                if free_dt < target:
                    target, switched = max(free_dt, now), True
            if not switched:
                self.limit_misses += 1
            log_event(self.sdir, "limited_wait", until_local=target.astimezone().isoformat(timespec="minutes"),
                      limit_type=st.limit_type, from_banner=st.resets_at is None, detail=st.detail)
            how = self.sleep_until(target, st.uuid)
            if how != "ok":
                log_event(self.sdir, "wait_interrupted", by=how)
                return None
            return self._resume_and_check("rate_limit_reset", st.uuid)

        if st.state == Q.TRANSIENT and Q.is_cloudflare(st.detail):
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
            idle = self.wallclock() - last_activity(sf)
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

    def wait_for_account(self, baseline_uuid: str = "") -> str:
        """Managed accounts: none free -> sleep until the earliest thaw (zero requests, wall-clock chunks). Returns 'ok' /
        'marker' / 'progress' / 'no account' (the source of truth has none). No managed accounts -> 'ok'."""
        while self.auth is not None and self.auth.pick() is None:
            free = self.auth.next_free_at()
            if free is None:
                return "no account"
            target = datetime.fromtimestamp(free, timezone.utc)
            log_event(self.sdir, "accounts_cooling", until_local=target.astimezone().isoformat(timespec="minutes"))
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
        if how == "no account":
            write_marker(self.session_id, BLOCKED, self._no_account_note())
            return "blocked: no account"
        if how != "ok":
            log_event(self.sdir, "wait_interrupted", by=how)
            return None
        if mk := marker(self.sdir):   # marker landed after step() checked but before claude starts: do not send another nudge
            log_event(self.sdir, "resume_skipped_marker", marker=mk[0], reason=reason)
            return f"{mk[0]}: {mk[1]}"
        rc = self.resume(reason)
        if rc == -1:
            return "blocked: max rounds"
        if rc == -4:
            return "blocked: dev cred"
        sf = self.session_file()
        after = self.state_of(sf) if sf else Q.SessionState(Q.EMPTY)
        if after.uuid == before_uuid or after.state == Q.EMPTY:
            self.no_progress += 1
            log_event(self.sdir, "no_progress", count=self.no_progress, rc=rc)
            if self.no_progress >= 3:
                af = AF.AUTH if after.state == Q.AUTH else AF.account_fault(after.detail) if after.state == Q.FATAL else ""
                if af:                    # every switched resume hit an account fault before writing anything: report the last account, let dispatch switch engine
                    bad = getattr(self.auth, "account", "") if self.auth is not None else ""
                    bad_id = account_id(self.auth)
                    if self.auth is not None and bad:
                        if af == AF.AUTH:
                            self.auth.auth_failed()
                        else:
                            self.auth.limited((self.clock() + timedelta(seconds=NO_RESET_WAIT_SEC)).timestamp(),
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
            if not (after.state == Q.TRANSIENT and Q.is_cloudflare(after.detail)):
                self.cf_n = 0
            if after.state != Q.LIMITED:
                self.limit_misses = 0
        return None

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
        try:
            lock.write(str(os.getpid()))
            lock.flush()
            (self.sdir / "relay.pid").write_text(str(os.getpid()))
            self._pgid = os.getpgid(0)
            (self.sdir / "config.json").write_text(json.dumps({
                "session_id": self.session_id, "cwd": str(self.cwd), "config_dir": str(self.config_dir),
                "permission_mode": self.permission_mode, "nudge_idle_min": self.nudge_idle_min, "agent": self.agent,
                "max_rounds": self.max_rounds, "pid": os.getpid(), "pgid": os.getpgid(0), "engine": self.engine,
                **({"codex_home": str(self.codex.home)} if self.codex is not None else {})}, ensure_ascii=False, indent=1))
            yield True
        finally:
            (self.sdir / "relay.pid").unlink(missing_ok=True)
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()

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
    return str(getattr(getattr(auth, "_choice", None), "account", "") or getattr(auth, "account", "") or "")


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
        if cfg.get("engine") == "codex":      # codex tool children may be in other process groups: kill the process tree first
            from . import codexdev as CXD
            CXD.kill_tree(pid)
        try:
            os.killpg(pgid, signal.SIGTERM)   # started by background start: group = caffeinate + relay + claude children
        except ProcessLookupError:
            pass                              # the codex branch was already killed via the process tree
        _codex_cleanup(cfg)
        return f"stopped relay process group {pgid}"
    if cfg.get("engine") == "codex":           # foreground run (in-process watch by dispatch): stop codex and descendants so they stop editing the worktree
        from . import codexdev as CXD
        CXD.kill_tree(pid)
        _codex_cleanup(cfg)
        return f"stopped relay pid={pid} and its codex children"
    os.kill(pid, signal.SIGTERM)               # started by foreground run: stop only itself, not the caller's process group
    return f"stopped relay pid={pid}"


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
        else:
            sf = Q.find_session_file(session_id, Path(c["config_dir"]))
            st = Q.session_state(sf) if sf else None
        if st is not None:
            out["session_state"] = {"state": st.state, "resets_at": st.resets_at.isoformat() if st.resets_at else None,
                                    "limit_type": st.limit_type, "detail": st.detail[:160]}
    return out
