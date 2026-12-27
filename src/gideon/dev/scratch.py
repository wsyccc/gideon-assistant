# -*- coding: utf-8 -*-
"""External-disk scratch root (manual docs/design/scratch.md): friday's main disk holds software only.

All test / temporary files go to an external Thunderbolt 5 disk. Reason: heavy temporary-file
writes grew fseventsd to 10GB and squeezed out the local model's memory. The root is configured in one place only, `scratch_root` in `config/machines.toml`
(friday = /Volumes/Models/gideon); dispatch worktrees, TMPDIR of dispatch sessions and their subprocesses, pytest temp dirs, mutate / replay output
and package / tool caches all derive from it. Machines without `scratch_root` behave exactly as before.

- `probe`: is the disk really usable (mount point / mkdir / write + fsync + read back + delete). ⛔ Probed only in a subprocess with a hard timeout: when the OS
  denies access, open hangs forever (seen on friday, `ls` stuck in `__open_nocancel`, same stack as a local-model freeze); hang = `hung`.
- `gate`: the check before dispatching. Unusable → returns the reason (nothing dispatched this round) and alerts **once** (same fault not re-pushed, mark cleared on recovery); ⛔ no fallback to the main disk.
- `child_env`: environment variables for dispatch sessions / subprocesses (TMPDIR + cache dirs).
- `adopt_session_tmp`: each pytest process gets its own temp dir, removed entirely at the end (success / failure / interrupt); used on all machines.
- `snapshot` / `leaks`: compares the main disk's system temp dir and Gideon state dir before / after a dispatch; extra test / temp files are reported with path and source item.
- `legacy_candidates` / `sweep_legacy`: list and clean leftover Gideon temp dirs on the main disk (list only by default).
"""
from __future__ import annotations

import functools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

ROOT_ENV = "GIDEON_SCRATCH_ROOT"      # in subprocesses = the already derived root; value off = explicitly disabled (test isolation only)
OFF = "off"
PROBE_TIMEOUT_S = 10.0
ALERT_FILE = "scratch-alert.json"
SUBDIRS = ("worktrees", "tmp", "cache", "artifacts")
RUN_PREFIX = "gideon-run-"            # per-pytest-process temp dir: gideon-run-<pid>-<timestamp>

#: Temp-name prefixes in the main disk's system temp dir that belong to Gideon (created by tests / tools). Decided by code; other programs' temp files don't count.
TMP_PREFIXES = ("gpg", "pytest-of-", "gideon-", "gideon_", "autockin_test_", "wandou_pages_test_", "school-know-img-",
                "idle-", "face-enroll-", "agy-", "pi-run-", "nasprune-", "graph-selftest-", "probe-", ".gideon-")
#: Known top-level names under ~/.local/state/gideon (of new names in the state dir, only those that look like test / temp files are reported, see LEAKISH).
KNOWN_STATE = frozenset({
    "agents", "ask", "backlog", "catalog", "deploy", "devcreds", "dispatch", "ego-klasso", "findings", "gideon.db",
    "health", "knowledge", "logship", "prepush", "relay", "state", "worktrees", "pool-spool.jsonl.lock",
    "scratch-gb1b38",     # leftover (36K), already on the list, not new
})

#: Which new top-level names in the state dir count as "test / temp files": names containing these words, or ... other than .tmp / .swp (.tmp / .lock of atomic writes don't count)
LEAKISH = ("scratch", "tmp", "temp", "test", "pytest", "gpg", "mutate", "probe", "work")
NOISE_SUFFIXES = (".tmp", ".lock", ".swp", ".pid")

# ---- Probe subprocess: exit code 0 ok / 13 access denied / 14 cannot write / 15 read-back mismatch / 16 not mounted ----
_PROBE = r"""
import os, sys
root = sys.argv[1]
try:
    for sub in sys.argv[2:]:
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    p = os.path.join(root, ".probe-%d" % os.getpid())
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, b"gideon-scratch")
    os.fsync(fd)
    os.close(fd)
    with open(p, "rb") as f:
        back = f.read()
    os.unlink(p)
    os.listdir(root)
except PermissionError as e:
    print(e); sys.exit(13)
except OSError as e:
    print(e); sys.exit(14)
if back != b"gideon-scratch":
    print("read-back mismatch"); sys.exit(15)
print("ok")
"""


