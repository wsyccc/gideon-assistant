# -*- coding: utf-8 -*-
"""Sole entry to the MI 6: bare adb from a session is always refused, cron / pm2 / repo code pass; install / remove the door; wrapper subcommand allow-list."""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gideon.phone.guardlib import CHECKIN_PKG_DIR, adbdoor

guardadb = importlib.import_module("autocheckin.guardadb")

ROOT = Path(__file__).resolve().parents[1]
# cases that really run the script name an interpreter: a copied repo (mutate) has no .venv
SCRIPT_ENV = {"GIDEON_PYTHON": sys.executable}


def proc(comm, *argv, cwd="/home/alex", pythonpath=""):
    return {"comm": comm, "argv": list(argv) or [comm], "cwd": cwd, "pythonpath": pythonpath}


PY = str(ROOT / ".venv/bin/python")
SRC, PKG = str(ROOT / "src"), str(CHECKIN_PKG_DIR)
SSHD = [proc("bash", "bash", "-c", "x"), proc("sshd", "sshd: alex@notty"), proc("sshd", "sshd: /usr/sbin/sshd -D")]
CRON = [proc("sh", "/bin/sh", "-c", "x"), proc("cron", "/usr/sbin/CRON", "-f")]
PM2 = [proc("PM2 v7.1.4: God", "PM2 v7.1.4: God Daemon"), proc("systemd", "systemd", "--user")]

# ---------------- bare adb in a session ----------------

SESSIONS = {
    "spawned directly by ssh": [proc("sshd-session", "sshd-session: alex@notty")],
    "via a shell in ssh": SSHD,
    "claude": [proc("bash", "/bin/bash", "-c", "x"), proc("claude", "claude", "--agent", "gideon-android"), *CRON],
    "native claude install": [proc("2.1.302", "/home/alex/.local/share/claude/versions/2.1.302"), *PM2],
    "codex(node)": [proc("bash", "bash"), proc("node", "node", "/usr/lib/node_modules/@openai/codex/bin/codex.js"), *PM2],
    "qwen(node)": [proc("bash", "bash"), proc("node", "node", "/usr/bin/qwen"), *PM2],
    "agy": [proc("bash", "bash"), proc("agy", "agy"), *PM2],
    "tailscale ssh": [proc("bash", "bash"), proc("tailscaled", "/usr/sbin/tailscaled", "be-child", "ssh")],
    "supervisor agent started by cron": [proc("bash", "bash"), proc("claude", "claude", "-p"),
                         proc("python", PY, "-m", "autocheckin", "run", cwd=str(CHECKIN_PKG_DIR)), *CRON],
    "python -c subprocess in a session": [proc("python3", "python3", "-c", "import subprocess"), *SSHD],
    "script outside the repo in a session": [proc("python3", "python3", "/tmp/x.py"), *SSHD],
    "pytest in a session": [proc("python", PY, "-m", "pytest"), *SSHD],
}


@pytest.mark.parametrize("chain", list(SESSIONS.values()), ids=list(SESSIONS))
def test_session_callers_are_refused(chain):
    """Red if: the session is not recognised / any python in a session passes as repo code."""
    assert adbdoor.refusal(chain, ROOT)


PRODUCTION = {
    "cron script": CRON,
    "pm2 service": [proc("python", PY, str(ROOT / "services/phone_guard/watch.py")), *PM2],
    "relative-path script under cron": [proc("python", PY, "services/idle_run/run.py", "run", cwd=str(ROOT)), *CRON],
    "bin/gideon in a session (muse.chat)": [proc("python", PY, "-m", "gideon.cli", "run", "muse.chat", pythonpath=SRC), *SSHD],
    "check-in framework in a session": [proc("python", PY, "-m", "autocheckin", "preflight", cwd=PKG), *SSHD],
    "repo code via timeout": [proc("timeout", "timeout", "15"), proc("python", PY, "-m", "gideon.cli", pythonpath=SRC), *SSHD],
}


@pytest.mark.parametrize("chain", list(PRODUCTION.values()), ids=list(PRODUCTION))
def test_services_and_repo_code_pass(chain):
    """Red if: production services / repo code are wrongly refused, breaking check-in, Muse and the SMS guard."""
    assert adbdoor.refusal(chain, ROOT) == ""


