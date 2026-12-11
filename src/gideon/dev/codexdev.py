# -*- coding: utf-8 -*-
"""Codex dev sessions: the codex engine for dispatch / relay. Design doc: docs/design/codex-dev.md "Launch".

- `CodexSession`: one CODEX_HOME per dispatched session (`<state dir>/dispatch/codex-home/<relay session id>`, 0700, stable across resumes —
  the rollout lives under it, so a resume on another account still finds it); we write `config.toml` ourselves (hooks on, this worktree trusted, credentials excluded from the shell env);
  first round `codex exec -C <wt> … --json -` / resume `codex exec resume <thread> … --json -`, prompt always on stdin.
- `CodexSessionAuth`: same NAS source of truth / cooldowns / account order as runner tier 2 (`agents.codex`), same interface as
  `agents.claude.SessionAuth` (relay / dispatch call pick / limited / auth_failed / next_free_at regardless of engine);
  `pick()` writes the chosen account's managed auth.json (refresh token always empty) into CODEX_HOME, `after_run()` deletes it.
- `session_state`: rollout tail + this round's `--json` output → `quota.SessionState` (the same states relay uses for rate-limited / stuck).

Why not the runner: the runner is "use a model for one job and get a structured result"; this starts a hook-gated **dev session**.
Registered in the ALLOW list of `tests/test_agent_gate.py`, like dispatch / relay.
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..agents import codex as CX
from ..agents import modeltiers as MT
from ..agents import poolhost as PH
from . import quota as Q

SESSION_FILE = "codex.json"            # stores thread id / CODEX_HOME in the relay session dir
RUN_STARTED = "gideon.run_started"    # first line run_round writes to each round's output: round start time (codex events carry no timestamps)
#: Extensions still disabled in dev sessions (the runner's list minus hooks: hooks are the gates; view_image kept for screenshots)
DEV_OFF_FEATURES = tuple(f for f in CX.OFF_FEATURES if f not in ("hooks", "view_image"))
#: Env vars kept out of shell tools (hooks still inherit them; codex's shell_environment_policy only covers tool subprocesses)
SHELL_EXCLUDE = ("GIDEON_DEV_CRED",)
#: Among unrecognized failures these count as transient (wait, then resume); other unknown errors are transient too (relay caps backoff)
FATAL_RE = re.compile(r"context[_ ](?:length|window)|maximum context|prompt is too long|invalid_request_error"
                      r"|unsupported model|model .* (?:not found|does not exist)", re.I)
WINDOW_TYPE = {300: "five_hour", 10080: "seven_day"}
ROLLOUT_TAIL_BYTES = 512_000


def _q(s: str) -> str:
    return json.dumps(str(s), ensure_ascii=False)


@dataclass
class CodexSession:
    home: Path
    worktree: Path
    model: str
    effort: str = ""
    codex_bin: str = "codex"
    sdir: Path | None = None              # relay session dir (stores codex.json); None = nothing on disk (tests)
    thread_id: str = ""
    auth: object | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        bad = MT.check_cloud_model_allowed(self.model)
        if bad:
            raise MT.ModelTierError(bad)
        self.model = MT.cap_cloud_model_suffix(self.model, "codex")
        self.effort = MT.cap_cloud_effort(self.effort, "codex")

    # ---- config ----
    def config_toml(self) -> str:
        wt = str(Path(self.worktree).resolve())
        lines = ['approval_policy = "never"', 'default_permissions = ":danger-full-access"',
                 'cli_auth_credentials_store = "file"', "", "[features]", "hooks = true"]
        lines += [f"{f} = false" for f in DEV_OFF_FEATURES]
        lines += ["", "[shell_environment_policy]", 'inherit = "all"',
                  "exclude = [" + ", ".join(_q(x) for x in SHELL_EXCLUDE) + "]",
                  "", f"[projects.{_q(wt)}]", 'trust_level = "trusted"']
        return "\n".join(lines) + "\n"

    def prepare(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.home.chmod(0o700)
        from ..agents.base import write_private
        from . import dispatch
        write_private(self.home / "config.toml", self.config_toml())
        if self.home.parent == dispatch.state_dir() / "codex-home":
            try:
                prune_homes(self.home.parent)
            except OSError as exc:
                logging.getLogger(__name__).warning("failed to scan old Codex session dirs: %s", exc)

    # ---- command line ----
    def _common(self) -> list[str]:
        out = ["-m", self.model] if self.model else []
        if self.effort:
            out += ["-c", f'model_reasoning_effort="{self.effort}"']
        # hook-trust bypass only on this launcher: hook source = this repo's reviewed .codex/hooks.json, so dispatched sessions always hit the gates
        return out + ["--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "--json"]

    def first_argv(self) -> list[str]:
        return [self.codex_bin, "exec", "-C", str(self.worktree), *self._common(), "-"]

    def resume_argv(self) -> list[str]:
        if not self.thread_id:
            self.load()
        return [self.codex_bin, "exec", "resume", self.thread_id or "--last", *self._common(), "-"]

    def env(self, base: dict) -> dict:
        """Subprocess env: drop inherited CODEX_* (session id / home when nested in another codex), API keys and an explicit outer session id
        (`GIDEON_SESSION` would override Codex's own `CODEX_THREAD_ID` and misattribute receipts / claims); point at this session's CODEX_HOME."""
        env = {k: v for k, v in base.items()
               if not k.startswith("CODEX_") and k not in ("OPENAI_API_KEY", "GIDEON_SESSION")}
        env["CODEX_HOME"] = str(self.home)
        env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"] = CX.DEAD_REFRESH_URL
        return env

    # ---- thread id ----
    def capture_thread(self, run_out: Path) -> str:
        """`thread.started` in the first round's `--json` output → thread id (stored in codex.json); unreadable → ""."""
        tid = thread_of(run_out)
        if tid:
            self.thread_id = tid
            self.save()
        return tid

    def save(self) -> None:
        if self.sdir is not None:
            self.sdir.mkdir(parents=True, exist_ok=True)
            (self.sdir / SESSION_FILE).write_text(json.dumps(
                {"thread_id": self.thread_id, "home": str(self.home), "worktree": str(self.worktree)}), encoding="utf-8")

    def load(self) -> None:
        if self.sdir is None:
            return
        try:
            d = json.loads((self.sdir / SESSION_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.thread_id = self.thread_id or str(d.get("thread_id") or "")

    def rollout(self) -> Path | None:
        if not self.thread_id:
            self.load()
        return find_rollout(self.home, self.thread_id)

    def state(self, rollout: Path, run_out: Path | None = None, now: datetime | None = None) -> Q.SessionState:
        return session_state(rollout, run_out, now=now)


def kill_tree(pid: int) -> None:
    """Kill pid and all its descendants (shells / deploy commands codex started; killing only codex left descendants editing the worktree)."""
    import psutil
    try:
        root = psutil.Process(pid)
    except psutil.Error:
        return
    seen: dict[int, "psutil.Process"] = {}
    for _ in range(5):       # new descendants spawned while killing: enumerate again until none are new (detached daemons cannot be tracked, see design doc)
        try:
            fresh = [p for p in [*root.children(recursive=True), root] if p.pid not in seen]
        except psutil.Error:
            fresh = [p for p in seen.values() if p.is_running()]
        if not fresh:
            break
        for p in fresh:
            seen[p.pid] = p
            try:
                p.suspend()      # freeze first so it cannot spawn more children meanwhile
            except psutil.Error:
                pass
    for p in seen.values():
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(list(seen.values()), timeout=10)


def run_round(argv: list[str], prompt: str, env: dict, cwd: Path, out_path: Path, timeout: int,
              popen: Callable[..., subprocess.Popen] = subprocess.Popen) -> int:
    """Run one codex round (shared by first round / resume): prompt on stdin, `--json` event stream to out_path. Timeout → kill with descendants, -9; fails to start → -2.
    No separate process group: when `relay stop` kills relay's process group, codex stops with it."""
    try:
        with out_path.open("w", encoding="utf-8") as out:
            out.write(json.dumps({"type": RUN_STARTED, "at": time.time()}) + "\n")
            out.flush()
            proc = popen(argv, cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT,
                         text=True)
            try:
                proc.communicate(input=prompt, timeout=timeout)
            except subprocess.TimeoutExpired:
                kill_tree(proc.pid)
                proc.wait()
                return -9
            return proc.returncode
    except OSError:
        return -2


def _events(path: Path | None) -> list[dict]:
    if path is None:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for ln in text.splitlines():
        try:
            ev = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def thread_of(run_out: Path) -> str:
    for ev in _events(run_out):
        if ev.get("type") == "thread.started" and ev.get("thread_id"):
            return str(ev["thread_id"])
    return ""


def run_failure(run_out: Path | None) -> tuple[str, bool]:
    """This round's `--json` output → (failure text, whether turn.completed). Only top-level `error` / `turn.failed` count;
    error items inside `item.completed` are warnings (e.g. "--dangerously-bypass-hook-trust is on"), ⛔ not failures."""
    fails, done = [], False
    for ev in _events(run_out):
        kind = ev.get("type")
        if kind == "turn.completed":
            done = True
        elif kind == "turn.failed":
            err = ev.get("error")
            fails.append(str(err.get("message") if isinstance(err, dict) else err or "turn.failed"))
        elif kind == "error":
            fails.append(str(ev.get("message") or "error"))
    return "\n".join(f for f in fails if f), done


def find_rollout(home: Path, thread_id: str) -> Path | None:
    if not thread_id or not re.fullmatch(r"[0-9A-Za-z-]{8,80}", thread_id):
        return None
    hits = sorted((Path(home) / "sessions").glob(f"**/rollout-*-{thread_id}.jsonl"))
    return hits[-1] if hits else None


def _tail_lines(path: Path) -> list[str]:
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - ROLLOUT_TAIL_BYTES))
            raw = fh.read()
    except OSError:
        return []
    lines = raw.decode("utf-8", "replace").splitlines()
    return lines[1:] if size > ROLLOUT_TAIL_BYTES else lines          # first line may be cut in half


def _parse_ts(s) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def limit_reset(rate_limits: dict | None) -> tuple[datetime | None, str]:
    """rollout `token_count.rate_limits` → (unblock time of the exhausted window, five_hour / seven_day). None exhausted → (None, "")."""
    if not isinstance(rate_limits, dict):
        return None, ""
    best: tuple[float, str] | None = None
    for key in ("primary", "secondary"):
        w = rate_limits.get(key)
        if not isinstance(w, dict):
            continue
        try:
            used, at = float(w.get("used_percent") or 0), float(w.get("resets_at") or 0)
        except (TypeError, ValueError):
            continue
        reached = str(rate_limits.get("rate_limit_reached_type") or "")
        if at > 0 and (used >= 100 or reached in (key, WINDOW_TYPE.get(int(w.get("window_minutes") or 0), "?"))):
            kind = WINDOW_TYPE.get(int(w.get("window_minutes") or 0), key)
            if best is None or at > best[0]:
                best = (at, kind)
    if best is None:
        return None, ""
    return datetime.fromtimestamp(best[0], timezone.utc), best[1]


def run_started(run_out: Path | None) -> float | None:
    """Round start time: the `gideon.run_started` line `run_round` writes before codex output (codex --json events carry no timestamps)."""
    for ev in _events(run_out)[:3]:
        if ev.get("type") == RUN_STARTED:
            try:
                return float(ev.get("at"))
            except (TypeError, ValueError):
                return None
    return None


def _classify(text: str, rate: dict | None, at, uuid: str) -> Q.SessionState:
    detail = text[-300:]
    kind = CX.classify(text)
    if kind == "rate_limited":
        resets, ltype = limit_reset(rate)
        return Q.SessionState(Q.LIMITED, at=at, resets_at=resets, limit_type=ltype, detail=detail, uuid=uuid)
    if kind == "auth":
        return Q.SessionState(Q.AUTH, at=at, detail=detail, uuid=uuid)
    if FATAL_RE.search(text):
        return Q.SessionState(Q.FATAL, at=at, detail=detail, uuid=uuid)
    return Q.SessionState(Q.TRANSIENT, at=at, detail=detail, uuid=uuid)


def session_state(rollout: Path, run_out: Path | None = None, *, now: datetime | None = None) -> Q.SessionState:
    """rollout tail + our latest round's `--json` output → state:
    - This round's output is authoritative for the round (a resume that fails before writing task_started leaves the previous round's task_complete at the rollout end):
      `turn.completed` = ENDED; failure text = classified with the runner vocabulary (`agents.codex.classify`) as LIMITED / AUTH, then FATAL,
      else TRANSIENT. A rollout task_started newer than this round's output = someone resumed again outside; this round's output is void, use the rollout only.
    - Rollout only: last task_complete after the last task_started = ENDED; this round's error events judged as above;
      else ACTIVE (wait, never resume by mistake).
    - Unblock time only from **this round's** `token_count.rate_limits` (task_started after this round began): the previous account's window does not count after a switch."""
    lines = _tail_lines(rollout)
    recs: list[dict] = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(r, dict):
            recs.append(r)
    if not recs:                       # rollout still empty / tail unrecognized: judge what this round's output makes clear
        fail, done = run_failure(run_out)
        if done:
            return Q.SessionState(Q.ENDED)
        return _classify(fail, None, None, "") if fail else Q.SessionState(Q.EMPTY)
    uuid = hashlib.sha1(lines[-1].encode("utf-8", "replace")).hexdigest()[:16]
    at = _parse_ts(recs[-1].get("timestamp"))
    started = completed = -1
    started_at: datetime | None = None
    errs: list[str] = []
    rate: dict | None = None
    for i, r in enumerate(recs):
        p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        if r.get("type") != "event_msg":
            continue
        kind = str(p.get("type") or "")
        if kind == "task_started":
            started, errs, rate, started_at = i, [], None, _parse_ts(r.get("timestamp"))
        elif kind in ("task_complete", "turn_complete"):
            completed = i
        elif kind == "token_count" and isinstance(p.get("rate_limits"), dict):
            rate = p["rate_limits"]
        elif "error" in kind:
            errs.append(str(p.get("message") or p.get("error") or kind))
    fail, done = run_failure(run_out)
    t0 = run_started(run_out)
    try:
        t1 = run_out.stat().st_mtime if run_out is not None else None
    except OSError:
        t1 = None
    st = started_at.timestamp() if started_at is not None else None
    stale = st is not None and t1 is not None and st > t1 + 1          # resumed again outside
    ours = st is not None and t0 is not None and st >= t0 - 1           # the last task_started belongs to this round
    if (fail or done) and not stale:
        if done:
            return Q.SessionState(Q.ENDED, at=at, uuid=uuid)
        text = "\n".join(x for x in (fail, *(errs if ours else ())) if x).strip()
        return _classify(text, rate if ours else None, at, uuid)
    if completed > started:
        return Q.SessionState(Q.ENDED, at=at, uuid=uuid)
    if errs:
        return _classify("\n".join(errs), rate, at, uuid)
    return Q.SessionState(Q.ACTIVE, at=at, uuid=uuid)


def worktree_ready(wt: Path) -> str:
    """Does this worktree's code support Codex dev sessions: the hook entry must route codex-pre / codex-post, identity must accept dev credentials.
    → empty string = usable; otherwise the reason (an older branch lacking these would either block codex entirely or run it ungated)."""
    hooks = Path(wt) / ".codex" / "hooks.json"
    try:
        cfg = json.loads(hooks.read_text(encoding="utf-8")).get("hooks") or {}
    except (OSError, ValueError, AttributeError):
        return "worktree has no readable .codex/hooks.json (Codex session would be ungated)"
    # check structurally (a substring check would pass a matcher that misses write tools): both write and shell tools must reach codex-pre
    if not all(_hooked(cfg, "PreToolUse", t, "hook codex-pre") for t in WRITE_TOOLS):
        return "worktree .codex/hooks.json does not route apply_patch / Bash to codex-pre"
    if not _hooked(cfg, "PostToolUse", "Bash", "hook codex-post"):
        return "worktree .codex/hooks.json does not wire codex-post"
    if not (Path(wt) / "src" / "gideon" / "dev" / "devcred.py").is_file():
        return "worktree code does not accept Codex dev credentials yet (branch predates dev-credential support)"
    return ""


WRITE_TOOLS = ("apply_patch", "Bash")


def _hooked(cfg: dict, event: str, tool: str, cmd_tail: str) -> bool:
    for group in cfg.get(event) or []:
        if not isinstance(group, dict):
            continue
        m = str(group.get("matcher") or "*")
        try:
            hit = m == "*" or re.fullmatch(m, tool) is not None
        except re.error:
            hit = False
        if hit and any(isinstance(h, dict) and str(h.get("command") or "").strip().endswith(cmd_tail)
                       for h in group.get("hooks") or []):
            return True
    return False


def sweep_auth(root: Path, alive: Callable[[str], bool]) -> list[str]:
    """Delete auth.json left in CODEX_HOMEs of sessions whose watcher is gone (finally did not run on relay stop / -9; it contains an access_token).
    alive(session id) → that session's relay is still running."""
    gone = []
    for home in Path(root).iterdir() if Path(root).is_dir() else []:
        f = home / "auth.json"
        if home.is_symlink() or not home.is_dir() or not f.exists() or alive(home.name):
            continue
        # preserve the dir's activity time, so later pruning does not treat an old dir whose credentials were just deleted as fresh.
        try:
            home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                st = os.fstat(home_fd)
                os.unlink(f.name, dir_fd=home_fd)
                os.utime(home_fd, ns=(st.st_atime_ns, st.st_mtime_ns))
            finally:
                os.close(home_fd)
        except (FileNotFoundError, NotADirectoryError):
            continue
        gone.append(home.name)
    return gone


def _has_recent_content(home_fd: int, cutoff: float) -> bool:
    def onerror(exc):
        raise exc

    # appending to an existing rollout does not bump ancestor dirs' mtime.
    with closing(os.fwalk(".", dir_fd=home_fd, follow_symlinks=False, onerror=onerror)) as tree:
        for _, dirs, files, fd in tree:
            for child in dirs + files:
                st = os.stat(child, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISLNK(st.st_mode) and st.st_mtime >= cutoff:
                    return True
    return False


def _remove_old_home(root_fd: int, name: str, observed: os.stat_result, cutoff: float,
                     alive: Callable[[str], bool]) -> bool:
    home_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
    try:
        st = os.fstat(home_fd)
        if not os.path.samestat(st, observed) or st.st_mtime_ns != observed.st_mtime_ns:
            return False
        if _has_recent_content(home_fd, cutoff):
            return False
        current = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if not os.path.samestat(st, current) or st.st_mtime_ns != current.st_mtime_ns or alive(name):
            return False
        # delete contents through the already-checked descriptor, so a swapped same-named dir is never handed to rmtree.
        with os.scandir(home_fd) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.name, dir_fd=home_fd)
                else:
                    os.unlink(entry.name, dir_fd=home_fd)
        if not os.path.samestat(st, os.stat(name, dir_fd=root_fd, follow_symlinks=False)):
            return False
        os.rmdir(name, dir_fd=root_fd)
        return True
    finally:
        os.close(home_fd)


def prune_homes(root: Path, keep_days: int = 14, alive: Callable[[str], bool] | None = None) -> list[str]:
    """Delete CODEX_HOMEs last modified beyond the retention period whose watcher lock is released; return the deleted session ids."""
    if alive is None:
        from . import dispatch, relay

        def alive(sid: str) -> bool:
            # relay stop also uses this lock to judge liveness; pruning only probes, so it never makes relay treat a stale pid as a running watcher.
            if relay.lock_held(relay.session_dir(sid)):
                return True
            # the current dispatch may release the relay lock briefly between the first round, resumes, or verification fixes.
            try:
                current = json.loads((dispatch.state_dir() / "current.json").read_text(encoding="utf-8"))
            except FileNotFoundError:
                return False
            except ValueError:
                return dispatch.running()
            return isinstance(current, dict) and current.get("session_id") == sid and dispatch.running()
    cutoff = time.time() - keep_days * 86400
    # pin the parent dir so nothing from scan to recursive delete goes through a path that could be swapped for a symlink.
    try:
        root_fd = os.open(Path(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return []
        raise
    removed = []
    try:
        with os.scandir(root_fd) as entries:
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                    if not stat.S_ISDIR(st.st_mode) or st.st_mtime >= cutoff or alive(entry.name):
                        continue
                    if _remove_old_home(root_fd, entry.name, st, cutoff, alive):
                        removed.append(entry.name)
                except FileNotFoundError:
                    continue  # another pruning pass already deleted it
                except OSError as exc:
                    logging.getLogger(__name__).warning("failed to prune old Codex session dir %s: %s", entry.name, exc)
    finally:
        os.close(root_fd)
    return removed


class CodexSessionAuth:
    """Codex accounts for long sessions (same interface as `agents.claude.SessionAuth`), fully backed by the account pool `model_accounts.codexpool`.

    - Before each round, pick an account via `codexpool.pick(caller="gideon/codex-dev", allow_paid=True)`;
    - subscription slots: `materialize()` writes the managed auth.json (refresh token always empty), `after_run()` deletes it;
      paid slots return `CODEX_API_KEY` from `Choice.full_env()`;
    - rate limit / auth failure / success are reported to the pool via `codexpool.report` (cooldown until the real server reset), ⛔ `agents/cooldown.py` is no longer used.
    """

    def __init__(self, home: Path, creds=None, cooldowns=None, now=None, *,
                 allow_paid: bool = True, snapshot_fn=None, health_path: Path | None = None):
        import time
        from ..agents.creds import Creds
        self.home = Path(home)
        self.now = now or time.time
        self._custom_creds = creds is not None
        self.creds = creds or Creds(now=self.now)
        self.allow_paid = allow_paid
        self.snapshot_fn = snapshot_fn
        self.health_path = health_path
        self.account = ""
        self._fp = ""
        self._row: dict | None = None
        self._choice = None
        self._wait_until: float | None = None

    def _rows(self, force: bool = False) -> dict:
        """Managed codex rows minus retired accounts (`agents/retire.py`; the next_free_at precheck must ⛔ not treat a retired primary account as available either)."""
        from ..agents.retire import keep
        raw = self.creds.get(force=force).get("codex") or {}
        rows = keep("codex", raw, self.now())
        self._retired_only = bool(raw) and not rows
        return rows

    def _load_health(self) -> dict:
        PH.ensure_installed()
        from model_accounts import codexauto as CA
        return CA.load_health(str(self.health_path)) if self.health_path is not None else CA.load_health()

    def pick(self) -> dict | None:
        PH.ensure_installed()
        from model_accounts import codexpool as CXP
        rows = self._rows()
        if not rows and self._custom_creds:
            self.account, self._fp, self._row, self._choice, self._wait_until = "", "", None, None, None
            return None
        # only retired accounts left: pass an empty list (⛔ not None — the pool would discover accounts itself and pick the retired primary again)
        accounts = (CX._pool_accounts_from_rows(rows, self.now(), CX.MIN_LEFT_S) if rows
                    else ([] if getattr(self, "_retired_only", False) else None))
        snap_fn = self.snapshot_fn
        if snap_fn is None and self._custom_creds:
            snap_fn = lambda live: {n: {"state": "unknown", "reason": "test"} for n, _h in live}
        picked = CXP.pick(
            caller="gideon/codex-dev",
            allow_paid=self.allow_paid and not self._custom_creds,
            no_keys=not (self.allow_paid and not self._custom_creds),
            now=self.now(),
            accounts=accounts,
            snapshot_fn=snap_fn,
            health=self._load_health(),
        )
        if isinstance(picked, CXP.Wait):
            self.account, self._fp, self._row, self._choice = "", "", None, None
            self._wait_until = picked.until
            return None
        self._choice = picked
        self.account = picked.name
        self._wait_until = None
        if picked.tier == CXP.TIER_PAID:
            self._row = None
            self._fp = picked.key_sha
            env = {k: v for k, v in picked.full_env().items() if v}
            env["CODEX_HOME"] = str(self.home)
            return env
        row = rows.get(picked.name)
        if not row:
            self.account, self._fp, self._row, self._choice = "", "", None, None
            return None
        self._row = row
        self._fp = str(row.get("fp") or "")
        return {"CODEX_HOME": str(self.home), "CODEX_REFRESH_TOKEN_URL_OVERRIDE": CX.DEAD_REFRESH_URL}

    def materialize(self) -> None:
        """Write the subscription account chosen by pick() as this session's managed auth.json in CODEX_HOME (0600); paid slot / nothing chosen → write nothing."""
        if not self._row:
            return
        from ..agents.base import write_private
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_private(self.home / "auth.json", json.dumps(CX.managed_auth(self._row, self.now())))

    def after_run(self) -> None:
        (self.home / "auth.json").unlink(missing_ok=True)

    def _report(self, outcome: str, *, reason: str = "", until: float | None = None) -> None:
        if self._choice is None:
            return
        PH.ensure_installed()
        from model_accounts import codexauto as CA
        from model_accounts import codexpool as CXP
        if self.health_path is not None and self._choice.tier == CXP.TIER_SUB:
            if outcome in ("limited", "auth_failed"):
                target = max(float(until or 0), self.now() + 60) if until else self.now() + CXP.COOLDOWN_S
                CA.mark_limited(self._choice.name, until=target, reason=reason,
                                health_path=str(self.health_path), now=self.now())
            elif outcome == "ok":
                CA.clear_limited(self._choice.name, health_path=str(self.health_path))
            return
        kw: dict = {"text": reason, "now": self.now()}
        if self._choice.key_sha:
            kw["key_sha"] = self._choice.key_sha
        if until is not None and outcome == "limited":
            # caller already has the server/rollout reset time: hand it to the pool via reader to record until then (no extra network probe)
            target = max(float(until), self.now() + 60)
            kw["reader"] = lambda _home: {"state": "exhausted", "resets_at": target}
        elif self._custom_creds:
            kw["reader"] = lambda _home: {"state": "unknown", "reason": "test"}
        CXP.report(self._choice.account, outcome, **kw)

    def limited(self, until: float, reason: str = "") -> None:
        if self.account:
            self._report("limited", reason=reason or "session hit rate limit", until=until)

    def auth_failed(self) -> None:
        if not self.account:
            return
        PH.ensure_installed()
        from model_accounts import codexpool as CXP
        # a paid slot's (key) fingerprint is the key's sha, not comparable with the subscription source-of-truth token fingerprint: comparing always says "different" → treated as refreshed, ⛔ never reported,
        # so a bad key keeps getting picked (an org-restricted API key once failed a whole night of tasks) → paid slots report directly
        if getattr(self._choice, "tier", "") != CXP.TIER_PAID:
            new = self._rows(force=True).get(self.account)
            if new and new.get("fp") != self._fp:
                return
        self._report("auth_failed", reason="session auth failed")

    def succeeded(self) -> None:
        if self.account:
            self._report("ok")

    def next_free_at(self) -> float | None:
        if self._wait_until is not None:
            return self._wait_until
        rows = self._rows()
        if not rows:
            return None
        health = self._load_health()
        accts = (health.get("accounts") or {}) if isinstance(health, dict) else {}
        times = []
        for acct, row in rows.items():
            h = accts.get(acct) if isinstance(accts.get(acct), dict) else {}
            until = float(h.get("limited_until") or 0)
            at = until if until > self.now() else self.now()
            if float(row.get("access_exp") or 0) - at < CX.MIN_LEFT_S:
                continue
            times.append(at)
        return min(times) if times else None
