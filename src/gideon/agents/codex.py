# -*- coding: utf-8 -*-
"""Tier 2: Codex (`codex exec`), fully on the pool's `model_accounts.codexpool.pick` / `report`.

- Account switching / zero-token quota reads / real server-side reset cooldowns / paid slots (`CODEX_API_KEY` + dedicated CODEX_HOME) all belong to `codexpool`;
  no more `DEFAULT_ACCOUNTS` and no more fixed 1-hour cooldowns from `agents/cooldown.py`.
- Subscription slots still build a throwaway 0700 CODEX_HOME per call + managed `auth.json` (refresh token always empty) + a dead refresh URL + Gideon's read-only sandbox `config.toml`;
  paid slots use `CODEX_API_KEY` from `Choice.full_env()` + the dedicated `Choice.home`.
- Every cloud reasoning tier is permanently capped at `high` (no xhigh / max); codex max `gpt-6.2-sol high` (chores `gpt-6-luna`); `astra` is never used.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import modeltiers as MT
from . import poolhost as PH
from .base import AgentTask, Attempt, Run, agents_dir, clean_env, default_run, which, write_private
from .creds import Creds, fingerprint

#: If codex ever tries to refresh, the request goes here (local discard port, nobody listening)
DEAD_REFRESH_URL = "http://127.0.0.1:9/gideon-never-refresh"
#: Minimum remaining lifetime of an access_token before use (plus the task timeout)
MIN_LEFT_S = 30 * 60
READ_PROFILE = "gideon_read"
#: Extensions disabled for read-only / tool-less tasks (codex ignores unknown names, no error)
OFF_FEATURES = ("apps", "browser_use", "browser_use_external", "browser_use_full_cdp_access", "computer_use",
                "in_app_browser", "image_generation", "plugins", "remote_plugin", "plugin_sharing", "view_image",
                "multi_agent", "multi_agent_v2", "hooks", "skill_mcp_dependency_install", "tool_suggest",
                "skill_search", "memories", "realtime_conversation", "worktrees")
NO_SHELL = ("shell_tool", "unified_exec")
#: Owner PID recorded in each throwaway CODEX_HOME; if the owner is kill -9 / SIGTERMed the finally block never runs, so the next call cleans up from this
OWNER_FILE = "gideon-owner.pid"
#: How long a leftover dir without an owner record lives before it counts as dead
ORPHAN_AGE_S = 3600


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep_stale_homes(root: Path, now: float) -> list[str]:
    """Delete throwaway CODEX_HOMEs whose owner process is gone (they contain an access_token)."""
    gone = []
    for d in root.iterdir() if root.is_dir() else []:
        if not d.is_dir() or d.is_symlink():
            continue
        try:
            pid = int((d / OWNER_FILE).read_text(encoding="utf-8").strip())
            dead = pid != os.getpid() and not _alive(pid)
        except (OSError, ValueError):
            try:
                dead = now - d.stat().st_mtime > ORPHAN_AGE_S
            except OSError:
                continue
        if dead:
            shutil.rmtree(d, ignore_errors=True)
            gone.append(d.name)
    return gone


def _q(s: str) -> str:
    return json.dumps(str(s), ensure_ascii=False)


def tmp_roots() -> list[str]:
    cands = ["/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp", tempfile.gettempdir()]
    out = []
    for c in cands:
        try:
            r = str(Path(c).resolve())
        except OSError:
            continue
        if Path(r).is_dir() and r not in out:
            out.append(r)
    return out


def _is_ancestor_or_same(a: str, b: str) -> bool:
    a, b = a.rstrip("/") or "/", b.rstrip("/") or "/"
    return b == a or b.startswith(a + "/")


def install_dir(exe: str) -> str:
    """codex itself must be readable inside the sandbox (Linux bubblewrap re-execs it there). Returns the install dir to allow; unsuitable -> ""."""
    real = Path(exe).resolve().parent
    d = real.parent if real.name == "bin" else real
    if str(d) in ("/", str(Path.home())) or Path.home().resolve() == d:
        return ""
    return str(d)


def config_toml(task: AgentTask, cwd: Path, codex_dir: str) -> str:
    cwd_s = str(Path(cwd).resolve())
    web = "live" if task.web and task.tools == "none" else "disabled"
    lines = ['approval_policy = "never"', 'cli_auth_credentials_store = "file"', f'web_search = "{web}"']
    if task.tools == "device":
        lines.append('default_permissions = ":danger-full-access"')
    elif task.tools == "write":
        lines.append('default_permissions = ":workspace"')
    else:
        lines.append(f'default_permissions = "{READ_PROFILE}"')
    lines += ["", "[shell_environment_policy]", 'inherit = "core"', "", "[features]"]
    off = list(OFF_FEATURES) + (list(NO_SHELL) if task.tools == "none" else [])
    if task.tools == "inspect":
        off.remove("view_image")
    lines += [f"{f} = false" for f in off]
    if task.read_only:
        lines += ["", f"[permissions.{READ_PROFILE}.filesystem]", '":minimal" = "read"']
        if codex_dir:
            lines.append(f'{_q(codex_dir)} = "read"')
        for t in tmp_roots():
            if not _is_ancestor_or_same(t, cwd_s) and not (codex_dir and _is_ancestor_or_same(t, codex_dir)):
                lines.append(f'{_q(t)} = "deny"')
        lines.append(f'{_q(cwd_s)} = "read"')
        if task.tools == "inspect":
            for d in task.add_dirs:
                lines.append(f'{_q(str(Path(d).expanduser().resolve()))} = "read"')
            for f in task.deny_paths:
                p = Path(f).expanduser()
                if not p.is_symlink():
                    lines.append(f'{_q(str(p.resolve()))} = "deny"')
        lines += ["", f"[permissions.{READ_PROFILE}.network]", "enabled = false"]
    return "\n".join(lines) + "\n"


def managed_auth(row: dict, now: float) -> dict:
    """Managed auth.json: refresh token always empty; last_refresh is a fixed instant."""
    last = row.get("last_refresh") or datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return {"auth_mode": "chatgptAuthTokens", "OPENAI_API_KEY": None,
            "tokens": {"id_token": row.get("id_token", ""), "access_token": row["access_token"],
                       "refresh_token": "", "account_id": row["account_id"]},
            "last_refresh": last}


def parse_jsonl(stdout: str) -> tuple[list[str], str, bool]:
    """codex exec --json event stream -> (assistant message, raw failure text, whether a turn completed)."""
    msgs, fails, done = [], [], False
    for raw in (stdout or "").splitlines():
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            if raw.strip():
                fails.append(raw.strip())
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        if kind == "turn.completed":
            done = True
        elif kind in ("turn.failed", "error"):
            fails.append(json.dumps(ev, ensure_ascii=False))
        elif kind == "item.completed" and item.get("type") == "agent_message" and str(item.get("text") or "").strip():
            msgs.append(str(item["text"]))
        elif kind == "item.completed" and item.get("type") in ("error", "failure"):
            fails.append(json.dumps(item, ensure_ascii=False))
    return msgs, "\n".join(fails), done


def parse_usage(stdout: str) -> dict[str, int] | None:
    """Extract token usage from the `turn.completed` event of codex exec `--json`."""
    usage: dict[str, int] = {}
    for raw in (stdout or "").splitlines():
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
            u = ev["usage"]
            for src, dst in (("input_tokens", "input"), ("output_tokens", "output"),
                             ("cached_input_tokens", "cache_read")):
                v = u.get(src)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                    usage[dst] = usage.get(dst, 0) + int(v)
    return usage or None


def classify(text: str, *, account: str = "codex:codex") -> str:
    """Classify codex failure text (reuses the pool's `model_accounts.codexpool.classify`) -> rate_limited / auth / failed."""
    PH.ensure_installed()
    from model_accounts import codexpool as CXP
    kind = CXP.classify(account, text or "")
    if kind == "limited":
        return "rate_limited"
    if kind == "auth_failed":
        return "auth"
    # Account-level failures the pool vocabulary misses (revoked / org restriction codex_byok_restricted / out of credit): single vocabulary source `acctfault`
    from .acctfault import AUTH, LIMITED, account_fault
    return {LIMITED: "rate_limited", AUTH: "auth"}.get(account_fault(text), "failed")


def _fmt(ts: float | None) -> str:
    if not ts:
        return "unknown"
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


class _PoolAccount:
    """Account duck-type for `model_accounts.codexpool.pick` (name / home / logged_in); availability judged from Gideon-managed credentials."""
    __slots__ = ("name", "home", "logged_in")

    def __init__(self, name: str, home: str, logged_in: bool):
        self.name = name
        self.home = home
        self.logged_in = logged_in


def _pool_accounts_from_rows(rows: dict, now: float, need_s: float):
    """Turn Gideon creds codex rows into the pool account list (drops near-expiry access_tokens; retired accounts are never handed out, see `retire.py`)."""
    from .retire import keep
    rows = keep("codex", rows, now)
    PH.ensure_installed()
    from model_accounts import codexauto as CA
    names_env = os.environ.get("GIDEON_CODEX_ACCOUNTS", "")
    preferred = [n.strip() for n in names_env.split(",") if n.strip()]
    if not preferred:
        preferred = [a.name for a in CA.parse_accounts()]
    order = [n for n in preferred if n in rows] + [n for n in sorted(rows) if n not in preferred]
    out = []
    for name in order:
        row = rows[name]
        exp = float(row.get("access_exp") or 0)
        usable = bool(row.get("access_token")) and (exp - now >= need_s)
        out.append(_PoolAccount(name=name, home=str(agents_dir() / "codex-slot" / name), logged_in=usable))
    return out


class CodexBackend:
    name = "codex"

    def __init__(self, run: Run = default_run, creds: Creds | None = None, cooldowns=None,
                 now=time.time, *, allow_paid: bool = True, snapshot_fn=None, health_path: Path | None = None):
        self.run_ = run
        self._custom_creds = creds is not None
        self.creds = creds or Creds(run=run, now=now)
        self.now = now
        self.allow_paid = allow_paid
        self.snapshot_fn = snapshot_fn
        self.health_path = health_path

    def _load_health(self) -> dict:
        PH.ensure_installed()
        from model_accounts import codexauto as CA
        if self.health_path is not None:
            return CA.load_health(str(self.health_path))
        return CA.load_health()

    def _report(self, choice, outcome: str, *, reason: str = "") -> None:
        PH.ensure_installed()
        from model_accounts import codexpool as CXP
        if self.health_path is not None:
            # isolate the cooldown ledger in tests
            from model_accounts import codexauto as CA
            if choice.tier == CXP.TIER_SUB and outcome in ("limited", "auth_failed"):
                CA.mark_limited(choice.name, until=self.now() + CXP.COOLDOWN_S, reason=reason,
                                health_path=str(self.health_path), now=self.now())
                return
            if choice.tier == CXP.TIER_SUB and outcome == "ok":
                CA.clear_limited(choice.name, health_path=str(self.health_path))
                return
        kw: dict = {"text": reason, "now": self.now()}
        if choice.key_sha:
            kw["key_sha"] = choice.key_sha
        if self._custom_creds:
            # no real zero-token network reads in tests
            kw["reader"] = lambda _home: {"state": "unknown", "reason": "test"}
        CXP.report(choice.account, outcome, **kw)

    def _once(self, exe: str, task: AgentTask, cwd: Path, *, row: dict | None,
              choice, model: str, effort: str) -> tuple[Attempt, str]:
        root = agents_dir() / "codex-run"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(root, 0o700)
        sweep_stale_homes(root, time.time())
        home = root / uuid.uuid4().hex[:12]
        home.mkdir(mode=0o700)
        try:
            (home / OWNER_FILE).write_text(str(os.getpid()), encoding="utf-8")
            write_private(home / "config.toml", config_toml(task, cwd, install_dir(exe)))
            env = clean_env()
            auth_text = ""
            if getattr(choice, "tier", "subscription") == "paid":
                # paid slot: CODEX_API_KEY from the pool Choice.full_env() + dedicated dir (never writes a subscription auth.json)
                for k, v in choice.full_env().items():
                    if v:
                        env[k] = str(v)
                    else:
                        env.pop(k, None)
                # keep the throwaway CODEX_HOME holding the read-only config.toml, or write into Choice.home
                env["CODEX_HOME"] = str(home)
            else:
                auth_text = json.dumps(managed_auth(row, self.now()))
                write_private(home / "auth.json", auth_text)
                env["CODEX_HOME"] = str(home)
                env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"] = DEAD_REFRESH_URL

            argv = [exe, "exec", "-C", str(cwd), "--skip-git-repo-check", "--ephemeral", "--ignore-rules"]
            argv += ["-m", model]
            if effort:
                argv += ["-c", f'model_reasoning_effort="{effort}"']
            for img in task.images:
                argv += ["-i", str(img)]
            argv.append("--json")
            argv.append("-")
            try:
                p = self.run_(argv, input=task.prompt, capture_output=True, text=True, env=env,
                              timeout=task.timeout_sec, cwd=str(cwd), start_new_session=True)
            except subprocess.TimeoutExpired:
                return Attempt(self.name, "timeout", f"exceeded {task.timeout_sec}s"), ""
            msgs, fails, done = parse_jsonl(p.stdout or "")
            note = ""
            if auth_text:
                try:
                    if fingerprint((home / "auth.json").read_text(encoding="utf-8")) != fingerprint(auth_text):
                        note = "; ⚠ codex rewrote auth.json (it held no refresh token; the source of truth is unaffected)"
                except OSError:
                    pass
            if p.returncode == 0 and msgs:
                return Attempt(self.name, "ok", note), "\n".join(msgs)
            why = (fails + "\n" + (p.stderr or "")).strip()
            return Attempt(self.name, classify(why), why[-300:] + note), ""
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def run(self, task: AgentTask, *, cwd: Path, **_):
        PH.ensure_installed()
        from model_accounts import codexpool as CXP
        exe = which("codex", "GIDEON_CODEX_BIN")
        if not exe:
            return Attempt(self.name, "unavailable", "codex not found")
        if task.read_only and not install_dir(exe):
            return Attempt(self.name, "unavailable", f"codex is installed at {exe}; that install dir is unsuitable for the read-only allowlist")
        try:
            tier = MT.resolve("codex", task.tier)
        except MT.ModelTierError as e:
            return Attempt(self.name, "unavailable", str(e))
        model = task.codex_model or tier.model
        effort = MT.cap_cloud_effort(task.codex_effort or tier.effort, "codex")
        if not model:
            return Attempt(self.name, "unavailable", f"tier codex.{task.tier} has no model name (models set codex.{task.tier} --model ...)")
        bad = MT.check_cloud_model_allowed(model)
        if bad:
            return Attempt(self.name, "unavailable", bad)

        rows = self.creds.get().get("codex") or {}
        if not rows and self._custom_creds:
            return Attempt(self.name, "unavailable", "no usable Codex account in the source of truth" + (f" ({self.creds.note})"
                                                                              if self.creds.note else ""))
        need = max(MIN_LEFT_S, task.timeout_sec + 15 * 60)
        avoid: list[str] = []
        notes: list[str] = []
        limited = False
        refreshed = False

        for _ in range(max(len(rows), 1) + 3):
            accounts = _pool_accounts_from_rows(rows, self.now(), need) if rows else None
            snap_fn = self.snapshot_fn
            if snap_fn is None and self._custom_creds:
                # unit tests with injected creds skip the real zero-token read
                snap_fn = lambda live: {n: {"state": "unknown", "reason": "test"} for n, _h in live}
            picked = CXP.pick(
                caller=f"gideon/runner/{task.name}",
                allow_paid=self.allow_paid and not self._custom_creds,
                avoid=avoid,
                no_keys=not (self.allow_paid and not self._custom_creds),
                now=self.now(),
                accounts=accounts,
                snapshot_fn=snap_fn,
                health=self._load_health(),
            )
            if isinstance(picked, CXP.Wait):
                reasons = "; ".join(f"{k}:{v}" for k, v in (picked.reasons or {}).items())[:300]
                msg = f"pool Wait (earliest {_fmt(picked.until)}): {reasons}"
                if notes:
                    msg = ";".join(notes) + " | " + msg
                return Attempt(self.name, "rate_limited" if (limited or picked.until) else "unavailable", msg)

            acct = picked.name
            row = rows.get(acct) if picked.tier == CXP.TIER_SUB else None
            if picked.tier == CXP.TIER_SUB and not row:
                avoid.append(picked.account)
                notes.append(f"{acct}: missing credential row")
                continue

            att, text = self._once(exe, task, cwd, row=row, choice=picked, model=model, effort=effort)
            if att.status == "ok":
                try:
                    self._report(picked, "ok")
                except (OSError, RuntimeError, ValueError, LookupError, TypeError):
                    pass
                att.detail = f"account={acct} tier={picked.tier} model={model}/{effort or 'default'}" + att.detail
                return att, text

            if att.status == "rate_limited":
                limited = True
                try:
                    self._report(picked, "limited", reason=att.detail[:200])
                except (OSError, RuntimeError, ValueError, LookupError, TypeError):
                    pass
                avoid.append(picked.account)
                notes.append(f"{acct}: rate limited")
                continue

            if att.status == "auth":
                if picked.tier == CXP.TIER_SUB and not refreshed:
                    refreshed = True
                    new_rows = self.creds.get(force=True).get("codex") or {}
                    new = new_rows.get(acct)
                    if new and row and new.get("fp") != row.get("fp"):
                        rows = new_rows
                        continue
                try:
                    self._report(picked, "auth_failed", reason=att.detail[:200])
                except (OSError, RuntimeError, ValueError, LookupError, TypeError):
                    pass
                avoid.append(picked.account)
                notes.append(f"{acct}: auth failed")
                continue

            att.detail = f"account={acct} " + att.detail
            return att

        return Attempt(self.name, "rate_limited" if limited else "unavailable", "; ".join(notes) or "no usable account")

    def status(self) -> list[dict]:
        PH.ensure_installed()
        from model_accounts import codexauto as CA
        data = self.creds.get()
        rows = data.get("codex") or {}
        health = self._load_health()
        accts = (health.get("accounts") or {}) if isinstance(health, dict) else {}
        # Status values stay Chinese: a data contract parsed by services/android_checkin (alex_agent.chain_usable).
        out = []
        for acct in sorted(rows):
            row = rows[acct]
            h = accts.get(acct) if isinstance(accts.get(acct), dict) else {}
            until = float(h.get("limited_until") or 0)
            left = float(row.get("access_exp") or 0) - self.now()
            out.append({
                "account": acct,
                "fp": str(row.get("fp") or "")[:8],
                "access_left_days": round(left / 86400, 1),
                "refresh_state(真源)": row.get("refresh_state", ""),
                "state": (f"冷却到 {_fmt(until)}({str(h.get('reason') or '')[:60]})" if until > self.now()
                          else "可用" if left > MIN_LEFT_S else "access_token 快过期"),
            })
        return out
