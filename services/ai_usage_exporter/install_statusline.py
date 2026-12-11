#!/usr/bin/env python3
"""Hook a machine's Claude Code statusline up to the quota pusher.

In the settings.json of ~/.claude and ~/.claude_all (only those that exist), wrap statusLine.command with
claude_statusline.py: the original command goes verbatim into `--inner '<original>'` (the dev harness's
usage-wrapper.sh still receives the same stdin and still renders; its files are never touched). With no original
command, the pusher prints a line itself. Backs up to `settings.json.bak-gideon-<time>` before writing and reads
back afterwards; rerunning with the same arguments changes nothing (idempotent).

Usage (without --apply / --uninstall = check only; prints each directory's current and intended command):
  local:   bin/gideon-python services/ai_usage_exporter/install_statusline.py --host mac [--apply|--uninstall]
  remote:  on server add --target <ssh alias>, e.g. --host rusty --target rusty --apply
           (copies the pusher to the remote ~/.local/share/gideon/ai-usage/, then pipes this file over ssh
           to the remote's own python3)
Placement / shipping: on server the pusher is the repo copy (~/services/ai_usage/claude_statusline.py symlink,
autosynced with main) and POSTs to the local exporter; other machines use the copied pusher and relay via
`ssh server-remote` (the exporter port is only open to HA).

This file is piped verbatim to the remote's system python3 (3.9 on rusty): stdlib only, no 3.10+ syntax.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PUSHER_NAME = "claude_statusline.py"
SERVER_PUSHER = "~/services/ai_usage/claude_statusline.py"     # server: symlink to the repo copy
REMOTE_PUSHER = "~/.local/share/gideon/ai-usage/claude_statusline.py"
SERVER_SSH = "server-remote"                                   # alias for server in each machine's ~/.ssh/config
CONFIG_DIRS = (".claude", ".claude_all")
_HOST_RE = re.compile(r"^[a-z0-9_-]{1,20}$")
_TARGET_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")


def plan_for_host(host: str) -> dict:
    """Where this machine's pusher lives and how it ships data."""
    if host == "server":
        return {"pusher": os.path.expanduser(SERVER_PUSHER), "ship": "local", "copy": False}
    return {"pusher": os.path.expanduser(REMOTE_PUSHER), "ship": "ssh:" + SERVER_SSH, "copy": True}


def pick_python() -> str:
    for candidate in ("/usr/bin/python3", shutil.which("python3") or ""):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return sys.executable


def desired_command(python: str, pusher: str, host: str, ship: str, inner: str) -> str:
    command = "%s %s --host %s --ship %s" % (shlex.quote(python), shlex.quote(pusher), host, ship)
    return command + (" --inner " + shlex.quote(inner) if inner else "")


def split_existing(command) -> tuple[bool, str, str | None]:
    """Existing command -> (wrapped by us?, original inner command, reason if unsure). A foreign command becomes the inner command as a whole."""
    if not command:
        return False, "", None
    if PUSHER_NAME not in command:
        return False, command, None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return True, "", "statusLine command mentions %s but cannot be parsed; fix by hand" % PUSHER_NAME
    if len(tokens) >= 2 and tokens[1].endswith(PUSHER_NAME):
        rest = tokens[2:]
        if len(rest) == 1 and rest[0] in ("claude", "claude_all"):
            return True, "", None            # legacy server form: python3 .../claude_statusline.py claude
        options, inner = {}, ""
        while rest:
            flag = rest.pop(0)
            if flag not in ("--host", "--ship", "--inner") or not rest or flag in options:
                # Unrecognized tail (e.g. a hand-added `&& ...`): reinstall/uninstall would drop it, so stop for a human
                return True, "", "statusLine command has extra parts after %s; fix by hand" % PUSHER_NAME
            options[flag] = rest.pop(0)
        return True, options.get("--inner", inner), None
    # E.g. another command already pipes into our script: wrapping again would push twice, so stop for a human
    return True, "", "%s already appears inside another statusLine command; fix by hand" % PUSHER_NAME


def current_command(settings: dict) -> tuple[str | None, str | None]:
    line = settings.get("statusLine")
    if line is None:
        return None, None
    if not isinstance(line, dict) or line.get("type", "command") != "command":
        return None, "statusLine is not a command statusline; fix by hand"
    command = line.get("command")
    return (command if isinstance(command, str) else None), None


