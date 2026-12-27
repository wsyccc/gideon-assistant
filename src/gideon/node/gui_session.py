# -*- coding: utf-8 -*-
"""Runs on unattended Macs (friday / rusty): reads facts about the graphical session and "is it safe to act", and does a few hardcoded things (bl-87aa94ed).

Run with the target's own python3 over SSH stdin (Rusty 3.9); stdlib only. Argument = base64 JSON, last line prints JSON.
op: probe (read-only) / reboot (checks again itself before calling the root entry) / rehearse (root entry --dry-run) / spotlight (turn indexing off and read back) /
heal (bring back this user's login items).
⛔ Root only via `reboot-if-no-gui` / `spotlight-off` of the single hardcoded path `ENTRY` (neither path nor subcommand is taken from arguments); installs nothing, changes no authorization.
Manual docs/design/gui-session.md; root entry assessment docs/design/gui-session-root.md.
"""
from __future__ import annotations

import base64
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
import urllib.request

ENTRY = "/usr/local/sbin/devharness-gui"
SUDO = "/usr/bin/sudo"
SPOT_VOLS = ("/", "/System/Volumes/Data", "/System/Volumes/Preboot")   # same as baked into the root entry
SPOT_MARK = "/System/Volumes/Data/.metadata_never_index"
PM2_LABEL = "com.PM2"                       # pm2's login item (resurrects once and exits)
DOMAIN_ABSENT_EXS = (112, 125)              # exit codes of `launchctl print gui/<uid>` meaning "no such domain" (measured)
BUSY_MARKS = ("git push", "git-push", "prepush", "-m pytest", "brew upgrade")
DEV_HARNESS_STATE_NAME = "gui-selfheal-state.json"
OPS = ("probe", "reboot", "rehearse", "spotlight", "heal")
HEALS = ("browser", "pm2")
LAUNCH_TIMEOUT_S = 30


def run(argv, timeout=15):
    """(rc, stdout, stderr); failed to start / timeout → rc = None (= cannot tell, ⛔ never treat as absent)."""
    try:
        p = subprocess.run(list(argv), capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.SubprocessError) as e:
        return None, "", type(e).__name__
    return p.returncode, p.stdout, p.stderr


def check_payload(p):
    """Unknown op / wrong shape → ValueError (nothing touched yet)."""
    if not isinstance(p, dict) or p.get("op") not in OPS:
        raise ValueError("op must be one of %s" % (OPS,))
    b = p.get("browser")
    if b is not None:
        if not (isinstance(b, dict) and type(b.get("port")) is int and 1024 <= b["port"] <= 65535
                and re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$", str(b.get("label") or ""))):
            raise ValueError("browser must be {port, label}")
    s = p.get("dev_harness_state") or ""
    if s and os.path.basename(s) != DEV_HARNESS_STATE_NAME:
        raise ValueError("dev_harness_state may only point to %s" % DEV_HARNESS_STATE_NAME)
    if any(h not in HEALS for h in p.get("heal") or []):
        raise ValueError("heal must be one of %s" % (HEALS,))
    if p["op"] == "reboot" and not (type(p.get("in_use_idle_s")) is int and p["in_use_idle_s"] >= 300):
        raise ValueError("reboot needs in_use_idle_s (≥300)")
    return p


# ---------------------------------------------------------------- three pieces of session evidence

def judge(user, console, domain, loginwindow):
    """Present = any one says yes; lost = all three definitely say no; otherwise cannot tell. domain / loginwindow: True / False / None."""
    if console == user or domain is True or loginwindow is True:
        return "present"
    if console == "root" and domain is False and loginwindow is False:
        return "lost"
    return "unknown"


def session(run, user, uid):
    rc, out, _ = run(["/usr/bin/stat", "-f", "%Su", "/dev/console"])
    console = out.strip() if rc == 0 else None
    rc, _, _ = run(["/bin/launchctl", "print", "gui/%d" % uid])
    domain = True if rc == 0 else (False if rc in DOMAIN_ABSENT_EXS else None)
    rc, _, _ = run(["/usr/bin/pgrep", "-u", str(uid), "-x", "loginwindow"])
    lw = {0: True, 1: False}.get(rc)
    ev = "console=%s gui_domain=%s loginwindow=%s" % (console, domain, lw)
    return judge(user, console, domain, lw), ev


# ---------------------------------------------------------------- is anyone using it

def hid_idle_s(run):
    rc, out, _ = run(["/usr/sbin/ioreg", "-c", "IOHIDSystem"])
    m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out) if rc == 0 else None
    return int(m.group(1)) / 1e9 if m else None


