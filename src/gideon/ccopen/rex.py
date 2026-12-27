# -*- coding: utf-8 -*-
"""Run a command in a new Rex tab. Uses Rex's own command line (local unix socket), no AppleScript permission needed."""
from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable

from .target import Refused

BUNDLE = "com.superlogical.rex"
#: the running service's version first, else the one installed in the app
BINARIES = ("~/Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS/rex",
            "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex")


def binary(exists: Callable[[str], bool] = os.path.isfile) -> str:
    for raw in BINARIES:
        path = os.path.expanduser(raw)
        if exists(path):
            return path
    raise Refused("Rex is not installed on this machine (its command line tool was not found)")


def _call(run: Callable, exe: str, *args: str) -> dict:
    r = run([exe, *args], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise Refused("Rex did not do it (%s): %s" % (args[0], (r.stderr or "").strip()[:200]))
    try:
        return json.loads(r.stdout) if r.stdout.strip() else {}
    except ValueError:
        raise Refused("cannot parse Rex's reply (%s)" % args[0]) from None


def open_tab(command: list, title: str, session: str, run: Callable = subprocess.run,
             sleep: Callable[[float], None] = time.sleep, exe: str = "", focus: bool = True) -> dict:
    """Open a tab running command in the Rex session named `session` and switch the window to it. Returns {session_id, window_id, shown}."""
    exe = exe or binary()
    found = [s for s in _call(run, exe, "ls", "--json").get("sessions", []) if s.get("label") == session]
    head = ["--interactive", "--json"]          # --interactive: claude needs the proxy etc. environment from ~/.zshrc
    if found:
        sid = found[0]["session_id"]
        out = _call(run, exe, "run", "-s", sid, *head, "--", *command)
        window = out.get("window_id", "")
    else:
        out = _call(run, exe, "new", session, *head, "--", *command)
        sid = out.get("session_id", "")
        window = (out.get("initial_windows") or [{}])[0].get("window_id", "")
    if not sid or not window:
        raise Refused("Rex did not say where the new tab is")
    shown = False
    try:
        _call(run, exe, "window", "rename", "-s", sid, window, title)
        if focus:
            shown = _show(run, exe, sid, window, sleep)
    except (Refused, OSError, subprocess.SubprocessError):
        pass                                    # the tab is already open; failing to rename / switch isn't failure (reporting it would make people open another)
    return {"session_id": sid, "window_id": window, "shown": shown}


def _show(run: Callable, exe: str, sid: str, window: str, sleep: Callable) -> bool:
    run(["/usr/bin/open", "-b", BUNDLE], capture_output=True, text=True, timeout=30)
    for delay in (0, 1, 2, 3):                  # a freshly started app needs time to connect to the service
        sleep(delay)
        apps = [c["client_id"] for c in _call(run, exe, "client", "list", "--json").get("clients", [])
                if (c.get("info") or {}).get("kind") == "app"]
        if apps:
            _call(run, exe, "do", "-C", apps[0], "session.select", "session_id=" + sid, "window_id=" + window)
            return True
    return False