def plan_settings(settings: dict, mode: str, python: str, pusher: str, host: str, ship: str):
    """-> (new settings or None = no change, info). Pure function; touches no files."""
    command, problem = current_command(settings)
    ours, inner, unsure = (False, "", None) if problem else split_existing(command)
    problem = problem or unsure
    info = {"before": command, "after": command, "changed": False, "problem": problem}
    if problem:
        return None, info
    new = copy.deepcopy(settings)
    if mode == "uninstall":
        if not ours:
            return None, info
        if inner:
            new["statusLine"]["command"] = inner
        else:
            new.pop("statusLine", None)
        info.update({"after": inner or None, "changed": True})
        return new, info
    want = desired_command(python, pusher, host, ship, inner)
    info["after"] = want
    if command == want:
        return None, info
    line = new.get("statusLine") if isinstance(new.get("statusLine"), dict) else {}
    line.update({"type": "command", "command": want})
    new["statusLine"] = line
    info["changed"] = True
    return new, info


class SettingsChanged(RuntimeError):
    """settings.json changed between our read and our replace (Claude Code saving settings / another installer)."""


_UNCHECKED = object()


def _read_bytes(path: Path, dir_fd: int | None = None):
    """Raw bytes; None if the file is missing. With dir_fd, read by name inside that (locked) directory inode."""
    try:
        fd = os.open(path.name if dir_fd is not None else str(path), os.O_RDONLY, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def _stat_or_none(name: str, dir_fd: int | None = None):
    try:
        return os.stat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None


def _make_temp(dir_fd: int, name: str) -> tuple[int, str]:
    """Exclusively create a temp file in the locked directory (via dir fd, never by path) -> (fd, name)."""
    while True:
        temp = ".%s.%s" % (name, os.urandom(4).hex())
        try:
            return os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd), temp
        except FileExistsError:
            continue


def _backup(path: Path, data: bytes, mode: int, stamp: str) -> str:
    """Create the backup with O_EXCL: two runs in the same second or two concurrent installers never overwrite each other's backup."""
    counter = 0
    while True:
        name = "%s.bak-gideon-%s%s" % (path, stamp, "-%d" % counter if counter else "")
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        except FileExistsError:
            counter += 1
            continue
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return name


def _lock_holds(path: Path, lock) -> bool:
    """`lock` = (dir fd, real file) from _lock_target; None = unlocked (check only), always holds. Holds iff both:
    the symlink still resolves to the locked file (same realpath, and stat by path equals stat by name inside the
    locked dir, or both are missing -- realpath folds missing/.. lexically while the kernel cannot resolve it); and
    the locked directory is still at that path (not replaced by a same-named directory, not moved away)."""
    if lock is None:
        return True
    fd, target = lock
    try:
        if os.path.realpath(str(path)) != str(target) \
                or not os.path.samestat(os.fstat(fd), os.stat(str(target.parent))):
            return False
    except FileNotFoundError:
        return False
    via_path, in_dir = _stat_or_none(str(path)), _stat_or_none(target.name, fd)
    if via_path is None or in_dir is None:
        return via_path is None and in_dir is None
    return os.path.samestat(via_path, in_dir)


def _changed() -> SettingsChanged:
    return SettingsChanged("settings.json changed while installing; nothing written, rerun")


def write_settings(path: Path, settings: dict, stamp: str, original=_UNCHECKED, lock=None) -> str | None:
    """Backup -> atomic write (preserving mode) -> return the backup path.

    A symlink (centrally managed config) is written through to its target; it is never replaced by a regular file.
    `original` = the raw bytes read earlier (None = file was absent): re-read before backup and before replace; on
    mismatch raise SettingsChanged and write nothing, so settings saved meanwhile by Claude Code or anyone else are
    never clobbered by a stale snapshot. `lock` = the lock from _lock_target (taken here if not given): read, temp
    file, replace and cleanup all go through the locked dir fd (never by path, never re-resolving the symlink), so a
    swapped directory cannot receive the write; the lock is re-validated before backup and before replace (a
    retargeted symlink -- even with identical content -- or a replaced directory aborts). A tiny window remains
    between the last check and the replace: a concurrent Claude Code save would be overwritten, a moved directory
    would get the write (read-back then reports verified=false). That is the narrowest possible without changing
    Claude Code itself."""
    own = lock is None
    if own:
        lock = _lock_target(path)
    try:
        return _write_locked(path, settings, stamp, original, lock)
    finally:
        if own:
            os.close(lock[0])


