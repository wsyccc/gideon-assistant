# -*- coding: utf-8 -*-
"""The part that runs **on the machine where the session opens**: probe / start the tmux session / close it.

For a remote machine this whole file is fed through `ssh <host> python3 - <b64 request>` (nothing to install there); locally it is imported.
⛔ Stdlib only, must run on Python 3.9 (python3 of non-interactive ssh on rusty). Login credentials are read from token files on that machine
into the claude process env only, ⛔ never in arguments, output or state files.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import glob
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
import uuid

LABEL_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
STATE = "~/.local/state/gideon/cc_open"
SNAPSHOTS = "~/.claude/cc-pane-snapshots"
TMUX_CONF = "~/.tmux-agent.conf"
EXTRA_PATH = ("~/.local/bin", "/opt/homebrew/bin")
#: Inherited ones would override the login from the pool → always clear them first
ALWAYS_UNSET = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR",
                "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",     # a leftover custom endpoint would receive the token
                "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
GEN_RE = re.compile(r"^[A-Za-z0-9-]{0,64}\Z")          # goes into a tmux format string


class Refused(Exception):
    """Do not open / do not touch; the reason is shown to a person."""


def _x(path):
    return os.path.expanduser(path)


def _label(label):
    """Session name = `ws-<label>`: it decides the kill target and state file path, so only this character set."""
    if not LABEL_RE.match(label or ""):
        raise Refused("invalid label: %r" % (label,))
    return label


def resolve_dir(raw):
    """Directory argument → absolute path; relative paths are under the home directory."""
    p = _x(raw)
    return os.path.realpath(p if os.path.isabs(p) else os.path.join(_x("~"), p))


def _path_env():
    return os.pathsep.join([_x(p) for p in EXTRA_PATH] + [os.environ.get("PATH", "/usr/bin:/bin")])


def _which(name):
    return shutil.which(name, path=_path_env()) or ""


def _tmux(run, *args):
    exe = _which("tmux")
    if not exe:
        raise Refused("this machine has no tmux")
    return run([exe, "-L", "agent"] + list(args), capture_output=True, text=True, timeout=20)


def has_session(label, run=subprocess.run):
    r = _tmux(run, "has-session", "-t", "=ws-" + label)
    if r.returncode == 0:
        return True
    err = r.stderr or ""
    if "can't find session" in err or "no server running" in err or "error connecting to" in err:
        return False
    raise Refused("cannot ask tmux whether this session exists: %s" % err.strip()[:200])


def session_gen(label, run=subprocess.run):
    """Which start created this session (`@cc_gen` set at start; started elsewhere = empty)."""
    r = _tmux(run, "display-message", "-p", "-t", "=ws-%s:" % label, "#{@cc_gen}")
    if r.returncode != 0:
        raise Refused("cannot read the session mark: %s" % (r.stderr or "").strip()[:200])
    return r.stdout.strip()


def file_name(label):
    """Label → local file name. tmux names are case-sensitive, macOS file names not by default: upper case positions are appended (`+` never occurs in a label)."""
    if label == label.lower():
        return label
    return "%s+%x" % (label.lower(), sum(1 << i for i, c in enumerate(label) if c.isupper()))


def _state_file(label):
    return os.path.join(_x(STATE), file_name(label) + ".json")


def _load(label):
    """→ (state, fingerprint of the content); missing / unreadable → ({}, fingerprint or empty). The fingerprint tells "did anyone change it since the probe"."""
    try:
        with open(_state_file(label), "rb") as f:
            raw = f.read()
    except OSError:
        return {}, ""
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}, hashlib.sha1(raw).hexdigest()


def read_state(label):
    return _load(label)[0]


@contextlib.contextmanager
def _starting(label):
    """For one label "check state → start session → record state" runs one at a time."""
    path = os.path.join(_x(STATE), file_name(label) + ".start.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def transcript_exists(config_dir, sid):
    root = _x(config_dir or "~/.claude")
    return bool(glob.glob(os.path.join(glob.escape(root), "projects", "*", glob.escape(sid) + ".jsonl")))


def talked(state):
    """The conversation of this record was really used (conversation file exists)."""
    sid = state.get("sid", "")
    return bool(sid) and transcript_exists(state.get("config_dir", ""), sid)


def probe(label, dir_arg, default_dir, tmux_needed, run=subprocess.run):
    """Read-only: is the session alive, which directory this time, can the old conversation be resumed."""
    _label(label)
    state, seen = _load(label)
    started = state.get("gen", "")                  # mark of the last session really created (the start reply may be lost)
    live, gen = bool(tmux_needed and has_session(label, run)), ""
    if live:
        try:
            gen = session_gen(label, run)
        except Refused:
            if has_session(label, run):
                raise
        if not gen and not has_session(label, run):  # it exited just as we asked for the mark (tmux returns empty for a missing target)
            live = False
    prev = state.get("prev")
    # Last time changed directory / new conversation but said nothing (probably never started): fall back to the last used one; not if another directory was given explicitly
    if not live and isinstance(prev, dict) and not talked(state):
        if not dir_arg or resolve_dir(dir_arg) == prev.get("dir"):
            state = prev
    workdir = resolve_dir(dir_arg or state.get("dir") or default_dir)
    if not live and not os.path.isdir(workdir) and workdir != resolve_dir(default_dir):
        raise Refused("directory does not exist: %s" % workdir)
    sid, account = state.get("sid", ""), state.get("account", "")
    resume = bool(account and state.get("dir") == workdir and talked(state))
    return {"live": live, "gen": gen, "dir": workdir, "resume": resume, "home_dir": state.get("dir", ""), "seen": seen, "started": started,
            "sid": sid if resume else str(uuid.uuid4()), "account": account if resume else ""}


def login_env(account):
    """The pool's entry → (keys to unset, key/values to set, {key: token file}); token file missing / empty → do not open."""
    files = {k: _x(v) for k, v in account["token_files"].items()}
    env = dict(account.get("env") or {})
    config_dir = account.get("config_dir")
    # ⛔ Do not set the default dir explicitly (claude would use a different .claude.json); judged on the target: only here is an absolute pool path recognised
    if config_dir and os.path.realpath(_x(config_dir)) != os.path.realpath(_x("~/.claude")):
        env["CLAUDE_CONFIG_DIR"] = _x(config_dir)
    if "CLAUDE_CODE_OAUTH_TOKEN" not in files:
        raise Refused("the pool gave no login credential location; not opening a session without a login")
    for key in list(files) + list(env) + list(account.get("unset") or []):
        if not ENV_KEY_RE.match(key):
            raise Refused("invalid env var name from the pool: %r" % key)
    for key, path in files.items():
        try:
            with open(path, encoding="utf-8") as f:
                empty = not f.read().strip()
        except OSError:
            empty = True
        if empty:
            raise Refused("no login credential for account %s on this machine (%s missing or empty); not opening a session without a login" % (account["name"], path))
    unset = sorted(set(ALWAYS_UNSET) | set(account.get("unset") or []))
    return unset, env, files


