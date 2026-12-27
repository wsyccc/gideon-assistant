"""Sole entry to the MI 6: a "door" installed at the original `~/opt/platform-tools/adb`.

Bare `adb` (absolute path / PATH / alias / subprocess) lands here; callers from an agent session or ssh -> refused, leaving only
`guardbin/adb` (through the phoneguard allow-list). Production services under cron / pm2 and Python code in the repo pass as before.
The real adb is renamed `adb.real` in the same directory. Guards against mistakes, not a sandbox. Design doc docs/design/phone-guard.md "MI 6 sole entry".
Standard library only, a single runnable file: `adbdoor.py run|install|uninstall|ensure|status <adb path> [args…]`.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import shlex
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
REAL_SUFFIX = ".real"
MARK = b"# gideon-adb-door"
#: "a door was installed here" is recorded outside the platform-tools directory: it can be reinstalled after an upgrade replaces the whole directory
INSTALLED = ".gideon-adb-door"
RC_BLOCKED = 126
#: commands that don't touch a phone: allowed even typed bare in a session
HARMLESS = frozenset(("devices", "version", "help", "--version", "--help"))
#: agent CLI process names; for node-launched ones look at the script name, for native installs at the path
AGENT_NAMES = frozenset(("claude", "codex", "qwen", "agy", "gemini"))
AGENT_PATHS = ("/claude/versions/", "/claude-code/", "@openai/codex", "/qwen-code/")
#: scripts under these repo trees and `-m` of these two packages count as Gideon's own code
CODE_DIRS = ("services", "src/gideon", "bin")
CODE_PACKAGES = frozenset(("gideon", "autocheckin"))

ENTRY = "services/android_checkin/auto_checkin/guardbin/adb"


def _sibling(path: str) -> Path:
    full = Path(path).resolve()
    return full.with_name(full.name + REAL_SUFFIX)


def real_binary(path: str) -> str:
    """Path of a doored adb -> real adb; without a door returns it unchanged. Trusted repo code uses it directly (it passes the code gate itself)."""
    if not path:
        return path
    try:
        full = path if os.sep in path else shutil.which(path)        # bare names like ADB=adb are resolved on PATH
        if not full:
            return path
        cand = _sibling(full)
        # the entry is not the door (uninstalled / overwritten by an upgrade): use the entry itself; the .real beside it may be old
        return str(cand) if is_door(Path(full)) and cand.is_file() else path
    except OSError:
        return path


# ---------------- who is calling ----------------


def _python_env(base: Path) -> "dict[str, str]":
    """The two environment variables that affect where `-m` loads from."""
    try:
        env = (base / "environ").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        env = []
    got = dict(e.split("=", 1) for e in env if e.startswith(("PYTHONPATH=", "PYTHONSAFEPATH=")))
    return {"pythonpath": got.get("PYTHONPATH", ""), "safepath": got.get("PYTHONSAFEPATH", "")}


def read_chain(pid: int, proc: str = "/proc", limit: int = 40) -> "list[dict]":
    """Process chain from the caller up to init; if not reaching the top (unreadable / too deep) append a truncated marker."""
    chain: "list[dict]" = []
    while pid > 1 and len(chain) < limit:
        base = Path(proc) / str(pid)
        try:
            stat = (base / "stat").read_text(errors="replace")
            argv = (base / "cmdline").read_bytes().decode(errors="replace").split("\0")
            parent = int(stat[stat.rfind(")") + 2:].split()[1])
        except (OSError, IndexError, ValueError):
            break
        try:
            cwd = os.readlink(base / "cwd")
        except OSError:
            cwd = ""
        chain.append({"comm": stat[stat.find("(") + 1:stat.rfind(")")], "argv": [a for a in argv if a], "cwd": cwd,
                      **_python_env(base)})
        pid = parent
    if chain and pid > 1:
        chain.append({"comm": "", "argv": [], "truncated": True})
    return chain


def session_marker(p: dict) -> str:
    """Is this level a session (came in via ssh / agent CLI) -> its name; otherwise empty."""
    argv = p.get("argv") or []
    head = os.path.basename(argv[0]) if argv else ""
    if p.get("comm", "").startswith("sshd") or head.startswith("sshd"):
        return "ssh session"
    if head == "tailscaled" and "be-child" in argv:
        return "ssh session"
    names = {os.path.basename(a.split()[0]) for a in argv[:2] if a.split()} | {p.get("comm", "")}
    if hit := names & AGENT_NAMES:
        return f"agent({sorted(hit)[0]})"
    if any(m in a for a in argv[:2] for m in AGENT_PATHS):
        return "agent"
    return ""


def _inside(path: str, repo: Path) -> bool:
    real = os.path.realpath(path) + os.sep      # the package directory itself (src/gideon) counts as inside
    return any(real.startswith(os.path.realpath(repo / d) + os.sep) for d in CODE_DIRS)


def _module_from_repo(name: str, p: dict, repo: Path, flags: str = "") -> bool:
    """Which copy `-m <pkg>` would actually load (current directory first, then PYTHONPATH): it must be the repo's, a same-name package outside doesn't count.
    flags = single-letter switches before `-m`: -I / -P skip the current directory, -I / -E ignore PYTHONPATH."""
    if name not in CODE_PACKAGES:
        return False
    cwd = p.get("cwd") or "/nonexistent"
    no_env = bool(set(flags) & {"I", "E"})
    here = [] if set(flags) & {"I", "P"} or (p.get("safepath") and not no_env) else [cwd]
    extra = [] if no_env else p.get("pythonpath", "").split(os.pathsep)
    for d in [*here, *filter(None, extra)]:
        base = os.path.join(cwd, d, name)
        for found in (base, base + ".py"):
            if os.path.exists(found):
                return _inside(found, repo)
    return False


def gideon_code(p: dict, repo: Path = REPO) -> bool:
    """Is this level a Python running repo code (`-c`, scripts outside the repo and pytest don't count)."""
    argv = p.get("argv") or []
    if not argv or not os.path.basename(argv[0]).lower().startswith("python"):
        return False
    args = argv[1:]
    i, flags = 0, ""
    while i < len(args):
        a = args[i]
        if a == "-" or a.startswith("--") and a != "--check-hash-based-pycs":
            return False
        if a.startswith("--"):
            i += 2
            continue
        if not a.startswith("-"):
            return _inside(os.path.join(p.get("cwd") or "/nonexistent", a), repo)
        step = 1
        for n, ch in enumerate(a[1:], 1):     # short options may be bundled (-Ic / -Imgideon): split them the way Python reads them
            if ch == "c":
                return False
            if ch == "m":
                name = a[n + 1:] or "".join(args[i + 1:i + 2])
                return _module_from_repo(name.split(".")[0], p, repo, flags)
            if ch in "WX":
                step = 1 if a[n + 1:] else 2
                break
            flags += ch
        i += step
    return False


def refusal(chain: "list[dict]", repo: Path = REPO) -> str:
    """Process chain (first = direct caller) -> refusal reason; empty = allow. Unreadable / incomplete chain = refuse."""
    if not chain:
        return "caller unknown"
    direct = next((p for p in chain if p.get("comm") != "timeout"), None)
    if direct and gideon_code(direct, repo):
        return ""
    for p in chain:
        if who := session_marker(p):
            return f"from {who}"
    return "incomplete process chain" if any(p.get("truncated") for p in chain) else ""


def run(public: str, args: "list[str]", chain: "list[dict] | None" = None) -> int:
    real = str(_sibling(public))          # only the door script gets here; don't look at the entry content (it may be being uninstalled)
    if not os.path.isfile(real):
        print(f"adb door: cannot find {real}", file=sys.stderr)
        return 127
    if not (not args or (len(args) <= 2 and args[0] in HARMLESS)):
        why = refusal(read_chain(os.getppid()) if chain is None else chain)
        if why:
            print(f"⛔ bare adb may not touch the MI 6 ({why}). Sole entry: {shlex.quote(str(REPO / ENTRY))} "
                  "[-s <ip:port>] shell … (through the phoneguard allow-list)", file=sys.stderr)
            return RC_BLOCKED
    os.execv(real, [real, *args])
    return 0      # reached only when a test replaces execv


# ---------------- install / uninstall ----------------


def is_door(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return MARK in f.read(400)
    except OSError:
        return False


def door_text(repo: Path = REPO) -> str:
    script = repo / "services/android_checkin/auto_checkin/autocheckin/adbdoor.py"
    return ("#!/bin/sh\n"
            f"{MARK.decode()}: sole entry to the MI 6; the real adb is adb{REAL_SUFFIX} in this directory. "
            "Remove: adbdoor.py uninstall, see docs/design/phone-guard.md\n"
            f"PY={shlex.quote(str(repo / 'bin/gideon-python'))}\n"
            f"[ -x \"$PY\" ] || PY=/usr/bin/python3\n"
            f"exec \"$PY\" -I {shlex.quote(str(script))} run \"$0\" \"$@\"\n")


def _marker(public: Path) -> Path:
    return public.parent.parent / INSTALLED


@contextlib.contextmanager
def _locked(public: Path):
    """Install / uninstall / reinstall are mutually exclusive: installing halfway through an uninstall would overwrite the only real adb."""
    with open(public.parent.parent / (INSTALLED + ".lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _install(public: Path, repo: Path) -> str:
    """Idempotent. The original location always has an executable (hard-link .real first, then swap the door in atomically). Caller holds the lock."""
    real = public.with_name(public.name + REAL_SUFFIX)
    if public.is_symlink():
        raise ValueError(f"{public} is a symlink, not installing (the link would be taken for adb itself)")
    done = "already a door, rewritten"
    if public.is_file() and not is_door(public):
        tmp = public.with_name(public.name + ".link-tmp")
        tmp.unlink(missing_ok=True)
        os.link(public, tmp)
        os.replace(tmp, real)
        done = "installed"
    if not real.is_file():
        raise ValueError(f"no real adb: neither {public} nor {real} is one")
    _marker(public).touch()              # record the marker before swapping the door: if it fails midway, the next ensure finishes
    tmp = public.with_name(public.name + ".door-tmp")
    tmp.write_text(door_text(repo), encoding="utf-8")
    tmp.chmod(0o755)
    os.replace(tmp, public)
    return done


def _absolute(public) -> Path:
    """Marker and lock live in the parent's parent: `./adb` without an absolute path would land inside platform-tools. Don't resolve symlinks (install must recognise them)."""
    return Path(os.path.abspath(public))


def install(public: Path, repo: Path = REPO) -> str:
    """-> what was done."""
    public = _absolute(public)
    if not public.parent.is_dir():
        raise ValueError(f"no such directory: {public.parent}")
    with _locked(public):
        return _install(public, repo)


def uninstall(public: Path) -> str:
    """Put the real adb back at the entry; keep `.real` (processes launching by that path are unaffected, the next install overwrites it)."""
    public = _absolute(public)
    real = public.with_name(public.name + REAL_SUFFIX)
    if not public.parent.is_dir():
        return "no door installed"
    with _locked(public):
        done = "no door installed"
        if is_door(public) and not real.is_file():
            raise ValueError(f"door present but {real} is missing: restore {real} from backup first, then uninstall")
        if is_door(public):
            tmp = public.with_name(public.name + ".link-tmp")
            tmp.unlink(missing_ok=True)
            os.link(real, tmp)
            os.replace(tmp, public)
            done = "uninstalled"
        _marker(public).unlink(missing_ok=True)       # delete the marker only after swapping back
    return done


def ensure(public: Path, repo: Path = REPO) -> str:
    """On a machine that had it, the door was overwritten (platform-tools upgrade) -> reinstall; never-installed machines untouched. -> what was done (empty = nothing to do)."""
    public = _absolute(public)
    if not _marker(public).is_file() or not public.is_file():
        return ""
    with _locked(public):
        real = public.with_name(public.name + REAL_SUFFIX)
        if is_door(public) and not real.is_file():
            raise ValueError(f"door present but {real} is missing, phone unreachable: restore {real} from backup")
        if not _marker(public).is_file() or is_door(public):     # check again under the lock: it may just have been uninstalled
            return ""
        _install(public, repo)
    return "adb door had been overwritten, reinstalled"


def main(argv: "list[str]") -> int:
    if len(argv) < 2 or argv[0] not in ("run", "install", "uninstall", "ensure", "status"):
        print("usage: adbdoor.py run|install|uninstall|ensure|status <adb path> [args…]", file=sys.stderr)
        return 2
    cmd, path, rest = argv[0], argv[1], argv[2:]
    if cmd == "run":
        return run(path, rest)
    if cmd == "status":
        print("installed" if is_door(Path(path)) and real_binary(path) != path else "not installed")
        return 0
    try:
        out = {"install": install, "uninstall": uninstall, "ensure": ensure}[cmd](Path(path))
    except (OSError, ValueError) as e:
        print(f"adb door {cmd} failed: {e}", file=sys.stderr)
        return 1
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
