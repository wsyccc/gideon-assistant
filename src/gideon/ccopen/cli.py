# -*- coding: utf-8 -*-
"""Command line of the three entry points: `open` (called by Raycast) opens a Rex tab -> the tab runs `tab` -> which starts a remote `reap` watcher.

On closing a tab, Rex force-kills about 0.2 s after sending SIGHUP, too fast for the process in the tab to clean up; so closing the remote
session is left to the detached `reap`: wait until that process is gone, then close the session on the target (not if other connections remain).
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
import tomllib
import traceback
from collections.abc import Callable
from pathlib import Path

from . import flow as F
from . import rex as R
from . import target as T

ROOT = Path(__file__).resolve().parents[3]
RUNNER = ROOT / "services/cc_open/run.py"
LOG = "~/.local/state/gideon/cc_open/close.log"
MACHINES = ("mac", "server", "rusty")
REAP_DELAYS_S = (0, 5, 20, 60)          # sums to more than one session-start request timeout (60 s): a session created only after the tab closed is caught too


def load_config(root: Path = ROOT) -> dict:
    config = tomllib.loads((root / "config/cc_open.toml").read_text(encoding="utf-8"))
    conf = root / "services/cc_open/tmux-agent.conf"
    config["tmux_conf"] = conf.read_text(encoding="utf-8") if conf.is_file() else ""
    return config


def clean_label(raw: str) -> str:
    """Labels keep only [A-Za-z0-9_-], empty = main (same name reattaches, different name opens anew)."""
    label = "".join(c if c.isascii() and (c.isalnum() or c in "_-") else "-" for c in raw or "").strip("-")
    return label[:64] or "main"


def _self(*args: str) -> list:
    return [sys.executable, str(RUNNER), *args]


def cmd_open(config: dict, machine: str, label: str, account: str, directory: str,
             open_tab: Callable = R.open_tab, focus: bool = True) -> str:
    label = clean_label(label)
    command = _self("tab", "--machine", machine, "--label", label)
    command += ["--account", account] if account else []
    command += ["--dir", directory] if directory else []
    title = "%s · %s" % (label, config["machine"][machine]["short"])
    open_tab(command, title, config["rex_session"], focus=focus)
    return "opened tab %s" % title


def watch(machine: str, label: str, gen: str, popen: Callable = subprocess.Popen) -> None:
    """Start the watcher process: in its own session group, out of reach of the tab's force kill."""
    log = Path(os.path.expanduser(LOG))
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as out:
        popen(_self("reap", "--machine", machine, "--label", label, "--gen", gen, "--pid", str(os.getpid())),
              stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


def cmd_reap(config: dict, machine: str, label: str, gen: str, pid: int, getppid: Callable = os.getppid,
             sleep: Callable = time.sleep, target: Callable = F.call_target) -> str:
    """Wait until the starting process is gone (parent pid changed), then have the target clean up. Retry a few times if unreachable, else leave the session.
    "No such session" is also watched for 60 s: it may still be starting when the tab closes. "Other connections remain" ends it, ⛔ don't wait for them to drop:
    that tab is most likely just temporarily offline and the claude inside is still working. Only this `gen` is recognized, so a retry can't close a later session of the same name."""
    while getppid() == pid:
        sleep(1)
    host = config["machine"][machine]["ssh"]
    out: dict = {}
    for delay in REAP_DELAYS_S:
        sleep(delay)
        out = target(host, {"op": "close", "label": label, "gen": gen})
        if not out.get("down") and out.get("result") != "gone":
            break
    return "%s %s ws-%s:%s" % (time.strftime("%F %T"), machine, label,
                               out.get("result") or "kept(%s)" % out.get("error"))


def cmd_tab(config: dict, machine: str, label: str, account: str, directory: str) -> int:
    in_child = {"on": False}

    def interrupt(*_):
        if not in_child["on"]:           # Ctrl-C belongs to the local claude while it's in the foreground; don't exit with it here
            raise KeyboardInterrupt

    def local(req):
        in_child["on"] = True
        try:
            return F.run_local_claude(req)
        finally:
            in_child["on"] = False

    signal.signal(signal.SIGINT, interrupt)
    print("\033]0;%s · %s\007" % (label, config["machine"][machine]["short"]), end="", flush=True)
    deps = F.Deps(config=config, machine=machine, say=lambda text: print(text, flush=True), local=local,
                  watch=lambda name, gen: watch(machine, name, gen))
    return F.run_flow(deps, label, directory, account)


def _hold(rc: int, ask: Callable = input) -> None:
    """Pause when it failed to open / errored, so the reason can be seen (the tab disappears when the process exits)."""
    if rc:
        try:
            ask("press Enter to close this tab ")
        except (EOFError, KeyboardInterrupt, OSError):
            pass


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cc_open", description="open a Claude session (mac / server / rusty)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("open")
    p.add_argument("machine", choices=MACHINES)
    p.add_argument("label", nargs="?", default="")
    p.add_argument("account", nargs="?", default="")
    p.add_argument("dir", nargs="?", default="")
    p.add_argument("--no-focus", action="store_true", help="only open the tab, don't bring Rex to the front")
    p = sub.add_parser("tab")
    p.add_argument("--machine", required=True, choices=MACHINES)
    p.add_argument("--label", required=True)
    p.add_argument("--account", default="")
    p.add_argument("--dir", default="")
    p = sub.add_parser("reap")
    p.add_argument("--machine", required=True, choices=MACHINES)
    p.add_argument("--label", required=True)
    p.add_argument("--gen", default="")
    p.add_argument("--pid", required=True, type=int)
    a = ap.parse_args(argv)
    if a.cmd == "open":
        try:
            print(cmd_open(load_config(), a.machine, a.label, a.account, a.dir.strip(), focus=not a.no_focus))
        except (T.Refused, OSError, subprocess.SubprocessError, tomllib.TOMLDecodeError) as e:
            print("cannot open: %s" % e, file=sys.stderr)
            return 1
        return 0
    if a.cmd == "reap":
        print(cmd_reap(load_config(), a.machine, a.label, a.gen, a.pid), flush=True)
        return 0
    try:
        rc = cmd_tab(load_config(), a.machine, a.label, a.account, a.dir)
    except KeyboardInterrupt:
        return 130
    except Exception:       # the tab closes as soon as the process exits: show any surprise first
        traceback.print_exc()
        rc = 1
    _hold(rc)
    return rc