def claude_argv(req):
    exe = _which("claude")
    if not exe:
        raise Refused("claude not found on this machine")
    return [exe, "--resume" if req["resume"] else "--session-id", req["sid"], "--name", req["label"]]


def ensure_dir(req):
    workdir = resolve_dir(req["dir"])
    if workdir == resolve_dir(req["default_dir"]):
        os.makedirs(workdir, exist_ok=True)
    if not os.path.isdir(workdir):
        raise Refused("directory does not exist: %s" % workdir)
    return workdir


def save_state(req):
    account = req["account"]
    old = read_state(req["label"])
    keep = old if talked(old) else old.get("prev")          # keep the last used conversation so a new one that never started can fall back
    data = {"sid": req["sid"], "account": account["name"], "config_dir": account.get("config_dir", ""),
            "dir": resolve_dir(req["dir"]), "gen": req.get("gen", "")}
    if isinstance(keep, dict) and keep:
        data["prev"] = {k: keep.get(k, "") for k in ("sid", "account", "config_dir", "dir")}
    _atomic(_state_file(req["label"]), json.dumps(data, ensure_ascii=False))


def pane_script(req):
    """sh run in the tmux pane: token read from file on the spot; pauses on non-zero claude exit so the reason is visible."""
    unset, env, files = login_env(req["account"])
    lines = ["unset " + " ".join(unset), "export PATH=" + shlex.quote(_path_env())]
    lines += ["export %s=%s" % (k, shlex.quote(v)) for k, v in sorted(env.items())]
    lines += ['%s="$(cat %s)"; [ -n "$%s" ] || { echo "cannot read the login credential; not opening a session without a login; press Enter to close"; read -r _; exit 1; }; '
              'export %s' % (k, shlex.quote(p), k, k) for k, p in sorted(files.items())]
    lines.append(" ".join(shlex.quote(a) for a in claude_argv(req)))
    lines.append('rc=$?; [ "$rc" = 0 ] || { echo "claude exited rc=$rc, press Enter to close"; read -r _; }')
    return "\n".join(lines)


