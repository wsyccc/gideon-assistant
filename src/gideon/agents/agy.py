# -*- coding: utf-8 -*-
"""agy (Antigravity CLI) tier: the Google slot in runner's main / review / consult chains.

Chains (defined only in `runner`): main `CHAIN = qwen → codex → agy → claude`, review `REVIEW_CHAIN = codex → agy → claude`,
consult `consult.CONSULT_CHAIN = codex → agy → claude`; inside the Claude-first window of `config/engine_prefs.toml` Claude goes before agy (`runner.active_chain`).
Model tier `agy.<tier>` (default / review = gemini-4-neon-high, dev = gemini-helium-medium; a tier that cannot be read falls back to `agy.default`).

## Slot picking / rate limits / leg switching (agy is the primary engine and switches engine automatically on quota exhaustion)
- **Tickets / quota hits / slot swaps all go through the pool flow** (`poolagy.AgyTicket`: `flow_start` takes a ticket → run → `flow_report limited / auth_failed / ok`): the pool picks
  login (`agy:google`) / Gemini key (`agy-api:gemini`; never pay as you go, only soon-to-expire free credit the pool marks `promoted`) and reads `/usage` itself (Gideon never reads it locally);
  on a quota hit the pool cools that slot and either swaps slots and returns a new ticket (run once more) or returns wait. No local cooldown records (`cooldown.py` is gone), no `import model_accounts`.
- **Wait, or a quota hit with no other slot in the pool (`FAIL_QUOTA` / `FAIL_TOOL_429`) → this tier returns `rate_limited`**, and runner moves the same task to the next tier
  (consult / doctor chain Codex → agy → Claude; once the pool retires Claude that slot is skipped, see `runner.active_chain`). All hosts are logged in to **the same Google account with one quota**:
  after a quota hit never move to another host to burn the same quota (the old "switch account = switch host" behaviour is gone). Pool unreachable = `unavailable` (never run around the pool).
- **Fallback / restore ledger**: `Leg` — `<state dir>/agents/agy-leg.json` (current state) + `agy-leg.jsonl` (one line per switch): quota hit → `fallback`
  (with earliest recovery time), then the first successful agy run → `restored`. No timer: every new task asks the pool for a ticket again.
- **Identity = the agy already logged in on that host** (the Google session lives there; never copy or read its credential files). Hosts `hosts()` (env `GIDEON_AGY_HOSTS`
  → `DEFAULT_HOSTS`) are tried in turn: locally run directly, others via ssh (the `ssh` alias in `machines.toml`); the key slot only runs locally (the key never leaves this host).
  Not logged in (rc=1 "authentication required") → this process skips that host for `AUTH_BAD_S` and tries the next (kept in memory, never on disk); unreachable (ssh rc=255) / not installed → next host, not recorded;
  other host-independent failures / timeouts → do not burn another host on it.

## Tool tiers (permissions come from the per-session `--settings`, never written to disk, never left to the prompt)
Every run passes `--settings`: `toolPermission=request-review` (unattended = any tool not allowed is refused), `trustedWorkspaces=[]`
(overrides that machine's global "trust the whole home dir / always-proceed" settings), then allows only what the tier needs (`settings_for`; observed with 1.5.31:
a read that was not allowed → the whole turn is denied_actions with an empty answer; a deny rule beats allow and only returns an error to the model):
- `none`: run in a throwaway empty dir, allow nothing (read / write / command explicitly denied), `--mode plan --sandbox`; only this tier can go to other hosts over ssh
  (prompt via stdin, never the command line).
- `read`: cwd = task dir, allow only `read_file(<cwd>/**)`, `command(*)` / `write_file(*)` explicitly denied, `--mode plan --sandbox`.
  An explicit deny only returns an error to the model and it carries on; merely "not allowed" gets the whole turn refused (observed: the repo's AGENTS.md makes it want to run `bin/gideon-dev`).
  agy has no grep / list-directory tool, the model can only read by path — the dev-review diff contains paths, which is enough.
- `inspect`: like read, plus reads under `add_dirs`; each of `deny_paths` is denied (directories including what is below).
- `write`: allow reads and writes inside cwd + `command(*)`, `--sandbox` (commands can only write the workspace, no network), not in plan mode.
- `device`: same level as Claude dontAsk / Codex danger-full-access: `--dangerously-skip-permissions` + one `--add-dir` per `add_dirs` entry,
  `--settings` only denies `mcp(*)` (observed: deny still applies when permissions are skipped, commands still run).
- Images: runner has already copied them into a throwaway dir (cwd); that dir is allowed like the read tier, the prompt names the files and tells it to view them with read_file (observed: it reads Chinese text in images).
- tools≠none / images need local paths → **run locally only** (not installed / not logged in here = unavailable, next tier); the `search` tier is Qwen-only.
- MCP is always denied (`mcp(*)`): MCP tools installed on the account are not for Gideon tasks (like Claude's `--strict-mcp-config`).
- Search: agy's built-in search_web (Google) cannot be turned off (no setting; observed it still searches under request-review); it only goes to Google and fetches no arbitrary pages.
  Tasks with `no_search` or `consult_web=False` (source text such as gmail that must not go online) → this tier returns skipped. `web=False` only means "give no web tools"
  (the source text goes to Google's Gemini anyway, and search only reaches Google): run, adding `NO_SEARCH_HINT` to the prompt; call sites that truly forbid search set `no_search`.
Design docs: docs/design/agy-leg.md (agy tier tool permissions), docs/design/agents-consult.md.
"""
from __future__ import annotations