def screen_share(run):
    """Someone connected via screen sharing / VNC (ESTABLISHED on local 5900); unreadable → None."""
    rc, out, _ = run(["/usr/sbin/netstat", "-an", "-p", "tcp"])
    if rc != 0:
        return None
    for ln in out.splitlines():
        f = ln.split()
        if len(f) >= 6 and f[3].endswith(".5900") and f[5] == "ESTABLISHED":
            return True
    return False


def parse_idle(word):
    """Idle column of `who -u`: "." = within a minute, "old" = over a day, "HH:MM"; unrecognized → 0 (treated as in use)."""
    if word == "old":
        return 86400
    m = re.match(r"^(\d+):(\d\d)$", word)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 if m else 0


def tty_idle_s(run):
    """Idle seconds of the most recently active interactive terminal (ssh logins; the console line does not count); no terminal → -1; unreadable → None."""
    rc, out, _ = run(["/usr/bin/who", "-u"])
    if rc != 0:
        return None
    idles = []
    for ln in out.splitlines():
        f = ln.split()
        if len(f) >= 6 and f[1] != "console":
            idles.append(parse_idle(f[5]))
    return min(idles) if idles else -1


def busy(run):
    """Work a reboot must not interrupt (returns only the matched marker, ⛔ never the command line: it may carry credentials); unreadable → None (cannot tell, ⛔ treated as "busy", done once the wait limit is reached)."""
    rc, out, _ = run(["/bin/ps", "-axo", "command="])
    if rc != 0:
        return None
    return [m for m in BUSY_MARKS if any(m in ln for ln in out.splitlines())]


# ---------------------------------------------------------------- root entry / auto login / Spotlight

def entry_state(run, path=ENTRY):
    """"ok" = installed, writable by root only, allowed by passwordless sudo (one call without arguments = just prints usage with rc 2, does nothing)."""
    try:
        st = os.lstat(path)
    except OSError:
        return "%s not installed" % path
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
        return "%s is not a regular file writable by root only" % path
    rc, out, err = run([SUDO, "-k", "-n", path])
    if rc == 2 and "reboot-if-no-gui" in err + out and "spotlight-off" in err + out:
        return "ok"
    return "passwordless sudo not allowed or wrong version (rc=%s %s)" % (rc, (err or out).strip()[:80])


def autologin_ok(run, user):
    rc, out, _ = run(["/usr/bin/defaults", "read", "/Library/Preferences/com.apple.loginwindow", "autoLoginUser"])
    if rc != 0 or out.strip() != user:
        return False
    _, out, _ = run(["/usr/bin/fdesetup", "isactive"])
    return out.strip() == "false"


def spotlight(run):
    """({the three fixed volumes: on/off/unknown}, other volumes with indexing on)."""
    vols = {v: "unknown" for v in SPOT_VOLS}
    rc, out, _ = run(["/usr/bin/mdutil", "-sa"], 30)
    other, cur = [], None
    if rc is None:
        return vols, other
    for ln in out.splitlines():
        if ln and not ln[0].isspace() and ln.rstrip().endswith(":"):
            cur = ln.rstrip()[:-1]
            continue
        word = ln.strip()
        state = "on" if word.startswith("Indexing enabled") else (
            "off" if word.startswith(("Indexing disabled", "Indexing and searching disabled")) else None)
        if cur is None or state is None:
            continue
        if cur in vols:
            vols[cur] = state
        elif state == "on":
            other.append(cur)
    return vols, other