def test_unreadable_chain_is_refused(tmp_path):
    """Red if: an unreadable process chain passes; a half-read (or too deep) chain counts as no session above."""
    assert adbdoor.refusal([], ROOT)
    d = tmp_path / "30"
    d.mkdir()
    (d / "stat").write_text("30 (bash) S 20 1 1 0")          # parent process 20 unreadable
    (d / "cmdline").write_bytes(b"bash\0")
    assert adbdoor.refusal(adbdoor.read_chain(30, str(tmp_path)), ROOT)


@pytest.mark.parametrize("where", ["cwd", "pythonpath"])
def test_same_named_package_outside_repo_is_not_trusted(where, tmp_path):
    """Red if: only the package name after `-m` is checked, so a same-named package outside the repo bypasses the session check."""
    (tmp_path / "gideon").mkdir()
    fake = proc("python", PY, "-m", "gideon.x", **{"cwd": str(tmp_path)} if where == "cwd" else
                {"pythonpath": f"{tmp_path}{os.pathsep}{SRC}"})
    assert adbdoor.refusal([fake, *SSHD], ROOT)


def test_read_chain_parses_proc(tmp_path):
    """Red if: a comm with spaces / parentheses misparses PPID and the chain breaks at level one (session ancestor unseen → passes)."""
    for pid, comm, ppid, argv in ((30, "bash", 20, b"bash\0-c\0x\0"), (20, "PM2 (x) y", 10, b"PM2\0"),
                                  (10, "sshd", 1, b"sshd: alex\0")):
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 1 0")
        (d / "cmdline").write_bytes(argv)
    chain = adbdoor.read_chain(30, str(tmp_path))
    assert [p["comm"] for p in chain] == ["bash", "PM2 (x) y", "sshd"]
    assert "ssh" in adbdoor.refusal(chain, ROOT)


# ---------------- installing the door / violation samples ----------------

@pytest.fixture()
def tools(tmp_path):
    """Fake platform-tools: the real adb = an sh script recording its args. One extra directory level: the installed marker lives outside the directory, so cases don't mix."""
    tools = tmp_path / "platform-tools"
    tools.mkdir()
    adb = tools / "adb"
    adb.write_text(f'#!/bin/sh\necho "$@" >> {tools}/sent\n')
    adb.chmod(0o755)
    return tools


def _sent(tools):
    return (tools / "sent").read_text().splitlines() if (tools / "sent").exists() else []


@pytest.mark.parametrize("argv", [
    ["shell", "settings", "put", "system", "accelerometer_rotation", "0"], ["shell", "pm", "list", "packages"],
    ["shell", "input", "keyevent", "26"], ["-s", "10.0.1.41:5555", "shell", "pm path x"], ["pull", "/data/app/x.apk"],
    ["connect", "10.0.1.41:5555"], ["kill-server"], ["devices", "-l", "shell"],
])
def test_bare_adb_in_a_session_is_blocked(argv, tools, monkeypatch, capsys):
    """Red if: the acceptance violation samples (settings put / pm list / input keyevent) sent from a session reach the phone."""
    adbdoor.install(tools / "adb", ROOT)
    ran = []
    monkeypatch.setattr(adbdoor.os, "execv", lambda *a: ran.append(a))
    assert adbdoor.run(str(tools / "adb"), argv, chain=SSHD) == adbdoor.RC_BLOCKED
    err = capsys.readouterr().err
    assert ran == [] and "guardbin/adb" in err and "adb.real" not in err


@pytest.mark.parametrize("argv,chain", [(["devices"], SSHD), (["version"], SSHD), (["shell", "dumpsys", "power"], CRON)])
def test_door_passes_harmless_and_production(argv, chain, tools, monkeypatch):
    """Red if: the door also refuses harmless subcommands / cron calls, or never reaches the real adb."""
    adbdoor.install(tools / "adb", ROOT)
    ran = []
    monkeypatch.setattr(adbdoor.os, "execv", lambda path, a: ran.append(a))
    adbdoor.run(str(tools / "adb"), argv, chain=chain)
    assert ran == [[str((tools / "adb.real").resolve()), *argv]]