def _write_locked(path: Path, settings: dict, stamp: str, original, lock) -> str | None:
    dir_fd, target = lock
    name = target.name
    current = _read_bytes(target, dir_fd)
    if (original is not _UNCHECKED and current != original) or not _lock_holds(path, lock):
        raise _changed()
    backup = None
    mode = 0o600
    if current is not None:
        mode = os.stat(name, dir_fd=dir_fd).st_mode & 0o777
        backup = _backup(path, current, mode, stamp)
    fd, temp = _make_temp(dir_fd, name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
        if (original is not _UNCHECKED and _read_bytes(target, dir_fd) != current) or not _lock_holds(path, lock):
            raise _changed()
        os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        try:
            os.unlink(temp, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
    return backup


LOCK_TRIES = 3
LOCK_RETRY_WAIT = 0.1   # seconds: wait out a directory being renamed away and back, then re-resolve


def _lock_target(path: Path) -> tuple[int, Path]:
    """Mutual exclusion for installers editing the same settings.json -> (lock fd, locked real file).

    Locks the directory of the symlink-resolved real file: ~/.claude and ~/.claude_all may both symlink to one
    centrally managed settings.json, and locking each config dir separately would not stop two installers editing
    that one file. Locks the directory, not the file: settings.json gets replaced, so locking its old inode is
    useless. After locking, checks _lock_holds: if the symlink was retargeted, the directory replaced, or briefly
    missing, release, wait and relock the new target; after LOCK_TRIES failures raise FileNotFoundError if the
    directory never appeared, else SettingsChanged. Only one lock at a time, so no deadlock.
    Unreadable directory (write + execute only) -> cannot open, cannot lock, no dir fd: report the error and write
    nothing. Never fall back to an unlocked write (that is the clobbering again), and never leave lock files in
    someone else's dotfiles directory."""
    for attempt in range(LOCK_TRIES):
        if attempt:
            time.sleep(LOCK_RETRY_WAIT)
        target = Path(os.path.realpath(str(path)))
        try:
            fd = os.open(str(target.parent), os.O_RDONLY)
        except FileNotFoundError:
            if attempt == LOCK_TRIES - 1:
                raise
            continue
        except PermissionError:
            raise PermissionError("cannot lock %s: the directory needs read permission; settings not changed"
                                  % target.parent) from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if _lock_holds(path, (fd, target)):
                return fd, target
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
    raise SettingsChanged("settings.json symlink keeps changing or does not resolve; nothing written, rerun")


def _apply_dir(config: Path, entry: dict, mode: str, python: str, pusher: Path, host: str, ship: str,
               stamp: str) -> None:
    path = config / "settings.json"
    lock = _lock_target(path) if mode in ("apply", "uninstall") else None
    try:
        original = _read_bytes(lock[1], lock[0]) if lock is not None else _read_bytes(path)
        if not _lock_holds(path, lock):
            raise _changed()     # Retargeted between lock and read: what we read is not the live file, so even "no change" cannot be reported
        try:
            settings = json.loads(original.decode("utf-8")) if original is not None else {}
        except ValueError as exc:
            raise ValueError("settings.json unreadable: %s" % exc) from None
        if not isinstance(settings, dict):
            raise ValueError("settings.json unreadable: settings.json is not an object")
        new, info = plan_settings(settings, mode, python, str(pusher), host, ship)
        entry.update(info)
        if new is not None and mode in ("apply", "uninstall"):
            entry["backup"] = write_settings(path, new, stamp, original=original, lock=lock)
            got, _ = current_command(json.loads(path.read_text(encoding="utf-8")))
            entry["verified"] = got == info["after"]
        elif new is not None:
            entry["would_change"] = True
            entry["changed"] = False
    finally:
        if lock is not None:
            os.close(lock[0])   # closing releases the lock


def login_email(config: Path) -> str | None:
    try:
        account = json.loads((config / ".claude.json").read_text(encoding="utf-8")).get("oauthAccount") or {}
    except (OSError, ValueError, AttributeError):
        return None
    return account.get("emailAddress") if isinstance(account, dict) else None


def sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def run_local(host: str, mode: str, copy_pusher: bool = True, home: Path | None = None,
              source_dir: Path | None = None, python: str | None = None, expect_sha: str = "") -> dict:
    """Run locally: copy the pusher (on --apply when needed) -> edit settings.json per config dir -> read back."""
    home = home or Path.home()
    plan = plan_for_host(host)
    pusher = Path(plan["pusher"].replace(os.path.expanduser("~"), str(home), 1))
    python = python or pick_python()
    report: dict = {"host": host, "mode": mode, "python": python, "pusher": str(pusher), "ship": plan["ship"], "dirs": []}
    if mode == "apply" and plan["copy"] and copy_pusher:
        source = (source_dir or Path(__file__).resolve().parent) / PUSHER_NAME
        pusher.parent.mkdir(parents=True, exist_ok=True)
        # Atomic replace: Claude Code may be running this script; truncating in place could expose half a file
        fd, temp = tempfile.mkstemp(prefix="." + PUSHER_NAME + ".", dir=str(pusher.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(source.read_bytes())
            os.chmod(temp, 0o644)
            os.replace(temp, str(pusher))
        finally:
            try:
                os.unlink(temp)
            except FileNotFoundError:
                pass
    if mode == "apply" and not expect_sha and not plan["copy"]:
        # server does not copy: the statusline points at the ~/services/ai_usage symlink (main clone). It must be
        # the same version as this installer's sibling, or the new arguments may be unknown to an older script
        # (main clone not pulled yet / installer run from another worktree)
        source = (source_dir or Path(__file__).resolve().parent) / PUSHER_NAME
        expect_sha = sha256(source) or ""
    report["pusher_sha256"] = sha256(pusher)
    if mode == "apply" and not report["pusher_sha256"]:
        report["error"] = "pusher script missing at %s" % pusher
        return report
    if mode == "apply" and expect_sha and report["pusher_sha256"] != expect_sha:
        # The remote copy differs from the repo (corrupted / overwritten concurrently): never point the statusline at it
        report["error"] = "pusher script at %s does not match the repo copy; settings not changed" % pusher
        return report
    stamp = time.strftime("%Y%m%d%H%M%S")
    for name in CONFIG_DIRS:
        config = home / name
        if not config.is_dir():
            continue
        entry = {"dir": "~/" + name, "login": login_email(config)}
        try:
            _apply_dir(config, entry, mode, python, pusher, host, plan["ship"], stamp)
        except (OSError, ValueError, RuntimeError) as exc:
            # Any read/backup/write/read-back error is recorded on this directory only; never crash the process:
            # an earlier directory may already be changed, and the report must show what it became and where the
            # backup is (a remote caller only gets this JSON)
            entry["problem"] = str(exc) if isinstance(exc, (SettingsChanged, ValueError)) \
                else "%s: %s" % (type(exc).__name__, exc)
        report["dirs"].append(entry)
    return report


def run_remote(target: str, host: str, mode: str, run=subprocess.run, source_dir: Path | None = None) -> dict:
    """Run from server against a remote machine: copy the pusher over ssh, then pipe this file to the remote python3 in local mode."""
    source_dir = source_dir or Path(__file__).resolve().parent
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", target]
    pusher_source = (source_dir / PUSHER_NAME).read_text(encoding="utf-8")
    if mode == "apply":
        directory = os.path.dirname(REMOTE_PUSHER)
        # unique temp name per run, then mv (atomic; concurrent installs never clobber each other)
        copy_cmd = ('mkdir -p %s && t=$(mktemp %s/.claude_statusline.XXXXXX) && cat > "$t" && chmod 644 "$t" && mv "$t" %s'
                    % (directory, directory, REMOTE_PUSHER))
        copied = run(ssh + [copy_cmd], input=pusher_source, capture_output=True, text=True, timeout=30)
        if copied.returncode:
            return {"host": host, "target": target, "error": "copy pusher failed (exit %s)" % copied.returncode}
    expected = hashlib.sha256(pusher_source.encode("utf-8")).hexdigest()
    result = run(ssh + ["python3", "-", "--host", host, "--mode", mode, "--no-copy", "--expect-sha", expected],
                 input=(source_dir / "install_statusline.py").read_text(encoding="utf-8"),
                 capture_output=True, text=True, timeout=60)
    lines = (result.stdout or "").strip().splitlines()
    try:
        report = json.loads(lines[-1]) if lines else {}
    except ValueError:
        report = {}
    if not isinstance(report, dict) or not report:
        return {"host": host, "target": target, "error": "remote run failed (exit %s): %s"
                % (result.returncode, (result.stderr or "").strip()[-200:])}
    # A non-zero remote exit still carries a full report (one dir changed, another failed): keep it so changed settings stay visible
    report["target"] = target
    report["remote_exit"] = result.returncode
    # Only apply requires the remote script to match the repo; a missing/old script is not a failure for uninstall/check
    report["pusher_matches_repo"] = report.get("pusher_sha256") == expected if mode == "apply" else None
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Wrap Claude Code statusline with the usage pusher")
    parser.add_argument("--host", required=True, help="this machine's name on the panel: server / rusty / friday / mac")
    parser.add_argument("--target", default="", help="run on another machine over ssh (from server)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true")
    group.add_argument("--uninstall", action="store_true")
    parser.add_argument("--mode", default="", help=argparse.SUPPRESS)       # internal, used by remote runs
    parser.add_argument("--no-copy", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--expect-sha", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not _HOST_RE.match(args.host):
        parser.error("bad --host")
    mode = args.mode or ("apply" if args.apply else "uninstall" if args.uninstall else "check")
    if mode not in ("check", "apply", "uninstall"):
        parser.error("bad mode")
    if args.target:
        if not _TARGET_RE.match(args.target):
            parser.error("bad --target")
        report = run_remote(args.target, args.host, mode)
    else:
        report = run_local(args.host, mode, copy_pusher=not args.no_copy, expect_sha=args.expect_sha)
    bad = report.get("error") or report.get("pusher_matches_repo") is False or report.get("remote_exit") \
        or any(d.get("problem") or d.get("verified") is False for d in report.get("dirs", []))
    print(json.dumps(report, ensure_ascii=False))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
