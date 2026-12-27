# -*- coding: utf-8 -*-
"""The graph `cc-open` run by the process inside a tab (bl-e6c07c30; manual docs/design/cc-open.md).

Probe → session alive: connect directly (no pool query) → otherwise query the pool → start the session → connect; on network loss (ssh rc=255) wait a bit and start over from the probe.
Local (mac) does not wrap in tmux and runs claude right after getting the account. If any step cannot tell whether login is possible, stop at fail, ⛔ never open a session that is not logged in."""
from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import shlex
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypedDict

from ..adapters import flowgraph as FG
from . import account as A
from . import target as T

TARGET_SOURCE = Path(T.__file__)
SSH_DOWN = 255
RECONNECT_S = (2, 2, 5, 10, 15)
CONNECTED_AFTER_S = 45      # a connection counts as "connected once" only if it lasts this long (must exceed ssh's ConnectTimeout)
FIRST_TRIES = 3             # max attempts when never connected
CHANGED = 75                # the session changed / vanished before attaching: go back to probing


class State(TypedDict, total=False):
    label: str
    dir: str
    want_account: str
    probe: dict
    account: dict
    error: str
    rc: int
    connected: bool      # connected once = later ssh failures are retried as network loss, not treated as failure to open
    tries: int
    gen: str             # which start the current remote session is from (the watcher closes only this one)
    down: bool           # this step failed because the network was down
    stale: bool          # found the probe result out of date while starting the session
    changed: int         # number of consecutive "session changed"


def call_target(host: str, req: dict, run: Callable = subprocess.run) -> dict:
    """Empty host = call locally; otherwise feed target.py to the other side's python3. Cannot connect returns {ok:False, down:True}."""
    if not host:
        return T.handle(req)
    blob = base64.b64encode(json.dumps(req).encode()).decode()
    try:
        r = run([*A.SSH_BATCH, host, "python3 - " + blob], input=TARGET_SOURCE.read_text(encoding="utf-8"),
                capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "down": True, "error": "cannot connect to %s (%s)" % (host, type(e).__name__)}
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        tail = (r.stderr or "").strip().splitlines()[-1:] or ["no output"]
        return {"ok": False, "down": r.returncode == SSH_DOWN,
                "error": "execution on %s failed (rc=%s, %s)" % (host, r.returncode, tail[0][:200])}