import fcntl
import json
import os
import shlex
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any, Callable

from . import poolagy as PA
from . import poolclient as PC
from .base import AgentTask, Attempt, Run, agents_dir, clean_env, default_run, which, write_private

#: Hosts with agy installed and logged in, tried in this order (server and rusty logged in; friday not logged in).
#: All hosts share one Google account: switching hosts never yields more quota; it only guards against "not installed / not logged in / unreachable".
DEFAULT_HOSTS = ("server", "rusty", "friday")
#: call site of the pool flow (model order looked up by `site#category`, computed from tier `agy.<tier>`): one-shot calls = gideon/agy#<tier>
SITE = "gideon/agy"
#: how long this process skips a host after "not logged in" (in memory, never on disk; a new process retries once and finds out)
AUTH_BAD_S = 6 * 3600
#: max runs (first included) when the pool hands a new slot after a quota hit; only read-only tiers rerun (write / device may already have written before the quota hit: no repeated side effects)
READ_ONLY_TOOLS = ("none", "read", "inspect")
MAX_TICKETS = 2
HOSTS_ENV = "GIDEON_AGY_HOSTS"
#: status values agy reports as failure in stdout (--output-format json)
ERROR_STATUSES = frozenset({"ERROR", "FAILED", "CANCELLED", "CANCELED", "TIMEOUT"})
SSH_UNREACHABLE_RC = 255
NOT_FOUND_RC = 127
#: Slack for ssh connect + starting agy remotely (seconds; agy's own --print-timeout covers the model part)
SSH_SLACK_S = 30
FLAGS = ("--output-format", "json", "--mode", "plan", "--sandbox")
#: base flags per tool tier (none / read / inspect share FLAGS; write is not in plan mode; device has no sandbox and skips permissions)
WRITE_FLAGS = ("--output-format", "json", "--sandbox")
DEVICE_FLAGS = ("--output-format", "json", "--dangerously-skip-permissions")
#: tool tiers the agy tier accepts (search is Qwen-only)
TOOLS = ("none", "read", "inspect", "write", "device")
# Chinese by design: hints appended to prompts whose replies the family reads.
#: appended when there are images (they are in cwd; same as the claude tier using Read)
IMAGE_HINT = "\n\n(随附图片文件在当前目录,用 read_file 工具逐张查看:{names})"
#: appended for offline tasks (search_web cannot be disabled, we can only ask; tasks that truly must not search set no_search and skip the tier)
NO_SEARCH_HINT = "\n\n(这单不需要联网:不要用 search_web,只按上面的内容和放行的文件作答。)"
MIN_HOST_S = 40                  # if this tier has less than this left, do not try the next host
#: the prompt is one command-line argument (local `-p <prompt>`, remote `-p "$(cat)"`; Linux per-argument limit 128KB): above this do not call (same as the claude tier's call-site cap)
PROMPT_MAX_BYTES = 110_000
#: remote script: run in a throwaway empty dir, read the prompt from stdin, delete the dir, pass the exit code through. $HOME/.local/bin = agy's official install location.
#: remote hosts only run the login slot: unset GEMINI_API_KEY first (even if that host's profile sets it, never let agy bill a pay-as-you-go key).
#: `env -u`: keeps it out of agy even if that shell marks it readonly.
REMOTE = ('d=$(mktemp -d) && cd "$d" && PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" '
          'env -u GEMINI_API_KEY agy -p "$(cat)" {flags}; rc=$?; cd / && rm -rf "$d"; exit $rc')