# ---------------------------------------------------------------- what should be there after recovery

def browser_up(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=5) as r:
            return "Browser" in json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # cannot connect / not CDP = unavailable
        return False


def pm2_names(run, home):
    """Names of online pm2 processes, **read passively** (⛔ no pm2 command: if the daemon has just exited, it would start another inside the ssh session):
    the process in `~/.pm2/pids/<name>-<id>.pid` is alive and its parent is the God Daemon. Daemon gone → []; unreadable → None."""
    pids = os.path.join(home, ".pm2", "pids")
    try:
        with open(os.path.join(home, ".pm2", "pm2.pid")) as fh:
            god = int(fh.read().strip())
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None
    rc, out, _ = run(["/bin/ps", "-axo", "pid=,ppid=,command="])
    if rc != 0:
        return None
    rows = [ln.split(None, 2) for ln in out.splitlines()]
    parents = {int(f[0]): int(f[1]) for f in rows if len(f) >= 2 and f[0].isdigit() and f[1].isdigit()}
    if not any(len(f) == 3 and f[0] == str(god) and "God Daemon" in f[2] for f in rows):   # pids get reused by other processes
        return []
    try:
        files = os.listdir(pids)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    names = set()
    for name in files:
        m = re.match(r"^(.+)-\d+\.pid$", name)
        if not m:
            continue
        try:
            with open(os.path.join(pids, name)) as fh:
                pid = int(fh.read().strip())
        except (OSError, ValueError):
            continue                                                       # the one that is exiting / restarting
        if parents.get(pid) == god:
            names.add(m.group(1))
    return sorted(names)


def dev_harness_age_s(path, now):
    """How long since dev-harness's own self-heal rewrote its state file (it does every tick); no such file → None; unreadable (permissions etc.) → -1 (treated as cannot tell)."""
    try:
        return max(0.0, now - os.stat(os.path.expanduser(path)).st_mtime) if path else None
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return -1.0


def dev_harness_owns(p, age):
    """Look once more on the target before acting: dev-harness's one is running (again) / cannot tell → True."""
    return age is not None and age < p.get("takeover_after_s", 0)


# ---------------------------------------------------------------- op

def me():
    u = pwd.getpwuid(os.getuid())
    return u.pw_name, u.pw_uid, u.pw_dir


def off_file(home):
    return os.path.exists(os.path.join(home, ".config", "devharness", "gui-selfheal.off"))


def facts(run, p, now=None):
    """What to check before acting. Fast ones first, the most volatile (busy / session / who is using it) last: act right after reading them."""
    user, uid, home = me()
    out = {"entry": entry_state(run), "off_file": off_file(home),
           "dev_harness_age_s": dev_harness_age_s(p.get("dev_harness_state"), time.time() if now is None else now)}
    out["busy"] = busy(run)
    out["session"], out["evidence"] = session(run, user, uid)
    out.update(hid_idle_s=hid_idle_s(run), tty_idle_s=tty_idle_s(run), screen_share=screen_share(run))
    return out


def probe(run, p, now=None):
    """Full current state: the slow ones (indexing / browser / pm2) first, `facts` last (⛔ do not let them sit between "is anyone there" and the conclusion)."""
    user, _, home = me()
    rc, out, _ = run(["/usr/sbin/sysctl", "-n", "kern.boottime"])
    m = re.search(r"sec\s*=\s*(\d+)", out) if rc == 0 else None
    vols, other = spotlight(run)
    b = p.get("browser")
    obs = {"boot_time": int(m.group(1)) if m else None, "autologin_ok": autologin_ok(run, user),
           "spotlight": vols, "other_indexed": other,
           "browser": browser_up(b["port"]) if b else None, "pm2": pm2_names(run, home)}
    obs.update(facts(run, p, now))
    return obs