@dataclass(frozen=True)
class Status:
    ok: bool
    kind: str            # ok / unmounted / hung / denied / unwritable / readback
    detail: str = ""
    root: str = ""

    def line(self) -> str:
        return f"{self.kind}:{self.detail}" if self.detail else self.kind


Probe = Callable[[Path], Status]


class ScratchUnavailable(RuntimeError):
    pass


class ScratchConfigError(ScratchUnavailable):
    """Machine registry unreadable / root not an absolute path: ⛔ must not count as "this machine needs no external disk" (would silently fall back to the main disk); callers must refuse to dispatch / run."""


@functools.lru_cache(maxsize=8)
def _registry_root(host: str) -> str:
    from .. import config as C
    try:
        machines = C.load(check_handlers=False).machines
    except (C.ConfigError, OSError, ValueError, KeyError, TypeError) as e:     # registry missing / broken / unreadable: always refuse as "can't tell"
        raise ScratchConfigError(f"machine registry unreadable, cannot determine the scratch root: {type(e).__name__}: {str(e)[:120]}") from e
    for m in machines:
        if m.id == host:
            if m.scratch_root and not os.path.isabs(m.scratch_root):
                raise ScratchConfigError(f"scratch_root of {host} must be an absolute path: {m.scratch_root!r}")
            return m.scratch_root
    return ""


def configured_root(host: str | None = None, env: dict | None = None) -> Path | None:
    """This machine's external-disk root; not registered / explicitly off / machine unknown → None (unrestricted, as before); registry unreadable → ScratchConfigError.
    In subprocesses the dispatcher has already set `GIDEON_SCRATCH_ROOT`; trust it (no need to read the registry again)."""
    env = os.environ if env is None else env
    v = env.get(ROOT_ENV, "").strip()
    if v:
        return None if v.lower() == OFF else Path(v)
    if host is None:
        from .. import hostid
        try:
            host = hostid.host_id()
        except hostid.HostUnknown:     # machine unknown: can't claim it needs the disk (dispatch machines also have server_gate checking identity, fail-closed)
            return None
    raw = _registry_root(host)         # registry unreadable → ScratchConfigError, ⛔ don't swallow
    return Path(raw) if raw else None


def mount_point(root: Path) -> Path | None:
    """Root under /Volumes/<name> → that mount point; otherwise None (no mount required)."""
    parts = root.parts
    if len(parts) >= 3 and parts[1] == "Volumes":
        return Path("/", "Volumes", parts[2])
    return None


def safe_to_prune(host: str | None = None) -> bool:
    """May `git worktree prune` run: with the disk unmounted the worktree dirs on it "don't exist" and prune would delete their registrations as leftovers
    (worktrees become orphans when the disk returns); machines with a root registered must check the mount first (stat only, won't hang)."""
    try:
        root = configured_root(host)
    except ScratchConfigError:
        return False
    if root is None:
        return True
    mp = mount_point(root)
    return mp is None or mounted(mp)


def dirs(root: Path) -> dict[str, Path]:
    return {n: root / n for n in SUBDIRS}


def mounted(mp: Path, stat: Callable[[str], os.stat_result] = os.stat) -> bool:
    """The mount point is really mounted: exists and is on a different device from /Volumes (an empty dir left on the main disk doesn't count). stat doesn't hang, safe in-process."""
    try:
        return stat(str(mp)).st_dev != stat("/Volumes").st_dev
    except OSError:
        return False