def _abs(p: str | Path) -> str:
    return str(Path(p).expanduser().absolute())


def _forms(p: str | Path) -> list[str]:
    """The path as written + its symlink-resolved real path (deduped): allow / deny rules list both so agy matches whichever way it compares."""
    q = Path(p).expanduser()
    return list(dict.fromkeys((_abs(q), str(q.resolve()) if q.exists() else _abs(q))))


def settings_for(task: AgentTask, ws: str | Path | None) -> str:
    """This session's `--settings` JSON (pure function; never written to disk). ws = work dir (read / inspect / write / images allow it); device does not use it."""
    if task.tools == "device":                        # tier that skips permissions: deny only MCP (everything else allowed, like Claude dontAsk)
        return json.dumps({"permissions": {"deny": ["mcp(*)"]}})
    allow: list[str] = []
    deny: list[str] = ["mcp(*)"]
    if task.tools in ("none", "read", "inspect"):     # read-only tiers: explicit deny just errors to the model and it keeps reading by path (the repo's AGENTS.md
        deny += ["command(*)", "write_file(*)"]       # makes it want to run bin/gideon-dev; merely not allowed = whole turn refused, empty answer)
    if ws is not None and (task.tools in ("read", "inspect", "write") or task.images):
        allow += [f"read_file({w}/**)" for w in _forms(ws)]
    elif task.tools == "none":
        deny.append("read_file(*)")
    if task.tools == "inspect":
        allow += [f"read_file({w}/**)" for d in task.add_dirs for w in _forms(d)]
        for f in task.deny_paths:
            for q in _forms(f):
                deny += [f"read_file({q})", f"read_file({q}/**)"]
    if task.tools == "write" and ws is not None:
        allow += [*(f"write_file({w}/**)" for w in _forms(ws)), "command(*)"]
    perms: dict = {"deny": deny}
    if allow:
        perms["allow"] = allow
    return json.dumps({"toolPermission": "request-review", "trustedWorkspaces": [], "permissions": perms},
                      ensure_ascii=False)


def base_flags(task: AgentTask, ws: str | Path | None) -> list[str]:
    """Tool tier → base flags (without --print-timeout / --model)."""
    if task.tools == "device":
        out = list(DEVICE_FLAGS)
        for d in task.add_dirs:
            out += ["--add-dir", _abs(d)]
        return [*out, "--settings", settings_for(task, None)]
    return [*(WRITE_FLAGS if task.tools == "write" else FLAGS), "--settings", settings_for(task, ws)]


def needs_local(task: AgentTask) -> bool:
    """Needs local paths (tool tier / images) → can only run on this host."""
    return task.tools != "none" or bool(task.images)


def prompt_for(task: AgentTask) -> str:
    out = task.prompt if task.web else task.prompt + NO_SEARCH_HINT
    if task.images:
        out += IMAGE_HINT.format(names="、".join(Path(p).name for p in task.images))
    return out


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
    """"Resets in 65h1m37s" in the limit text → seconds until it lifts (reset time judged by the pool's `classify_text` over the full text);
    pool cannot tell / unreachable → 0 (caller falls back to the default cooldown; no local parsing vocabulary)."""
    v = PC.judge_text(text, "agy", "tail")
    return float(max(0, round(v.resets_at - time.time()))) if v.resets_at else 0.0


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
    denied = [str((d or {}).get("action") or "?") for d in (obj.get("denied_actions") or []) if isinstance(d, dict)]
    if denied and not answer.strip():                    # wanted a tool that is not allowed (read outside cwd / write or command in a read-only tier) → whole turn refused
        return "failed", "", f"tools not allowed were refused ({', '.join(dict.fromkeys(denied))}): this tier's permissions are not enough for this task"
    if rc == SSH_UNREACHABLE_RC and not obj:
        return "unreachable", "", why
    if rc == NOT_FOUND_RC and not obj:                   # connected but agy is not installed there (command not found): next host, no cooldown
        return "unreachable", "", "agy not installed on that host: " + why
    kind = failure_kind(stdout, stderr, rc)
    if not kind:                                         # structured parse found nothing (e.g. merged output is not one JSON): ask the pool to judge the failure text
        v = PC.judge_text(why, "agy", "tail")
        kind = PC.UNKNOWN if v.unknown else "tool_429" if v.tool_429 else {"limited": "quota", "auth": "auth"}.get(v.fault, "")
    if kind == "tool_429":                               # a third-party tool's HTTP 429 (not agy's own quota): give up this tier, do not record quota
        return "tool_429", "", why
    if kind == "quota":
        return "rate_limited", "", why
    if kind == "auth":
        return "auth", "", why
    if kind == PC.UNKNOWN:                               # pool unreachable: cannot judge, let runner move up a tier (never fall back to a local vocabulary)
        return PC.UNKNOWN, "", why
    return "failed", "", why


