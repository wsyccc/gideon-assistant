"""The `adb` shell: bare `adb …` typed by the supervisor agent / check-in scripts passes the same code gate and call gate through it, then goes to the real adb.

The only way to the MI 6 (bare adb in a session is refused by `adbdoor`). `alex/_env.sh` also puts `guardbin/` at the front of PATH.
`shell` / `exec-out` / `exec-in` pass phoneguard; other subcommands and global flags go through a whitelist, anything unrecognised is blocked.
Blocked -> exit code 126, reason on stderr. Spec: docs/design/phone-guard.md.
"""
from __future__ import annotations

import os
import shlex
import shutil
import sys
from pathlib import Path

from . import adbdoor, phoneguard
from .adb import STATE, Adb, AdbError

GUARD_DIR = Path(__file__).resolve().parents[1] / "guardbin"
RC_BLOCKED = 126
_VALUE_FLAGS = ("-s", "-t", "-H", "-P", "-L")        # for splitting off the subcommand; whether it's allowed is _ALLOWED_FLAGS
# : only device selection / version (value = number of words taken). ⛔ -a / -L / -H / -P: they can open the adb server on another interface or connect to another server
_ALLOWED_FLAGS = {"-s": 2, "-t": 2, "-d": 1, "-e": 1, "--version": 1, "--help": 1}
# : sources of adb pull; single files only (recursive directory pulls would take SMS / call backups inside)
_PULLABLE = ("/sdcard/", "/data/local/tmp/", "/data/app/")
_PULL_TYPES = (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".xml", ".txt", ".raw", ".gz", ".apk")
# : env vars pointing the real adb at another server (equivalents of -H / -P / -L)
_SERVER_ENV = ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS", "ANDROID_ADB_SERVER_PORT")
# : subcommands that run nothing on the phone and can't change it. Install / uninstall, reboot, root, tcpip / usb, sideload, backup, logcat
# : (notification bodies) and forward are all absent
_HOST_OK = frozenset(("", "devices", "connect", "disconnect", "reconnect", "start-server", "kill-server",
                      "get-state", "get-serialno", "get-devpath", "version", "help", "pull", "push"))


def real_adb(env=None) -> str:
    """Path of the real adb (⛔ must not point back at this shell)."""
    env = os.environ if env is None else env
    path = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p and Path(p).resolve() != GUARD_DIR)
    for cand in (env.get("GIDEON_REAL_ADB"), env.get("ADB"), shutil.which("adb", path=path),
                 str(Path("~/opt/platform-tools/adb").expanduser())):
        if cand and Path(cand).resolve().parent != GUARD_DIR and Path(cand).exists():
            return adbdoor.real_binary(cand)      # machine with the door installed: go straight to adb.real (only what passed this gate gets here)
    return ""


def split_argv(argv: "list[str]") -> "tuple[list[str], str, list[str]]":
    """-> (global flags, subcommand, subcommand args)."""
    i = 0
    while i < len(argv) and argv[i].startswith("-"):
        i += 2 if argv[i] in _VALUE_FLAGS else 1
    return argv[:i], (argv[i] if i < len(argv) else ""), argv[i + 1:]


def device_command(sub: str, rest: "list[str]") -> "str|None":
    """The command string to run on the phone; subcommand that runs nothing on the phone -> None."""
    if sub not in ("shell", "exec-out", "exec-in"):
        return None
    while rest and rest[0].startswith("-"):            # -n / -T / -t / -x / -e of adb shell
        rest = rest[2:] if rest[0] == "-e" else rest[1:]
    return " ".join(rest)


class _Via(Adb):
    def __init__(self, adb: str, flags: "list[str]"):
        self.adb, self.flags = adb, flags

    def _run(self, *args):
        import subprocess
        r = subprocess.run([self.adb, *self.flags, *args], capture_output=True, text=True, timeout=60)
        return r.returncode, (r.stdout or "") + (r.stderr or "")


def host_violation(flags: "list[str]", sub: str, rest: "list[str]") -> str:
    """Violation reason for global flags and non-shell subcommands; empty = allow."""
    i = 0
    while i < len(flags):
        if flags[i] not in _ALLOWED_FLAGS:      # an unknown flag may swallow the next word and the subcommand would be misread
            return f"adb flag not allowed / not recognised:{flags[i]}"
        i += _ALLOWED_FLAGS[flags[i]]
    if sub.startswith("wait-for-"):
        return "no other command may follow wait-for-*" if rest else ""
    if sub not in _HOST_OK:
        return f"adb subcommand not whitelisted:{sub}"
    if sub == "push" and not (len(rest) >= 2 and phoneguard._writable(rest[-1])):
        return "adb push may only write to /sdcard or /data/local/tmp"
    if sub == "pull":
        remotes = pull_sources(rest)
        if not remotes or not all(p.startswith(_PULLABLE) and ".." not in p and p.lower().endswith(_PULL_TYPES)
                                  for p in remotes):
            return "adb pull may only fetch single image / UI / apk files under /sdcard, /data/local/tmp, /data/app"
        if any(phoneguard._PRIVATE_FILES.search(p) for p in remotes):
            return "SMS / call log database files are off limits"
    return ""


def pull_sources(rest: "list[str]") -> "list[str]":
    """Phone paths in `adb pull [-a] [-z algo] phone-path... [local path]`."""
    paths = [a for i, a in enumerate(rest) if not a.startswith("-") and rest[i - 1:i] != ["-z"]]
    return paths[:-1] if len(paths) > 1 else paths


def _not_a_file(remotes: "list[str]", via) -> str:
    """A directory with a file-like name would be pulled recursively: check on the phone that each source is a regular file."""
    for p in remotes:
        rc, out = via._run("shell", f"stat -L -c %F {shlex.quote(p)}")
        if rc != 0 or out.strip() not in ("regular file", "regular empty file"):
            return f"adb pull fetches single files only; this is not one (or unreadable):{p}"
    return ""


def check(flags: "list[str]", sub: str, rest: "list[str]", adb: str, guard=None) -> str:
    """-> reason for blocking; empty = allow (an incoming call is waited out here)."""
    cmd = device_command(sub, list(rest))
    why = host_violation(flags, "devices" if cmd is not None else sub, rest)    # shell-type ones must check global flags too
    if why:
        phoneguard.record(STATE, f"adb {sub}", why)
        return why
    if cmd is None:
        if sub != "pull":
            return ""
        why = _not_a_file(pull_sources(rest), guard or _Via(adb, flags))
        if why:
            phoneguard.record(STATE, "adb pull", why)
        return why
    why = "exec-in not allowed" if sub == "exec-in" else phoneguard.violation(cmd)
    if why:
        phoneguard.record(STATE, cmd, why)
        return why
    if phoneguard.interactive(cmd) and not phoneguard.screen_off_only(cmd):
        via = guard or _Via(adb, flags)
        try:
            why = via._clear_to_act(cmd)
        except AdbError as e:
            return str(e)
        if why:
            phoneguard.record(STATE, cmd, why)
    return why


def main(argv: "list[str] | None" = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    for key in _SERVER_ENV:
        os.environ.pop(key, None)
    adb = real_adb()
    if not adb:
        print("guardadb: real adb not found (GIDEON_REAL_ADB / ADB / PATH)", file=sys.stderr)
        return 127
    flags, sub, rest = split_argv(argv)
    why = check(flags, sub, rest, adb)
    if why:
        print(f"⛔ blocked by the code gate (the SIM is receive-only):{why}", file=sys.stderr)
        return RC_BLOCKED
    os.execv(adb, [adb, *argv])


if __name__ == "__main__":
    sys.exit(main())
