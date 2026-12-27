# -*- coding: utf-8 -*-
"""Tier 3: Claude (`claude -p`); picking / switching accounts, cooldowns, retirement, reserve line and quota settlement all belong to the pool.

- Gideon only carries **business preferences** (which model / effort for which work: tier table via `poolpick.order_for`;
  Claude priority window: `enginepref`). The pool opens a ticket (`flow_start`) on them and returns the env for this host (token only via env, never printed / written to disk);
  on rate-limit / auth failure just `flow_report`: the pool cools that account down and switches.
  No local cooldowns, account order, retirement dates or rotation; pool unreachable = no account for now, never fall back to old local code.
- One-shot calls (`ClaudeBackend.run`) and long dispatch sessions (`SessionAuth`) share one flow (`OneShotAuth` only changes the call site);
- Every cloud reasoning tier is permanently capped at `high` (no xhigh / max); `astra` is never used.
- No order defined (pool `order_show` rc 78) -> `poolpick.ask_owner_for_order` DMs the owner and waits in a thread.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import modeltiers as MT
from . import poolclient as PC
from . import poolpick as PP
from .base import AgentTask, Attempt, Run, agents_dir, clean_env, default_run, judge, which

LOG = logging.getLogger(__name__)

TOOLS = {"none": "", "read": "Read,Grep,Glob", "write": "Bash,Read,Edit,Write,Grep,Glob",
         "device": "Bash,Read,Edit,Write,Grep,Glob", "inspect": "Read,Grep,Glob"}
#: inspect tier (read-only investigation): dontAsk allows only these; reading outside cwd via --add-dir from task.add_dirs, task.deny_paths become per-path Read denies
INSPECT_ALLOW = "Read,Grep,Glob"
#: device tier (device-operation supervisor): no human approval, actions within the tool set are auto-allowed (dontAsk allows only allowedTools)
DEVICE_ALLOW = "Bash,Read,Edit,Write,Grep,Glob"
#: Do not load the account's MCP servers or user-level settings / hooks (Gideon tasks use only the tools they are given)
ISOLATION = ("--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "")
#: Read-only / tool-less: deny every action that needs permission
READ_GUARD = ("--permission-mode", "dontAsk", "--permission-prompts", "none")
#: Read-only web (task.web with tools=none, used by consults)
WEB_TOOLS = "WebSearch,WebFetch"
TAIL = 2000
#: family aliases the claude CLI accepts
CLI_ALIASES = ("sonnet", "opus", "haiku")
#: models a subscription account can use (read-only metadata endpoint, costs no quota)
MODELS_URL = "https://api.anthropic.com/v1/models?limit=100"
#: On rate-limit / auth failure claude -p prints only a line or two; rc=0 with longer stdout -> treat as the model's answer, not as account state
BANNER_MAX_CHARS = 400


def _local_zone_name() -> str:
    """Local zone name: rate-limit banners without a zone (`resets 3pm`) are read in it (the pool runs on friday, whose default may differ)."""
    from ..dev.quota import zone_name
    from ..timeutil import local_tz
    return zone_name(local_tz())


def classify_failure(text: str) -> str:
    """Failure text of one claude -p run -> rate_limited / transient / auth / failed / unknown. All criteria live in the pool's full-text
    classifier (`classify_text` family=claude, scope=tail; `poolclient.judge_text`), no local word lists (Cloudflare fallback included);
    organization verification counts as rate_limited (pool cools down and switches, as before); pool unreachable -> unknown (caller treats it as undecidable, no local criteria)."""
    v = PC.judge_text((text or "")[-TAIL:], "claude", "tail", org_as="limited")
    if v.unknown:
        return PC.UNKNOWN
    return {"limited": "rate_limited", "auth": "auth", "transient": "transient"}.get(v.fault, "failed")


def _normalize_claude_model(model: str) -> str:
    m = MT.cap_cloud_model_suffix(model, "claude")
    low = m.lower()
    if low in CLI_ALIASES:                     # alias -> first model of that family in the tier table (no hardcoded versions); else let the CLI resolve it
        table = MT.tiers().table()
        for name in ("claude.default", "claude.review", "claude.dev", "claude.doctor"):
            if (t := table.get(name)) is not None and low in t.model:
                return t.model
        return low
    return m


def claude_tier(task: AgentTask) -> tuple[str, str]:
    """-> (model, effort): explicit values win, otherwise Gideon tier table claude.<tier>; cloud capped at high, astra banned."""
    if task.claude_model and task.claude_effort:
        model, effort = task.claude_model, task.claude_effort
    else:
        try:
            t = MT.resolve("claude", task.tier)
        except Exception:
            if not task.claude_model:
                raise
            t = None
        model = task.claude_model or t.model
        effort = task.claude_effort or (t.effort if t else "")
    bad_model = MT.check_cloud_model_allowed(model)
    if bad_model:
        raise MT.ModelTierError(bad_model)
    model = MT.cap_cloud_model_suffix(model, "claude")
    effort = MT.cap_cloud_effort(effort, "claude")
    if effort and effort not in MT.EFFORTS["claude"]:
        print(f"⚠ claude effort {effort!r} not recognized (allowed: {', '.join(MT.EFFORTS['claude'])}); not passing --effort this time; "
              f"fix with `bin/gideon-dev models set claude.{task.tier} --effort high`", file=sys.stderr)
        effort = ""
    return model, effort


def claude_model(task: AgentTask) -> str:
    return claude_tier(task)[0]


def _deny_rule(path: str) -> str:
    """Read deny rules: absolute paths written as //abs; a dir (or link) plus everything under it (/**)."""
    p = Path(path).expanduser()
    return f"Read(/{p.absolute()}/**)" if p.is_dir() else f"Read(/{p.absolute()})"


