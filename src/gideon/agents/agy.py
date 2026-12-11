# -*- coding: utf-8 -*-
"""agy (Antigravity CLI) tier: a backend for **read-only consults only**.

Used by the consult chain `consult.CONSULT_CHAIN = codex -> agy -> claude`; it is not in the main `runner.CHAIN` (joining the main chain / tools / images
is a later phase; do not slip it in here). Model tier `agy.default` (seed gemini-4-neon-high).

## Slot picking / rate limits / leg switching (design decision: agy is the primary engine and switches engine automatically on quota exhaustion)
- **Slot picking belongs to the pool**: every call first runs `model_accounts.pool.pick("agy")` (= `model-accounts agy pick`; host root injected via `poolhost`, so Gideon never sees
  HostRootUnset) -> login (`agy:google`) / Gemini key (`agy-api:gemini`; `ALLOW_PAID=False`: only soon-to-expire free credit surfaced by the pool,
  never pay-as-you-go) / `Wait`. Afterwards `pool.report` reports back (ok / limited / auth_failed).
- **Wait or quota hit (agyauto `FAIL_QUOTA` / `FAIL_TOOL_429`) -> this tier returns `rate_limited`**, and runner moves the same task to the next tier
  (consult / doctor chain Codex -> agy -> Claude; the Claude slot is skipped once retired, see `retire.py`). All hosts are logged in to **the same Google account with one quota**:
  after a quota hit never move to another host to burn the same quota (the old "switch account = switch host" behaviour is gone).
- **Fallback / restore ledger**: `Leg` -- `<state dir>/agents/agy-leg.json` (current state) + `agy-leg.jsonl` (one line per switch): quota hit -> `fallback`
  (with earliest recovery time), then the first successful agy run -> `restored`. No timer: every new task re-picks, and the pool reads `/usage` live and returns to agy once it is not full.
- When `/usage` cannot be read locally (not installed / read fails) the pool still "tries first": after one quota hit the local `Cooldowns` records `agy:google` (from "Resets in",
  else `DEFAULT_LIMIT_S`) as a backstop and no retries happen during the cooldown; when `/usage` is readable the pool wins.
- **Identity = the agy already logged in on that host** (the Google session lives there; never copy or read its credential files). Hosts `hosts()` (env `GIDEON_AGY_HOSTS`
  -> `DEFAULT_HOSTS`) are tried in turn: locally run directly, others via ssh (the `ssh` alias in `machines.toml`); the key slot only runs locally (the key never leaves this host).
  Not logged in (rc=1 "authentication required") -> cool that host for `AUTH_COOLDOWN_S` and try the next; unreachable (ssh rc=255) / not installed -> next host, no cooldown;
  other host-independent failures / timeouts -> do not burn another host on it.

## Read-only
`tools` must be `none` (consults; agy's built-in search_web goes online); tasks with images / file tools are unavailable. Each run uses a throwaway empty dir
(`--mode plan --sandbox`, dir removed afterwards; `--disable-slash-commands` was found to break `--mode plan`, so it is not passed),
and never `--dangerously-skip-permissions`. The prompt reaches the remote via stdin (never the ssh command line). Design doc: docs/design/agents-consult.md.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

from .base import AgentTask, Attempt, Run, agents_dir, clean_env, default_run, which, write_private
from .cooldown import AUTH_COOLDOWN_S, DEFAULT_LIMIT_S, Cooldowns

#: Hosts with agy installed and logged in, tried in this order (server and rusty logged in; friday not logged in).
#: All hosts share one Google account: switching hosts never yields more quota; it only guards against "not installed / not logged in / unreachable".
DEFAULT_HOSTS = ("server", "rusty", "friday")
#: Pool account ids for the two agy slots (`model_accounts.agypool`): login / Gemini API key
LOGIN_ACCOUNT = "agy:google"
#: Never pay as you go (no paid key); soon-to-expire free credit surfaced by the pool is exempt (`agypool.pick` exception clause)
ALLOW_PAID = False
#: Local backstop cooldown key (used when /usage is unreadable; `agy:google` in `Cooldowns`)
LOGIN_COOL = "google"
#: What pool slot picking may raise (missing host slot / state file read / usage error); caught = this slot cannot be judged
POOL_ERRORS = (OSError, RuntimeError, ValueError, LookupError, TypeError, ImportError, AttributeError)
#: Reason prefix for "not logged in" host cooldowns (the only way cooldown kind is judged; never re-run the auth regex on truncated error text)
AUTH_TAG = "auth:"
HOSTS_ENV = "GIDEON_AGY_HOSTS"
#: status values agy reports as failure in stdout (--output-format json)
ERROR_STATUSES = frozenset({"ERROR", "FAILED", "CANCELLED", "CANCELED", "TIMEOUT"})
QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|\bcode 429\b|\"error_code\"\s*:\s*429|quota (?:reached|exceeded)|rate.?limit",
                      re.I)
AUTH_RE = re.compile(r"authentication (?:required|failed)|run 'agy' to log in|unauthenticated|not logged in|\b401\b", re.I)
RESET_RE = re.compile(r"Resets in\s+(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", re.I)
SSH_UNREACHABLE_RC = 255
NOT_FOUND_RC = 127
#: Slack for ssh connect + starting agy remotely (seconds; agy's own --print-timeout covers the model part)
SSH_SLACK_S = 30
FLAGS = ("--output-format", "json", "--mode", "plan", "--sandbox")
MIN_HOST_S = 40                  # if this tier has less than this left, do not try the next host
#: Remote script: run in a throwaway empty dir, read the prompt from stdin, delete the dir, pass the exit code through. $HOME/.local/bin = agy's official install location.
#: Remote hosts only run the login slot: unset GEMINI_API_KEY first (even if that host's profile sets it, never let agy bill a pay-as-you-go key).
#: `env -u`: keeps it out of agy even if that shell marks it readonly.
REMOTE = ('d=$(mktemp -d) && cd "$d" && PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" '
          'env -u GEMINI_API_KEY agy -p "$(cat)" {flags}; rc=$?; cd / && rm -rf "$d"; exit $rc')


def hosts() -> list[str]:
    raw = os.environ.get(HOSTS_ENV, "")
    return [h.strip() for h in raw.split(",") if h.strip()] or list(DEFAULT_HOSTS)


def ssh_alias(host: str, root: Path | None = None) -> str:
    """Host id -> ssh alias (`config/machines.toml`); unreadable / unregistered -> unchanged (the id is usually the alias)."""
    from ..config import REPO_ROOT
    try:
        d = tomllib.loads(((root or REPO_ROOT) / "config" / "machines.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return host
    for m in d.get("machine") or []:
        if isinstance(m, dict) and m.get("id") == host and m.get("ssh"):
            return str(m["ssh"])
    return host


def _here() -> str:
    from ..hostid import HostUnknown, host_id
    try:
        return host_id()
    except HostUnknown:
        return ""


def reset_seconds(text: str) -> float:
    """"Resets in 65h1m37s" -> seconds; unparseable -> 0."""
    m = RESET_RE.search(text or "")
    if not m or not any(m.groups()):
        return 0.0
    h, mi, s = (int(x or 0) for x in m.groups())
    return float(h * 3600 + mi * 60 + s)


def parse(stdout: str, stderr: str, rc: int) -> tuple[str, str, str]:
    """Output of agy -p --output-format json -> (status, answer, reason). status in ok / rate_limited / auth / unreachable / failed.
    Rule: the last JSON object on stdout; rc=0, `status` not in ERROR_STATUSES and non-empty `response` = ok (the success status value of 1.5.18
    was never observed, so only "not a failure + has an answer" counts); everything else is classified by failure text."""
    obj: dict = {}
    for line in reversed((stdout or "").strip().splitlines()):
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            obj = d
            break
    status = str(obj.get("status") or "").upper()
    answer = str(obj.get("response") or "")
    if obj and rc == 0 and status not in ERROR_STATUSES and answer.strip():
        return "ok", answer, ""
    why = " ".join(x for x in (str(obj.get("error") or ""), stderr or "") if x).strip() or f"agy rc={rc}, no answer"
    if rc == SSH_UNREACHABLE_RC and not obj:
        return "unreachable", "", why
    if rc == NOT_FOUND_RC and not obj:                   # connected but agy is not installed there (command not found): next host, no cooldown
        return "unreachable", "", "agy not installed on that host: " + why
    kind = failure_kind(stdout, stderr, rc)
    if kind == "tool_429":                               # a third-party tool's HTTP 429 (not agy's own quota): give up this tier, do not record quota
        return "tool_429", "", why
    if kind == "quota" or QUOTA_RE.search(why):
        return "rate_limited", "", why
    if kind == "auth" or AUTH_RE.search(why):
        return "auth", "", why
    return "failed", "", why


def failure_kind(stdout: str, stderr: str, rc: int) -> str:
    """Pool agy failure classification (`model_accounts.agyauto.classify_result`, vocabulary `agy_quota_markers.json`) -> quota / tool_429 / auth / "".
    Pure function; anything the pool misses falls back to this module's QUOTA_RE / AUTH_RE (observed 1.5.18 wording)."""
    from model_accounts import agyauto as AA
    k = AA.classify_result(rc, stdout or "", stderr or "").failure_kind
    return {AA.FAIL_QUOTA: "quota", AA.FAIL_TOOL_429: "tool_429", AA.FAIL_AUTH: "auth"}.get(k, "")


