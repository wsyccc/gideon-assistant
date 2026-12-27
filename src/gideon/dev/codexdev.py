# -*- coding: utf-8 -*-
"""Codex dev sessions: the codex engine for dispatch / relay. Design doc: docs/design/codex-dev.md "Launch".

- `CodexSession`: one CODEX_HOME per dispatched session (`<state dir>/dispatch/codex-home/<relay session id>`, 0700, stable across resumes —
  the rollout lives under it, so a resume on another account still finds it); we write `config.toml` ourselves (hooks on, this worktree trusted, credentials excluded from the shell env,
  `[hooks.state] trusted_hash` for this repo's hooks (the currentHash codex itself reports via `hooks/list`; start only once read back all trusted:
  trust follows CODEX_HOME, so trusting the default ~/.codex does not cover it));
  first round `codex exec -C <wt> … --json -` / resume `codex exec resume <thread> … --json -`, prompt always on stdin.
- `CodexSessionAuth`: picking accounts / reporting outcomes all go through the pool interface (`agents.poolcodex`: `pick_family` / `report_outcome`), same interface as
  `agents.claude.SessionAuth` (relay / dispatch call pick / limited / auth_failed / next_free_at regardless of engine);
  `materialize()` **symlinks** the auth.json delivered by the pool into CODEX_HOME (never generates / copies credentials), `after_run()` removes the link.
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
import signal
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
from ..agents import poolclient as PC
from ..agents import poolcodex as PX
from . import codexhooks as CH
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
    #: function querying hook trust (signature of `codexhooks.query`); None = module-level `default_hook_query` (tests swap in a simulator via conftest)
    hook_query: Callable[..., CH.QueryResult] | None = field(default=None, repr=False)
    hook_status: str = ""                 # last `codexhooks.session_status` line read back
    hook_timeout: float = CH.DEFAULT_TIMEOUT   # timeout per hooks/list query (fleet probes pass a short one)

    def __post_init__(self) -> None:
        bad = MT.check_cloud_model_allowed(self.model)
        if bad:
            raise MT.ModelTierError(bad)
        self.model = MT.cap_cloud_model_suffix(self.model, "codex")
        self.effort = MT.cap_cloud_effort(self.effort, "codex")

    # ---- config ----
    def config_toml(self, trusted: dict[str, str] | None = None) -> str:
        """`trusted` = {hooks/list key: currentHash} → `[hooks.state."<key>"] trusted_hash`."""
        wt = str(Path(self.worktree).resolve())
        lines = ['approval_policy = "never"', 'default_permissions = ":danger-full-access"',
                 'cli_auth_credentials_store = "file"', "", "[features]", "hooks = true"]
        lines += [f"{f} = false" for f in DEV_OFF_FEATURES]
        lines += ["", "[shell_environment_policy]", 'inherit = "all"',
                  "exclude = [" + ", ".join(_q(x) for x in SHELL_EXCLUDE) + "]",
                  "", f"[projects.{_q(wt)}]", 'trust_level = "trusted"']
        for key, digest in sorted((trusted or {}).items()):
            lines += ["", f"[hooks.state.{_q(key)}]", f"trusted_hash = {_q(digest)}"]
        return "\n".join(lines) + "\n"

    def prepare(self) -> str:
        """Create CODEX_HOME, write config.toml, clear old session dirs, then trust this repo's hooks and read back (`trust_hooks`).
        → problem text; empty = may start. Never start with a problem: codex exec silently skips untrusted hooks = no gates."""
        from . import dispatch
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.home.chmod(0o700)
        if self.home.parent == dispatch.state_dir() / "codex-home":
            try:
                prune_homes(self.home.parent)
            except OSError as exc:
                logging.getLogger(__name__).warning("failed to scan old Codex session dirs: %s", exc)
        return self.trust_hooks()

    def trust_hooks(self) -> str:
        """Ask codex itself for `hooks/list` with this session's CODEX_HOME (never recompute hashes), write the currentHash of every hook of the main clone's
        `.codex/hooks.json` (`hook_sources`; other sources are not approved) as trusted_hash, then query again to read back.
        → problem text; empty = all trusted / managed and a PreToolUse runs codex-pre. Also called before each resumed round (main clone pulled new hooks →
        hashes changed, rewrite). Unreadable (timeout / app-server crash) is retried once (one hiccup must not become a terminal BLOCKED)."""
        from ..agents.base import write_private
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_private(self.home / "config.toml", self.config_toml())     # draft without trust first: hooks are only listed once the project is trusted
        query = self.hook_query or default_hook_query
        cwd = str(self.worktree)
        env = self.env(dict(os.environ))

        def ask() -> CH.QueryResult:
            res = query(cwd, codex_bin=self.codex_bin, env=env, timeout=self.hook_timeout)
            return res if res.ok else query(cwd, codex_bin=self.codex_bin, env=env, timeout=self.hook_timeout)
        first = ask()
        trusted: dict[str, str] = {}
        if first.ok:
            ours = hook_sources(self.worktree)
            trusted = {e.key: e.current_hash for e in first.entries
                       if e.key and e.current_hash and _resolved(e.source_path) in ours}
        write_private(self.home / "config.toml", self.config_toml(trusted))
        after = ask() if first.ok else first
        self.hook_status, problem = CH.session_status(after)
        # check the structure codex actually loads (event + matcher of the read-back entries), same criteria as worktree_ready (command tail alone
        # would pass a matcher missing Bash / no codex-post; worktree_ready reads the worktree copy, codex loads the main clone's)
        if not problem and not all(_entries_hooked(after.entries, "PreToolUse", t, "hook codex-pre") for t in WRITE_TOOLS):
            problem = "Codex's PreToolUse hook does not route apply_patch / Bash to codex-pre (write gate / shell gate incomplete)"
        if not problem and not _entries_hooked(after.entries, "PostToolUse", "Bash", "hook codex-post"):
            problem = "Codex's PostToolUse hook does not run codex-post"
        return problem

    # ---- command line ----
    def _common(self) -> list[str]:
        out = ["-m", self.model] if self.model else []
        if self.effort:
            out += ["-c", f'model_reasoning_effort="{self.effort}"']
        # belt and braces: (1) prepare / trust_hooks write trust into this session's CODEX_HOME and read it back, failure = no start; (2) the launcher still passes
        # the one-off hook-trust bypass, so hooks run even if the main clone pulls new ones mid-round (hash changed, trust void). Tested on codex 0.174: (1) alone
        # blocks, (2) alone blocks, neither = silently skipped (codex-hook-trust-mechanism.md, dispatched sessions)
        return out + ["--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "--json"]

    def first_argv(self) -> list[str]:
        return [self.codex_bin, "exec", "-C", str(self.worktree), *self._common(), "-"]

    def resume_argv(self, prompt: str = "") -> list[str]:
        """Resume command line; `prompt` is not in argv (codex reads stdin, run_round feeds it); only for the same interface as AgySession."""
        if not self.thread_id:
            self.load()
        return [self.codex_bin, "exec", "resume", self.thread_id or "--last", *self._common(), "-"]

    def run_round(self, argv: list[str], prompt: str, env: dict, cwd: Path, out_path: Path, timeout: int) -> int:
        """Called by relay regardless of engine; looks up the module-level `run_round` by name (tests monkeypatch it)."""
        return run_round(argv, prompt, env, cwd, out_path, timeout)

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
            # killed by SIGILL (this CPU cannot run that build) = -4, colliding with relay's -4 "dev credential cannot renew" sentinel → report 132 as shells do
            return 128 + int(signal.SIGILL) if proc.returncode == -int(signal.SIGILL) else proc.returncode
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


def limit_reset(rate_limits: dict | None, at: datetime | None = None) -> tuple[datetime | None, str]:
    """rollout `token_count.rate_limits` → (unblock time of the exhausted window, five_hour / seven_day). None exhausted → (None, "").
    The criteria live in the pool: the event is passed as is to `classify_text family=codex`; as of **event time `at`** (that token_count's timestamp; default now)
    the pool returns the exhausted window's unblock time (5-hour exhausted, weekly not = the 5-hour one; both = the latest), windows in the reply's `rate_limits.windows`;
    locally we only label window minutes as five_hour / seven_day. Pool unreachable = (None, "") (callers treat it as no reset time, never compute locally)."""
    if not isinstance(rate_limits, dict):
        return None, ""
    when = at if at is not None else datetime.now(timezone.utc)
    ev = {"type": "event_msg", "timestamp": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
          "payload": {"type": "token_count", "rate_limits": rate_limits}}
    v = PC.judge_text(json.dumps(ev, ensure_ascii=False), "codex", "tail")
    if v.resets_at is None:
        return None, ""
    kind = ""
    for w in (v.rate_limits or {}).get("windows") or []:
        try:
            if isinstance(w, dict) and abs(float(w.get("resets_at")) - v.resets_at) < 1:
                kind = WINDOW_TYPE.get(int(w.get("window_mins") or 0), str(w.get("name") or ""))
        except (TypeError, ValueError):
            continue
    return datetime.fromtimestamp(v.resets_at, timezone.utc), kind


def run_started(run_out: Path | None) -> float | None:
    """Round start time: the `gideon.run_started` line `run_round` writes before codex output (codex --json events carry no timestamps)."""
    for ev in _events(run_out)[:3]:
        if ev.get("type") == RUN_STARTED:
            try:
                return float(ev.get("at"))
            except (TypeError, ValueError):
                return None
    return None


def _classify(text: str, rate: dict | None, at, uuid: str, rate_at: datetime | None = None) -> Q.SessionState:
    """Ask the pool only once per failed round (during rate-limit sleep relay re-reads the same output every 60 s); no verdict (pool_unknown) is not cached."""
    from ..agents import poolclient as PC
    return PC.settled(("codex", text, json.dumps(rate, sort_keys=True, default=str), at, uuid, rate_at),
                      lambda: _classify_uncached(text, rate, at, uuid, rate_at), lambda st: not st.pool_unknown)


def _classify_uncached(text: str, rate: dict | None, at, uuid: str, rate_at: datetime | None = None) -> Q.SessionState:
    detail = text[-300:]
    kind = CX.classify(text)
    if kind == "rate_limited":
        resets, ltype = limit_reset(rate, rate_at or at)
        return Q.SessionState(Q.LIMITED, at=at, resets_at=resets, limit_type=ltype, detail=detail, uuid=uuid)
    if kind == "auth":
        return Q.SessionState(Q.AUTH, at=at, detail=detail, uuid=uuid)
    if kind == "unknown":     # pool verdict unreachable: cannot tell rate limit / bad account / permanent / transient → FATAL candidate, relay re-judges by unknown count (no local word lists)
        return Q.SessionState(Q.FATAL, at=at, detail=detail, uuid=uuid, pool_unknown=True,
                              fatal_hint=bool(FATAL_RE.search(text)))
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
    rate_at: datetime | None = None
    for i, r in enumerate(recs):
        p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        if r.get("type") != "event_msg":
            continue
        kind = str(p.get("type") or "")
        if kind == "task_started":
            started, errs, rate, rate_at, started_at = i, [], None, None, _parse_ts(r.get("timestamp"))
        elif kind in ("task_complete", "turn_complete"):
            completed = i
        elif kind == "token_count" and isinstance(p.get("rate_limits"), dict):
            rate, rate_at = p["rate_limits"], _parse_ts(r.get("timestamp"))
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
        return _classify(text, rate if ours else None, at, uuid, rate_at)
    if completed > started:
        return Q.SessionState(Q.ENDED, at=at, uuid=uuid)
    if errs:
        return _classify("\n".join(errs), rate, at, uuid, rate_at)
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


def codex_exe() -> str:
    """Local codex binary (env GIDEON_CODEX_BIN first; ~/.local/bin is often missing from PATH under cron / non-login shells)."""
    from ..agents.base import which
    return which("codex", "GIDEON_CODEX_BIN") or "codex"


def default_hook_query(cwd: str, **kw) -> CH.QueryResult:
    """Production: really ask codex (`codexhooks.query`, starts an app-server). Tests swap in a simulator via conftest (sealed subprocesses)."""
    return CH.query(cwd, **kw)


def _resolved(path: str) -> str:
    try:
        return str(Path(path).resolve()) if path else ""
    except (OSError, RuntimeError):
        return ""


def _hooked_cmd(command: str, tail: str) -> bool:
    return str(command or "").strip().endswith(tail)


def _entries_hooked(entries, event: str, tool: str, tail: str) -> bool:
    """Whether the hooks/list entries contain one for `event` whose matcher covers `tool` and whose command runs `tail` (same test as `_hooked`)."""
    for e in entries:
        if CH.event_label(e.event_name) != CH.event_label(event):
            continue
        m = str(e.matcher or "*")
        try:
            hit = m == "*" or re.fullmatch(m, tool) is not None
        except re.error:
            hit = False
        if hit and _hooked_cmd(e.command, tail):
            return True
    return False


def hook_sources(wt: Path) -> set[str]:
    """Hook files the code is willing to approve: the main clone's `.codex/hooks.json` (that is what codex loads in a linked worktree, knowledge card
    codex-hooks-worktree-trust-env; not a linked worktree = it is the main clone). Never accept the linked worktree's own copy:
    the session can write its worktree, so it could rewrite its own gates and have them approved before the next resume."""
    root = Path(wt).resolve()
    roots = {root}
    dotgit = root / ".git"
    try:
        if dotgit.is_file():
            line = dotgit.read_text(encoding="utf-8").strip()
            if line.startswith("gitdir:"):
                gitdir = Path(line[len("gitdir:"):].strip())
                gitdir = gitdir if gitdir.is_absolute() else root / gitdir
                common = gitdir / "commondir"
                cdir = gitdir / common.read_text(encoding="utf-8").strip() if common.is_file() else gitdir.parent.parent
                roots = {cdir.resolve().parent}
    except OSError:
        pass
    return {str(r / ".codex" / "hooks.json") for r in roots}


PROBE_STALE_S = 3600


def probe_trust(worktree: Path, codex_bin: str, base: Path, query: Callable[..., CH.QueryResult] | None = None,
                timeout: float = CH.DEFAULT_TIMEOUT) -> tuple[str, str]:
    """For fleet / CLI: create a throwaway session dir under `base`, trust and read back as a dispatched session does → (one status line, problem), then delete it.
    Created under the state dir (never /tmp: codex on Linux rejects a CODEX_HOME under /tmp, knowledge card codex-permission-profile-read-cwd).
    First removes `probe-*` older than 1 hour (left when an ssh timeout killed a probe before its finally ran)."""
    import tempfile
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = time.time()
    for old in base.glob("probe-*"):
        try:
            if old.is_dir() and not old.is_symlink() and now - old.stat().st_mtime > PROBE_STALE_S:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    home = Path(tempfile.mkdtemp(prefix="probe-", dir=base))
    try:
        cs = CodexSession(home=home, worktree=worktree, model="", codex_bin=codex_bin, hook_query=query,
                          hook_timeout=timeout)
        problem = cs.prepare()
        return cs.hook_status, problem
    finally:
        shutil.rmtree(home, ignore_errors=True)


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
            # the current dispatch may release the relay lock briefly between the first round, resumes, or verification fixes. The current item is in the DB or current.json;
            # unreadable (broken file / DB unreachable) = keep as possibly in use, clean up next time
            try:
                current = dispatch.current_record()
            except (ValueError, RuntimeError):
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
    """Codex accounts for long sessions (same interface as `agents.claude.SessionAuth`); picking / reporting all go through the pool interface (`agents.poolcodex`).

    - Before each round, pick an account via `pick_family(caller="gideon/codex-dev", allow_paid=True)` (read-only pick, no ticket);
    - subscription slots: `materialize()` symlinks the pool-delivered `auth.json` into this session's CODEX_HOME (never generates / copies credentials), `after_run()` removes the link;
      paid slots return `CODEX_API_KEY` from the env the pool gives (child env only);
    - rate limit / auth failure / success are reported via `report_outcome` (cooldown until the real server reset); no local cooldowns, no token refetch, no rotation of our own;
      pool unreachable = no account for now (`pick` returns None, `next_free_at` returns None, callers treat it as "no account").
    """

    def __init__(self, home: Path, now=None, *, allow_paid: bool = True, pick_fn=None, report_fn=None):
        import time
        self.home = Path(home)
        self.now = now or time.time
        self.allow_paid = allow_paid
        self.pick_fn = pick_fn or PX.pick
        self.report_fn = report_fn or PX.report
        self.account = ""
        self._fp = ""
        self._pick: PX.Pick | None = None
        self._wait_until: float | None = None
        self._unusable: list[str] = []       # accounts whose materialize failed (delivery problem here): avoided when picking again, never reported; cleared on a successful link

    def _reset(self) -> None:
        self.account, self._fp, self._pick = "", "", None

    #: max times to avoid an account the pool gave but this host cannot use (env unreadable / auth.json not delivered yet) and ask again
    MAX_REPICK = 4

    def _ask(self) -> PX.Pick:
        """Ask the pool to pick; slots unusable here (never reported: the account is not at fault) go to avoid and it picks again, until usable / wait / error."""
        avoid: list[str] = list(self._unusable)
        picked = PX.Pick(PX.ERROR, why="not asked")
        for _ in range(self.MAX_REPICK):
            picked = self.pick_fn("gideon/codex-dev", allow_paid=self.allow_paid, avoid=list(avoid))
            if picked.kind != PX.CHOICE or not PX.ready(picked):
                return picked
            avoid.append(picked.account)
        return PX.Pick(PX.ERROR, why="none of the accounts the pool gave is usable on this host")

    def pick(self) -> dict | None:
        picked = self._ask()
        if picked.kind == PX.WAIT:
            self._reset()
            self._wait_until = picked.until
            return None
        if picked.kind != PX.CHOICE:
            self._reset()
            self._wait_until = None
            return None
        self._pick = picked
        self.account = picked.name or picked.account
        self._fp = picked.key_sha or picked.account      # relay compares it for "did the account change"; not a credential fingerprint
        self._wait_until = None
        return PX.session_env(picked, self.home)

    def materialize(self) -> None:
        """Symlink the pool-delivered auth.json of the subscription account chosen by pick() into this session's CODEX_HOME; paid slot / nothing chosen → nothing."""
        if self._pick is None:
            return
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        why = PX.link_auth(self._pick, self.home)
        if why:            # delivery problem on this host: never start codex without credentials (401, then reported as a bad account); OSError = this round did not start
            raise OSError(f"codex session did not get the pool-delivered credentials: {why}")
        self._unusable.clear()

    def mark_unusable(self) -> None:
        """This host cannot hook up the chosen account's credentials (materialize raised): next pick avoids it; not reported to the pool (account not at fault)."""
        if self._pick is not None and self._pick.account not in self._unusable:
            self._unusable.append(self._pick.account)

    def after_run(self) -> None:
        PX.unlink_auth(self.home)

    def _report(self, outcome: str, *, reason: str = "", until: float | None = None) -> None:
        if self._pick is None:
            return
        target = max(float(until), self.now() + 60) if (until is not None and outcome == "limited") else None
        self.report_fn(self._pick.account, outcome, reason=reason, until=target, key_sha=self._pick.key_sha)

    def limited(self, until: float, reason: str = "") -> None:
        if self.account:
            self._report("limited", reason=reason or "session hit rate limit", until=until)

    def auth_failed(self) -> None:
        if self.account:
            self._report("auth_failed", reason="session auth failed")

    def succeeded(self) -> None:
        if self.account:
            self._report("ok")

    def next_free_at(self) -> float | None:
        """Earliest time an account is free: the pool's wait time; free now = now; pool cannot tell / unreachable = None (never guess)."""
        if self._wait_until is not None:
            return self._wait_until
        picked = self._ask()
        if picked.kind == PX.CHOICE:
            return self.now()
        if picked.kind == PX.WAIT:
            self._wait_until = picked.until
            return picked.until
        return None