def argv_for(exe: str, task: AgentTask, *, model: str = "", effort: str = "") -> list[str]:
    prompt, tools = task.prompt, TOOLS[task.tools]
    if task.images:             # with images: already copied into cwd; only Read is enabled so it can view them; no session kept
        names = "、".join(Path(p).name for p in task.images)
        prompt += f"\n\n(Attached image files; view each one with the Read tool: {names})"
        tools = TOOLS["read"] if task.tools == "none" else tools
    if task.web and task.tools == "none" and not task.images:
        tools = WEB_TOOLS
    if not model:
        model, effort = claude_tier(task)
    else:
        model = MT.cap_cloud_model_suffix(model, "claude")
        effort = MT.cap_cloud_effort(effort, "claude")
    argv = [exe, "-p", prompt, "--model", model, *(["--effort", effort] if effort else []), "--tools", tools,
            *ISOLATION, "--max-turns", "40"]
    if task.images:
        argv.append("--no-session-persistence")
    if task.tools == "device":
        argv += ["--permission-mode", "dontAsk", "--allowedTools", DEVICE_ALLOW]
        for d in task.add_dirs:
            argv += ["--add-dir", str(d)]
    elif task.tools == "inspect":
        argv += ["--allowedTools", INSPECT_ALLOW, *READ_GUARD]
        for d in task.add_dirs:
            argv += ["--add-dir", str(d)]
        if task.deny_paths:
            argv += ["--disallowedTools", ",".join(_deny_rule(f) for f in task.deny_paths)]
    elif task.tools != "write":
        if tools == WEB_TOOLS:
            argv += ["--allowedTools", WEB_TOOLS]
        argv += READ_GUARD
    return argv


def _claude_home(account: str) -> Path:
    cfg = agents_dir() / "claude-home" / account
    cfg.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(cfg.parent, 0o700)
    return cfg


def _extract_usage(stdout: str | dict) -> tuple[dict[str, int] | None, float | None]:
    """If stdout is claude `--output-format json`, extract token usage and total_cost_usd for pool.finish."""
    try:
        d = stdout if isinstance(stdout, dict) else json.loads(stdout or "")
    except json.JSONDecodeError:
        return None, None
    if not isinstance(d, dict):
        return None, None
    u = d.get("usage")
    usage: dict[str, int] | None = None
    if isinstance(u, dict):
        parsed = {}
        mapping = (("input_tokens", "input"), ("output_tokens", "output"),
                   ("cache_read_input_tokens", "cache_read"), ("cache_creation_input_tokens", "cache_write"))
        for src, dst in mapping:
            v = u.get(src)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float("inf"):  # 1e309 = inf
                parsed[dst] = int(v)
        if parsed:
            usage = parsed
    cost = d.get("total_cost_usd")
    cost_usd = (float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < float("inf")
                else None)
    return usage, cost_usd



def _result_json(output: Path) -> dict | None:
    """Result line of CLI `--output-format json`; with stderr diagnostics mixed in, search from the end for the `type == result` line. Unreadable -> None."""
    try:
        raw = output.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    for payload in (raw, *reversed(raw.splitlines())):
        if not payload.lstrip().startswith("{"):
            continue
        try:
            result = json.loads(payload)
        except ValueError:
            continue
        if isinstance(result, dict) and result.get("type") == "result":
            return result
    return None

def _fmt_until(ts: float | None) -> str:
    if not ts:
        return "unknown"
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None                      # never follow redirects with credentials (3xx is raised as an error)


def _http_json(url: str, headers: dict, timeout: float = 20.0) -> dict:
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:  # fixed URL
        return json.load(resp)