def probe(root: Path, *, timeout: float = PROBE_TIMEOUT_S, python: str | None = None) -> Status:
    """Is the disk really readable and writable. Mount check in-process (stat), read/write in a subprocess with a hard timeout: if stuck (removable-volume permission not granted /
    another process holding up the volume) kill it and report hung, ⛔ never let the dispatcher itself get stuck."""
    mp = mount_point(root)
    if mp is not None and not mounted(mp):
        return Status(False, "unmounted", f"{mp} is not mounted (or is just an empty dir on the main disk)", str(root))
    proc = subprocess.Popen([python or sys.executable, "-I", "-c", _PROBE, str(root), *SUBDIRS],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                            start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.communicate(timeout=1)      # reap + close pipes; a child stuck in uninterruptible I/O won't die soon, don't wait, leave it to the OS
        except (OSError, subprocess.TimeoutExpired):
            pass
        return Status(False, "hung", f"read/write of {root} did not return within {timeout:.0f}s (OS permission missing / volume held up)", str(root))
    out = (out or "").strip()[:200]
    kinds = {0: ("ok", True), 13: ("denied", False), 14: ("unwritable", False), 15: ("readback", False)}
    kind, ok = kinds.get(proc.returncode, ("unwritable", False))
    return Status(ok, kind, "" if ok else out or f"probe subprocess exit code {proc.returncode}", str(root))


# ---- Dispatch gate ----
def _read_stamp(p: Path) -> str:
    try:
        return str(json.loads(p.read_text(encoding="utf-8")).get("kind", ""))
    except (OSError, ValueError, AttributeError):
        return ""


def gate(*, stamp: Path, push: Callable[[str, str], bool], probe_fn: Probe | None = None,
         host: str | None = None, env: dict | None = None) -> str:
    """Check before dispatching → empty string = go (incl. "this machine needs no external disk"); non-empty = why nothing is dispatched this round.
    Alerts only when the fault kind changes (`stamp` records the last pushed kind, cleared on recovery); `push(title, body)` returning True = not pushed (retry next time)."""
    try:
        root = configured_root(host, env)
    except ScratchConfigError as e:
        root, st = Path("?"), Status(False, "config", str(e), "?")
    else:
        st = None
    if root is None:
        return ""
    st = st or (probe_fn or probe)(root)
    if st.ok:
        try:
            stamp.unlink()
        except OSError:
            pass
        return ""
    # Chinese by design: push text the owner reads (the returned reason is the start of its body).
    why = f"外接盘 {root} 不可用({st.line()}),该轮不派;⛔ 不退回主硬盘"
    if _read_stamp(stamp) != st.kind:
        failed = push("Gideon 派活:外接盘不可用,已停派",
                      f"{why}。主硬盘只装软件,盘挂上 / 权限放开后下一拍自动续派。"
                      + ("要点:friday 上给运行派活器的 python 开「完全磁盘访问 / 可移除宗卷」权限(系统设置 → 隐私与安全性)。"
                         if st.kind in ("hung", "denied") else ""))
        if not failed:
            try:
                stamp.parent.mkdir(parents=True, exist_ok=True)
                stamp.write_text(json.dumps({"kind": st.kind, "at": time.time()}), encoding="utf-8")
            except OSError:
                pass
    return why


# ---- Derived environment ----
def child_vars(root: Path) -> dict[str, str]:
    d = dirs(root)
    return {
        ROOT_ENV: str(root),
        "TMPDIR": str(d["tmp"]),
        "PIP_CACHE_DIR": str(d["cache"] / "pip"),
        "UV_CACHE_DIR": str(d["cache"] / "uv"),
        "npm_config_cache": str(d["cache"] / "npm"),
        "XDG_CACHE_HOME": str(d["cache"] / "xdg"),
    }


def child_env(env: dict[str, str], host: str | None = None) -> dict[str, str]:
    """Environment for dispatch sessions / subprocesses: if this machine requires the external disk, point TMPDIR and caches there (other keys untouched); else return as is.
    ⛔ No probing or mkdir here (`gate` probed and created before the session starts), so the dispatcher process can't get stuck on the disk."""
    root = configured_root(host, env)
    return env if root is None else {**env, **child_vars(root)}


def artifact_dir(name: str) -> Path | None:
    """Output dir for mutate / replay etc.: artifacts/<name> on the external disk; disk not required → None (caller uses the system temp dir)."""
    root = configured_root()
    return None if root is None else dirs(root)["artifacts"] / name


def worktrees_dir(host: str | None = None) -> Path | None:
    root = configured_root(host)
    return None if root is None else dirs(root)["worktrees"]


def listdir_guard(path: Path, timeout: float = 5.0) -> list[str] | None:
    """List a directory with a timeout (stuck on an inaccessible volume → None), for status display, ⛔ don't let `dispatch status` hang in it."""
    res: list[list[str]] = []

    def run() -> None:
        try:
            res.append(sorted(p.name for p in path.iterdir() if p.is_dir()))
        except OSError:
            res.append([])
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout)
    return res[0] if res else None


# ---- Per-pytest-process temp dir ----
def _alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _is_postgres(pid: int) -> bool:
    try:
        out = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "postgres" in out