def start(req, run=subprocess.run, sleep=time.sleep):
    """Start the tmux session and read back that it is there. Same name present = another tab just started it, use it; state changed by others since the probe
    (another page opened and closed) → return `stale` to re-probe, ⛔ never overwrite a newer resume record with an old session id."""
    label = _label(req["label"])
    gen = req["gen"]
    if not GEN_RE.match(gen) or not gen:
        raise Refused("invalid session mark")
    workdir = ensure_dir(req)
    with _starting(label):
        if has_session(label, run):
            return {"created": False, "gen": session_gen(label, run)}
        if _load(label)[1] != req.get("seen", ""):
            return {"created": False, "gen": "", "stale": True}
        script = pane_script(req)
        conf = _x(TMUX_CONF)
        if not os.path.exists(conf) and req.get("tmux_conf"):
            _atomic(conf, req["tmux_conf"])
        head = ["-f", conf] if os.path.exists(conf) else []
        r = _tmux(run, *(head + ["new-session", "-d", "-s", "ws-" + label, "-c", workdir, "/bin/sh", "-c", script,
                                 ";", "set-option", "-t", "=ws-%s:" % label, "@cc_gen", gen]))   # start + mark in one command
        if r.returncode != 0:
            if has_session(label, run):
                return {"created": False, "gen": session_gen(label, run)}
            raise Refused("tmux failed to start the session: %s" % (r.stderr or "").strip()[:200])
        try:
            save_state(req)
        except OSError as e:        # cannot record = cannot resume: close the one just started (still under the lock, can only be it)
            _tmux(run, "kill-session", "-t", "=ws-" + label)
            raise Refused("cannot write the resume record (%s); not opening" % e) from None
    sleep(1)
    if not has_session(label, run):
        raise Refused("the session exited right after starting (claude did not stay up)")
    return {"created": True, "gen": gen}


def close(label, gen, run=subprocess.run, sleep=time.sleep):
    """Wrap-up after the tab closed: close only the session started by `gen` with no other client; save the screen first, do not close if that fails."""
    _label(label)
    if not gen or not GEN_RE.match(gen):        # no mark = not started by this tool (hand-made session of the same name), ⛔ leave it
        raise Refused("invalid session mark")
    for delay in (0, 1, 2, 3):
        sleep(delay)
        # Hold the start lock from checking the mark to closing: in-flight starts finish first; no swap to a new session (screen snapshots stay right)
        with _starting(label):
            if not has_session(label, run):
                return "gone"
            if session_gen(label, run) != gen:
                return "kept-other-session"
            clients = _tmux(run, "list-clients", "-t", "=ws-" + label)
            if clients.returncode != 0:
                return "kept-unknown-clients"
            if not clients.stdout.strip():
                return _keep_screen_and_kill(label, gen, run)
    return "kept-clients"


def _keep_screen_and_kill(label, gen, run):
    target = "=ws-" + label
    shot = _tmux(run, "capture-pane", "-p", "-S", "-", "-t", target + ":")
    if shot.returncode != 0:
        return "kept-snapshot-failed"
    _atomic(os.path.join(_x(SNAPSHOTS), "ws-%s.last.txt" % file_name(label)), shot.stdout)
    # A new page may attach while saving the screen → the tmux server does check + close in one step
    unused = "#{&&:#{==:#{@cc_gen},%s},#{==:#{session_attached},0}}" % gen
    killed = _tmux(run, "if-shell", "-F", "-t", target + ":", unused,
                   "kill-session -t " + target, "display-message -p kept")
    if killed.returncode != 0:
        return "kept-kill-failed"
    return "kept-clients" if has_session(label, run) else "closed"


def handle(req, run=subprocess.run, sleep=time.sleep):
    """One request in, one JSON out (same entry for remote and local)."""
    try:
        op = req["op"]
        if op == "probe":
            out = probe(req["label"], req.get("dir", ""), req["default_dir"], req.get("tmux", True), run)
        elif op == "start":
            out = start(req, run, sleep)
        elif op == "close":
            out = {"result": close(req["label"], req["gen"], run, sleep)}
        else:
            return {"ok": False, "error": "unknown op %r" % (op,)}
    except Refused as e:
        return {"ok": False, "error": str(e)}
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
    out["ok"] = True
    return out


if __name__ == "__main__" and len(sys.argv) > 1:
    print(json.dumps(handle(json.loads(base64.b64decode(sys.argv[1]).decode("utf-8"))), ensure_ascii=False))