def _pool_tokens():
    """Usable Claude subscription tokens the pool gives this host, one at a time (process memory only, never printed / written); ValueError if none."""
    from . import poolflow as PF
    why, got = "the pool reports no usable Claude account", False
    for a in PC.account_list("claude"):
        if not (a.get("enabled") and a.get("usable")):
            continue
        try:
            env, bad = PF.load_env(PC.call("account_env", {"family": "claude", "name": str(a.get("name")),
                                                           "machine": PF.machine_key()}))
        except PC.PoolToolError as e:
            why = str(e.detail)[:120]
            continue
        if token := env.get("CLAUDE_CODE_OAUTH_TOKEN", ""):
            got = True
            yield token
        else:
            why = bad or "the pool gave no token for this account"
    if not got:
        raise ValueError(why)


def _fetch_models(token: str, get) -> list[dict]:
    headers = {"Authorization": "Bearer " + token, "anthropic-version": "2023-06-01", "anthropic-beta": "oauth-2025-04-20"}
    out, after = [], ""
    for _ in range(10):
        d = get(MODELS_URL + (f"&after_id={after}" if after else ""), headers)
        for m in d.get("data") or []:
            caps = m.get("capabilities") or {}
            effort = caps.get("effort") or {}
            out.append({"id": str(m["id"]), "label": str(m.get("display_name") or m["id"]),
                        "efforts": [e for e in ("low", "medium", "high") if (effort.get(e) or {}).get("supported")],
                        "vision": (caps.get("image_input") or {}).get("supported"),
                        "context": m.get("max_input_tokens")})
        after = str(d.get("last_id") or "")
        if not d.get("has_more") or not after:
            break
    return out


def list_models(*, tokens_fn=_pool_tokens, get=_http_json) -> list[dict]:
    """Models this kind of account can really use now -> `[{id, label, efforts, vision, context}]`. An account rejected by the API -> try the next;
    ValueError if unavailable (message carries no credentials)."""
    why = "no usable account"
    try:
        for token in tokens_fn():
            try:
                return _fetch_models(token, get)
            except urllib.error.HTTPError as e:
                if e.code not in (401, 403):
                    raise
                why = f"HTTP {e.code}"
    except (OSError, ValueError, http.client.HTTPException, PC.PoolError, KeyError, TypeError, AttributeError) as e:
        why = type(e).__name__     # class name only: an invalid-header error text contains the token
    raise ValueError(f"cannot get the Claude model list ({why})")