def kill_postmasters(run_dir: Path) -> list[int]:
    """Stop temp databases under run_dir (<x>/data/postmaster.pid): kill only pids confirmed to be postgres (guards against pid reuse)."""
    killed = []
    for pidf in run_dir.glob("*/data/postmaster.pid"):
        try:
            lines = pidf.read_text(encoding="utf-8").splitlines()
            pid = int(lines[0].strip())
        except (OSError, ValueError, IndexError):
            continue
        # line 2 of postmaster.pid is the data dir: it must be this temp db's (don't kill when the pid was reused by another postgres)
        if len(lines) < 2 or Path(lines[1].strip()).resolve() != pidf.parent.resolve():
            continue
        if _alive(pid) and _is_postgres(pid):
            try:
                os.kill(pid, signal.SIGQUIT)      # postgres "immediate" shutdown
                killed.append(pid)
            except OSError:
                pass
    if killed:
        time.sleep(0.5)
    return killed


def sweep_runs(base: Path) -> list[str]:
    """Remove gideon-run-<pid>-* dirs under base left by dead processes (tests cut off by SIGKILL / power loss) and stop their temp databases."""
    out = []
    try:
        names = [p for p in base.iterdir() if p.name.startswith(RUN_PREFIX)]
    except OSError:
        return out
    for p in names:
        try:
            pid = int(p.name[len(RUN_PREFIX):].split("-", 1)[0])
        except ValueError:
            continue
        if _alive(pid):
            continue
        kill_postmasters(p)
        shutil.rmtree(p, ignore_errors=True)
        out.append(str(p))
    return out


def adopt_session_tmp(*, probe_fn: Probe | None = None, env: dict | None = None, host: str | None = None,
                      now: float | None = None) -> Path | None:
    """Called at pytest start: give this run its own temp dir and point TMPDIR / tempfile at it, → the dir (`release_session_tmp` at the end).
    Machines requiring the external disk: unusable → ScratchUnavailable (⛔ no writing to the main disk); others: the dir is created in the system temp dir
    (which also sweeps up temp dirs tests didn't clean themselves)."""
    env_map = os.environ if env is None else env
    root = configured_root(host, env_map)
    if root is not None:
        st = (probe_fn or probe)(root)
        if not st.ok:
            raise ScratchUnavailable(f"external disk {root} unusable ({st.line()}): test temp files ⛔ must not go to the main disk, mount the disk / grant access first")
        base = dirs(root)["tmp"]
    else:
        base = Path(tempfile.gettempdir())
    sweep_runs(base)
    run = base / f"{RUN_PREFIX}{os.getpid()}-{int(time.time() if now is None else now)}"
    run.mkdir(parents=True, exist_ok=True)
    if root is not None:
        for k, v in child_vars(root).items():
            env_map.setdefault(k, v)
    env_map["TMPDIR"] = str(run)
    tempfile.tempdir = str(run)
    return run


def install_term_cleanup(run: Path | None) -> None:
    """Remove the private dir on SIGTERM / SIGHUP too (`timeout`, closed terminal, kill): by default Python just exits without pytest teardown.
    Remove the dir (incl. stopping temp dbs in it), then end with the default disposition; non-main threads (xdist workers) can't install it, skip (swept at next start)."""
    if run is None:
        return

    def handler(signum, frame):
        release_session_tmp(run)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def release_session_tmp(run: Path | None) -> None:
    if run is None:
        return
    kill_postmasters(run)
    shutil.rmtree(run, ignore_errors=True)


# ---- Leak check after dispatch ----
def system_tmp() -> Path:
    """The main disk's system temp dir (⛔ ignore TMPDIR: in dispatch sessions / pytest it already points to the external disk, the wrong place)."""
    if sys.platform == "darwin":
        try:       # _CS_DARWIN_USER_TEMP_DIR = 65537 (not in CPython's confstr_names, so only by number)
            v = os.confstr(65537)
            if v:
                return Path(v).resolve()
        except (ValueError, OSError):
            pass
    return Path("/tmp")