@pytest.mark.parametrize("how", ["absolute", "path", "alias"])
def test_installed_door_end_to_end(how, tools):
    """Red if: the door script fails to start / absolute path, PATH or alias reaches the real adb. Without /proc, "unrecognised = refused"."""
    adbdoor.install(tools / "adb", ROOT)
    adb = str(tools / "adb")
    line = {"absolute": f"{adb} shell input keyevent 26", "path": "adb shell input keyevent 26",
            "alias": f"a={adb}; $a shell input keyevent 26"}[how]
    code = ("import subprocess,sys; r=subprocess.run(['/bin/sh','-c',sys.argv[1]],capture_output=True,text=True);"
            "print(r.returncode); print(r.stderr)")
    env = {**os.environ, "PATH": os.pathsep.join([str(tools), "/usr/bin", "/bin"]), "PYTHONHOME": sys.base_prefix, **SCRIPT_ENV}
    # a fake claude (renamed argv[0]) in the chain: seen as an agent where /proc exists; without /proc the chain is empty
    r = subprocess.run(["claude", "-I", "-c", code, line], executable=sys.executable, capture_output=True, text=True,
                       env=env)
    assert r.stdout.split()[:1] == [str(adbdoor.RC_BLOCKED)], (r.stdout, r.stderr)
    assert "Sole entry" in r.stdout and _sent(tools) == []


def test_install_is_idempotent_and_reversible(tools):
    """Red if: installing twice moves the door away as the real adb (real adb lost), or uninstall does not restore."""
    original = (tools / "adb").read_bytes()
    assert adbdoor.install(tools / "adb", ROOT) == "installed"
    adbdoor.install(tools / "adb", ROOT)
    assert (tools / "adb.real").read_bytes() == original and adbdoor.is_door(tools / "adb")
    assert adbdoor.real_binary(str(tools / "adb")) == str((tools / "adb.real").resolve())
    assert adbdoor.uninstall(tools / "adb") == "uninstalled"
    # .real is kept: processes being launched by it must not hit ENOENT; the entry is the real adb again, trusted code uses the entry
    assert (tools / "adb").read_bytes() == original and (tools / "adb.real").is_file()
    assert adbdoor.real_binary(str(tools / "adb")) == str(tools / "adb")
    assert adbdoor.uninstall(tools / "adb") == "no door installed"


def test_ensure_restores_after_upgrade_but_never_first_installs(tools):
    """Red if: the door is not reinstalled after a platform-tools upgrade overwrites it; or it installs itself where never installed."""
    assert adbdoor.ensure(tools / "adb", ROOT) == "" and not adbdoor.is_door(tools / "adb")
    adbdoor.install(tools / "adb", ROOT)
    assert adbdoor.ensure(tools / "adb", ROOT) == ""
    new = tools / "upgrade"
    new.write_text("#!/bin/sh\necho new\n")
    new.chmod(0o755)
    os.replace(new, tools / "adb")
    assert adbdoor.real_binary(str(tools / "adb")) == str(tools / "adb")      # ⛔ do not keep using the old .real
    assert adbdoor.ensure(tools / "adb", ROOT)
    assert adbdoor.is_door(tools / "adb") and "echo new" in (tools / "adb.real").read_text()
    # whole directory replaced (adb.real gone too): still reinstalled; after uninstall never reinstalled
    for f in tools.iterdir():
        f.unlink()
    (tools / "adb").write_text("#!/bin/sh\necho newer\n")
    assert adbdoor.ensure(tools / "adb", ROOT) and adbdoor.is_door(tools / "adb")
    adbdoor.uninstall(tools / "adb")
    assert adbdoor.ensure(tools / "adb", ROOT) == "" and not adbdoor.is_door(tools / "adb")


def test_running_watcher_follows_door_install_and_uninstall(tools):
    """Red if: a resident guard caches adb.real and stays offline after uninstall (no hang-up, no SMS) until restarted."""
    watch = importlib.import_module("gideon.phone.watch")
    used = []

    def fake(argv, **kw):
        used.append(argv[0])
        return subprocess.CompletedProcess(argv, 0, "", "")

    phone = watch.Phone(str(tools / "adb"), "x", run=fake)
    adbdoor.install(tools / "adb", ROOT)
    phone._adb("devices")
    adbdoor.uninstall(tools / "adb")
    phone._adb("devices")
    assert used == [str((tools / "adb.real").resolve()), str(tools / "adb")]


@pytest.mark.parametrize("flags", [["-I"], ["-E", "-P"]])
def test_isolated_python_does_not_borrow_cwd_or_pythonpath(flags):
    """Red if: in isolated mode the process does not load from cwd / PYTHONPATH yet is judged repo code by them."""
    p = proc("python", PY, *flags, "-m", "gideon.cli", cwd=SRC, pythonpath=SRC)
    assert adbdoor.refusal([p, *SSHD], ROOT)