class ClaudeBackend:
    """One-shot `claude -p`: picking / switching accounts is the pool flow's job (`OneShotAuth`); this class only runs the process, judges the output and reports back."""
    name = "claude"

    def __init__(self, run: Run = default_run, *, now=time.time,
                 allow_paid: bool = True, flow=None):
        self.run_ = run
        self.now = now
        self.allow_paid = allow_paid
        self._flow = flow                  # test injection: pool flow handle (default: a new poolflow.Flow per call)

    def env_for(self, account: str, env_add: dict) -> dict:
        """Child env: clean base + the pool's auth env (token only here, never printed) + this account's own config dir."""
        env = clean_env()
        env["CLAUDE_CONFIG_DIR"] = str(_claude_home(account))
        env.update({k: v for k, v in env_add.items() if v})
        return env

    def _order_for_task(self, task: AgentTask):
        """Model / effort given explicitly -> just that slot; otherwise pool call site gideon/claude#<tier> (model from the tier table, resolved by the pool, capped at high)."""
        if task.claude_model or task.claude_effort:
            m, e = claude_tier(task)
            return [PP.Entry(model=_normalize_claude_model(m), effort=MT.cap_cloud_effort(e or "high", "claude"))]
        return PP.order_for(OneShotAuth.SITE, task.tier or "default", now=self.now())

    @staticmethod
    def _wait_attempt(auth, notes: list[str]) -> Attempt:
        until = auth.next_free_at()
        reasons = "; ".join(f"{k}:{v}" for k, v in (auth.wait_reasons or {}).items())[:300]
        msg = f"pool Wait (earliest {_fmt_until(until)}): {reasons}"
        if notes:
            msg = ";".join(notes) + " | " + msg
        return Attempt("claude", "rate_limited" if until is not None else "unavailable", msg)

    def run(self, task: AgentTask, *, cwd: Path, **_):
        exe = which("claude", "CLAUDE_BIN")
        if not exe:
            return Attempt(self.name, "unavailable", "claude not found")
        try:
            order = self._order_for_task(task)
        except PC.PoolError as e:                          # pool cannot resolve the order / unreachable: no account for now, never guess locally
            return Attempt(self.name, "unavailable", f"pool unavailable ({type(e).__name__}), cannot read the model order")
        except (ValueError, MT.ModelTierError) as e:        # model unreadable (OrderError) / bad engine preference (EnginePrefError) / non-compliant model tier: this tier is out, try the next
            return Attempt(self.name, "unavailable", f"model order error: {e}")
        if not order:
            PP.ask_owner_for_order(OneShotAuth.SITE, task.tier or "default", task_id=task.name, where=OneShotAuth.SITE)
            return Attempt(self.name, "unavailable", "model order undefined (Undefined); owner DMed, waiting for a reply")

        auth = OneShotAuth(now=self.now, category=task.tier or "default", task_id=task.name, chain=order,
                           allow_paid=self.allow_paid, flow=self._flow)
        notes: list[str] = []
        last: Attempt | None = None
        tries = 0
        try:
            while tries < task.max_claude_attempts:
                env_add = auth.pick()
                if env_add is None:                        # whole chain out (pool gave the earliest time = rate_limited) / no order / pool unreachable
                    return self._wait_attempt(auth, notes)
                tries += 1
                acct, model, effort = auth.account, auth.ticket.model, auth.ticket.effort
                run_argv = argv_for(exe, task, model=model, effort=effort)
                env = self.env_for(acct, env_add)
                try:
                    p = auth.run_cli(self.run_, run_argv, capture_output=True, text=True, env=env,
                                     timeout=task.timeout_sec, cwd=str(cwd), stdin=subprocess.DEVNULL)
                except (subprocess.TimeoutExpired, OSError) as e:
                    timed_out = isinstance(e, subprocess.TimeoutExpired)
                    if timed_out:
                        auth.note_started()                # the process ran: a timeout may have cost money, settle on the cost read (unreadable = pool's conservative figure)
                    auth.release()
                    if timed_out:
                        return Attempt(self.name, "timeout", f"account={acct} exceeded {task.timeout_sec}s")
                    return Attempt(self.name, "unavailable", f"account={acct} Claude failed to start: {e}")

                out = (p.stdout or "") + (p.stderr or "")
                usage, cost_usd = _extract_usage(p.stdout or "")
                auth.note_started(usage, cost_usd)
                if judge(task, p.stdout or "")[0]:
                    auth.complete_ok()
                    return Attempt(self.name, "ok", f"account={acct} model={model}/{effort} attempt {tries}"), p.stdout

                # long rc=0 output is the model's own answer (just badly formatted): judge account state from stderr only
                answer = p.returncode == 0 and len((p.stdout or "").strip()) > BANNER_MAX_CHARS
                check_text = (p.stderr or "") if answer else out
                verdict = PC.judge_text(check_text[-TAIL:], "claude", "tail", org_as="limited")
                fault = verdict.fault                       # all criteria live in the pool (it also rules Cloudflare block pages transient), no local word lists
                kind = {"limited": "rate_limited", "auth": "auth", "transient": "transient", PC.UNKNOWN: PC.UNKNOWN}.get(fault, "failed")
                last = Attempt(self.name, kind, f"account={acct} " + out.strip()[-200:])

                if fault == "limited":
                    until = verdict.resets_at
                    if not until:                          # pool gave no reset time: read the banner's (for the pool cooldown)
                        until = PC.judge_text(check_text[-TAIL:], "claude", "banner", tz=_local_zone_name(), now=self.now()).resets_at   # the pool parses the banner's reset time
                    auth.limited(until)
                    notes.append(f"{acct}: rate limited")
                    continue
                if fault == "auth":
                    auth.auth_failed()
                    notes.append(f"{acct}: auth failed")
                    continue
                break
        finally:
            auth.release()                                  # still holding a ticket -> close as failed (success path already released); what cannot be delivered goes to the spool queue

        if last is None:
            return Attempt(self.name, "unavailable", "; ".join(notes) or "no usable account")
        if notes:
            last.detail = (";".join(notes) + " | " + last.detail).strip()
        return last

    def status(self) -> list[dict]:
        """Claude accounts as the pool sees them (no credentials): usable / retirement scheduled / cooling down. Pool unreachable -> one explanatory line."""
        try:
            rows = PC.account_list("claude")
            cool = ((PC.call("pool_status", {"family": "claude"}) or {}).get("claude") or {}).get("cooldowns") or {}
        except (PC.PoolError, OSError, ValueError) as e:
            return [{"account": "-", "state": f"号池不可用({type(e).__name__})"}]
        cds = cool.get("accounts") if isinstance(cool.get("accounts"), dict) else {}
        out = []
        for r in rows:
            name = str(r.get("name") or "")
            cd = cds.get(name) or cds.get(f"claude:{name}")
            # Status values stay Chinese: a data contract parsed by services/android_checkin (alex_agent.chain_usable).
            state = ("停用" if not r.get("enabled", True) else f"停用排期 {r['retire']}" if r.get("retire")
                     else "冷却中" if cd else "可用" if r.get("usable") else "号池说不可用")
            out.append({"account": name, "fp": str((r.get("login") or {}).get("fp8") or ""), "state": state})
        return out