def hands_off(obs, p):
    """Why a reboot is not allowed right now (empty string = allowed): same facts as the controller, re-checked on the target before acting."""
    idle_min = p["in_use_idle_s"]
    if obs["session"] != "lost":
        return "not-lost"
    if dev_harness_owns(p, obs.get("dev_harness_age_s")):
        return "observe"
    if obs.get("busy", []) is None:
        return "busy-unknown"
    if obs.get("busy") and not p.get("busy_ok"):
        return "busy"
    if obs["off_file"]:
        return "off-file"
    if obs["screen_share"] is not False:
        return "screen-share"
    if obs["hid_idle_s"] is None or obs["hid_idle_s"] < idle_min:
        return "in-use"
    if obs["tty_idle_s"] is None or 0 <= obs["tty_idle_s"] < idle_min:
        return "in-use"
    return "" if obs["entry"] == "ok" else "no-entry"


def reboot(run, p):
    obs = facts(run, p)
    why = hands_off(obs, p)
    if why:
        return {"called": False, "why": why}
    rc, out, err = run([SUDO, "-n", ENTRY, "reboot-if-no-gui"], 150)     # the root side debounces, re-checks and keeps its own record
    return {"called": True, "rc": rc, "out": (out + err)[-500:]}


def rehearse(run, p):
    rc, out, err = run([SUDO, "-n", ENTRY, "reboot-if-no-gui", "--dry-run"], 150)
    return {"rc": rc, "out": (out + err)[-500:]}


def spotlight_off(run, p):
    if dev_harness_owns(p, dev_harness_age_s(p.get("dev_harness_state"), time.time())):
        return {"called": False, "why": "observe"}
    if off_file(me()[2]):
        return {"called": False, "why": "off-file"}
    rc, out, err = run([SUDO, "-n", ENTRY, "spotlight-off"], 150)
    vols, _ = spotlight(run)                                              # ⛔ do not trust the exit code, read it ourselves
    return {"rc": rc, "out": (out + err)[-500:], "spotlight": vols, "mark": os.path.isfile(SPOT_MARK)}


def heal(run, p):
    """Only bring up this user's own login items when the session exists (no root)."""
    user, uid, home = me()
    if dev_harness_owns(p, dev_harness_age_s(p.get("dev_harness_state"), time.time())):
        return {"done": [], "why": "dev-harness's one is running"}
    if off_file(home):
        return {"done": [], "why": "the off switch is set"}
    state, _ = session(run, user, uid)
    if state != "present":
        return {"done": [], "why": "no graphical session"}
    done = []
    for item in p.get("heal") or []:
        label = PM2_LABEL if item == "pm2" else (p.get("browser") or {}).get("label")
        if not label:
            continue
        target = "gui/%d/%s" % (uid, label)
        rc, _, _ = run(["/bin/launchctl", "kickstart", target], LAUNCH_TIMEOUT_S)  # ⛔ no -k: do not kill what is running
        if rc is not None and rc != 0:                                     # clearly not loaded → load once (timeout = result unknown, ⛔ no retry)
            plist = "pm2.%s.plist" % user if item == "pm2" else label + ".plist"
            rc, _, _ = run(["/bin/launchctl", "bootstrap", "gui/%d" % uid,
                            os.path.join(home, "Library", "LaunchAgents", plist)], LAUNCH_TIMEOUT_S)
        done.append({"item": item, "rc": rc})
    return {"done": done}


HANDLERS = {"probe": probe, "reboot": reboot, "rehearse": rehearse, "spotlight": spotlight_off, "heal": heal}


def main(argv):
    try:
        p = check_payload(json.loads(base64.b64decode(argv[0]).decode("utf-8")))
    except (IndexError, ValueError, TypeError) as e:
        print(json.dumps({"error": "bad arguments: %s" % e}))
        return 1
    try:
        print(json.dumps(HANDLERS[p["op"]](run, p)))       # escaped to ASCII by default: the target's locale varies
    except Exception as e:  # the last line must be JSON
        print(json.dumps({"error": "%s: %s" % (type(e).__name__, e)}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