def watch_roots(env: dict | None = None) -> dict[str, Path]:
    """Main-disk places to watch: the dispatcher's own system temp dir + /tmp + Gideon state dir (+ old worktree dir). env defaults to the process environment."""
    env = os.environ if env is None else env
    base = env.get("GIDEON_STATE_DIR") or os.path.join(
        env.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    state = Path(base)
    roots = {"tmp": system_tmp(), "state": state, "state/worktrees": state / "worktrees"}
    if Path("/tmp").exists() and Path("/tmp").resolve() != roots["tmp"].resolve():
        roots["/tmp"] = Path("/tmp")
    return roots


def snapshot(roots: dict[str, Path] | None = None) -> dict[str, float]:
    """{<place>/<name>: mtime}: the system temp dir records only Gideon-prefixed names, the state dir all top-level names."""
    roots = roots or watch_roots()
    snap: dict[str, float] = {}
    for label, base in roots.items():
        try:
            entries = list(os.scandir(base))
        except OSError:
            continue
        for e in entries:
            if label in ("tmp", "/tmp") and not e.name.startswith(TMP_PREFIXES):
                continue
            try:
                snap[f"{base}/{e.name}"] = e.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
    return snap


def leaks(before: dict[str, float], after: dict[str, float], roots: dict[str, Path] | None = None) -> list[str]:
    """Gideon temp / state entries newly appearing on the main disk during a dispatch (list of paths). Known top-level names in the state dir and updates of existing worktrees don't count."""
    roots = roots or watch_roots()
    state = str(roots.get("state", ""))
    out = []
    for path in sorted(set(after) - set(before)):
        name = os.path.basename(path)
        if name.endswith(NOISE_SUFFIXES):          # other services' atomic-write .tmp / lock files: not test leftovers
            continue
        if state and os.path.dirname(path) == state:
            if name in KNOWN_STATE or not any(w in name.lower() for w in LEAKISH):
                continue                           # known, or a state file legitimately created by another service
        out.append(path)
    return out


# ---- Leftover list (Gideon's own, in the main disk's system temp dir) ----
def _live_pytest() -> bool:
    try:
        out = subprocess.run(["pgrep", "-f", "pytest"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return True        # can't tell if something is running → assume it is
    return bool(out.strip())


GRACE_S = 3600.0       # don't clean freshly created temp dirs (initdb not started yet, mutate running)


def legacy_candidates(tmp: Path | None = None, *, pytest_running: Callable[[], bool] = _live_pytest,
                      now: float | None = None) -> list[tuple[str, str, str]]:
    """Cleanable Gideon leftovers in the main disk's system temp dir → [(path, kind, note)]. Only names certainly Gideon's;
    anything in use (temp db process alive, pytest running) is kept."""
    tmp = tmp or system_tmp()
    out = []
    try:
        entries = sorted(os.scandir(tmp), key=lambda e: e.name)
    except OSError:
        return out
    busy = None
    now = time.time() if now is None else now
    for e in entries:
        name, p = e.name, Path(e.path)
        if not e.is_dir(follow_symlinks=False):
            continue
        try:
            fresh = now - e.stat(follow_symlinks=False).st_mtime < GRACE_S
        except OSError:
            continue
        if name.startswith(("autockin_test_", "wandou_pages_test_")):
            try:
                if not fresh and not any(p.iterdir()):
                    out.append((str(p), "empty-test-dir", "empty test temp dir (android_checkin test did not clean up)"))
            except OSError:
                pass
        elif name.startswith("gpg") and (p / "data").is_dir():
            pidf = p / "data" / "postmaster.pid"
            alive = fresh          # no postmaster.pid: possibly initdb in progress / just created, judge by age
            if pidf.is_file():
                try:
                    alive = _alive(int(pidf.read_text(encoding="utf-8").splitlines()[0].strip()))
                except (OSError, ValueError, IndexError):
                    alive = fresh
            if not alive:
                out.append((str(p), "stale-pg", "temp Postgres leftover (db process gone)"))
        elif name.startswith("pytest-of-"):
            busy = pytest_running() if busy is None else busy
            if not busy:
                out.append((str(p), "pytest-base", "pytest base dir (no pytest running)"))
        elif name.startswith("gideon-mutate-") and not fresh:
            out.append((str(p), "mutate", "mutate temp copy"))
    return out


def sweep_legacy(cands: list[tuple[str, str, str]], *, apply: bool = False) -> list[str]:
    """Delete the listed entries (list only by default); read back after deleting: still there = not deleted. → one result line each."""
    lines = []
    for path, kind, why in cands:
        if not apply:
            lines.append(f"[dry-run] {kind} {path}  {why}")
            continue
        shutil.rmtree(path, ignore_errors=True)
        lines.append(f"{'deleted' if not os.path.exists(path) else 'NOT deleted'} {kind} {path}")
    return lines