def _fmt(ts: float | None) -> str:
    return time.strftime("%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "unknown"


def pool_pick(caller: str, *, record: bool = True):
    """Ask the pool to pick an agy slot -> (`Choice` / `Wait`, whether /usage is readable locally). Same as `model-accounts agy pick`; host slots injected by poolhost."""
    from . import poolhost as PH
    PH.ensure_installed()
    from model_accounts import agypool as AP
    from model_accounts import pool
    usage = AP.read_usage()
    return pool.pick("agy", caller=caller, allow_paid=ALLOW_PAID, usage=usage, record=record), bool(usage.get("ok"))


def pool_report(choice, outcome: str, text: str = "") -> None:
    """Report back to the pool after a run (`pool.report` -> `agypool.report`; the login slot is not tracked, the key slot by sha). Report failures do not affect this result."""
    from . import poolhost as PH
    PH.ensure_installed()
    from model_accounts import pool
    try:
        pool.report(choice, outcome, text=text[-500:])
    except (OSError, RuntimeError, ValueError, LookupError, TypeError):
        pass


class Leg:
    """Fallback / restore ledger for the agy leg: `agy-leg.json` = current state (agy / fallback), `agy-leg.jsonl` = one line per switch.
    A line is written only on state changes (another hit within the same fallback only updates the earliest recovery time)."""

    def __init__(self, base: Path | None = None, now=time.time):
        self._base, self.now = base, now

    @property
    def dir(self) -> Path:
        return self._base or agents_dir()

    def state(self) -> dict:
        try:
            d = json.loads((self.dir / "agy-leg.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"state": "agy"}
        return d if isinstance(d, dict) and d.get("state") in ("agy", "fallback") else {"state": "agy"}

    def _update(self, make) -> None:
        """Hold the file lock for the whole read-modify-write (concurrent tasks must not record the same switch twice); append the event before updating state (exit midway = one extra line next time, never a missing one).
        Ledger failures are swallowed (never drop an answer already obtained, or fail this tier because of bookkeeping)."""
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.dir / "agy-leg.lock", os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                row, event = make(self.state())
                if row is None:
                    return
                if event:
                    efd = os.open(self.dir / "agy-leg.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    with os.fdopen(efd, "a", encoding="utf-8") as f:
                        f.write(json.dumps(row, ensure_ascii=False) + "\n")
                write_private(self.dir / "agy-leg.json", json.dumps(row, ensure_ascii=False))
            finally:
                os.close(fd)
        except OSError:
            pass

    def fallback(self, why: str, until: float | None, task: str = "") -> None:
        def make(cur):
            row = {"state": "fallback", "at": self.now(), "until": until, "why": why[:300], "task": task[:80]}
            if cur.get("state") == "fallback":       # same fallback period: no new line, keep the earliest start and update the recovery time
                row["at"] = cur.get("at", row["at"])
            return row, cur.get("state") != "fallback"
        self._update(make)

    def restored(self, detail: str, task: str = "") -> None:
        def make(cur):
            if cur.get("state") != "fallback":
                return None, False
            return {"state": "agy", "at": self.now(), "since": cur.get("at"), "why": detail[:200], "task": task[:80]}, True
        self._update(make)


class AgyBackend:
    name = "agy"

    def __init__(self, run: Run = default_run, cooldowns: Cooldowns | None = None, now=time.time,
                 hosts_fn=hosts, here_fn=_here, alias_fn=ssh_alias, pick_fn=pool_pick, report_fn=pool_report,
                 leg: Leg | None = None):
        self.run_ = run
        self.cool = cooldowns or Cooldowns(now=now)
        self.now = now
        self._hosts, self._here, self._alias = hosts_fn, here_fn, alias_fn
        self._pick, self._report = pick_fn, report_fn
        self.leg = leg or Leg(now=now)

    @staticmethod
    def flags(task: AgentTask, model: str, effort: str, left: float | None = None) -> list[str]:
        """`left` = seconds remaining this time (all hosts share task.timeout_sec): agy's own --print-timeout minus the ssh slack."""
        secs = round(task.timeout_sec if left is None else left) - (SSH_SLACK_S if left is not None else 0)
        out = [*FLAGS, "--print-timeout", f"{max(10, secs)}s"]
        if model:
            out += ["--model", model]
        if effort:
            out += ["--effort", effort]
        return out

    def _once(self, host: str, task: AgentTask, flags: list[str], timeout: float,
              env_over: dict | None = None) -> tuple[str, str, str]:
        """Run once on one host -> (status, answer, reason); timeout = max wait for this host (including ssh).
        `env_over`: env the pool slot wants (empty value = key to remove; the login slot removes GEMINI_API_KEY; local only, remote hosts use their own login)."""
        timeout = max(1, int(timeout))
        if host == self._here():
            exe = which("agy", "GIDEON_AGY_BIN")
            if not exe:
                return "unreachable", "", "agy not installed on this host"
            env = clean_env()
            for k, v in (env_over or {}).items():
                if v:
                    env[k] = v
                else:
                    env.pop(k, None)
            base = agents_dir() / "agy-run"
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.TemporaryDirectory(prefix="agy-", dir=base) as wd:
                try:
                    p = self.run_([exe, "-p", task.prompt, *flags], capture_output=True, text=True, env=env,
                                  timeout=timeout, cwd=wd, stdin=subprocess.DEVNULL)
                except subprocess.TimeoutExpired:
                    return "timeout", "", f"exceeded {timeout}s"
            return parse(p.stdout or "", p.stderr or "", p.returncode)
        remote = REMOTE.format(flags=shlex.join(flags))
        try:
            p = self.run_(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", self._alias(host), remote],
                          input=task.prompt, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return "timeout", "", f"exceeded {timeout}s"
        return parse(p.stdout or "", p.stderr or "", p.returncode)

    def _limited(self, task: AgentTask, why: str, until: float | None) -> Attempt:
        """This agy slot cannot be used right now: record the fallback, return rate_limited so runner moves the same task to the next tier."""
        self.leg.fallback(why, until, task.name)
        return Attempt(self.name, "rate_limited", f"{why} (earliest recovery {_fmt(until)}) -> next tier")

    def run(self, task: AgentTask, *, cwd: Path | None = None, **_):
        if task.tools != "none" or task.images:
            return Attempt(self.name, "unavailable", "agy tier only takes read-only consults (tools=none, no images)")
        if not task.web:                                  # agy's built-in search_web cannot be disabled: consults that must stay offline never go to it
            return Attempt(self.name, "skipped", "this consult must stay offline, and agy's built-in search cannot be disabled")
        from .modeltiers import ModelTierError, resolve
        try:
            tier = resolve("agy", task.tier)
        except ModelTierError:
            try:
                tier = resolve("agy", "default")
            except ModelTierError as e:
                return Attempt(self.name, "unavailable", str(e))
        if int(task.timeout_sec) < MIN_HOST_S:            # not enough time for even one host: skip picking (reading /usage takes time too), hand to the next tier
            return Attempt(self.name, "unavailable", f"this tier has only {int(task.timeout_sec)}s, not enough to start agy")
        end = time.monotonic() + int(task.timeout_sec)           # all hosts share this tier's time limit, including picking / reading /usage
        try:
            picked, usage_ok = self._pick(f"gideon/agy/{task.name}")
        except POOL_ERRORS as e:                         # pool error = slot cannot be judged; never bypass the pool, hand to the next tier
            return Attempt(self.name, "unavailable", f"pool pick error: {type(e).__name__}: {str(e)[:160]}")
        if not hasattr(picked, "account"):               # Wait: login quota used up, key not allowed / unusable
            reasons = "; ".join(f"{k}:{v}" for k, v in (getattr(picked, "reasons", None) or {}).items())[:240]
            until = getattr(picked, "until", None)
            if usage_ok and until and until > self.now():   # also record the pool's recovery time as a local backstop, so the next task cannot slip through when /usage is unreadable
                self.cool.set("agy", LOGIN_COOL, until, f"pool: {reasons[:120]}")
            return self._limited(task, f"pool Wait: {reasons or 'agy unusable'}", until)
        login = picked.account == LOGIN_ACCOUNT
        if login and not usage_ok and (cd := self.cool.active("agy", LOGIN_COOL)):
            return self._limited(task, f"cannot read agy /usage locally; cooling down after the last quota hit ({str(cd.get('reason', ''))[:80]})",
                                 float(cd["until"]))
        env_over = picked.full_env()
        secrets = [v for v in (getattr(picked, "secret_env", None) or {}).values() if v]
        local_only = bool(secrets)                               # key slot: the key never leaves this host
        t_start = self.now()
        notes = []
        # key slot: run locally only (the key never leaves this host), ignore the host list and the "not logged in" cooldowns (the key does not need a login)
        for host in ([self._here()] if local_only else self._hosts()):
            cd = None if local_only else self.cool.active("agy", host)
            if cd and str(cd.get("reason") or "").startswith(AUTH_TAG):   # only "not logged in" cooldowns count; legacy per-host quota cooldowns are void
                notes.append(f"{host}: not logged in, cooling down")
                continue
            left = end - time.monotonic()
            if left < MIN_HOST_S:
                notes.append(f"{host}: only {max(0, int(left))}s left, not tried")
                continue
            status, text, why = self._once(host, task, self.flags(task, tier.model, tier.effort, left), left, env_over)
            for v in secrets:                                    # agy echoing the key -> must never reach Attempt.detail / the pool ledger
                why = why.replace(v, "***")
            short = " ".join(why.split())[-200:]
            if status == "ok":
                self._report(picked, "ok")
                if login:                                # login run succeeded: clear the stale backstop from before this task (check and delete under one lock; errors never drop the answer)
                    try:
                        self.cool.clear_if_older("agy", LOGIN_COOL, t_start)
                    except OSError:
                        pass
                self.leg.restored(f"{host} {picked.account}", task.name)
                return Attempt(self.name, "ok", f"host={host} account={picked.account}"
                               + (f" model={tier.model}" if tier.model else "")), text
            if status == "rate_limited":                 # one Google account, one quota: never burn it again on another host
                secs = reset_seconds(why)
                until = self.now() + secs if secs else None
                self._report(picked, "limited", why)
                if login:
                    self.cool.set("agy", LOGIN_COOL, self.now() + (secs or DEFAULT_LIMIT_S), short)
                return self._limited(task, f"{host} {picked.account}: quota hit", until)
            if status == "tool_429":
                return self._limited(task, f"{host}: tool 429 ({short[:80]})", None)
            if status == "auth":
                if not login:                            # key rejected: same on every host
                    self._report(picked, "auth_failed", why)
                    return Attempt(self.name, "auth", f"{picked.account} rejected: {short}")
                self.cool.set("agy", host, self.now() + AUTH_COOLDOWN_S, AUTH_TAG + short)
                notes.append(f"{host}: not logged in / auth failed")
                continue
            if status == "unreachable":
                notes.append(f"{host}: unreachable ({short[:80]})")
                continue
            return Attempt(self.name, "timeout" if status == "timeout" else "failed", f"host={host} {short}")
        return Attempt(self.name, "unavailable", "; ".join(notes) or "no usable agy host")

    def status(self) -> list[dict]:
        out = []
        for host in self._hosts():
            cd = self.cool.active("agy", host)
            out.append({"host": host, "via": "local" if host == self._here() else f"ssh {self._alias(host)}",
                        "state": (f"not logged in, cooling down until {time.strftime('%Y-%m-%d %H:%M', time.gmtime(cd['until']))} UTC"
                                  f" ({cd.get('reason', '')[:60]})" if cd else "available (no cooldown)")})
        return out

    def pool_view(self) -> dict:
        """Which agy slot the pool would hand out right now (read-only: zero-quota /usage read, no pick event recorded) + current fallback ledger state."""
        try:
            picked, usage_ok = self._pick("gideon/agy/status", record=False)
            view = dict(picked.public(), usage_readable=usage_ok)
            cd = self.cool.active("agy", LOGIN_COOL)
            if cd:                                       # at runtime an unreadable /usage falls back to this (the status page must not show only the pool slot)
                view["backstop"] = {"until": cd["until"], "reason": str(cd.get("reason") or "")[:120],
                                    "blocks_now": not usage_ok and getattr(picked, "account", "") == LOGIN_ACCOUNT}
        except POOL_ERRORS as e:
            view = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
        return {"pick": view, "leg": self.leg.state()}
