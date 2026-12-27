# -*- coding: utf-8 -*-
"""Tier 2: Codex (`codex exec`); picking accounts / reporting outcomes all go through the pool interface `pick_family` / `report_outcome` (`poolcodex`).

- Which account, switching, cooldowns, paid slots (API key) are all decided by the pool; Gideon only starts the process, judges output and reports back.
  No `DEFAULT_ACCOUNTS`, no fetching tokens from the NAS DB, no generating / caching auth.json: credential files are pushed to this machine by the pool
  (friday fleet-push); each call builds a throwaway 0700 CODEX_HOME and only symlinks the pool-delivered `auth.json` into it (`poolcodex.link_auth`)
  + a dead refresh URL + Gideon's read-only sandbox `config.toml`; paid slots use the env given by the pool (`CODEX_API_KEY`).
- Every cloud reasoning tier is permanently capped at `high` (no xhigh / max), `astra` is never used; which model to use comes only from the tier table (`modeltiers`).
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

from . import codexbin as CB
from . import codexfault as CF
from . import modeltiers as MT
from . import poolclient as PC
from . import poolcodex as PX
from .base import AgentTask, Attempt, Run, agents_dir, clean_env, default_run, which, write_private
from .creds import purge_legacy_copies

#: If codex ever tries to refresh, the request goes here (local discard port, nobody listening; the pool-delivered auth.json has no refresh token)
DEAD_REFRESH_URL = PX.DEAD_REFRESH_URL
#: Internal state of `_once`: the pool-delivered credential file hasn't arrived here / can't be symlinked (a local delivery problem: don't report
#: to the pool, don't treat the account as broken), try the next account
NO_CRED = "no_cred"
#: Max account picks per run (rate limit / auth failure / missing local credential = avoid it and pick again; usually three per vendor, with margin)
MAX_PICKS = 8
READ_PROFILE = "gideon_read"
#: Extensions disabled for read-only / tool-less tasks (codex ignores unknown names, no error)
OFF_FEATURES = ("apps", "browser_use", "browser_use_external", "browser_use_full_cdp_access", "computer_use",
                "in_app_browser", "image_generation", "plugins", "remote_plugin", "plugin_sharing", "view_image",
                "multi_agent", "multi_agent_v2", "hooks", "skill_mcp_dependency_install", "tool_suggest",
                "skill_search", "memories", "realtime_conversation", "worktrees")
NO_SHELL = ("shell_tool", "unified_exec")
#: Internal state of `_once`: the local codex binary crashed (SIGILL), not the account's fault (`codexbin`)
BROKEN = CB.BROKEN
#: Internal state of `_once`: the local sandbox / execution environment won't start (`codexfault`), not the account's fault either
LOCAL_FAULT = "local_fault"
#: Tool tiers that can be rerun as is after self-healing a crash (no side effects)
RETRY_SAFE_TOOLS = ("none", "read", "search")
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


def launch_path(exe: str, task: AgentTask) -> str:
    """Path used to start codex. Read-only tiers use the **real path**: codex's fs sandbox helper re-executes "its own path" under `sandbox-exec`; via symlinks
    (`~/.local/bin/codex` → `current` → `releases/…`) the seatbelt read allowlist (`:minimal` + install dir + cwd) lacks the symlink's dir,
    execvp is denied and codex never starts; the real binary is inside the allowed install dir. Don't work around it by widening read access."""
    if exe and task.read_only:
        try:
            return str(Path(exe).resolve())
        except OSError:
            return exe
    return exe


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
    """Classify codex failure text -> rate_limited / auth / failed / unknown. Judged entirely by the pool's full-text classifier (`classify_text` family=codex,
    `poolclient.judge_text`), no local word list; org restriction / revoked / out of credit count as auth (needs a human), pool unreachable → unknown
    (the runner escalates, no falling back to local rules). `account` is kept only for old callers and not used."""
    v = PC.judge_text(text, "codex", "full", org_as="auth")
    if v.unknown:
        return PC.UNKNOWN
    return {"limited": "rate_limited", "auth": "auth"}.get(v.fault, "failed")


def _fmt(ts: float | None) -> str:
    if not ts:
        return "unknown"
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")




