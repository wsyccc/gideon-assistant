# -*- coding: utf-8 -*-
"""Tier 3: Claude (`claude -p`), fully on the pool's `model_accounts.pool.pick_for` / `finish`.

- Credentials come from `creds.Creds` (backed by `model_accounts.creds.Creds`, read-only 0600 copies from the NAS); no token -> do not run, never fall back to interactive login.
- Account switching / cooldowns / reserve line (claude:claude 7d >= 90%, decided only in the pool's `reserve.RESERVES`) / quota estimate reservation and settlement
  all belong to the pool `model_accounts.pool.pick_for` + `pool.finish(usage=...)`; no `DEFAULT_ACCOUNTS`, no home-grown account-switch branches.
- Every cloud reasoning tier is permanently capped at `high` (no xhigh / max); `astra` is never used.
- No order defined (`pool.Undefined`) -> `poolpick.ask_owner_for_order` DMs the owner and waits in a thread.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ..dev.quota import AUTH_RE, BANNER_RE, is_cloudflare, parse_banner_reset
from . import modeltiers as MT
from . import poolhost as PH
from . import poolpick as PP
from .base import AgentTask, Attempt, Run, agents_dir, clean_env, default_run, judge, which
from .creds import Creds
from .retire import keep as _keep_active, retired as _retired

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
#: On rate-limit / auth failure claude -p prints only a line or two; rc=0 with longer stdout -> treat as the model's answer, not as account state
BANNER_MAX_CHARS = 400


def classify_failure(text: str) -> str:
    """Failure text of one claude -p run -> rate_limited / transient / auth / failed (reuses the pool's `claudepool.classify_output`)."""
    PH.ensure_installed()
    from model_accounts import pool
    tail = (text or "")[-TAIL:]
    res = pool.classify_output(tail, rc=1, is_error=True)
    oc = str(res.get("outcome") or "failed")
    if oc == "limited":
        return "rate_limited"
    if oc == "auth_failed":
        return "auth"
    if oc == "transient":
        return "transient"
    # fallback for plain-text Cloudflare fragments without a 403 status code
    if is_cloudflare(tail):
        return "transient"
    return "failed"


def account_order(present=None) -> list[str]:
    """Account order: explicit env `GIDEON_CLAUDE_ACCOUNTS` -> pool `balance.env_order()` (env `ACCOUNT_ORDER`; no more DEFAULT_ACCOUNTS)."""
    raw = os.environ.get("GIDEON_CLAUDE_ACCOUNTS", "")
    order = [n.strip() for n in raw.split(",") if n.strip()]
    if not order:
        PH.ensure_installed()
        from model_accounts import balance as BAL
        order = list(BAL.env_order())
    if present is None:
        return order
    return [n for n in order if n in present]


def _normalize_claude_model(model: str) -> str:
    m = MT.cap_cloud_model_suffix(model, "claude")
    low = m.lower()
    if low == "sonnet":
        return "claude-sonnet-5-5"
    if low == "opus":
        return "claude-opus-5-5"
    if low == "haiku":
        return "claude-haiku-4-5"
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


def _extract_usage(stdout: str) -> tuple[dict[str, int] | None, float | None]:
    """If stdout is claude `--output-format json`, extract token usage and total_cost_usd for pool.finish."""
    s = (stdout or "").strip()
    if not s.startswith("{"):
        return None, None
    try:
        d = json.loads(s)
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
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                parsed[dst] = int(v)
        if parsed:
            usage = parsed
    cost = d.get("total_cost_usd")
    cost_usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else None
    return usage, cost_usd


def _merge_env(base: dict[str, str], overlay: dict[str, str]) -> dict[str, str]:
    out = dict(base)
    for k, v in overlay.items():
        if v:
            out[k] = str(v)
        else:
            out.pop(k, None)
    return out


def _fmt_until(ts: float | None) -> str:
    if not ts:
        return "unknown"
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _pool_state_path(custom: Path | str | None = None) -> str | None:
    if custom is not None:
        return str(custom)
    return None


class ClaudeBackend:
    name = "claude"

    def __init__(self, run: Run = default_run, creds: Creds | None = None, cooldowns=None,
                 now=time.time, *, probe_fn=None, orders_file: Path | str | None = None,
                 pool_state: Path | str | None = None, allow_paid: bool = True):
        self.run_ = run
        self._custom_creds = creds is not None
        self.creds = creds or Creds(run=run, now=now)
        self.now = now
        self.probe_fn = probe_fn
        self.orders_file = orders_file
        self.pool_state = pool_state
        self.allow_paid = allow_paid

    def env_for(self, account: str, token: str) -> dict:
        cfg = _claude_home(account)
        env = clean_env()
        env["CLAUDE_CONFIG_DIR"], env["CLAUDE_CODE_OAUTH_TOKEN"] = str(cfg), token
        return env

    def _order_for_task(self, task: AgentTask):
        PH.ensure_installed()
        from model_accounts import modelorder as MO
        if task.claude_model or task.claude_effort:
            m, e = claude_tier(task)
            c = MO.Candidate(model=_normalize_claude_model(m), effort=MT.cap_cloud_effort(e or "high", "claude"))
            return [c]
        return PP.order_for("gideon/claude", task.tier or "default", path=self.orders_file)

    def _claude_opts(self, tok_map: dict[str, str], argv: list[str] | None = None, *,
                     exclude: set[str] | None = None) -> dict:
        order_names = account_order(tok_map) if tok_map else account_order()
        if exclude:
            order_names = [n for n in order_names if n not in exclude and f"claude:{n}" not in exclude]
        opts: dict = {
            "token_source": tok_map if (self._custom_creds or tok_map) else "store",
            "config_dir": lambda acct: str(_claude_home(acct)),
            "order": order_names,
            "no_keys": not self.allow_paid,
        }
        if argv:
            opts["argv"] = list(argv)
        if self.probe_fn is not None:
            opts["probe_fn"] = self.probe_fn
        if self.pool_state is not None:
            from model_accounts import claudepool as CP
            opts["state"] = CP.load(str(self.pool_state))
        return opts

    def run(self, task: AgentTask, *, cwd: Path, **_):
        PH.ensure_installed()
        from model_accounts import pool
        exe = which("claude", "CLAUDE_BIN")
        if not exe:
            return Attempt(self.name, "unavailable", "claude not found")
        toks = _keep_active("claude", self.creds.get().get("claude") or {}, self.now())
        if not toks and (gone := _retired("claude", "", self.now())):     # retired: skip this slot; never fall back to re-probing the store / asking the owner for an order
            return Attempt(self.name, "unavailable", f"Claude retired: {gone}")
        try:
            order = self._order_for_task(task)
        except Exception as e:
            return Attempt(self.name, "unavailable", f"model order error: {e}")
        if not order:
            PP.ask_owner_for_order("gideon/claude", task.tier or "default", task_id=task.name, where="gideon/claude")
            return Attempt(self.name, "unavailable", "model order undefined (Undefined); owner DMed, waiting for a reply")

        if not toks and not self.allow_paid:
            return Attempt(self.name, "unavailable", "no usable Claude setup-token in the source of truth"
                           + (f"({self.creds.note})" if self.creds.note else ""))
        if not toks and self._custom_creds:
            return Attempt(self.name, "unavailable", "no usable Claude setup-token in the source of truth"
                           + (f"({self.creds.note})" if self.creds.note else ""))

        tok_map = {a: str(r.get("token") or "") for a, r in toks.items() if isinstance(r, dict) and r.get("token")}
        notes: list[str] = []
        avoid: list[str] = []
        last: Attempt | None = None
        tries = 0
        refreshed = False

        while tries < task.max_claude_attempts:
            tok_map = _keep_active("claude", tok_map, self.now())      # a retry that crosses the retirement instant does not start either
            if not tok_map and (gone := _retired("claude", "", self.now())):
                return Attempt(self.name, "unavailable", f"Claude retired: {gone}")
            base_argv = argv_for(exe, task, model=order[0].model, effort=order[0].effort)
            claude_opts = self._claude_opts(tok_map, argv=base_argv, exclude=set(avoid))
            picked = PP.pick_task(
                "gideon/claude",
                task.tier or "default",
                task_id=task.name,
                order=order,
                caller=f"gideon/claude/{task.name}",
                claude=claude_opts,
                now=self.now(),
                orders_file=self.orders_file,
            )
            if isinstance(picked, pool.Undefined):
                PP.ask_owner_for_order("gideon/claude", task.tier or "default", task_id=task.name, where="gideon/claude")
                return Attempt(self.name, "unavailable", "model order undefined (Undefined); owner DMed, waiting for a reply")
            if isinstance(picked, pool.Wait):
                reasons = "; ".join(f"{k}:{v}" for k, v in (picked.reasons or {}).items())[:300]
                msg = f"pool Wait (earliest {_fmt_until(picked.until)}): {reasons}"
                if notes:
                    msg = ";".join(notes) + " | " + msg
                return Attempt(self.name, "rate_limited", msg)
            if isinstance(picked, pool.External):
                return Attempt(self.name, "unavailable", f"order slot is an external model {picked.candidate.model}")

            # got a Ticket
            tries += 1
            acct = picked.choice.name
            acct_id = picked.choice.account
            run_argv = list(picked.choice.argv) if getattr(picked.choice, "argv", None) else argv_for(
                exe, task, model=picked.candidate.model, effort=picked.candidate.effort
            )
            env = _merge_env(clean_env(), picked.choice.full_env())
            try:
                p = self.run_(run_argv, capture_output=True, text=True, env=env,
                              timeout=task.timeout_sec, cwd=str(cwd), stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                try:
                    PP.finish_ticket(picked, {"outcome": "failed", "reason": "timeout"}, claude=claude_opts, now=self.now())
                except (OSError, RuntimeError, ValueError, LookupError, TypeError):
                    pass
                return Attempt(self.name, "timeout", f"account={acct} exceeded {task.timeout_sec}s")

            out = (p.stdout or "") + (p.stderr or "")
            usage, cost_usd = _extract_usage(p.stdout or "")
            if judge(task, p.stdout or "")[0]:
                try:
                    PP.finish_ticket(picked, {"outcome": "ok"}, claude=claude_opts,
                                     usage=usage, cost_usd=cost_usd, now=self.now())
                except (OSError, RuntimeError, ValueError, LookupError, TypeError):
                    pass
                return Attempt(self.name, "ok",
                               f"account={acct} model={picked.candidate.model}/{picked.candidate.effort} attempt {tries}"), p.stdout

            # long rc=0 output is the model's own answer (just badly formatted): judge account state from stderr only
            answer = p.returncode == 0 and len((p.stdout or "").strip()) > BANNER_MAX_CHARS
            check_text = (p.stderr or "") if answer else out
            classified = pool.classify_output(check_text[-TAIL:], rc=p.returncode,
                                              is_error=(p.returncode != 0 or not answer), account=acct_id)
            oc = str(classified.get("outcome") or "failed")
            if oc == "failed" and is_cloudflare(check_text[-TAIL:]):
                oc = "transient"
                classified = {"outcome": "transient", "reason": "Cloudflare 临时拦截"}   # shared tag (dev/quota.CF_BLOCK_TAG), kept verbatim
            kind = {"limited": "rate_limited", "auth_failed": "auth", "transient": "transient"}.get(oc, "failed")
            last = Attempt(self.name, kind, f"account={acct} " + out.strip()[-200:])

            if oc == "limited":
                # fill in the banner reset time for the pool cooldown
                if not classified.get("until"):
                    reset = parse_banner_reset(check_text[-TAIL:], now=datetime.fromtimestamp(self.now(), timezone.utc))
                    if reset is not None:
                        classified = dict(classified, until=reset.timestamp())
                try:
                    PP.finish_ticket(picked, classified, claude=claude_opts,
                                     usage=usage, cost_usd=cost_usd, now=self.now())
                except (OSError, RuntimeError, ValueError, LookupError, TypeError):
                    pass
                avoid.append(acct_id)
                notes.append(f"{acct}: rate limited")
                continue

            if oc == "auth_failed":
                if not refreshed:
                    refreshed = True
                    new_toks = _keep_active("claude", self.creds.get(force=True).get("claude") or {}, self.now())
                    new_row = new_toks.get(acct)
                    if isinstance(new_row, dict) and new_row.get("token") and new_row.get("fp") != picked.choice.token_fp:
                        tok_map = {a: str(r.get("token") or "") for a, r in new_toks.items()
                                   if isinstance(r, dict) and r.get("token")}
                        # token changed: close the old ticket without cooling the new token, ask the pool again
                        try:
                            PP.finish_ticket(picked, {"outcome": "failed", "reason": "token refreshed"},
                                             claude=claude_opts, now=self.now())
                        except (OSError, RuntimeError, ValueError, LookupError, TypeError):
                            pass
                        continue
                try:
                    PP.finish_ticket(picked, classified, claude=claude_opts, now=self.now())
                except (OSError, RuntimeError, ValueError, LookupError, TypeError):
                    pass
                avoid.append(acct_id)
                notes.append(f"{acct}: auth failed")
                continue

            try:
                PP.finish_ticket(picked, classified, claude=claude_opts,
                                 usage=usage, cost_usd=cost_usd, now=self.now())
            except (OSError, RuntimeError, ValueError, LookupError, TypeError):
                pass
            break

        if last is None:
            return Attempt(self.name, "unavailable", "; ".join(notes) or "no usable account")
        if notes:
            last.detail = (";".join(notes) + " | " + last.detail).strip()
        return last

    def status(self) -> list[dict]:
        PH.ensure_installed()
        from model_accounts import claudepool as CP
        toks = self.creds.get().get("claude") or {}
        st = CP.load(str(self.pool_state) if self.pool_state else None)
        cds = st.get("cooldowns") or {}
        out = []
        for acct in account_order(toks):
            t = toks[acct]
            fp = str(t.get("fp") or "")
            row = cds.get(f"claude:{acct}") if isinstance(cds.get(f"claude:{acct}"), dict) else {}
            cd = row.get("all") if isinstance(row.get("all"), dict) else None
            active = (cd is not None and float(cd.get("until") or 0) > self.now()
                      and (not cd.get("fp") or not fp or cd.get("fp") == fp))
            # Status values stay Chinese: a data contract parsed by services/android_checkin (alex_agent.chain_usable).
            out.append({
                "account": acct,
                "fp": fp[:8],
                "体检(真源)": t.get("check_state", ""),
                "state": (f"冷却到 {_fmt_until(cd['until'])}({str(cd.get('reason') or '')[:60]})"
                          if active else "可用"),
            })
        return out


class SessionAuth:
    """Claude account for long sessions (dispatch dev sessions): via the pool `pool.pick_for` / `finish`.

    - fixed config dir `claude-home/dispatch`;
    - `pick()` asks the pool for a `Ticket` and returns the child-process auth env (token only via env, never printed);
      whole chain unavailable (`pool.Wait`) records `wait_until` and returns None; `Undefined` DMs the owner and returns None;
    - `limited(until, reason)` / `auth_failed()` / `finish_ok()` report back via `pool.finish`;
    - `next_free_at()` returns the pool `Wait.until` (`now` if an account is free right now).
    """

    HOME = "dispatch"

    def __init__(self, creds: Creds | None = None, cooldowns=None, now=time.time, *,
                 category: str = "claude", task_id: str = "", probe_fn=None,
                 orders_file: Path | str | None = None, pool_state: Path | str | None = None,
                 allow_paid: bool = True):
        self._custom_creds = creds is not None
        self.creds = creds or Creds(now=now)
        self.now = now
        self.category = category
        self.task_id = task_id
        self.probe_fn = probe_fn
        self.orders_file = orders_file
        self.pool_state = pool_state
        self.allow_paid = allow_paid
        self.account = ""
        self._fp = ""
        self.ticket = None
        self._wait_until: float | None = None
        self.wait_reasons: dict[str, str] = {}

    @staticmethod
    def config_dir() -> Path:
        cfg = agents_dir() / "claude-home" / SessionAuth.HOME
        cfg.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(cfg.parent, 0o700)
        return cfg

    def _tokens(self, force: bool = False) -> dict:
        return _keep_active("claude", self.creds.get(force=force).get("claude") or {}, self.now())

    def _claude_opts(self, tok_map: dict[str, str]) -> dict:
        opts: dict = {
            "token_source": tok_map if (self._custom_creds or tok_map) else "store",
            "config_dir": str(self.config_dir()),
            "order": account_order(tok_map) if tok_map else account_order(),
            "no_keys": not self.allow_paid,
        }
        if self.probe_fn is not None:
            opts["probe_fn"] = self.probe_fn
        if self.pool_state is not None:
            from model_accounts import claudepool as CP
            opts["state"] = CP.load(str(self.pool_state))
        return opts

    def pick(self) -> dict | None:
        """Ask the pool for an account -> auth env for the child process; Wait / Undefined -> None."""
        PH.ensure_installed()
        from model_accounts import pool
        toks = self._tokens()
        tok_map = {a: str(r.get("token") or "") for a, r in toks.items() if isinstance(r, dict) and r.get("token")}
        if not tok_map and (gone := _retired("claude", "", self.now())):   # retired: never fall back to re-probing the store
            self.account, self._fp, self.ticket, self._wait_until = "", "", None, None
            self.wait_reasons = {"claude": f"retired: {gone}"}
            return None
        if not tok_map and self._custom_creds:
            self.account, self._fp, self.ticket, self._wait_until = "", "", None, None
            return None
        claude_opts = self._claude_opts(tok_map)
        picked = PP.pick_task(
            "gideon/dispatch",
            self.category,
            task_id=self.task_id,
            caller="gideon/dispatch",
            claude=claude_opts,
            now=self.now(),
            orders_file=self.orders_file,
        )
        if isinstance(picked, pool.Undefined):
            PP.ask_owner_for_order("gideon/dispatch", self.category, task_id=self.task_id, where="gideon/dispatch")
            self.account, self._fp, self.ticket, self._wait_until = "", "", None, None
            return None
        if isinstance(picked, pool.Wait):
            self.account, self._fp, self.ticket = "", "", None
            self._wait_until = picked.until
            self.wait_reasons = dict(picked.reasons or {})
            return None
        if isinstance(picked, pool.Ticket):
            self.ticket = picked
            self.account = picked.choice.name
            self._fp = str((toks.get(self.account) or {}).get("fp") or getattr(picked.choice, "token_fp", "") or "")
            self._wait_until = None
            self.wait_reasons = {}
            return {k: v for k, v in picked.choice.full_env().items() if v and k != "CLAUDE_CONFIG_DIR"}
        self.account, self._fp, self.ticket = "", "", None
        return None

    def limited(self, until: float, reason: str = "") -> None:
        if not self.ticket:
            return
        toks = self._tokens()
        tok_map = {a: str(r.get("token") or "") for a, r in toks.items() if isinstance(r, dict) and r.get("token")}
        try:
            PP.finish_ticket(
                self.ticket,
                {"outcome": "limited", "until": max(float(until), self.now() + 60), "reason": reason or "session hit rate limit"},
                claude=self._claude_opts(tok_map),
                now=self.now(),
            )
        finally:
            self.ticket = None

    def auth_failed(self) -> None:
        if not self.ticket:
            return
        new = self._tokens(force=True).get(self.account)
        toks = self._tokens()
        tok_map = {a: str(r.get("token") or "") for a, r in toks.items() if isinstance(r, dict) and r.get("token")}
        try:
            if isinstance(new, dict) and new.get("fp") and new.get("fp") != self._fp:
                PP.finish_ticket(self.ticket, {"outcome": "failed", "reason": "token refreshed"},
                                 claude=self._claude_opts(tok_map), now=self.now())
            else:
                PP.finish_ticket(self.ticket, {"outcome": "auth_failed", "reason": "session auth failed"},
                                 claude=self._claude_opts(tok_map), now=self.now())
        finally:
            self.ticket = None

    def finish_ok(self, *, usage: dict | None = None, cost_usd: float | None = None) -> None:
        if not self.ticket:
            return
        toks = self._tokens()
        tok_map = {a: str(r.get("token") or "") for a, r in toks.items() if isinstance(r, dict) and r.get("token")}
        try:
            PP.finish_ticket(self.ticket, {"outcome": "ok"}, claude=self._claude_opts(tok_map),
                             usage=usage, cost_usd=cost_usd, now=self.now())
        finally:
            self.ticket = None

    def next_free_at(self) -> float | None:
        """Earliest time an account is free (free now -> now); all cooling down -> pool Wait.until; no accounts at all -> None."""
        if self._wait_until is not None:
            return self._wait_until
        PH.ensure_installed()
        from model_accounts import claudepool as CP
        toks = self._tokens()
        if not toks:
            return None
        st = CP.load(str(self.pool_state) if self.pool_state else None)
        cds = st.get("cooldowns") or {}
        times = []
        for acct in account_order(toks):
            fp = str((toks[acct] or {}).get("fp") or "")
            row = cds.get(f"claude:{acct}") if isinstance(cds.get(f"claude:{acct}"), dict) else {}
            cd = row.get("all") if isinstance(row.get("all"), dict) else None
            if isinstance(cd, dict) and float(cd.get("until") or 0) > self.now() and (
                not cd.get("fp") or not fp or cd.get("fp") == fp
            ):
                times.append(float(cd["until"]))
            else:
                times.append(self.now())
        return min(times) if times else None