def failure_kind(stdout: str, stderr: str, rc: int) -> str:
    """agy failure classification, entirely the pool's structured parse (`classify_output family=agy`) → quota / tool_429 / auth / "" / unknown (pool unreachable).
    No vocabulary kept here; what the pool cannot recognise = "" (ordinary failure)."""
    v = PC.judge_agy(stdout, stderr, rc)
    if v.unknown:
        return PC.UNKNOWN
    if v.tool_429:
        return "tool_429"
    return {"limited": "quota", "auth": "auth"}.get(v.fault, "")


def _fmt(ts: float | None) -> str:
    return time.strftime("%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "unknown"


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


#: `_run_hosts` signal "quota hit, pool swapped slots" (not an Attempt)
SWAP = object()


def list_models(run: Run = default_run, exe: str = "") -> list[dict]:
    """Models listed by `agy models` (thinking level is part of the name) → `[{id, label, efforts: [], vision: None, context: None}]`."""
    exe = exe or which("agy", "GIDEON_AGY_BIN")
    if not exe:
        raise ValueError("cannot get the agy model list: agy is not installed here")
    try:
        p = run([exe, "models"], capture_output=True, text=True, timeout=60, env=clean_env())
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise ValueError(f"cannot get the agy model list ({type(e).__name__})") from None
    out = []
    for line in (p.stdout or "").splitlines() if p.returncode == 0 else []:
        name, tab, label = line.partition("\t")
        if tab and name.strip():
            out.append({"id": name.strip(), "label": label.strip() or name.strip(), "efforts": [], "vision": None,
                        "context": None})
    if not out:
        raise ValueError(f"cannot get the agy model list (rc={p.returncode})")
    return out


class AgyBackend:
    name = "agy"

    def __init__(self, run: Run = default_run, now=time.time, hosts_fn=hosts, here_fn=_here, alias_fn=ssh_alias,
                 ticket_fn: Callable[[AgentTask, Any], PA.AgyTicket] | None = None, usage_fn=None, leg: Leg | None = None):
        self.run_ = run
        self.now = now
        self._hosts, self._here, self._alias = hosts_fn, here_fn, alias_fn
        self._ticket_fn = ticket_fn or self._default_ticket
        self._usage_fn = usage_fn or PC.usage_read
        self.leg = leg or Leg(now=now)
        self._auth_bad: dict[str, float] = {}      # host → time until which "not logged in" holds (in process)

    def _default_ticket(self, task: AgentTask, tier) -> PA.AgyTicket:
        """One pool flow for a one-shot call: model order = the single tier being run (`agy.<tier>`, already fallen back to default if unreadable),
        so the pool never hands out a model that differs from `--model`."""
        chain = [PA.entry(tier.model, tier.effort)] if tier.model else None
        return PA.AgyTicket(site=SITE, category=task.tier or "default", chain=chain, task_id=task.name, now=self.now)

    @staticmethod
    def flags(task: AgentTask, model: str, effort: str, left: float | None = None, ws: str | Path | None = None) -> list[str]:
        """`left` = seconds remaining this time (all hosts share task.timeout_sec): agy's own --print-timeout minus the ssh slack.
        `ws` = local work dir (tool tier / images); the none tier runs remotely and allows no files."""
        secs = round(task.timeout_sec if left is None else left) - (SSH_SLACK_S if left is not None else 0)
        out = [*base_flags(task, ws), "--print-timeout", f"{max(10, secs)}s"]
        if model:
            out += ["--model", model]
        if effort:
            out += ["--effort", effort]
        return out

    def _once(self, host: str, task: AgentTask, flags: list[str], timeout: float,
              env_over: dict | None = None, ws: Path | None = None) -> tuple[str, str, str]:
        """Run once on one host → (status, answer, reason); timeout = max wait for this host (including ssh).
        `env_over`: env the pool slot wants (empty value = key to remove; the login slot removes GEMINI_API_KEY; local only, remote hosts use their own login).
        `ws`: work dir for tool tier / images (local; None = throwaway empty dir)."""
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
            argv = [exe, "-p", prompt_for(task), *flags]
            if ws is not None:
                try:
                    p = self.run_(argv, capture_output=True, text=True, env=env, timeout=timeout, cwd=str(ws),
                                  stdin=subprocess.DEVNULL)
                except subprocess.TimeoutExpired:
                    return "timeout", "", f"exceeded {timeout}s"
                return parse(p.stdout or "", p.stderr or "", p.returncode)
            base = agents_dir() / "agy-run"
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.TemporaryDirectory(prefix="agy-", dir=base) as wd:
                try:
                    p = self.run_(argv, capture_output=True, text=True, env=env,
                                  timeout=timeout, cwd=wd, stdin=subprocess.DEVNULL)
                except subprocess.TimeoutExpired:
                    return "timeout", "", f"exceeded {timeout}s"
            return parse(p.stdout or "", p.stderr or "", p.returncode)
        remote = REMOTE.format(flags=shlex.join(flags))
        try:
            p = self.run_(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", self._alias(host), remote],
                          input=prompt_for(task), capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return "timeout", "", f"exceeded {timeout}s"
        return parse(p.stdout or "", p.stderr or "", p.returncode)

    def _limited(self, task: AgentTask, why: str, until: float | None) -> Attempt:
        """This agy slot cannot be used right now: record the fallback, return rate_limited so runner moves the same task to the next tier."""
        self.leg.fallback(why, until, task.name)
        return Attempt(self.name, "rate_limited", f"{why} (earliest recovery {_fmt(until)}) -> next tier")

    def run(self, task: AgentTask, *, cwd: Path | None = None, **_):
        if task.tools not in TOOLS:
            return Attempt(self.name, "unavailable", f"agy tier does not take tools={task.tools}")
        if task.no_search or task.consult_web is False:   # agy's built-in search_web cannot be disabled: work whose source text must stay offline never goes to it
            return Attempt(self.name, "skipped", "this task forbids web search, and agy's built-in search cannot be disabled")
        ws = None
        if needs_local(task):                             # tool tier / images: reads / writes this local dir, run locally only
            ws = Path(cwd or task.cwd or "")
            if not (cwd or task.cwd) or not ws.is_dir():
                return Attempt(self.name, "unavailable", f"tools={task.tools} needs a local work dir")
            if not which("agy", "GIDEON_AGY_BIN"):        # local only: if not installed, do not pick a slot first (records a pick and reads /usage for nothing)
                return Attempt(self.name, "unavailable", "agy is not installed here (tool tiers / images run locally only)")
        from .modeltiers import ModelTierError, resolve
        try:
            tier = resolve("agy", task.tier)
        except ModelTierError:
            try:
                tier = resolve("agy", "default")
            except ModelTierError as e:
                return Attempt(self.name, "unavailable", str(e))
        if len(prompt_for(task).encode()) > PROMPT_MAX_BYTES:   # would be E2BIG anyway: do not pick a slot or hold one, next tier
            return Attempt(self.name, "unavailable", f"prompt is {len(prompt_for(task).encode())} bytes, over the single command-line argument limit")
        if int(task.timeout_sec) < MIN_HOST_S:            # not enough time for even one host: skip picking (reading /usage takes time too), hand to the next tier
            return Attempt(self.name, "unavailable", f"this tier has only {int(task.timeout_sec)}s, not enough to start agy")
        end = time.monotonic() + int(task.timeout_sec)           # all hosts share this tier's time limit, including getting a ticket from the pool
        ticket = self._ticket_fn(task, tier)
        try:
            return self._run_ticket(task, ticket, tier, ws, end)
        finally:
            ticket.release()                             # return tickets not closed successfully (failed / timeout / no host); successful ones already ok(), no-op here

    def _run_ticket(self, task: AgentTask, ticket: PA.AgyTicket, tier, ws: Path | None, end: float):
        swaps = 0
        notes: list[str] = []
        while True:
            if not ticket.start():
                if ticket.state == PA.DOWN:                # pool error = slot cannot be judged; never run around the pool, next tier
                    return Attempt(self.name, "unavailable", f"pool ticket error: {ticket.why[:200]}")
                return self._limited(task, ticket.why or "pool Wait: agy unusable", ticket.reset_at)   # Wait: login quota used up, key not allowed / unusable
            att = self._run_hosts(task, ticket, tier, ws, end, notes)
            if att is not SWAP:
                return att
            swaps += 1                                    # quota hit, pool swapped slots and returned a new ticket: run again (at most MAX_TICKETS tickets)
            notes = []
            if swaps >= MAX_TICKETS or end - time.monotonic() < MIN_HOST_S:
                ticket.release()
                return self._limited(task, f"quota hit (still failing after {swaps} slot swaps)", ticket.reset_at)

    def _run_hosts(self, task: AgentTask, ticket: PA.AgyTicket, tier, ws: Path | None, end: float, notes: list[str]):
        """Try the ticket in hand across hosts → Attempt / (Attempt, answer) / `SWAP` (quota hit, pool swapped slots)."""
        env_over = ticket.env
        secrets = ticket.secrets
        account = ticket.account
        local_only = bool(secrets) or ws is not None             # key slot: the key never leaves this host; tool tier / images: the dir is local
        # key slot / tool tier: run locally only, ignore the host list; the key slot is not blocked by a "not logged in" record (the key needs no login)
        for host in ([self._here()] if local_only else self._hosts()):
            if not secrets and self._auth_bad.get(host, 0) > self.now():
                notes.append(f"{host}: not logged in (recorded in this process)")
                continue
            left = end - time.monotonic()
            if left < MIN_HOST_S:
                notes.append(f"{host}: only {max(0, int(left))}s left, not tried")
                continue
            status, text, why = self._once(host, task, self.flags(task, tier.model, tier.effort, left, ws), left, env_over, ws)
            for v in secrets:                                    # agy echoing the key → must never reach Attempt.detail / the pool ledger
                why = why.replace(v, "***")
            short = " ".join(why.split())[-200:]
            if status != "unreachable":
                ticket.used = True
            if status == "ok":
                ticket.ok()
                self.leg.restored(f"{host} {account}", task.name)
                return Attempt(self.name, "ok", f"host={host} account={account}"
                               + (f" model={tier.model}" if tier.model else "")), text
            if status == "rate_limited":                 # one Google account, one quota: never burn it on another host; just report to the pool, which swaps slots and returns a new ticket
                secs = reset_seconds(why)
                until = self.now() + secs if secs else None
                if ticket.limited(until) and task.tools in READ_ONLY_TOOLS:
                    self.leg.fallback(f"{host} {account}: quota hit, pool swapped slots", until, task.name)
                    return SWAP
                return self._limited(task, f"{host} {account}: quota hit", until if until is not None else ticket.reset_at)
            if status == "tool_429":
                return self._limited(task, f"{host}: tool 429 ({short[:80]})", None)
            if status == "auth":
                if not ticket.login:                     # key rejected: same on every host, report to the pool to swap slots
                    ticket.auth_failed()
                    return Attempt(self.name, "auth", f"{account} rejected: {short}")
                self._auth_bad[host] = self.now() + AUTH_BAD_S
                notes.append(f"{host}: not logged in / auth failed")
                continue
            if status == "unreachable":
                notes.append(f"{host}: unreachable ({short[:80]})")
                continue
            return Attempt(self.name, status if status in ("timeout", PC.UNKNOWN) else "failed", f"host={host} {short}")
        return Attempt(self.name, "unavailable", "; ".join(notes) or "no usable agy host")

    def status(self) -> list[dict]:
        out = []
        for host in self._hosts():
            bad = self._auth_bad.get(host, 0)
            out.append({"host": host, "via": "local" if host == self._here() else f"ssh {self._alias(host)}",
                        "state": (f"recorded as not logged in by this process until {time.strftime('%Y-%m-%d %H:%M', time.gmtime(bad))} UTC" if bad > self.now()
                                  else "available (nothing recorded)")})
        return out

    def pool_view(self) -> dict:
        """Current usage of each agy slot in the pool (read-only `usage_read family=agy`; no ticket, no local `/usage` read) + current fallback ledger state."""
        try:
            res = self._usage_fn("agy")
            view = {"accounts": [{"account": a.get("account"), "line": str(a.get("line") or "")[:200]}
                                 for a in res.get("accounts", []) if isinstance(a, dict)]}
        except (PC.PoolError, OSError, ValueError, TypeError, AttributeError) as e:
            view = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
        return {"pick": view, "leg": self.leg.state()}