def attach_argv(host: str, label: str, gen: str = "", mark: str = "") -> list:
    """Non-empty gen = attach only to the session from that start (it may be replaced between probe and attach; the watcher goes by the marker).
    Checking the marker and attaching is done in one step by the tmux server (`if-shell`); mismatch / session gone exits `CHANGED`.
    mark = file written **locally** once ssh authentication succeeds (`LocalCommand`): tells "connected then dropped" from "never connected"."""
    label = T._label(label)
    remote = 'export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"; '
    attach = "attach-session -t '=ws-%s'" % label          # quotes: zsh would treat a bare =word as a command path
    if gen:
        if not T.GEN_RE.match(gen):
            raise T.Refused("invalid session marker")
        remote += ("tmux -u -L agent if-shell -F -t '=ws-%s:' '#{==:#{@cc_gen},%s}' \"%s\" \"run-shell 'exit %d'\""
                   % (label, gen, attach, CHANGED))
        # when it is the server's last session, the server is gone after exit too: tmux just returns 1, so ask once more whether the session is there
        remote += ("; rc=$?; [ \"$rc\" = 1 ] && ! tmux -L agent has-session -t '=ws-%s' 2>/dev/null && rc=%d; exit $rc"
                   % (label, CHANGED))
    else:
        remote += "exec tmux -u -L agent " + attach
    marker = ["-o", "PermitLocalCommand=yes",
              "-o", "LocalCommand=: > " + shlex.quote(mark).replace("%", "%%")] if mark else []
    return ["ssh", "-tt", *marker, "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=20",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", host, remote]


def native_login(exe: str, env: dict, email: str, run: Callable = subprocess.run) -> bool:
    """This config dir's own claude.ai login is still valid and is the account the pool picked → use it (only a full login has Remote Control).
    Cannot query / expired / email mismatch all give False, falling back to the pool's token."""
    try:
        got = json.loads(run([exe, "auth", "status"], env=env, capture_output=True, text=True, timeout=20).stdout)
        expires = datetime.fromisoformat(got["loginExpiresAt"].replace("Z", "+00:00"))
        return bool(email and got["loggedIn"] is True and got["authMethod"] == "claude.ai"
                    and got["email"].lower() == email.lower()
                    and expires > datetime.now(timezone.utc) + timedelta(days=1))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return False


@contextlib.contextmanager
def one_tab(label: str):
    """Open a label only once per host: two pages at once would each start a conversation and overwrite each other's recorded session id."""
    path = os.path.join(os.path.expanduser(T.STATE), T.file_name(T._label(label)) + ".lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise T.Refused("label %s is already open in another tab; use another label or close that tab first" % label) from None
        yield


def run_local_claude(req: dict, run: Callable = subprocess.run, check: Callable = subprocess.run) -> int:
    """Local: prepare the login environment and run claude in the foreground (no tmux)."""
    unset, env, files = T.login_env(req["account"])
    workdir = T.ensure_dir(req)
    argv = T.claude_argv(req)
    child = {k: v for k, v in os.environ.items() if k not in unset and k != "__PYVENV_LAUNCHER__"}
    child.update(env)
    if not native_login(argv[0], child, req["account"].get("email", ""), check):
        for key, path in files.items():
            child[key] = Path(path).read_text(encoding="utf-8").strip()
            if not child[key]:
                raise T.Refused("cannot read login credentials; not opening a session without login")
    T.save_state(req)
    return run(argv, cwd=workdir, env=child).returncode


@dataclass
class Deps:
    config: dict
    machine: str
    say: Callable[[str], None]
    target: Callable[[str, dict], dict] = call_target
    pool: Callable = A.ask
    connect: Callable = subprocess.run
    local: Callable = run_local_claude
    watch: Callable[[str, str], None] = lambda label, gen: None     # start the watcher that cleans up once the tab is gone
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic

    @property
    def host(self) -> str:
        return self.config["machine"][self.machine]["ssh"]


class Flow:
    def __init__(self, deps: Deps):
        self.d = deps
        self.watched: set = set()
        self.gen = str(uuid.uuid4())      # marker for the next session start: changed only once the session is confirmed created, so repeated timeouts leave one watcher

    def _used(self, gen: str) -> None:
        """The session with this marker is confirmed created: next start gets a new marker, ⛔ so another tab's watcher for the old session does not reap the rebuilt one."""
        if gen == self.gen:
            self.gen = str(uuid.uuid4())

    def _watch(self, label: str, gen: str) -> None:
        if gen and gen not in self.watched:            # a session without a marker was not started by this tool; closing the tab leaves it alone
            self.watched.add(gen)
            self.d.watch(label, gen)

    def probe(self, state: State) -> dict:
        d = self.d
        out = d.target(d.host, {"op": "probe", "label": state["label"], "dir": state.get("dir", ""),
                                "default_dir": d.config["default_dir"], "tmux": bool(d.host)})
        if not out.get("ok"):
            return {"probe": out, "error": out.get("error", "probe failed")}
        if out["live"] and state.get("dir") and out.get("dir") != out.get("home_dir"):   # both are resolved by the target machine
            d.say("session still alive, reattaching; the directory argument has no effect this time (use another label to change directory)")
        self._used(out.get("gen", ""))
        self._used(out.get("started", ""))      # reply lost and the session already exited: the state records that it was created
        return {"probe": out, "gen": out.get("gen", ""), "error": ""}

    def account(self, state: State) -> dict:
        d, probe, want = self.d, state["probe"], state.get("want_account", "")
        pinned = probe.get("account", "")
        if pinned and want and want != pinned:
            d.say("this conversation is pinned to account %s; the requested %s has no effect this time (use another label to change account)" % (pinned, want))
        d.say("querying the pool…")
        try:
            got = d.pool(d.config["broker_ssh"], d.config["broker_repo"],
                         d.config["machine"][d.machine]["pool"], pinned or want)
        except T.Refused as e:
            return {"error": str(e)}
        if got.get("warning"):
            d.say(got["warning"])
        d.say("account %s (%s)" % (got["name"], got.get("reason", "")))
        return {"account": got, "error": ""}

    def _request(self, state: State, op: str) -> dict:
        probe = state["probe"]
        return {"op": op, "label": state["label"], "dir": probe["dir"], "sid": probe["sid"],
                "resume": probe["resume"], "default_dir": self.d.config["default_dir"],
                "seen": probe.get("seen", ""), "account": state["account"],
                "tmux_conf": self.d.config.get("tmux_conf", "")}

    def start(self, state: State) -> dict:
        d, probe = self.d, state["probe"]
        d.say("%s: %s" % ("resuming the conversation" if probe["resume"] else "new conversation", probe["dir"]))
        if not d.host:
            return {"error": ""}
        gen = self.gen
        self._watch(state["label"], gen)        # watcher before start: a tab closed halfway through starting is still cleaned up
        out = d.target(d.host, dict(self._request(state, "start"), gen=gen))
        if not out.get("ok"):
            return {"error": out.get("error", "failed to start the session"), "down": bool(out.get("down")), "stale": False}
        if out.get("stale"):
            changed = state.get("changed", 0) + 1
            error = "this label keeps being opened and closed elsewhere, cannot open" if changed >= FIRST_TRIES else ""
            return {"stale": True, "changed": changed, "error": error, "down": False}
        self._used(out.get("gen", gen))
        return {"gen": out.get("gen", gen), "error": "", "down": False, "stale": False}

    def attach(self, state: State) -> dict:
        d = self.d
        self._watch(state["label"], state.get("gen", ""))
        mark = os.path.join(tempfile.gettempdir(), "cc-open-%d.up" % os.getpid())
        with contextlib.suppress(OSError):
            os.unlink(mark)
        began = d.clock()
        rc = d.connect(attach_argv(d.host, state["label"], state.get("gen", ""), mark)).returncode
        lasted = d.clock() - began
        up = os.path.exists(mark)
        with contextlib.suppress(OSError):
            os.unlink(mark)
        if rc == CHANGED:
            changed = state.get("changed", 0) + 1
            error = "the session keeps changing, cannot attach" if changed >= FIRST_TRIES else ""
            return {"rc": rc, "changed": changed, "error": error}
        connected = state.get("connected", False) or up or rc != SSH_DOWN or lasted >= CONNECTED_AFTER_S
        out: dict = {"rc": rc, "connected": connected, "error": "", "changed": 0}
        if rc == SSH_DOWN:
            if not connected:          # never connected: every attempt counts, however long it lasted before dropping
                if state.get("tries", 0) + 1 >= FIRST_TRIES:
                    out["error"] = "could not connect after %s tries" % FIRST_TRIES
            elif lasted > 30:
                out["tries"] = 0       # dropped after a while = a new network outage, start again from the shortest interval
        elif rc != 0:
            out["error"] = "failed to connect to the session (rc=%s)" % rc
        return out

    def wait(self, state: State) -> dict:
        tries = state.get("tries", 0)
        delay = RECONNECT_S[min(tries, len(RECONNECT_S) - 1)]
        self.d.say("[connection lost, reconnecting in %ss… close this tab to quit]" % delay)
        self.d.sleep(delay)
        return {"tries": tries + 1}

    def launch(self, state: State) -> dict:
        try:
            rc = self.d.local(self._request(state, "start"))
        except (T.Refused, OSError) as e:
            return {"rc": 1, "error": str(e)}
        return {"rc": rc, "error": "" if rc == 0 else "claude exited rc=%s" % rc}

    def fail(self, state: State) -> dict:
        self.d.say("could not open: " + state.get("error", "unknown reason"))
        return {"rc": state.get("rc") or 1}

    # ---- routing
    def _again(self, state: State) -> bool:
        """Is a network-type failure worth retrying: keep trying if connected once, only a few times otherwise."""
        return bool(state.get("connected")) or state.get("tries", 0) < FIRST_TRIES - 1

    def after_probe(self, state: State) -> str:
        if state.get("error"):
            started = state.get("connected") or state.get("tries", 0) > 0     # fails on the very first connect: say so right away
            return "down" if started and self._again(state) and state["probe"].get("down") else "fail"
        return "live" if state["probe"]["live"] else "account"

    def after_account(self, state: State) -> str:
        return "fail" if state.get("error") else "start"

    def after_start(self, state: State) -> str:
        if state.get("error"):
            return "down" if state.get("down") and self._again(state) else "fail"   # go back and probe to see whether it came up
        if state.get("stale"):
            return "changed"
        return "attach" if self.d.host else "local"

    def after_attach(self, state: State) -> str:
        if state.get("error"):
            return "fail"
        if state.get("rc") == CHANGED:
            return "changed"
        return "down" if state.get("rc") == SSH_DOWN else "done"

    def after_launch(self, state: State) -> str:
        return "fail" if state.get("error") else "done"


def build(flow: Flow):
    return FG.build(
        State,
        {"probe": flow.probe, "account": flow.account, "start": flow.start, "attach": flow.attach,
         "wait": flow.wait, "launch": flow.launch, "fail": flow.fail},
        entry="probe",
        edges=[("wait", "probe"), ("fail", FG.END)],
        branches={
            "probe": (flow.after_probe, {"live": "attach", "account": "account", "down": "wait", "fail": "fail"}),
            "account": (flow.after_account, {"start": "start", "fail": "fail"}),
            "start": (flow.after_start, {"attach": "attach", "local": "launch", "changed": "probe", "down": "wait",
                                         "fail": "fail"}),
            "attach": (flow.after_attach, {"down": "wait", "changed": "probe", "done": FG.END, "fail": "fail"}),
            "launch": (flow.after_launch, {"done": FG.END, "fail": "fail"}),
        },
        name="cc-open")


def run_flow(deps: Deps, label: str, dir_arg: str, want_account: str) -> int:
    try:
        # locally hold the label from before the probe: no other tab may slip in between getting the session id and launching
        with contextlib.nullcontext() if deps.host else one_tab(label):
            final = build(Flow(deps)).invoke(
                {"label": label, "dir": dir_arg, "want_account": want_account},
                {"recursion_limit": 10 ** 9})    # reconnecting is a cycle in the graph: a lid closed for hours must not exit on the step limit
    except T.Refused as e:
        deps.say("could not open: %s" % e)
        return 1
    return int(final.get("rc") or 0)