def test_wrapper_drops_server_redirect_env(monkeypatch):
    """Red if: environment variables point the real adb at another server (same as -H / -P / -L)."""
    seen = {}
    monkeypatch.setattr(guardadb, "real_adb", lambda env=None: "/x/adb")
    monkeypatch.setattr(guardadb.os, "execv", lambda *a: seen.update(os.environ))
    for key in guardadb._SERVER_ENV:
        monkeypatch.setenv(key, "tcp:1.2.3.4:5037")
    guardadb.main(["devices"])
    assert not set(guardadb._SERVER_ENV) & set(seen)


def test_install_refuses_symlink_and_missing(tmp_path):
    """Red if: a brew-style symlink is moved away as the binary; a door pointing at nothing is installed in an empty directory."""
    (tmp_path / "x").write_text("x")
    (tmp_path / "adb").symlink_to(tmp_path / "x")
    with pytest.raises(ValueError):
        adbdoor.install(tmp_path / "adb", ROOT)
    with pytest.raises(ValueError):
        adbdoor.install(tmp_path / "none" / "adb", ROOT)


def test_real_binary_leaves_unguarded_paths_alone(tools):
    """Red if: the adb path is rewritten on a machine without the door / a bare command name is resolved against cwd."""
    assert adbdoor.real_binary(str(tools / "adb")) == str(tools / "adb")
    assert adbdoor.real_binary("adb") == "adb" and adbdoor.real_binary("") == ""


def test_trusted_resolvers_skip_the_door(tools, monkeypatch):
    """Red if: guard services / the wrapper go through the door (the wrapper starts in a session; the door would refuse the sole entry itself)."""
    adbdoor.install(tools / "adb", ROOT)
    real = str((tools / "adb.real").resolve())
    adb_mod = importlib.import_module("autocheckin.adb")
    monkeypatch.setattr(adb_mod, "ADB_BIN", str(tools / "adb"))
    assert adb_mod.adb_exe() == real
    assert guardadb.real_adb({"ADB": str(tools / "adb"), "PATH": ""}) == real


# ---------------- sole entry guardbin: subcommand and global option allow-list ----------------

BAD_HOST = [
    "install /tmp/x.apk", "install-multiple a.apk", "uninstall spam.blocker", "root", "unroot", "reboot", "tcpip 5555",
    "usb", "sideload x.zip", "backup -all", "restore x", "remount", "disable-verity", "logcat", "bugreport",
    "forward tcp:1 tcp:2", "reverse tcp:1 tcp:2", "emu sms send 1 x", "sync", "pair 1.2.3.4",
    "wait-for-device shell input keyevent 5", "wait-for-device uninstall x",
    "--one-device x shell input keyevent 5", "--reply-fd devices shell input keyevent 5",
    "--reply-fd shell dumpsys power",
    "push x /system/app/x.apk", "push x /sdcard/../system/x", "pull /data/data/com.android.providers.telephony",
    "-a start-server", "-L tcp:0.0.0.0:5037 start-server", "-H 1.2.3.4 devices", "-P 9 devices",
    "pull /data /tmp/x", "pull / /tmp/x", "pull /sdcard/../data /tmp/x", "pull /sdcard/a /data /tmp/x",
    "pull /sdcard/ /tmp/x", "pull /sdcard/Download /tmp/x", "pull /sdcard/mmssms.db /tmp/x",
]
GOOD_HOST = ["devices -l", "version", "connect 10.0.1.41:5555", "get-state", "wait-for-device", "start-server",
             "-s 10.0.1.41:5555 get-state", "-d reconnect", "pull /sdcard/a.png /tmp/a.png",
             "push /tmp/a.jpg /sdcard/Pictures/a/1.jpg", "--version", "pull -z brotli /sdcard/a.png /tmp/a.png",
             "pull /data/app/x/base.apk /tmp/base.apk"]


@pytest.mark.parametrize("line", BAD_HOST)
def test_wrapper_blocks_host_subcommands(line, tmp_path, monkeypatch):
    """Red if: subcommands pass through: app install / removal, root, or wait-for- / unknown options bypass the allow-list."""
    monkeypatch.setattr(guardadb, "STATE", tmp_path)
    assert guardadb.check(*guardadb.split_argv(line.split()), "/x/adb")


@pytest.mark.parametrize("line", GOOD_HOST)
def test_wrapper_keeps_host_subcommands_in_use(line, tmp_path, monkeypatch):
    """Red if: tightening blocks subcommands check-in / usb_watch / Muse use."""
    monkeypatch.setattr(guardadb, "STATE", tmp_path)
    assert guardadb.check(*guardadb.split_argv(line.split()), "/x/adb", guard=_Stat("regular file")) == ""