class SessionAuth:
    """Claude account for long sessions (dispatch dev sessions): via the pool's ticket lifecycle `flow_start` / `flow_report`.

    - fixed config dir `claude-home/dispatch` (the pool's `CLAUDE_CONFIG_DIR` is not used; token only via env, never printed);
    - `pick()` reuses the ticket in hand (first and resumed rounds of one session = one job to the pool); else opens one with `flow_start` and returns the child auth env.
      Whole chain out (pool wait) -> None, `next_free_at()` = earliest recovery given by the pool, `wait_reasons` = per-account reasons; no order defined -> DM the owner, return None;
    - `limited(until)` / `auth_failed()` = **only report to the pool** (`flow_report`): the pool cools that account, switches away from it and returns a new ticket (continue at once),
      or wait (all full, wait until the time it gives). No local cooldowns, no sleeping until reset on our own, no rotation; pool unreachable = no account for now (ask again after `POOL_RETRY_S`),
      never fall back to old local code;
    - `check(keep=)` asks whether dispatch is possible: `keep=True` keeps the ticket for the run that follows, otherwise the unused ticket is returned at once;
    - `finish_round()` accumulates usage / cost per round; settled `ok` only when the session closed out (done / blocked marker) successfully;
      `release()` closes the ticket at session end (not closed out = `failed`, paid tickets at the cost actually read); settlements that fail go to the pool spool queue
      (`poolclient.send_or_spool`, survives process exit), and this process never runs on that ticket again;
    - orphan tickets: opener died without closing -> `poolflow.reap_orphans` (reaped before each new ticket).
    """

    HOME = "dispatch"
    SITE = "gideon/dispatch"
    #: relay uses this for the "on rate limit just report to the pool, switch / wait per its answer" branch (codex / agy session accounts not migrated yet, old path)
    pool_flow = True
    #: pool unreachable: ask again after this long (relay's wait loop sleeps until `next_free_at`)
    POOL_RETRY_S = 300
    #: max times to return and avoid a ticket this host cannot use / may not pay for, then pick again
    MAX_REPICK = 3
    #: recovery time from the pool already past: still wait at least this long before asking
    MIN_WAIT_S = 60

    def __init__(self, now=time.time, *, category: str = "claude", task_id: str = "",
                 allow_paid: bool = True, flow=None, chain=None):
        from . import poolflow as PF
        self.now = now
        self.category = category
        self.task_id = task_id
        self.chain = chain             # order already fixed by the call site (`[poolpick.Entry]`): if given, not regenerated from the site
        self.allow_paid = allow_paid
        self.flow = flow or PF.Flow()
        self.account = ""
        self._fp = ""                  # current ticket id: relay compares it for "did the account change" (not a token fingerprint; no credentials here)
        self.ticket = None             # poolflow.Step | None
        self._session_id = ""
        self._reset_round_state()
        #: settlements the pool refused / never received (old ticket's flow, ticket, outcome, usage, cost, tries): retried at next pick / release, never run on again
        self._pending: list[list] = []
        self._wait_until: float | None = None
        self._waited = False           # last pool answer was "no account" (next_free_at returns _wait_until, never treated as available)
        self.wait_reasons: dict[str, str] = {}

    @staticmethod
    def config_dir() -> Path:
        cfg = agents_dir() / "claude-home" / SessionAuth.HOME
        cfg.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(cfg.parent, 0o700)
        return cfg

    def _reset_round_state(self) -> None:
        self._ticket_used = False
        self._usage: dict[str, int] | None = None
        self._cost: float | None = None
        self._done_ok = False
        self._mismatch = False

    def bind_session(self, session_id: str, *, task_id: str | None = None) -> None:
        """Bind the dispatch session id to this SessionAuth and to the owner record of the ticket in hand (empty = unbind)."""
        from . import poolflow as PF
        self._session_id = str(session_id or "")
        if task_id is not None:
            self.task_id = task_id
        if self.ticket is not None and self._session_id:
            try:
                PF.bind_session(self.ticket.ticket, self._session_id)
            except (OSError, ValueError) as e:
                LOG.warning("failed to bind session id to in-flight ticket %s: %s", self.ticket.ticket, e)

    # ---- asking the pool ----
    def _orders(self):
        """Call-site order (model from the tier table; high cap / month-end Claude priority in `poolpick.order_for`) -> inline orders (paths on the HTTP pool host are not accepted)."""
        cands = self.chain or PP.order_for(self.SITE, self.category, now=self.now())
        if not cands:
            return None
        key = PP.site_key(self.SITE, self.category)
        return {"version": 1, "sites": {key: {"chain": [c.text() for c in cands], "by": "gideon", "at": "2026-12-06T00:00:00Z"}}}

    def _wait_note(self, why: str, until: float | None, reasons: dict | None = None) -> None:
        self.ticket, self.account, self._fp = None, "", ""
        self._waited, self._wait_until = True, until
        self.wait_reasons = dict(reasons or {"pool": why})

    def _down(self, e: Exception) -> None:
        """Pool unreachable / refused: treat as "no account for now", ask again after POOL_RETRY_S; never fall back to old local code or guess an account."""
        self._wait_note(f"pool unavailable ({type(e).__name__}: {str(e)[:120]})", self.now() + self.POOL_RETRY_S)

    def _take(self, step) -> bool:
        """One step from the pool -> ticket in hand / no account. True = a usable ticket is held."""
        from . import poolflow as PF
        if step.kind == PF.TICKET:
            self.ticket = step
            self.account, self._fp = step.account, step.ticket
            self._waited, self._wait_until, self.wait_reasons = False, None, {}
            self._reset_round_state()
            try:
                PF.record_open(step, session_id=self._session_id)
            except OSError as e:
                LOG.warning("failed to record owner of in-flight ticket %s (pool TTL covers it): %s", step.ticket, e)
            return True
        if step.kind == PF.WAIT:
            self._abandon(step.flow)
            # pool's recovery time already past / imminent: don't keep asking (each ask opens a flow), wait at least MIN_WAIT_S
            until = max(step.until, self.now() + self.MIN_WAIT_S) if step.until is not None else None
            self._wait_note("pool: whole chain has no account", until, step.reasons or {"pool": "whole chain has no account"})
        elif step.kind == PF.UNDEFINED:
            PP.ask_owner_for_order(self.SITE, self.category, task_id=self.task_id, where=self.SITE)
            self._wait_note(step.why or "no model order defined", None)
        else:                                  # pool says the flow is closed / capped / unreadable reply: drop this flow, open a new one later
            self.flow.reset()
            self._wait_note(step.why or step.note or "the pool gave no ticket", self.now() + self.POOL_RETRY_S)
        return False

    def _abandon(self, flow: str) -> None:
        """Chain out: the pool's flow is parked waiting to retry: abandon it (next pick opens a new flow; the old avoid list would also skip recovered accounts). Best effort."""
        if not flow:
            return
        try:
            PC.flow_report({"flow": flow, "outcome": "abandon"})
        except PC.PoolError as e:
            LOG.info("failed to abandon pool flow %s (harmless, the pool expires it): %s", flow, type(e).__name__)
        finally:
            self.flow.reset()

    def _usable(self, step) -> str:
        """Can / may this host use the pool's ticket; returns the reason if not (caller returns it, avoids it and picks again)."""
        if not step.usable:
            return step.why or "the pool says this slot cannot be used on this host"
        if step.family and step.family != "claude":
            return f"not a Claude account ({step.family})"
        if step.tier == "paid" and not self.allow_paid:
            return "paid key slot not allowed (allow_paid=False)"
        return ""

    def _vet(self, step, orders, avoid: list[str]):
        """A ticket this host cannot / may not use (both picking and switching pass here) -> return it as failed at 0 cost, avoid it and pick again, up to MAX_REPICK;
        if it cannot be returned (pool unreachable) spool it. Returns the final Step (still unusable = error)."""
        from . import poolflow as PF
        for _ in range(self.MAX_REPICK):
            if step.kind != PF.TICKET or not (why := self._usable(step)):
                return step
            LOG.info("pool ticket unusable, returning it and picking again: %s %s", step.account_id, why)
            self._put_back(step)
            if orders is None:                 # no order to send: cannot pick again
                return PF.Step(PF.ERROR, flow=step.flow, why=f"the pool's ticket cannot be used here ({why}) and there is no model order to send")
            avoid.append(step.account_id or step.account)
            self.wait_reasons = {step.account_id or step.account: why}
            step = self.flow.start(site=self.SITE, category=self.category, task_id=self.task_id, orders=orders, avoid=tuple(avoid))
        if step.kind == PF.TICKET and self._usable(step):
            self._put_back(step)
            return PF.Step(PF.ERROR, flow=step.flow, why="the pool kept giving tickets this host cannot use")
        return step

    def _put_back(self, step) -> None:
        """Return an unused ticket: failed + 0 cost (pool pick docs: the account is not blamed). Unreachable -> spool; never raise and interrupt picking."""
        try:
            PC.send_or_spool("flow_report", {"flow": step.flow, "ticket": step.ticket, "outcome": "failed", "cost_usd": 0})
        except PC.PoolError as e:
            LOG.warning("failed to return pool ticket %s (pool TTL covers it): %s", step.ticket, type(e).__name__)
        self.flow.reset()

    def pick(self) -> dict | None:
        """Get an account from the pool -> auth env for the child; reuse the ticket in hand (a resumed session is the same job); no account / no order / pool unreachable -> None."""
        from . import poolflow as PF
        self._settle_pending()
        if self.ticket is not None:
            return self._ticket_env()
        # "刚被别的任务挑走" (just picked by another task) stays Chinese: it matches the pool's reason text.
        if (self._waited and self._wait_until is not None and self.now() < self._wait_until
                and not any("刚被别的任务挑走" in r for r in self.wait_reasons.values())):
            return None                # pool just gave the earliest time (or is unreachable, retry after POOL_RETRY_S): don't ask early (no open-and-abandon every minute);
                                       # ticket contention does not count: relay waits briefly and must really ask again
        self._waited, self._wait_until, self.wait_reasons, self.account, self._fp = False, None, {}, "", ""
        if PC.family_usable("claude") is False:                  # pool says no Claude account is usable (retired): never probe elsewhere
            self._wait_note("the pool reports no usable Claude account (retired)", None, {"claude": "the pool reports no usable Claude account (retired)"})
            return None
        try:
            PC.flush_spool()
            PF.reap_orphans()
            orders = self._orders()
            if orders is None:
                PP.ask_owner_for_order(self.SITE, self.category, task_id=self.task_id, where=self.SITE)
                self._wait_note("no model order defined", None)
                return None
            step = self._vet(self.flow.start(site=self.SITE, category=self.category, task_id=self.task_id, orders=orders), orders, [])
        except (PC.PoolError, OSError, ValueError) as e:
            self._down(e)
            return None
        if self._take(step):
            return self._ticket_env()
        return None

    def _ticket_env(self) -> dict[str, str]:
        return {k: v for k, v in self.ticket.env.items() if v and k != "CLAUDE_CONFIG_DIR"}

    def run_cli(self, run, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        from . import poolflow as PF
        if self.ticket is None:
            raise OSError("the Claude pool has no usable in-flight ticket")
        return PF.run_with_ticket(self.ticket.ticket, run, argv, **kwargs)

    def check(self, *, keep: bool = False) -> bool:
        """Is there an account to dispatch with. keep=True: keep the ticket for the run that follows in this process (must `release()` afterwards)."""
        if self.pick() is None:
            return False
        if not keep and not self._ticket_used:
            self.release()
        return True

    def finish_round(self, output: Path, rc: int | None, *, model: str, effort: str, started: bool = True,
                     complete: bool = False) -> None:
        """One CLI round done: accumulate the usage / cost read; settle the job `ok` only if `complete` (session closed out) and successful.
        Account faults (rate limit / auth) are still reported by the watchdog via `limited()` / `auth_failed()`."""
        if self.ticket is None or not started:   # process failed to start: no quota spent, keep the ticket for the next round or the close
            return
        self._ticket_used = True
        if (model, effort) != (self.ticket.model, self.ticket.effort):
            self._mismatch = True                # tier differs from the ticket: don't use this job's usage to calibrate account selection
        result = _result_json(output)
        if result is None:
            return
        self.note_started(*_extract_usage(result))
        if complete and rc == 0 and result.get("is_error") is False and not self._mismatch:
            self._done_ok = True
            self.release()

    def note_started(self, usage: dict | None = None, cost_usd: float | None = None) -> None:
        """A model process really started on this ticket; accumulate usage / cost (cost only for paid tickets). Shared by one-shot (`ClaudeBackend.run`) and `finish_round`."""
        if self.ticket is None:
            return
        self._ticket_used = True
        if usage:
            total = dict(self._usage or {})
            for k, v in usage.items():
                total[k] = total.get(k, 0) + v
            self._usage = total
        if cost_usd is not None and self.ticket.tier == "paid":
            self._cost = (self._cost or 0.0) + cost_usd

    def complete_ok(self) -> None:
        """Job succeeded: settle `ok` (with accumulated usage) and close the ticket."""
        if self.ticket is not None:
            self._done_ok = True
            self.release()

    def release(self) -> bool:
        """Close the ticket at session end: closed out and successful -> `ok` (accumulated usage), else `failed` (never ran = 0 cost; else the cost actually read).
        Pool unreachable -> spool (survives process exit); explicit pool error -> keep for retry; False = something still unsettled."""
        if self.ticket is not None:
            if self._done_ok:
                entry = [self.flow.flow, self.ticket.ticket, "ok", self._usage, self._cost, 0]
            else:
                entry = [self.flow.flow, self.ticket.ticket, "failed", self._usage if self._ticket_used else None,
                         self._cost if self._ticket_used else 0, 0]            # failed rounds that ran also report usage (keeps the pool's quota estimate honest)
            self.ticket, self.account, self._fp = None, "", ""
            self._reset_round_state()
            self._pending.append(entry)
            self.flow.reset()                  # this flow ends here: next pick opens a new one (no report with the old flow id)
        self._settle_pending()
        return not self._pending

    def _settle_pending(self) -> None:
        self._pending = [e for e in self._pending if not self._close(e)]

    #: retries for a settlement the pool explicitly rejects (not unreachable), then log and drop (pool TTL covers it); unlimited retries would stall every pick
    CLOSE_TRIES = 3

    def _close(self, entry: list) -> bool:
        """Settle one ticket: sent / spooled = True; explicit pool error below the cap = False (retry later)."""
        from . import poolflow as PF
        flow, ticket, outcome, usage, cost, tries = entry
        args = {"flow": flow, "ticket": ticket, "outcome": outcome, "usage": usage or None,
                "cost_usd": float(cost) if cost is not None else None}
        try:
            sent = PC.send_or_spool("flow_report", args)
        except PC.PoolError as e:                   # includes rejection over a key: can be re-sent once the key is fixed, give up after three tries
            entry[5] = tries + 1
            if entry[5] >= self.CLOSE_TRIES:
                LOG.warning("pool ticket %s not settled after %d tries (%s), giving up, pool TTL covers it", ticket, entry[5], e)
                PF.forget(ticket)
                return True
            return False
        PF.forget(ticket)
        if not sent.get("sent"):
            LOG.info("pool unreachable, settlement of ticket %s (%s) spooled", ticket, outcome)
        return True

    # ---- account faults: just report to the pool, the pool switches ----
    def _swap(self, outcome: str, until: float | None) -> None:
        """Report limited / auth_failed to the pool: a new ticket (now holding a new account) or wait (record the pool's recovery time). Unreachable = no account for now."""
        from . import poolflow as PF
        old = self.ticket
        cost, usage = self._cost, self._usage
        try:
            orders = self._orders()            # computed first: a failure after a successful report must not lose the new ticket (order_show can raise)
        except (PC.PoolError, OSError, ValueError) as e:      # no order at all (pool down / bad definition): treat as "report failed", close the old ticket and re-report the fault
            self.ticket, self.account, self._fp = None, "", ""
            self._reset_round_state()
            self._settle_failed_swap(old, outcome, until, usage, cost)
            self._down(e)
            return
        avoid = [old.account_id or old.account]
        self.ticket, self.account, self._fp = None, "", ""
        self._reset_round_state()
        try:
            step = self.flow.report(outcome, until=until, usage=usage, cost_usd=cost,
                                    evidence={"family": "claude", "account": old.account_id or old.account,
                                              "outcome": outcome, "until": until})
        except (PC.PoolError, OSError, ValueError) as e:      # report failed: close the old ticket as failed, re-report the account via report_outcome
            self._settle_failed_swap(old, outcome, until, usage, cost)
            self._down(e)
            return
        PF.forget(old.ticket)                  # reported: the pool has the old ticket, nothing later touches it
        try:
            if step.is_ticket:                 # the new ticket must pass the same "usable here / may pay" check (old account stays avoided)
                step = self._vet(step, orders, avoid)
        except (PC.PoolError, OSError, ValueError) as e:      # pool dropped while re-picking: _vet already returned the rejected ticket, nothing to lose
            self._down(e)
            return
        self._take(step)

    def _settle_failed_swap(self, old, outcome: str, until: float | None, usage, cost) -> None:
        """Rate limit / auth failure not reported (pool unreachable / error): no local cooldown. Close the old ticket as failed (with cost / usage, spooled),
        then re-report the account fault with the ticketless `report_outcome` (re-sending flow_report limited would open a ticket nobody takes)."""
        self._pending.append([self.flow.flow, old.ticket, "failed", usage, cost, 0])
        # full account id (claude:claude / claude-api:claude): the short name claude is both a paid slot and the main subscription; the pool would cool the wrong one or reject it
        who = old.account_id or old.account
        evidence = {"family": "claude", "account": who, "outcome": outcome, "until": until}
        if not self.flow.outcome_deferred:     # pool answered after a timeout but unclear whether the report applied: re-report already queued on the pending-reap row, don't send again
            try:
                PC.send_or_spool("report_outcome", evidence)
            except PC.PoolError as e:
                LOG.warning("failed to re-report %s %s to the pool (it may pick this account again): %s", who, outcome, type(e).__name__)
        self.flow.reset()

    def limited(self, until: float | None = None, reason: str = "") -> None:
        """Rate limited: report to the pool (`until` = structured reset time read in the session; None if unread, never pass a guess). The pool returns a new ticket or the all-full recovery time."""
        if self.ticket is None:
            return
        self._swap("limited", max(float(until), self.now() + 60) if until is not None else None)

    def auth_failed(self) -> None:
        if self.ticket is None:
            return
        self._swap("auth_failed", None)

    def next_free_at(self) -> float | None:
        """Earliest time an account is available: ticket in hand -> now; pool says all full -> its recovery time (None if it cannot tell); pool unreachable -> ask again after POOL_RETRY_S.
        Only reads pool answers already known to this object; never opens a ticket just to answer (nobody would close a probe ticket)."""
        if self.ticket is not None:
            return self.now()
        return self._wait_until if self._waited else None


class OneShotAuth(SessionAuth):
    """Account for one-shot `claude -p` calls (`ClaudeBackend.run`): same pool flow, but call site `gideon/claude` and order given by the caller (`chain`).
    One ticket covers account-switch retries within a job: on rate limit / auth failure `limited()` / `auth_failed()` only report; the pool switches and returns a new ticket."""
    HOME = "claude"
    SITE = "gideon/claude"