def list_models(run: Run = default_run, exe: str = "") -> list[dict]:
    """Model catalog reported by the codex CLI (`codex debug models`) → `[{id, label, efforts, vision, context}]`; only what the CLI lists for users."""
    exe = exe or which("codex", "GIDEON_CODEX_BIN")
    if not exe:
        raise ValueError("Codex 模型清单取不到:本机没有 codex")   # Chinese by design: shown in the model panel
    try:
        p = run([exe, "debug", "models"], capture_output=True, text=True, timeout=60, env=clean_env())
        rows = json.loads(p.stdout)["models"] if p.returncode == 0 else []
        out = [{"id": str(m["slug"]), "label": str(m.get("display_name") or m["slug"]),
                "efforts": [str(e.get("effort")) for e in m.get("supported_reasoning_levels") or []
                            if e.get("effort") in MT.EFFORTS["codex"]],
                "vision": "image" in m["input_modalities"] if m.get("input_modalities") else None,
                "context": m.get("context_window")}
               for m in rows if m.get("visibility") == "list"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"Codex 模型清单取不到({type(e).__name__})") from None
    if not out:
        raise ValueError("Codex 模型清单取不到:CLI 没给出任何模型")
    return out


class CodexBackend:
    name = "codex"

    def __init__(self, run: Run = default_run, now=time.time, *, allow_paid: bool = True, heal_fn=None,
                 pick_fn=None, report_fn=None, fault_fn=None, ok_fn=None):
        self.run_ = run
        #: self-heal on SIGILL (roll back to a version that runs; tests inject a fake)→ `codexbin.HealResult` or None
        self.heal_fn = heal_fn or (lambda: CB.heal_quietly())
        self.now = now
        self.allow_paid = allow_paid
        #: pick / report: the pool interface by default (`poolcodex`); tests inject fakes
        self.pick_fn = pick_fn or PX.pick
        self.report_fn = report_fn or PX.report
        #: counting / alerting when the local sandbox fails to start, reset on success (tests inject fakes)
        self.fault_fn = fault_fn or CF.note_fault
        self.ok_fn = ok_fn or CF.note_success

    def _report(self, pick: PX.Pick, outcome: str, *, reason: str = "") -> None:
        self.report_fn(pick.account, outcome, reason=reason, key_sha=pick.key_sha)

    def _once(self, exe: str, task: AgentTask, cwd: Path, *, pick: PX.Pick, model: str, effort: str) -> tuple[Attempt, str]:
        purge_legacy_copies()                       # credential copies cached by older versions: credentials live only in the pool, delete on sight
        root = agents_dir() / "codex-run"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(root, 0o700)
        sweep_stale_homes(root, time.time())
        home = root / uuid.uuid4().hex[:12]
        home.mkdir(mode=0o700)
        try:
            (home / OWNER_FILE).write_text(str(os.getpid()), encoding="utf-8")
            write_private(home / "config.toml", config_toml(task, cwd, install_dir(exe)))
            why_not = PX.link_auth(pick, home)         # subscription slot: symlink the pool-delivered auth.json (never copy); paid slots use the key in env
            if why_not:
                return Attempt(self.name, NO_CRED, why_not[:300]), ""
            stamp = PX.source_stamp(pick)
            env = PX.child_env(pick, home, clean_env())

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
            auth = home / "auth.json"
            if not pick.paid and auth.exists() and not auth.is_symlink():
                note = "; ⚠ codex replaced the auth.json symlink with a real file (deleted with the throwaway dir; the pool-delivered copy is unaffected)"
            elif stamp is not None and PX.source_stamp(pick) != stamp:
                note = "; ⚠ the pool-delivered auth.json changed during this run (the pool just pushed a new one, or codex wrote through the symlink)"
            if p.returncode == 0 and msgs:
                return Attempt(self.name, "ok", note), "\n".join(msgs)
            why = (fails + "\n" + (p.stderr or "")).strip()
            if CB.is_sigill(p.returncode):        # only the exit signal counts: "Illegal instruction" quoted in failure text does not
                # the binary can't run on this CPU: blame the program on this machine, not the account
                return Attempt(self.name, BROKEN, f"rc={p.returncode} local codex binary crashed (Illegal instruction)"
                                                  + (f";{why[-200:]}" if why else "")), ""
            sig = CF.signature(why)
            if sig:                               # sandbox / execution environment won't start here (e.g. execvp denied): blame the machine, not the account
                return Attempt(self.name, LOCAL_FAULT, sig + (f"\n{why[-200:]}" if why else "")), ""
            return Attempt(self.name, classify(why), why[-300:] + note), ""
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def run(self, task: AgentTask, *, cwd: Path, **_):
        exe = which("codex", "GIDEON_CODEX_BIN")
        if exe:                                   # pinned to a rolled-back bad release: switch to current
            exe = CB.usable_exe(exe)
        exe = launch_path(exe, task)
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

        avoid: list[str] = []
        notes: list[str] = []
        limited = False
        healed = False

        for _ in range(MAX_PICKS):
            picked = self.pick_fn(f"gideon/runner/{task.name}", allow_paid=self.allow_paid, avoid=list(avoid))
            if picked.kind == PX.WAIT:
                reasons = "; ".join(f"{k}:{v}" for k, v in (picked.reasons or {}).items())[:300]
                msg = f"pool Wait (earliest {_fmt(picked.until)}): {reasons}"
                if notes:
                    msg = ";".join(notes) + " | " + msg
                return Attempt(self.name, "rate_limited" if (limited or picked.until) else "unavailable", msg)
            if picked.kind != PX.CHOICE:
                # pool silent / unrecognized reply: no account for now (never guess one locally), let the runner escalate
                return Attempt(self.name, "unavailable", ";".join(notes + [picked.why or "pool gave no account"])[:300])
            acct = picked.name or picked.account
            why_not = PX.ready(picked)
            if why_not:                          # local delivery problem: avoid this account, try the next from the pool (don't report it)
                avoid.append(picked.account)
                notes.append(f"{acct}: unusable here ({why_not[:80]})")
                continue

            att, text = self._once(exe, task, cwd, pick=picked, model=model, effort=effort)
            if att.status == BROKEN:
                # don't report, don't switch accounts (would crash too): roll back to a working version and retry the same one; can't → tier unavailable, next tier.
                # rerun only side-effect-free tiers (none / read / search): write / device may have crashed after the tool already wrote
                fixed = self.heal_fn() if not healed else None
                healed = True
                if fixed is not None and fixed.fixed and task.tools in RETRY_SAFE_TOOLS:
                    notes.append(f"local codex crashed, {fixed.action} → {CB.version_of(fixed.current)}")
                    exe = launch_path(CB.usable_exe(which("codex", "GIDEON_CODEX_BIN") or exe), task)
                    att, text = self._once(exe, task, cwd, pick=picked, model=model, effort=effort)
                if att.status == BROKEN:
                    why = f"{att.detail}" + (f"; self-heal: {fixed.line()}" if fixed is not None else "")
                    return Attempt(self.name, "unavailable", why[:400])
            if att.status == LOCAL_FAULT:
                # don't report, switch accounts or silently change tier: count it, alert once on repeats, tier unavailable → next tier (reason in detail)
                st = self.fault_fn(att.detail.split("\n", 1)[0])
                n = st.get("n", 1) if isinstance(st, dict) else 1
                return Attempt(self.name, "unavailable",
                               f"codex won't start on this machine (sandbox / execution env fault, {n} in a row, not the account): {att.detail.replace(chr(10), ';')}"[:400])
            if att.status == NO_CRED:             # credential gone / unlinkable on first run or self-heal rerun: next account
                avoid.append(picked.account)
                notes.append(f"{acct}:{att.detail[:80]}")
                continue
            if att.status == "ok":
                self._report(picked, "ok")
                self.ok_fn()
                att.detail = f"account={acct} tier={picked.tier} model={model}/{effort or 'default'}" + att.detail
                return att, text

            if att.status == "rate_limited":
                limited = True
                self._report(picked, "limited", reason=att.detail[:200])
                avoid.append(picked.account)
                notes.append(f"{acct}: rate limited")
                continue

            if att.status == "auth":
                # auth failure only gets reported (the pool decides expiry / reauthorization and re-delivers); never re-pull or refresh tokens here
                self._report(picked, "auth_failed", reason=att.detail[:200])
                avoid.append(picked.account)
                notes.append(f"{acct}: auth failed")
                continue

            att.detail = f"account={acct} " + att.detail
            return att

        return Attempt(self.name, "rate_limited" if limited else "unavailable", "; ".join(notes) or "no usable account")

    def status(self) -> list[dict]:
        """Which accounts are usable right now (pool `account_list`; no credentials, only the first 8 chars of the fingerprint). Pool unreadable → one error row."""
        try:
            rows = PC.account_list("codex")
        except (PC.PoolError, OSError) as e:
            return [{"account": "?", "state": f"号池读不到:{type(e).__name__}"}]
        # Status values stay Chinese: a data contract parsed by services/android_checkin (alex_agent.chain_usable).
        out = []
        for r in rows:
            login = r.get("login") if isinstance(r.get("login"), dict) else {}
            out.append({"account": r.get("name", ""), "fp": str(login.get("fp8") or ""),
                        "state": ("已停用" if not r.get("enabled", True)
                                  else "可用" if r.get("usable") else f"号池说不可用({str(login.get('reason') or '')[:60]})")})
        return out