class _Stat:
    """Fake phone: stat returns the given file type."""

    def __init__(self, kind, rc=0):
        self.kind, self.rc, self.sent = kind, rc, []

    def _run(self, *args):
        self.sent.append(args[-1])
        return self.rc, self.kind + "\n"


@pytest.mark.parametrize("kind,rc", [("directory", 0), ("", 1), ("error: closed", 1)])
def test_pull_refuses_anything_but_a_regular_file(kind, rc, tmp_path, monkeypatch):
    """Red if: a directory named like an image (or something unreadable) is pulled recursively."""
    monkeypatch.setattr(guardadb, "STATE", tmp_path)
    phone = _Stat(kind, rc)
    assert guardadb.check([], "pull", ["/sdcard/x.png", "/tmp/x"], "/x/adb", guard=phone)
    assert phone.sent == ["stat -L -c %F /sdcard/x.png"]
    assert guardadb.phoneguard.violation(phone.sent[0]) == ""           # the probe itself passes the code gate


@pytest.mark.parametrize("flags", [["-Ic", "x"], ["-c", "x"], ["-cimport os"], ["-Bc", "x"]])
def test_inline_code_is_never_repo_code(flags):
    """Red if: clustered short options are not split and an inline code string is taken as a repo script path."""
    p = proc("python", PY, *flags, cwd=str(ROOT / "services"))
    assert adbdoor.refusal([p, *SSHD], ROOT)


@pytest.mark.parametrize("flags", [["-Bm", "gideon.cli"], ["-mgideon.cli"], ["-W", "ignore", "-Xdev", "-m", "gideon.cli"]])
def test_combined_flags_still_find_the_module(flags):
    """Red if: splitting short options loses recognition of repo code."""
    assert adbdoor.refusal([proc("python", PY, *flags, pythonpath=SRC), *SSHD], ROOT) == ""


def test_safepath_env_does_not_borrow_cwd():
    """Red if: with PYTHONSAFEPATH cwd is not searched yet cwd makes it repo code."""
    p = {**proc("python", PY, "-m", "gideon.cli", cwd=SRC), "safepath": "1"}
    assert adbdoor.refusal([p, *SSHD], ROOT)


def test_bare_adb_name_resolves_through_path(tools, monkeypatch):
    """Red if: with ADB=adb trusted code goes through the public door and is refused in a session."""
    adbdoor.install(tools / "adb", ROOT)
    monkeypatch.setenv("PATH", str(tools))
    assert adbdoor.real_binary("adb") == str((tools / "adb.real").resolve())


def test_relative_install_keeps_marker_outside(tools, monkeypatch):
    """Red if: installing via `./adb` puts the marker inside platform-tools and a directory upgrade can't reinstall."""
    monkeypatch.chdir(tools)
    adbdoor.install(Path("adb"), ROOT)
    assert (tools.parent / adbdoor.INSTALLED).is_file() and not (tools / adbdoor.INSTALLED).exists()


def test_lost_real_binary_is_reported_not_forgotten(tools):
    """Red if: with adb.real lost it reports "no door" and removes the marker, leaving an entry that always returns 127."""
    adbdoor.install(tools / "adb", ROOT)
    (tools / "adb.real").unlink()
    for act in (adbdoor.uninstall, lambda p: adbdoor.ensure(p, ROOT)):
        with pytest.raises(ValueError, match="is missing"):
            act(tools / "adb")
    assert (tools.parent / adbdoor.INSTALLED).is_file()


@pytest.mark.parametrize("argv", [["shell", "input", "keyevent", "5"], ["shell", "settings", "put", "global", "x", "1"],
                                  ["shell", "pm", "uninstall", "spam.blocker"]])
def test_single_entry_still_applies_the_phone_whitelist(argv, tools):
    """Red if: the sole entry sends a command without the allow-list. Really runs the guardbin/adb script."""
    env = {**os.environ, "GIDEON_REAL_ADB": str(tools / "adb"), "AUTOCHECKIN_HOME": str(tools), **SCRIPT_ENV}
    r = subprocess.run([str(CHECKIN_PKG_DIR / "guardbin" / "adb"), *argv], capture_output=True, text=True, env=env)
    assert r.returncode == guardadb.RC_BLOCKED and _sent(tools) == [], r.stderr


def test_manual_documents_the_single_entry():
    """Red if: the docs don't describe the sole entry."""
    text = (ROOT / "docs/design/phone-guard.md").read_text(encoding="utf-8")
    assert "## Sole entry to the MI 6" in text and adbdoor.ENTRY in text
