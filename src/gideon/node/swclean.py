# -*- coding: utf-8 -*-
"""Clean old versions and package caches of shared software; runs on the **target machine** with its own python3 (friday / rusty / server / mac).

Reads: version dirs of nvm / Claude Code / codex, caches of npm·npx·yarn·node-gyp·pip·brew, the Playwright browser dir and the
packages its `.links` registers (browsers.json), symlinks, the process table (ps + lsof), playwright pins in project lock files,
files that reference a node version (pm2 dump, crontab, launchd / systemd units, shell rc, .nvmrc, agent configs).
Does: `plan` only lists (what would go, why the rest stays); `apply` re-judges live, rechecks before each delete and reads back.
⛔ Never: deletes the version in use / the previous rollback version / anything a symlink points at or a process holds; follows
symlinks out of the root; deletes when it can't tell; accepts any path / command argument (roots are hardcoded here).
"""
from __future__ import annotations

import base64
import contextlib
import errno
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time

DAY = 86400
GROUPS = ("claude-versions", "codex-releases", "node-versions",      #order matters: delete node first, then see which headers are still needed
          "node-gyp", "npm-cache", "npx-cache", "yarn-cache", "pkg-caches", "playwright-browsers")
VERSION_GROUPS = ("claude-versions", "codex-releases", "node-versions", "playwright-browsers")
VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)([-+].*)?$")
NODE_REF_RE = re.compile(r"versions/node/(v\d+\.\d+\.\d+)")
NVM_USE_RE = re.compile(r"\bnvm (?:use|exec|run)\s+(?:--(?!lts)\S+\s+)*[\"']?"
                        r"(--lts(?:=[\w*]+)?|v?\d+(?:\.\d+){0,2}|lts/[\w*]+|node\b|stable\b)")
LOCK_SHA_RE = re.compile(r"\.tgz#([0-9a-f]{40})")                     #resolved lines of yarn.lock
ENTRY_SHA_RE = re.compile(r"-([0-9a-f]{40})(?:-integrity)?$")           #the same sha1 inside a yarn v1 cache entry name
##: Playwright browser cache roots (a custom PLAYWRIGHT_BROWSERS_PATH is left alone)
PW_ROOTS = ("Library/Caches/ms-playwright", ".cache/ms-playwright")
##: Dirs blocked by macOS privacy permissions (EPERM over sshd, normal on a MacBook): pins unreadable = can't tell, keep all, no fault report
PRIVACY_DIRS = ("Desktop", "Documents", "Downloads")
##: Listing these can hang instead of erroring (friday's launchd with an unanswered permission dialog on screen): try in a child process first
PROBE_S = 15
PROBE_CODE = "import os, sys\ntry: os.listdir(sys.argv[1])\nexcept OSError: pass"      #an immediate error also counts as not hanging
LOCK_STALE_S = 600                             #installer __dirlock without a heartbeat this long = dead lock (it reclaims after 10 s itself)
LOCK_HOLD_S = 120                              #when we take the lock, set mtime this far ahead and keep the heartbeat; if we crash it expires and the installer reclaims it
LOCK_BEAT_S = 2
PW_DIR_RE = re.compile(r"^([a-z][a-z0-9_.]*)-(\d+)$")            #<browser name, - written as _>-<revision>
PW_SPECIAL_RE = re.compile(r"_(?:mac|ubuntu|debian|win)[0-9.]*(?:_(?:x64|arm64))?_special$")   #the kind whose revision differs per platform
##: Versions pinned in lock files: (file name, which version numbering, regex). yarn.lock goes through _read_lock; package-lock.json is read as JSON
PW_PIN_FILES = (
    (re.compile(r"^pnpm-lock\.yaml$"), "npm",
     re.compile(r"^ {2}['\"]?/?(?:playwright(?:-core)?|@playwright/test)[@/](\d+\.\d+\.\d+[\w.+-]*)", re.M)),
    (re.compile(r"^(?:uv|poetry)\.lock$"), "pip",
     re.compile(r'^name = "playwright"\r?\nversion = "([^"]+)"', re.M)),
    (re.compile(r"^requirements[\w.-]*\.txt$"), "pip",
     re.compile(r"^[ \t]*playwright[ \t]*(?:\[[^\]]*\])?[ \t]*==[ \t]*([\w.+-]+)", re.M | re.I)),
)
YARN_PW_RE = re.compile(r'^"?(?:[^ \n][^\n]*npm:)?(?:playwright(?:-core)?|@playwright/test)@[^\n]*:\r?\n(?:[ \t]+[^\n]*\n)*?'
                        r'[ \t]+version:?[ \t]+"?(\d+\.\d+\.\d+[\w.+-]*)', re.M)
LINK_DIRS = (".local/bin", "bin", "/usr/local/bin", "/opt/homebrew/bin")
SYSTEM_NODES = ("/usr/local/bin/node", "/opt/homebrew/bin/node", "/usr/bin/node")
READBACK = (("node", "-v"), ("npm", "-v"), ("claude", "--version"), ("codex", "--version"))
NAMES_SHOWN = 30
##: Hardcoded node version paths / nvm use read from these files (relative to home; read whatever the size)
REF_FILES = (".zshrc", ".zshenv", ".zprofile", ".bashrc", ".bash_profile", ".profile", ".pm2/dump.pm2",
             ".claude.json", ".claude/settings.json", ".codex/config.toml")
REF_TREES = (".local/bin", "services", ".config/systemd", "Library/LaunchAgents", "/Library/LaunchAgents",
             "/Library/LaunchDaemons", "/etc/systemd/system", "/etc/cron.d")
REF_TREE_DEPTH = 3
REF_TREE_MAX_BYTES = 8 * 1024 * 1024          #bigger than this in a directory scan = data / binary, not config
REF_SKIP_NAME = re.compile(r"\.(log|jsonl|bak|db|gz)$|\.bak[-.]")
##: Dirs not descended into when looking for .nvmrc / .node-version / yarn.lock
PIN_PRUNE = frozenset({"node_modules", ".git", "Library", ".nvm", ".npm", ".cache", ".Trash", ".venv", "Pictures",
                       "Movies", "Music", ".local", "dist", "build", ".next"})
PIN_DEPTH = 6
##: .cache is skipped entirely, but pins / yarn.lock in team repo mirrors count (only keeps more; a missing dir is fine)
PIN_ALSO = (".cache/devharness-team-mirror",)
##: Kinds of own-user processes lsof can't see into anyway (non-dumpable / zombie); any other blind one = list untrustworthy
UNSEEABLE = re.compile(r"^(?:\S*/)?(?:sshd|ssh-agent|gpg-agent)\b|^\S*systemd --user|<defunct>|^\(.*\)$")
REFRESH_S = 5                                  #when deleting caches, re-read the live state at most this often
MOUNTINFO = "/proc/self/mountinfo"             #only this reveals same-disk bind mounts on Linux
##: Processes installing packages: the matching cache group is left alone meanwhile
BUSY_CMD = {
    "npm-cache": re.compile(r"(?:^|/|\s)(?:npm|npm-cli\.js|pnpm)\s+(?:install|i|ci|update|add|rebuild|pack|publish|cache)\b", re.M),
    "yarn-cache": re.compile(r"(?:^|/|\s)yarn(?:\.js)?(?:\s+(?:install|add|upgrade)\b|[ \t]*$)", re.M),
    "pkg-caches": re.compile(r"(?:^|/|\s)(?:pip3?|brew(?:\.rb|\.sh)?)\s+(?:install|upgrade|reinstall|download|wheel|fetch|update)\b", re.M),
}
BUSY_CMD["npx-cache"] = BUSY_CMD["npm-cache"]
##: While installing browsers or installing / replacing packages (a half-replaced one looks deleted), browsers stay untouched
BUSY_CMD["playwright-browsers"] = re.compile(
    r"playwright\S*[ \t]+install\b|(?:^|/|\s)(?:npm|npm-cli\.js|pnpm|yarn|pip3?|uv[ \t]+pip|uv)[ \t]+"
    r"(?:install|i|ci|add|update|upgrade|sync)\b", re.M)
##: npm exec / npx processes linger (MCP servers): running a while with their program started, or very old, no longer counts as
##: installing; only the start of the command line counts (a prompt mentioning npx doesn't)
EXEC_GROUPS = ("npm-cache", "npx-cache")
EXEC_CMD = re.compile(r"^(?:\S*/)?(?:node\s+(?:\S*/)?)?"
                      r"(?:npx(?:-cli\.js)?|npm(?:-cli\.js)?(?:\s+-\S+)*\s+(?:exec|x))(?=\s|$)", re.M)
EXEC_SETTLE_S = 3600                                    #never seen starting a program: a slow-network install, counted for up to an hour
LAUNCHED_CMD = re.compile(r"/node_modules/\.bin/")      #what its children / grandchildren look like after install
##: Install scripts also run from .bin, hence the age requirement. A longer install script gets taken as done: npm downloads and
##: unpacks everything before running scripts, so the cache has been used and deleting it doesn't affect that install
LAUNCHED_S = 60


# ---------------------------------------------------------------- live facts

def run_cmd(argv, timeout=120, env=None):
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, "", str(e)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def _tool(name, *fallbacks):
    for p in fallbacks:
        if os.path.exists(p):
            return p
    return shutil.which(name) or name


def inside(path, root):
    """path is inside root (or is it). Both must be realpaths."""
    return path == root or path.startswith(root.rstrip("/") + "/")


def _ancestors(path, into):
    while path and path != "/" and path not in into:
        into.add(path)
        path = os.path.dirname(path)


def walk_links(path):
    """Every step touched resolving an absolute path: each symlink (intermediate dirs too), dirs left through `..`, the end point; parents are real paths."""
    pending, cur, hops, links = path.split("/"), "/", [], 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            hops.append(cur)
            cur = os.path.dirname(cur)
            continue
        step = os.path.join(cur, part)
        if not os.path.islink(step):
            cur = step
            continue
        hops.append(step)
        links += 1
        if links > 40:                     #looping
            break
        try:
            target = os.readlink(step)
        except OSError:                    #just deleted by someone / became a regular file
            cur = step
            continue
        if os.path.isabs(target):
            cur = "/"
        pending = target.split("/") + pending
    return hops + [cur]


def etime_s(text):
    """ps etime ([[days-]hours:]min:sec) -> seconds; unrecognized = 0 (just started)."""
    days, _, clock = text.rpartition("-")
    try:
        total = 0
        for part in clock.split(":"):
            total = total * 60 + int(part)
        return int(days or 0) * 86400 + total
    except ValueError:
        return 0


def unsettled(rows):
    """rows = [pid, uid, ppid, etime, command]. Command lines of processes that may still be installing."""
    kids = {}
    for r in rows:
        kids.setdefault(r[2], []).append(r)

    def launched(pid, depth=0):
        return depth < 3 and any(LAUNCHED_CMD.search(k[4]) or launched(k[0], depth + 1)
                                 for k in kids.get(pid, []) if k[0] != pid)

    def settled(r):
        age = etime_s(r[3])
        return age >= EXEC_SETTLE_S or (age >= LAUNCHED_S and launched(r[0]))
    return "\n".join(r[4] for r in rows if not settled(r))


def read_regular(path, limit=-1):
    """Content of a regular file; pipe / device / dir -> None (opening a pipe would block forever). Points into a hanging dir -> raise Hung."""
    if stuck_under(path):
        raise Hung(errno.EPERM, "listing hangs", path)
    if not stat.S_ISREG(os.stat(path).st_mode):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)      #no block even if swapped for a pipe after the check
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(limit)
    finally:
        os.close(fd)


class Hung(PermissionError):
    """Hanging listing = unreadable (handled as can't-tell, like EPERM)."""


_PROBED = {}                  #privacy dir -> whether listing it hangs; cleared at the start of operate


def hangs(path):
    """Try listing path in a child process; no return in time = hangs (listing here would hang us too). Can't start / abnormal exit also counts."""
    if path not in _PROBED:
        try:
            p = subprocess.Popen([sys.executable, "-I", "-c", PROBE_CODE, path], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            _PROBED[path] = True
            return True
        try:
            #0 = listable or immediate error (go in, the walk records it); killed / abnormal exit = probe failed, don't enter
            _PROBED[path] = p.wait(PROBE_S) != 0
        except subprocess.TimeoutExpired:
            _PROBED[path] = True
            p.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(5)                   #don't wait even if it can't be killed
    return _PROBED[path]


def hung_dir(path, home):
    """path (symlinks resolved) is inside a privacy dir whose listing hangs -> the dir name (e.g. Desktop); else empty."""
    real = os.path.realpath(path)
    for name in PRIVACY_DIRS:
        top = os.path.realpath(os.path.join(home, name))     #the privacy dir itself may be a symlink
        if inside(real, top):
            return name if os.path.isdir(top) and hangs(top) else ""
    return ""


def stuck_under(path):
    """path (symlinks resolved) is inside a dir already found to hang -> that dir; else empty."""
    if not any(_PROBED.values()):
        return ""
    real = os.path.realpath(path)
    return next((top for top, stuck in _PROBED.items() if stuck and inside(real, top)), "")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True
    return True


class Facts:
    def __init__(self):
        self.used = set()          #paths held open / mentioned on command lines, and all ancestors
        self.commands = ""         #command lines of all processes (one per line)
        self.young = ""            #those just started whose program isn't up yet
        self.links = {}            #symlink path -> every step of resolving it (last = final target)
        self.refs = {}             #node version name -> where it is referenced
        self.pins = []             #(version written by .nvmrc / nvm use, source)
        self.locked = set()        #sha1s required by local project yarn.lock files
        self.lock_files = {}       #yarn.lock path -> fingerprint when read
        self.locks_blind = ""      #non-empty = some yarn.lock unreadable, yarn cache untouched
        self.refs_blind = ""       #non-empty = some referencing file unreadable, node versions untouched
        self.pw_pins = []          #(npm / pip, version, project dir, source): playwright versions pinned by lock files
        self.pw_blind = ""         #non-empty = some lock file unreadable, browsers untouched
        self.pw_unseen = []        #dirs blocked by privacy permissions where pins can't be seen (non-empty also freezes the group, just no fault report)
        self.blind = ""            #non-empty = can't tell what is in use, delete nothing


def collect_processes(facts, run):
    rc, out, _ = run([_tool("ps", "/bin/ps"), "-axww", "-o", "pid=,uid=,ppid=,etime=,command="])
    rows = [r for r in (ln.split(None, 4) for ln in out.splitlines()) if len(r) == 5 and r[0].isdigit()]
    if rc != 0 or not rows:
        facts.blind = "cannot read the process table (ps rc=%s)" % rc
        return
    facts.commands = "\n".join(r[4] for r in rows)
    facts.young = unsettled(rows)
    for tok in re.split(r"[\s=:\"',]+", facts.commands):
        if tok.startswith("/"):
            _ancestors(os.path.normpath(tok), facts.used)
            #resolve both as written and with `..` folded: the former keeps passed-through dirs, the latter still resolves after a middle dir moves
            for p in {tok, os.path.normpath(tok)}:
                if os.path.lexists(p):
                    for hop in walk_links(p):
                        _ancestors(hop, facts.used)
    rc, out, err = run([_tool("lsof", "/usr/sbin/lsof", "/usr/bin/lsof"), "-n", "-P", "-w", "-F", "pn"])
    lines = out.splitlines()
    seen = {int(ln[1:]) for ln in lines if ln.startswith("p") and ln[1:].isdigit()}
    hidden = [r for r in rows if r[1] == str(os.getuid()) and int(r[0]) not in seen
              and not UNSEEABLE.search(r[4]) and alive(int(r[0]))]
    if os.getpid() not in seen or hidden:      #own-user processes we can't see = this list is untrustworthy
        facts.blind = "lsof open-file list incomplete (rc=%s, %d own-user processes invisible %s%s)" % (
            rc, len(hidden), ",".join("pid " + r[0] for r in hidden[:3]), err.strip()[:60])
        return
    for ln in lines:
        if ln.startswith("n/"):
            _ancestors(ln[1:].split(" (deleted)")[0], facts.used)


def collect_links(facts, home):
    dirs = [d if d.startswith("/") else os.path.join(home, d) for d in LINK_DIRS]
    paths = [os.path.join(home, p) for p in (".nvm/current", ".codex/packages/standalone/current",
                                             ".codex/packages/app-server-daemon/current")]
    for d in dirs:
        try:
            if stuck_under(d):
                raise Hung(errno.EPERM, "listing hangs", d)
            paths += [os.path.join(d, n) for n in os.listdir(d)]
        except OSError as e:           #unlistable symlink dir = don't know what is still pointed at
            if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                facts.blind = facts.blind or "cannot read symlink directory %s, can't tell which versions are still pointed at" % d
    for p in paths:
        if os.path.islink(p) and os.path.exists(p):
            facts.links[p] = walk_links(p)


def live(home, run):
    """Only the present: processes and symlinks (re-read before each delete)."""
    facts = Facts()
    for name in PRIVACY_DIRS:            #probe which ones hang first: reading files / listing symlink dirs below relies on it
        hung_dir(os.path.join(home, name), home)
    collect_processes(facts, run)
    collect_links(facts, home)
    return facts


def linked(facts, path):
    """A symlink pointing at / through path or inside it -> that link; none -> empty. path is a realpath."""
    for link, hops in facts.links.items():
        if not inside(link, path) and any(inside(hop, path) for hop in hops):
            return link
    return ""


def _cannot_read(facts, e, path):
    """Referencing file / dir unreadable: nonexistent (broken links too) doesn't count; anything else = don't know whether it names a version."""
    if getattr(e, "errno", None) not in (errno.ENOENT, errno.ENOTDIR):
        why = "listing hangs: check the screen for an unanswered macOS permission dialog" if isinstance(e, Hung) else e.__class__.__name__
        facts.refs_blind = facts.refs_blind or "cannot read %s (%s), can't tell which node versions are still referenced" % (path, why)


def _scan_file(facts, path, label, limit=None):
    try:
        if limit and os.stat(path).st_size > limit:
            return
        data = read_regular(path)
    except OSError as e:
        _cannot_read(facts, e, path)
        return
    if data is not None and b"\0" not in data[:4096]:
        _scan_text(facts, data.decode("utf-8", "replace"), label)


def _scan_text(facts, text, label):
    for m in NODE_REF_RE.finditer(text):
        facts.refs.setdefault(m.group(1), label)
    for m in NVM_USE_RE.finditer(text):
        ver = m.group(1)
        if ver.startswith("--lts"):
            ver = "lts/" + (ver[6:] or "*")
        facts.pins.append((ver, label))


def _walk(facts, top, depth, prune, home, locks=False):
    """locks = looking for project files this time: an unenterable dir may hold a yarn.lock. Hanging privacy dirs aren't entered, recorded as unenterable."""
    def failed(e):
        _cannot_read(facts, e, e.filename)
        if locks and e.errno not in (errno.ENOENT, errno.ENOTDIR):
            facts.locks_blind = facts.locks_blind or "cannot enter %s, yarn.lock inside is unreadable" % e.filename
            top_name = os.path.relpath(e.filename, home).split(os.sep)[0]
            if e.errno == errno.EPERM and top_name in PRIVACY_DIRS:
                facts.pw_unseen.append(e.filename)
            else:
                facts.pw_blind = facts.pw_blind or "cannot enter %s, version pins inside are unreadable" % e.filename

    def blocked(path):
        stuck = hung_dir(path, home)
        if stuck:
            #record under the hanging privacy dir (path may be a link into it; recording that would look like a fault elsewhere)
            failed(Hung(errno.EPERM, "listing hangs", os.path.join(home, stuck)))
        return bool(stuck)
    if blocked(top):                 #top itself is a symlink into a privacy dir
        return
    base = top.rstrip("/").count("/")
    for dp, dns, fns in os.walk(top, followlinks=False, onerror=failed):
        dns[:] = [] if dp.count("/") - base >= depth else [n for n in dns if n not in prune]
        if dp == home:               #ask in fixed order first: the recorded reason is the same every run (pushes dedupe on content)
            stuck = [n for n in PRIVACY_DIRS if n in dns and blocked(os.path.join(dp, n))]
            dns[:] = [n for n in dns if n not in stuck]
        yield dp, fns


def collect_refs(facts, home, run):
    for rel in REF_FILES:
        _scan_file(facts, os.path.join(home, rel), "~/" + rel)
    skip = frozenset({"node_modules", ".git", ".venv", "logs", "state", "cache"})
    for rel in REF_TREES:
        top = rel if rel.startswith("/") else os.path.join(home, rel)
        for dp, fns in _walk(facts, top, REF_TREE_DEPTH, skip, home):
            for n in fns:
                if not REF_SKIP_NAME.search(n):
                    _scan_file(facts, os.path.join(dp, n), os.path.join(dp, n), REF_TREE_MAX_BYTES)
    rc, out, err = run([_tool("crontab", "/usr/bin/crontab"), "-l"], timeout=30)
    if rc == 0:
        _scan_text(facts, out, "crontab")
    elif "no crontab" not in err:
        facts.refs_blind = facts.refs_blind or "cannot read crontab (rc=%s), can't tell which node versions are still referenced" % rc
    scan_projects(facts, home)


def _stamp(path):
    """Fingerprint of whether a file was replaced / changed; gone -> None."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read_lock(facts, path):
    facts.lock_files[path] = _stamp(path)
    try:
        data = read_regular(path)
    except OSError as e:
        if e.errno not in (errno.ENOENT, errno.ENOTDIR):
            facts.locks_blind = "cannot read %s" % path
            facts.pw_blind = facts.pw_blind or facts.locks_blind
        return
    if data is not None:
        text = data.decode("utf-8", "replace")
        facts.locked.update(LOCK_SHA_RE.findall(text))
        for ver in YARN_PW_RE.findall(text):
            _pin(facts, "npm", ver, path)


def _pin(facts, kind, version, path):
    row = (kind, version, os.path.dirname(path), path)
    if row not in facts.pw_pins:
        facts.pw_pins.append(row)


def _v1_dependencies(doc):
    """v1 lock dependencies are nested: list all (name, entry)."""
    for name, meta in (doc.get("dependencies") or {}).items():
        yield name, meta
        for row in _v1_dependencies(meta):
            yield row


def _npm_lock_versions(doc):
    """Versions of the three playwright packages in package-lock.json (v1 dependencies / v2+ packages); aliases count by real name."""
    names = ("playwright", "playwright-core", "@playwright/test")
    rows = [(m.get("name") or k.rsplit("node_modules/", 1)[1], m.get("version"))
            for k, m in (doc.get("packages") or {}).items() if "node_modules/" in k]
    for key, meta in _v1_dependencies(doc):
        version = meta.get("version") or ""
        if version.startswith("npm:"):                     #v1 alias: version = npm:<real name>@<version>
            key, _, version = version[4:].rpartition("@")
        rows.append((key, version))
    return [v for k, v in rows if k in names and v]


def _read_pins(facts, path, name):
    kind, pattern = next(((k, p) for f, k, p in PW_PIN_FILES if f.match(name)), ("npm", None))
    if pattern is None and name != "package-lock.json":
        return
    try:
        data = read_regular(path)
        if data is None:
            return
        text = data.decode("utf-8", "replace")
        if "playwright" not in text.lower():
            return
        versions = pattern.findall(text) if pattern else _npm_lock_versions(json.loads(text))
    except (OSError, ValueError, AttributeError, TypeError, KeyError) as e:
        if getattr(e, "errno", None) not in (errno.ENOENT, errno.ENOTDIR):
            facts.pw_blind = facts.pw_blind or "cannot read %s (%s)" % (path, e.__class__.__name__)
        return
    for ver in versions:
        _pin(facts, kind, ver, path)


def scan_projects(facts, home):
    """Version pins and yarn.lock files in projects."""
    tops = [home] + [os.path.join(home, rel) for rel in PIN_ALSO]
    for dp, fns in (x for top in tops for x in _walk(facts, top, PIN_DEPTH, PIN_PRUNE, home, locks=True)):
        for n in (".nvmrc", ".node-version"):
            if n in fns:
                p = os.path.join(dp, n)
                try:
                    data = read_regular(p, 200)
                except OSError as e:
                    _cannot_read(facts, e, p)
                    continue
                if data is not None:
                    facts.pins.append((data.decode("utf-8", "replace").strip(), p))
        if "yarn.lock" in fns:
            _read_lock(facts, os.path.join(dp, "yarn.lock"))
        for n in fns:
            _read_pins(facts, os.path.join(dp, n), n)


class Locks:
    """Follow lock files while deleting yarn cache: check known fingerprints before each delete, rescan now and then (to see new ones)."""

    def __init__(self, home):
        self.home, self.facts, self.at, self.cost = home, None, 0.0, 0.0

    def fresh(self):
        if self.facts is None or time.time() - self.at > max(REFRESH_S, 10 * self.cost):
            began = time.time()
            self.facts = Facts()
            scan_projects(self.facts, self.home)
            self.at = time.time()
            self.cost = self.at - began
        else:
            for path, was in list(self.facts.lock_files.items()):
                if _stamp(path) != was:
                    _read_lock(self.facts, path)
        return self.facts


def collect(home, run=run_cmd):
    facts = live(home, run)
    collect_refs(facts, home, run)
    return facts


# ---------------------------------------------------------------- common checks

def vkey(name):
    m = VERSION_RE.match(name)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def safe_root(res, home, rel):
    """Cache / version root: must be a real dir under home with no symlink on the way (else it may point elsewhere). Violations go to failed."""
    path = os.path.join(home, rel)
    if not os.path.lexists(path):
        return None
    real = os.path.join(os.path.realpath(home), rel)
    if os.path.realpath(path) != real or not os.path.isdir(path):
        res["failed"].append("~/%s goes elsewhere through a symlink or is not a directory, left alone" % rel)
        return None
    return real


def _raise(e):
    if e.errno != errno.ENOENT:           #vanishing midway isn't a read error (the parent's mtime is already newer)
        raise e


def measure(path):
    """(disk bytes, newest mtime in the tree, newest ctime). Doesn't follow symlinks; raises if anything is unreadable (partial = can't tell how long idle)."""
    st = os.lstat(path)
    size, newest, changed = st.st_blocks * 512, st.st_mtime, st.st_ctime_ns
    if stat.S_ISDIR(st.st_mode):
        for dp, dns, fns in os.walk(path, followlinks=False, onerror=_raise):
            for n in dns + fns:
                try:
                    s = os.lstat(os.path.join(dp, n))
                except FileNotFoundError:
                    continue
                size += s.st_blocks * 512
                newest, changed = max(newest, s.st_mtime), max(changed, s.st_ctime_ns)
    return size, newest, changed


def _ident(st):
    return (st.st_dev, st.st_ino, st.st_ctime_ns)


def identity(path):
    """Whether the entry is still the same one: device, inode, ctime (inodes get reused; users can't roll ctime back)."""
    return _ident(os.lstat(path))


def in_use(facts, *paths):
    for p in paths:
        if p in facts.used:
            return "a process is using it"
        link = linked(facts, p)
        if link:
            return "symlink %s points at it" % link
    return ""


def _new_result():
    return {"items": [], "kept": [], "skipped": [], "failed": []}   #skipped = not convenient this time; failed = can't tell (report it)


def _keep(res, name, why):
    res["kept"].append({"name": name, "why": why})


def _measured(res, name, path):
    """{identity, size, newest times}; can't measure fully -> None, recorded in failed (keep this one, clean the rest)."""
    try:
        ident = identity(path)                      #record identity first: a swap during measuring still shows
        size, newest, changed = measure(path)
    except OSError as e:
        res["failed"].append("%s: unreadable (%s), can't tell how long idle, kept" % (name, e))
        return None
    return {"ident": ident, "bytes": size, "newest": newest, "changed": changed}


def _item(res, root, name, path, link=None, found=None):
    found = found or _measured(res, name, path)
    if found:
        res["items"].append(dict(found, name=name, path=path, link=link, root=root))


# ---------------------------------------------------------------- versioned groups

def judge_versions(res, root, entries, primary, facts, conf, now, extra_keep, program, ready=None):
    """entries = [(name, version tuple, body realpath, symlink to delete too or None)]. primary = version in use (None = can't tell).
    ready = "is this version fully installed"; default: has the executable main program `program`."""
    if primary is None:
        if entries:
            res["failed"].append("%s: can't tell which version is in use, keeping all" % root)
        return
    older = [(v, body) for _, v, body, _ in entries if v < primary]
    usable = [v for v, body in older if (ready(body) if ready else runnable(body, program))]   #half-installed ones don't take the rollback slot
    previous = max(usable or [v for v, _ in older], default=None)        #none recognized -> keep by version number
    for name, ver, body, link in entries:
        if ver == primary:
            why = "in use now"
        elif ver > primary:
            why = "newer than the in-use version (just installed / pending switch)"
        elif ver == previous:
            why = "previous version kept for rollback"
        else:
            why = in_use(facts, body, *([link] if link else [])) or extra_keep(name, body)
        if not why and now - os.lstat(body).st_mtime < conf["min_age_days"] * DAY:
            why = "installed less than %d days ago" % conf["min_age_days"]
        if why:
            _keep(res, name, why)
        else:
            _item(res, root, name, body, link)


def runnable(body, program):
    """Whether this version is complete: has an executable non-empty main program inside / is one."""
    path = os.path.join(body, program) if os.path.isdir(body) else body
    try:
        return os.path.isfile(path) and os.access(path, os.X_OK) and os.path.getsize(path) > 0
    except OSError:
        return False


def _entry_of(path, root):
    """Which first-level entry under root holds path; none -> empty."""
    if path == root or not inside(path, root):
        return ""
    return path[len(root.rstrip("/")) + 1:].split("/")[0]


def plan_claude(home, conf, facts, now):
    res = _new_result()
    root = safe_root(res, home, ".local/share/claude/versions")
    if not root:
        return res
    entries = []
    for name in sorted(os.listdir(root)):
        ver = vkey(name)
        if ver is None:
            continue
        p = os.path.join(root, name)
        if not os.path.islink(p):
            entries.append((name, ver, p, None))
            continue
        #mac layout: versions/X -> versions/bundles/X@…/claude.app/…; the body is the level under bundles, the symlink goes with it
        bundle = _entry_of(os.path.realpath(p), os.path.join(root, "bundles"))
        body = os.path.join(root, "bundles", bundle)
        if not bundle or os.path.islink(body) or not os.path.isdir(body):
            _keep(res, name, "unrecognized symlink target, left alone")
            continue
        entries.append((name, ver, body, p))
    link = os.path.join(home, ".local/bin/claude")
    cur = os.path.realpath(link)
    primary = next((v for _, v, body, _ in entries if os.path.exists(link) and inside(cur, body)), None)
    bodies = [e[2] for e in entries]
    judge_versions(res, root, entries, primary, facts, conf, now,
                   lambda name, body: "several versions share one copy, left alone" if bodies.count(body) > 1 else "",
                   "claude.app/Contents/MacOS/claude")
    return res


def plan_codex(home, conf, facts, now):
    res = _new_result()
    for kind in ("standalone", "app-server-daemon"):
        root = safe_root(res, home, ".codex/packages/%s/releases" % kind)
        if not root:
            continue
        entries = []
        for name in sorted(os.listdir(root)):
            p = os.path.join(root, name)
            if vkey(name) and os.path.isdir(p) and not os.path.islink(p):
                label = name if kind == "standalone" else "daemon:" + name
                entries.append((label, vkey(name), p, None))
        current = os.path.join(os.path.dirname(root), "current")
        primary = vkey(_entry_of(os.path.realpath(current), root)) if os.path.isdir(current) else None
        judge_versions(res, root, entries, primary, facts, conf, now, lambda name, body: "", "bin/codex")
    return res


def installed_node(res, home):
    root = safe_root(res, home, ".nvm/versions/node")
    if not root:
        return None, []
    return root, [n for n in sorted(os.listdir(root))
                  if vkey(n) and os.path.isdir(os.path.join(root, n)) and not os.path.islink(os.path.join(root, n))]


def _read_alias(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read(100).strip()


def nvm_aliases(home, sub=""):
    top = os.path.join(home, ".nvm/alias", sub)
    out = {}
    try:
        names = os.listdir(top)
    except FileNotFoundError:
        return out
    for n in names:
        p = os.path.join(top, n)
        if os.path.isfile(p):
            out[n] = _read_alias(p)
    return out


def resolve_pin(text, installed, lts=None):
    """What .nvmrc / alias / nvm use says -> installed version names to keep. Can't tell which it means -> keep all.
    lts = {codename: version or lts/other codename} from ~/.nvm/alias/lts (`lts/*` is codename `*`)."""
    words = text.strip().split()
    if not words or not installed:
        return []
    text, lts, exact = words[0], lts or {}, []
    for _ in range(3):
        if text.startswith("lts/") and text[4:] in lts:
            text = lts[text[4:]]
            if not text.startswith("lts/"):
                exact = [n for n in installed if n == "v" + text.lstrip("v")]   #the exact version an alias names is kept too
                text = text.lstrip("v").split(".")[0]          #one codename = one major
    m = re.match(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?$", text)
    if m:
        want = tuple(int(x) for x in m.groups() if x is not None)
        hits = [n for n in installed if vkey(n)[:len(want)] == want]
        return sorted(set(exact + ([max(hits, key=vkey)] if hits else [])), key=vkey)
    if text in ("node", "stable"):
        return [max(installed, key=vkey)]
    return list(installed)


def default_node(home, names):
    """The version the nvm default alias points at now (alias chain, exact version written in lts/<codename>); unrecognized / not installed -> empty."""
    aliases, lts = nvm_aliases(home), nvm_aliases(home, "lts")
    text = "default"
    for _ in range(6):
        table, key = (lts, text[4:]) if text.startswith("lts/") else (aliases, text)
        if key not in table:
            break
        words = table[key].split()
        text = words[0] if words else ""
    if text in ("node", "stable"):
        return max(names, key=vkey) if names else ""
    m = re.match(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?$", text)
    if not m:
        return ""
    want = tuple(int(x) for x in m.groups() if x is not None)
    hits = [n for n in names if vkey(n)[:len(want)] == want]
    return max(hits, key=vkey) if hits else ""


def global_packages(root, name):
    top = os.path.join(root, name, "lib", "node_modules")
    out = set()
    try:
        names = os.listdir(top)
    except FileNotFoundError:
        return out
    for n in names:
        if n.startswith("@"):
            out |= {n + "/" + s for s in os.listdir(os.path.join(top, n))}
        elif not n.startswith("."):
            out.add(n)
    return out - {"npm", "corepack"}


def pinned_node(home, facts, names):
    """{version name: why it is pinned}: nvm alias + version pins everywhere."""
    lts = nvm_aliases(home, "lts")
    out = {}
    for text, where in [(t, "nvm alias %s" % a) for a, t in nvm_aliases(home).items()] + \
                       [(t, "version pin %s" % w) for t, w in facts.pins]:
        for hit in resolve_pin(text, names, lts):
            out.setdefault(hit, where)
    return out


def plan_node(home, conf, facts, now):
    res = _new_result()
    root, names = installed_node(res, home)
    if not root:
        return res
    if facts.refs_blind:
        res["failed"].append(facts.refs_blind)
        return res
    link = os.path.join(home, ".local/bin/node")
    if os.path.lexists(link):
        primary_name = _entry_of(os.path.realpath(link), root) if os.path.exists(link) else ""
    else:
        primary_name = default_node(home, names)
    pinned = pinned_node(home, facts, names)
    current_globals = global_packages(root, primary_name) if primary_name else set()

    def extra(name, body):
        if name in facts.refs:
            return "%s names it" % facts.refs[name]
        if name in pinned:
            return pinned[name]
        only = sorted(global_packages(root, name) - current_globals)
        return "has global packages installed only in this version %s" % ",".join(only[:4]) if only else ""
    entries = [(n, vkey(n), os.path.join(root, n), None) for n in names]
    judge_versions(res, root, entries, vkey(primary_name) if primary_name else None, facts, conf, now, extra,
                   "bin/node")
    return res


# ---------------------------------------------------------------- cache groups

def installing(group, facts):
    """Is some process installing into this group's cache right now -> the matching command; none -> empty."""
    hit = BUSY_CMD[group].search(facts.commands) if group in BUSY_CMD else None
    if not hit and group in EXEC_GROUPS:
        hit = EXEC_CMD.search(facts.young)
    return hit.group(0).strip() if hit else ""


def _busy(res, group, facts):
    hit = installing(group, facts)
    if hit:
        res["skipped"].append("a process is installing packages (%s), group untouched this time" % hit)
    return bool(hit)


def _old_entries(res, home, rel, match, facts, days, now, needed=None):
    """First-level entries of a cache root: whole tree idle for `days` days, unused, no symlink pointing at it, not wanted by projects."""
    root = safe_root(res, home, rel)
    if not root:
        return
    fresh = wanted = 0
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if not match(name) or os.path.islink(p):
            continue
        if needed and needed(name):
            wanted += 1
            continue
        why = in_use(facts, p)
        if why:
            _keep(res, name, why)
            continue
        found = _measured(res, name, p)
        if not found:
            continue
        if now - found["newest"] < days * DAY:
            fresh += 1
        else:
            _item(res, root, name, p, found=found)
    if fresh:
        _keep(res, "under ~/%s: %d items" % (rel, fresh), "used within %d days" % days)
    if wanted:
        _keep(res, "under ~/%s: %d items" % (rel, wanted), "still needed by a local project's yarn.lock")


def plan_npx(home, conf, facts, now):
    res = _new_result()
    if not _busy(res, "npx-cache", facts):
        _old_entries(res, home, ".npm/_npx", lambda n: not n.startswith("."), facts, conf["cache_days"], now)
    return res


def plan_yarn(home, conf, facts, now):
    res = _new_result()

    def needed(name):
        m = ENTRY_SHA_RE.search(name)
        return bool(m) and m.group(1) in facts.locked
    if facts.locks_blind:
        res["failed"].append(facts.locks_blind)
    elif not _busy(res, "yarn-cache", facts):
        for rel in ("Library/Caches/Yarn/v6", ".cache/yarn/v6"):
            _old_entries(res, home, rel, lambda n: n.startswith("npm-"), facts, conf["cache_days"], now, needed)
    return res


def plan_npm(home, conf, facts, now):
    """_cacache is one content-addressed set of index + content: only cleared whole, like `npm cache clean`, and only above the threshold."""
    res = _new_result()
    root = safe_root(res, home, ".npm")
    if not root or _busy(res, "npm-cache", facts):
        return res
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        leftover = name.startswith("_cacache.swclean-")      #left over from an interrupted delete: just clear it
        if not (name == "_cacache" or leftover) or os.path.islink(p) or not os.path.isdir(p):
            continue
        why = in_use(facts, p)
        if why:
            _keep(res, name, why)
            continue
        found = _measured(res, name, p)
        if not found:
            continue
        if not leftover and found["bytes"] < conf["npm_min_bytes"]:
            _keep(res, name, "%.1fGB, under %.1fGB" % (found["bytes"] / 1e9, conf["npm_min_bytes"] / 1e9))
        else:
            _item(res, root, name, p, found=found)
    return res


def plan_gyp(home, conf, facts, now, going=frozenset(), run=run_cmd):
    """Headers: kept if that node version is still installed / pinned after cleaning. going = node version names being deleted this run."""
    res = _new_result()
    if facts.pw_unseen:               #.nvmrc files in privacy dirs are invisible: don't know which versions are still pinned
        res["skipped"].append("system privacy permissions block %s, pins inside invisible, keeping all headers" % ",".join(facts.pw_unseen[:3]))
        return res
    _, names = installed_node(res, home)
    have = {vkey(n) for n in names if n not in going}
    for exe in SYSTEM_NODES:
        if os.path.exists(exe):
            rc, out, _ = run([exe, "-v"], timeout=20)
            if rc != 0 or not vkey(out.strip()):
                res["failed"].append("cannot read the version of %s, keeping all headers" % exe)
                return res
            have.add(vkey(out.strip()))
    if not have:
        res["skipped"].append("can't tell which node versions are installed, keeping all headers")
        return res
    have |= {vkey(n) for n in pinned_node(home, facts, names)}
    texts = [t.split()[0] for t in [t for t, _ in facts.pins] + list(nvm_aliases(home).values()) if t.split()]
    wanted = [t.lstrip("v") for t in texts if re.match(r"^v?\d+(\.\d+){0,2}$", t)]
    for rel in ("Library/Caches/node-gyp", ".cache/node-gyp"):
        root = safe_root(res, home, rel)
        if not root:
            continue
        for name in sorted(os.listdir(root)):
            p = os.path.join(root, name)
            ver = vkey(name)
            if ver is None or os.path.islink(p) or not os.path.isdir(p):
                continue
            pinned = any(name.lstrip("v") == w or name.lstrip("v").startswith(w + ".") for w in wanted)
            why = "this node version is installed / pinned" if ver in have or pinned else in_use(facts, p)
            if why:
                _keep(res, name, why)
                continue
            found = _measured(res, name, p)
            if not found:
                continue
            if now - found["newest"] < conf["min_age_days"] * DAY:
                _keep(res, name, "written less than %d days ago" % conf["min_age_days"])
            else:
                _item(res, root, name, p, found=found)
    return res


def plan_pkg(home, conf, facts, now):
    res = _new_result()
    if _busy(res, "pkg-caches", facts):
        return res
    for rel in ("Library/Caches/pip", ".cache/pip", "Library/Caches/Homebrew/downloads", ".cache/Homebrew/downloads"):
        root = safe_root(res, home, rel)
        if not root:
            continue
        fresh = 0
        for dp, _, fns in os.walk(root, followlinks=False):
            for n in fns:
                p = os.path.join(dp, n)
                if os.path.islink(p) or not os.path.isfile(p) or in_use(facts, p):
                    continue
                if now - os.lstat(p).st_mtime < conf["cache_days"] * DAY:
                    fresh += 1
                else:
                    _item(res, root, os.path.relpath(p, root), p)
        if fresh:
            _keep(res, "under ~/%s: %d files" % (rel, fresh), "written within %d days" % conf["cache_days"])
    return res


# ---------------------------------------------------------------- Playwright browsers

def _load_json(path):
    data = read_regular(path)
    if data is None:
        raise ValueError("%s is not a regular file" % path)
    return json.loads(data.decode("utf-8"))


def pw_package(pkg):
    """A playwright package dir -> the {browser name: {revisions}} it wants, npm version, (python install) pip version. Raises if unreadable."""
    revs = {}
    try:
        for b in _load_json(os.path.join(pkg, "browsers.json"))["browsers"]:
            numbers = [b["revision"]] + list(b.get("revisionOverrides", {}).values())    #revisions overridden per platform count too
            revs.setdefault(b["name"].replace("-", "_"), set()).update(int(n) for n in numbers)
        npm = str(_load_json(os.path.join(pkg, "package.json"))["version"])
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError("unrecognized browsers.json / package.json layout (%s)" % e.__class__.__name__)
    if not revs:
        raise ValueError("no browser at all in browsers.json")
    pip = set()
    if pkg.rstrip("/").endswith("/playwright/driver/package"):
        site = os.path.dirname(os.path.dirname(os.path.dirname(pkg.rstrip("/"))))
        pip = {m.group(1) for m in (re.match(r"^playwright-(.+)\.dist-info$", n) for n in os.listdir(site)) if m}
    return {"path": pkg, "revs": revs, "npm": npm, "pip": pip}


def off_disk(path):
    """path is gone: is it on a disk that isn't mounted right now (then it isn't deleted)."""
    parts = path.split("/")
    if len(parts) < 4 or parts[1] not in ("Volumes", "mnt", "media"):
        return False
    cur = "/" + parts[1]
    for part in parts[2:]:
        cur = os.path.join(cur, part)
        if os.path.ismount(cur):
            return False
    return True


def pw_links(res, root):
    """Packages in root/.links still alive; can't tell what they need -> None (reason recorded in res). A missing package dir is a dead link, ignored."""
    top = os.path.join(root, ".links")
    try:
        names = sorted(os.listdir(top))
    except FileNotFoundError:
        return []
    except OSError as e:
        res["failed"].append("%s unreadable (%s), keeping all browsers" % (top, e.__class__.__name__))
        return None
    out = []
    for n in names:
        if n.startswith("."):
            continue
        pkg = ""
        try:
            data = read_regular(os.path.join(top, n), 4096)
            pkg = (data or b"").decode("utf-8").strip()
            if not os.path.isabs(pkg):
                raise ValueError("content is not an absolute path")
            try:
                os.stat(pkg)
            except (FileNotFoundError, NotADirectoryError):
                if off_disk(pkg):
                    res["skipped"].append("the disk holding %s is not mounted, keeping all browsers this time" % pkg)
                    return None
                continue
            out.append(pw_package(pkg))
        except (OSError, ValueError) as e:
            res["failed"].append("%s points at package %s which is unreadable (%s), can't tell which browsers it needs, keeping all" % (os.path.join(top, n), pkg, e))
            return None
    return out


def _local_packages(kind, project):
    """playwright package dirs installed next to lock files (ones that never ran `playwright install` aren't in .links)."""
    if kind == "npm":
        tops = [os.path.join(project, "node_modules")]
        store = os.path.join(tops[0], ".pnpm")
        if os.path.isdir(store):
            tops += [os.path.join(store, n, "node_modules") for n in sorted(os.listdir(store))
                     if n.startswith("playwright-core@")]
        found = [os.path.join(t, "playwright-core") for t in tops]
    else:
        found = []
        for env in (".venv", "venv"):
            lib = os.path.join(project, env, "lib")
            if os.path.isdir(lib):
                found += [os.path.join(lib, v, "site-packages/playwright/driver/package") for v in sorted(os.listdir(lib))]
    return [p for p in found if os.path.exists(os.path.join(p, "browsers.json"))]


def pinned_browsers(res, facts, linked_packages):
    """Every version pinned by lock files needs its browsers.json readable here -> the in-project packages to count; otherwise None."""
    extra, unknown = [], []
    for kind, version, project, where in facts.pw_pins:
        try:
            local = [pw_package(p) for p in _local_packages(kind, project)]
        except (OSError, ValueError) as e:
            res["failed"].append("the playwright package next to %s is unreadable (%s), keeping all browsers" % (where, e))
            return None
        extra += local
        have = [p["npm"] for p in linked_packages + local] if kind == "npm" else \
            [v for p in linked_packages + local for v in p["pip"]]
        if version not in have:
            unknown.append("%s pins %s" % (where, version))
    if unknown:
        res["skipped"].append("can't tell which browsers %s needs (no browsers.json for that version here), keeping all" % ";".join(unknown[:3]))
        return None
    return extra


def pw_dirs(home):
    """{browser cache root (real dir): [version dir names]}."""
    out = {}
    for rel in PW_ROOTS:
        root = os.path.join(os.path.realpath(home), rel)
        if os.path.isdir(root) and os.path.realpath(os.path.join(home, rel)) == root:
            names = [n for n in sorted(os.listdir(root)) if PW_DIR_RE.match(n)
                     and os.path.isdir(os.path.join(root, n)) and not os.path.islink(os.path.join(root, n))]
            if names:
                out[root] = names
    return out


def _browser_paths(home):
    """Browser version dirs present now; can't list -> None."""
    try:
        return {os.path.join(r, n) for r, ns in pw_dirs(home).items() for n in ns}
    except OSError:
        return None


def _lock_stale(path):
    try:
        return time.time() - os.lstat(path).st_mtime > LOCK_STALE_S
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def installer_lock(root):
    """Take the same directory lock as the Playwright installer (proper-lockfile's `<cache root>/__dirlock`); can't (already locked / root swapped)
    -> False. ⛔ Never steal it (the installer reclaims dead locks); heartbeat while held, delete only our own. All via the root's fd."""
    name, fd, mine = "__dirlock", None, None
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        if os.path.realpath(root) == root:                   #only create things inside if no symlink on the way
            os.mkdir(name, dir_fd=fd)
            mine = os.stat(name, dir_fd=fd, follow_symlinks=False).st_ino
    except OSError:
        pass
    stop = threading.Event()

    def ours():
        try:
            return os.stat(name, dir_fd=fd, follow_symlinks=False).st_ino == mine
        except OSError:
            return False

    def beat():
        while ours():
            later = time.time() + LOCK_HOLD_S
            try:
                os.utime(name, (later, later), dir_fd=fd)
            except OSError:
                return
            if stop.wait(LOCK_BEAT_S):
                return
    thread = None
    try:
        if mine is not None:
            later = time.time() + LOCK_HOLD_S
            os.utime(name, (later, later), dir_fd=fd)
            thread = threading.Thread(target=beat, daemon=True)
            thread.start()
        yield mine is not None
    finally:
        stop.set()
        if thread:
            thread.join()
        if mine is not None and ours():
            try:
                os.rmdir(name, dir_fd=fd)
            except OSError:
                pass
        if fd is not None:
            os.close(fd)


def plan_playwright(home, conf, facts, now):
    """Per browser name: keep revisions wanted by live packages (.links + next to version pins), newer ones, the previous one, ones in use; delete the rest."""
    res = _new_result()
    for rel in PW_ROOTS:
        safe_root(res, home, rel)                       #note ones that point elsewhere through a symlink
    roots = pw_dirs(home)
    if not roots or _busy(res, "playwright-browsers", facts):
        return res
    for lock in (os.path.join(r, "__dirlock") for r in roots):
        if lock == conf.get("own_lock") or not os.path.lexists(lock):       #own_lock = the one we hold while rechecking before delete
            continue
        if _lock_stale(lock):
            res["failed"].append("%s is a leftover dead lock: cleaning resumes after running playwright install once (or deleting it after confirming nothing is installing)" % lock)
        else:
            res["skipped"].append("Playwright is installing browsers (__dirlock present), group untouched this time")
        return res
    if facts.pw_blind:
        res["failed"].append("%s, can't tell which playwright versions are still pinned" % facts.pw_blind)
        return res
    if facts.pw_unseen:
        res["skipped"].append("system privacy permissions block %s, pins inside invisible, can't tell, keeping all" % ",".join(facts.pw_unseen[:3]))
        return res
    packages = []
    for root in roots:
        found = pw_links(res, root)
        if found is None:
            return res
        packages += found
    extra = pinned_browsers(res, facts, packages)
    if extra is None:
        return res
    wanted = {}                                          #browser name -> {revision: package wanting it}
    for p in packages + extra:
        for family, revs in p["revs"].items():
            for rev in revs:
                wanted.setdefault(family, {}).setdefault(rev, p["path"])
    for root, names in roots.items():
        families = {}
        for name in names:
            family, rev = PW_DIR_RE.match(name).groups()
            families.setdefault(PW_SPECIAL_RE.sub("", family), []).append(
                (name, (int(rev),), os.path.join(root, name), None))
        for family, entries in families.items():
            want = wanted.get(family)
            if not want:
                for entry in entries:
                    _keep(res, entry[0], "no live package declares which revision it wants, can't tell")
                continue
            # in use = highest installed revision a package wants (per-platform overrides: an uninstalled generic number can't be the base); none installed -> highest wanted
            top = max((ver for _, ver, _, _ in entries if ver[0] in want), default=(max(want),))
            judge_versions(res, root, entries, top, facts, conf, now,
                           lambda name, body, want=want: _wanted_why(want, name), "",
                           ready=lambda body: os.path.isfile(os.path.join(body, "INSTALLATION_COMPLETE")))
    return res


def _wanted_why(want, name):
    rev = int(PW_DIR_RE.match(name).group(2))
    return "%s needs it" % want[rev] if rev in want else ""


PLANNERS = {"claude-versions": plan_claude, "codex-releases": plan_codex, "node-versions": plan_node,
            "node-gyp": plan_gyp, "npm-cache": plan_npm, "npx-cache": plan_npx, "yarn-cache": plan_yarn,
            "pkg-caches": plan_pkg, "playwright-browsers": plan_playwright}


def plan(home, conf, facts, now, run=run_cmd):
    out = {}
    for g in GROUPS:
        if g not in conf["groups"]:
            continue
        try:
            if facts.blind:
                out[g] = _new_result()
            elif g == "node-gyp":
                going = frozenset(i["name"] for i in out.get("node-versions", {}).get("items", []))
                out[g] = plan_gyp(home, conf, facts, now, going, run)
            else:
                out[g] = PLANNERS[g](home, conf, facts, now)
        except OSError as e:                     #group unreadable = can't tell, delete nothing
            out[g] = _new_result()
            out[g]["failed"].append("cannot read: %s" % e)
    return out


# ---------------------------------------------------------------- delete and read back

def within(item):
    """Out-of-bounds check: path is inside a registered root, isn't a symlink, realpath stays in the root."""
    path, root = item["path"], item["root"]
    return (os.path.realpath(root) == root and path != root and os.path.normpath(path) == path
            and inside(path, root) and not os.path.islink(path) and inside(os.path.realpath(path), root))


def recheck(item, group, home, facts):
    """Look at the live state once more before deleting this item; empty = still delete."""
    why = in_use(facts, item["path"], *([item["link"]] if item["link"] else []))
    if why:
        return why
    if installing(group, facts):
        return "a process is installing packages"
    if group == "node-gyp" and os.path.isdir(os.path.join(home, ".nvm/versions/node", "v" + item["name"].lstrip("v"))):
        return "this node version is still installed"
    try:
        if identity(item["path"]) != item["ident"]:
            return "replaced / modified since listing (inode or ctime mismatch)"
        _, newest, changed = measure(item["path"])
    except OSError as e:
        return "unreadable: %s" % e
    return "modified since listing" if newest > item["newest"] or changed > item["changed"] else ""


def mount_points():
    """All mount points on Linux; systems without the table (mac) -> empty; table present but unreadable -> raise (can't tell = no delete)."""
    try:
        with open(MOUNTINFO, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return frozenset()
    points = set()
    for line in data.split(b"\n"):
        cols = line.split(b" ")
        if len(cols) > 4:                   #column 5; spaces etc. are octal like \040
            raw = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), cols[4])
            points.add(os.fsdecode(raw))
    return frozenset(points)


def mounted(top):
    """A mount point at or inside top (a name in the cwd; deleting would go into the mounted source); none -> empty."""
    real = os.path.join(os.getcwd(), top)
    for point in sorted(mount_points()):
        if inside(point, real):
            return point
    if os.path.ismount(top):
        return top
    for dp, dns, _ in os.walk(top, followlinks=False, onerror=_raise):
        for d in dns:
            if os.path.ismount(os.path.join(dp, d)):
                return os.path.join(dp, d)
    return ""


def _same(st, ident):
    return (st.st_dev, st.st_ino) == ident[:2]


def _empty(fd, back):
    """Empty the dir fd points at (by inode, so a same-name swap can't reach something else), then return to back."""
    os.fchdir(fd)
    try:
        for n in os.listdir("."):
            for attempt in range(100):
                try:
                    if stat.S_ISDIR(os.lstat(n).st_mode):
                        shutil.rmtree(n)
                    else:
                        os.unlink(n)
                except FileNotFoundError:          #something inside was deleted by someone first: carry on
                    if os.path.lexists(n) and attempt < 99:
                        continue
                break
    finally:
        os.fchdir(back)


def _spare(prefix):
    """An unused temp name in the same dir (without the original name: fits even when that is near the length limit)."""
    return "%s%d-%s" % (prefix, os.getpid(), os.urandom(4).hex())


def _claim(name, gone, ident):
    """Rename to claim it first, then verify. Verified -> empty; what moved isn't the listed one -> put it back (overwriting nothing), return why."""
    os.rename(name, gone)
    st = os.lstat(gone)
    if _same(st, ident):
        return ""
    try:
        if not stat.S_ISDIR(st.st_mode):
            os.link(gone, name, follow_symlinks=False)  #errors if the original name exists again, never overwrites
            os.unlink(gone)
        elif os.path.lexists(name):
            raise OSError(errno.EEXIST, "the original name exists again")
        else:
            os.rename(gone, name)                       #a directory rename can't overwrite files or non-empty dirs
    except OSError as e:
        return "replaced since listing, could not restore the original name (%s), kept as %s" % (e.strerror, gone)
    return "replaced since listing, not deleted"


def remove(item):
    """Delete one item; returns the problem (empty = deleted and confirmed by readback). Pin the cwd to the parent (by inode), verify it is still in the root and the listed one,
    delete by file name: a path component swapped for a symlink afterwards can't delete outside the root, a same-name dir swapped in isn't emptied."""
    path, link = item["path"], item["link"]
    if not within(item):
        return "%s is outside the root, not deleted" % path
    if link and not (os.path.islink(link) and os.path.dirname(link) == item["root"]
                     and inside(os.path.realpath(link), path)):
        return "%s is not a version symlink under this root, not deleted" % link
    # the version symlink is in the root, the body in bundles/ under it: find it via ../ from the pinned body parent, not by absolute path
    near = os.path.join(os.path.relpath(item["root"], os.path.dirname(path)), os.path.basename(link)) if link else ""
    parent, name = os.path.split(path)
    back = os.open(".", os.O_RDONLY)
    here = fd = None
    try:
        os.chdir(parent)
        #getcwd != parent: a path component was swapped for a symlink (even one pointing elsewhere inside the root)
        if os.getcwd() != parent or not inside(parent, item["root"]) or os.path.islink(name):
            return "%s is outside the root, not deleted" % path
        here = os.open(".", os.O_RDONLY)
        st = os.lstat(name)                      #identity and type from the same read
        if _ident(st) != item["ident"]:
            return "%s was replaced since listing, not deleted" % path
        gone = name
        if stat.S_ISDIR(st.st_mode):
            mount = mounted(name)
            if mount:
                return "%s contains mount point %s, not deleted" % (path, mount)
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if _ident(os.fstat(fd)) != item["ident"]:    #things added while checking mounts count too
                return "%s was replaced since listing, not deleted" % path
            if measure(name)[2] > item["changed"]:       #changes in subdirectories only show when measuring the whole tree
                return "%s changed inside since listing, not deleted" % path
            if item["name"] == "_cacache":       #rename first: an npm starting meanwhile creates a fresh one instead of reading a half-deleted one
                gone = _spare(".swclean-")        #use the leftover name only once verified, so someone else's that can't be restored isn't deleted as leftover next run
                why = _claim(name, gone, item["ident"])
                if why:
                    return "%s %s" % (path, why)
                gone, claimed = _spare("_cacache.swclean-"), gone
                os.rename(claimed, gone)
            if not _same(os.lstat(gone), item["ident"]):     #moved / swapped: don't clear
                return "%s was replaced since listing, not deleted" % path
            _empty(fd, here)
            if not _same(os.lstat(gone), item["ident"]):
                return "%s was swapped during deletion: the original was emptied, the new one untouched" % path
            os.rmdir(gone)
        else:
            gone = _spare(".swclean-")
            why = _claim(name, gone, item["ident"])
            if why:
                return "%s %s" % (path, why)
            os.unlink(gone)
        if os.path.lexists(gone):
            return "readback after delete: %s still exists" % path
        if near:
            if not os.path.islink(near):
                return "%s is gone / not a symlink, left alone" % link
            os.unlink(near)
            if os.path.lexists(near):
                return "readback after delete: %s still exists" % link
    except OSError as e:
        return "error deleting %s: %s" % (path, e)
    finally:
        os.fchdir(back)
        for d in (fd, here, back):
            if d is not None:
                os.close(d)
    return ""


def readback(home, run):
    """{tool: version output / None}: run once through the ~/.local/bin symlink."""
    bindir = os.path.join(home, ".local/bin")
    env = dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))
    out = {}
    for tool, flag in READBACK:
        exe = os.path.join(bindir, tool)
        if not os.path.lexists(exe):
            continue
        rc, text, _ = run([exe, flag], timeout=60, env=env)
        out[tool] = text.strip().splitlines()[0] if rc == 0 and text.strip() else None
    return out


def _summary(groups):
    out = {}
    for g, res in groups.items():
        items = res["items"]
        out[g] = {"count": len(items), "bytes": sum(i["bytes"] for i in items),
                  "names": [i["name"] for i in items[:NAMES_SHOWN]],
                  "kept": res["kept"], "skipped": res["skipped"], "failed": res["failed"]}
    return out


def still_wanted(home, group, res, conf, run, now):
    """Before deleting versioned items: re-judge the whole group on the current state (including just-changed .nvmrc / alias / config / current), keep only still-deletable ones."""
    fresh = collect(home, run)
    again = plan(home, dict(conf, groups=[group]), fresh, now, run)[group]
    paths = {i["path"] for i in again["items"]}
    why_failed = again["failed"] + (["recheck before delete: " + fresh.blind] if fresh.blind else [])
    res["failed"] += [f for f in why_failed if f not in res["failed"]]
    for item in res["items"]:
        if item["path"] not in paths:
            why = next((k["why"] for k in again["kept"] if k["name"] == item["name"]), "no longer clearly deletable")
            _keep(res, item["name"], "recheck before delete: " + why)
    return [i for i in res["items"] if i["path"] in paths]


def delete_all(home, conf, groups, out, run, now, gone):
    """gone = collects the paths actually deleted this run."""
    errors, facts, seen_at, locks = [], None, 0.0, Locks(home)
    for g, res in groups.items():
        deleted, freed = 0, 0
        for item in res["items"]:
            browsers = g == "playwright-browsers"       #browsers: the group re-judging and deleting both happen under the installer lock
            guard = installer_lock(item["root"]) if browsers else contextlib.nullcontext(True)
            with guard as held:
                if not held:
                    _keep(res, item["name"], "recheck before delete: cannot take the Playwright installer lock (__dirlock)")
                    continue
                mine = dict(conf, own_lock=os.path.join(item["root"], "__dirlock")) if browsers else conf
                if g in VERSION_GROUPS and not still_wanted(home, g, dict(res, items=[item]), mine, run, now):
                    continue
                if facts is None or g in VERSION_GROUPS or time.time() - seen_at > REFRESH_S:
                    facts, seen_at = live(home, run), time.time()
                if facts.blind:                      #lost sight of the live state mid-delete: stop and report, the group can't count as done
                    errors.append("%s: recheck before delete: %s, stopping this group" % (g, facts.blind))
                    break
                why = recheck(item, g, home, facts)
                if g == "yarn-cache" and not why:    #branch switched / lock file changed since the inventory
                    current = locks.fresh()
                    if current.locks_blind:
                        errors.append("%s: recheck before delete: %s, stopping this group" % (g, current.locks_blind))
                        break
                    sha = ENTRY_SHA_RE.search(item["name"])
                    if sha and sha.group(1) in current.locked:
                        why = "still needed by a local project's yarn.lock"
                if why:                              #things changed since listing: keep, not an error
                    _keep(res, item["name"], "recheck before delete: " + why)
                    continue
                bad = remove(item)
            if bad:
                errors.append("%s:%s" % (g, bad))
            else:
                gone.add(item["path"])
                deleted, freed = deleted + 1, freed + item["bytes"]
        out["groups"][g].update(deleted=deleted, freed=freed)
    return errors


def operate(home, op, conf, run=run_cmd, now=None):
    now = time.time() if now is None else now
    _PROBED.clear()
    facts = collect(home, run)
    groups = plan(home, conf, facts, now, run)
    out = {"op": op, "groups": _summary(groups), "blind": facts.blind}
    if op != "apply":
        return out
    before = readback(home, run)
    free0 = shutil.disk_usage(home).free
    browsers = _browser_paths(home) if "playwright-browsers" in conf["groups"] else None
    unlisted = []
    if browsers is None and groups.get("playwright-browsers", {}).get("items"):
        groups["playwright-browsers"]["items"] = []          #can't list before deleting = can't read back after, leave it
        unlisted = ["playwright-browsers: cannot list browser dirs before deleting, group not deleted"]
    gone = set()
    errors = unlisted + delete_all(home, conf, groups, out, run, now, gone)
    if browsers:                                     #readback: not one browser we didn't delete may be missing
        left = _browser_paths(home)
        if left is None:
            errors.append("readback: cannot list browser dirs, can't confirm the kept ones are there")
        else:
            errors += ["readback: browser %s is gone" % p for p in sorted(browsers - gone - left)]
            out["browsers"] = sorted(os.path.basename(p) for p in left)
    after = readback(home, run)
    for tool, was in before.items():
        if was is not None and after.get(tool) != was:
            errors.append("readback: %s was %s before cleaning, %s after" % (tool, was, after.get(tool)))
    for link, hops in facts.links.items():
        if os.path.islink(link) and not os.path.exists(link):
            errors.append("readback: symlink %s is broken (pointed at %s)" % (link, hops[-1]))
    out.update(errors=errors[:20], readback=after, freed=sum(x["freed"] for x in out["groups"].values()),
               disk_free_before=free0, disk_free_after=shutil.disk_usage(home).free)
    return out


def check_payload(p):
    """Input whitelist: only op / group names / three numbers with lower bounds."""
    if not isinstance(p, dict) or p.get("op") not in ("plan", "apply"):
        raise ValueError("op must be plan / apply")
    groups = p.get("groups")
    if not isinstance(groups, list) or not groups or any(g not in GROUPS for g in groups):
        raise ValueError("groups must be some of %s" % (GROUPS,))
    conf = {"groups": groups}
    for key, low in (("min_age_days", 1), ("cache_days", 7), ("npm_min_bytes", 10 ** 8)):
        v = p.get(key)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < low:
            raise ValueError("%s must be a number no less than %s" % (key, low))
        conf[key] = v
    return p["op"], conf


def main(argv):
    try:
        op, conf = check_payload(json.loads(base64.b64decode(argv[1])))
        out = operate(os.path.expanduser("~"), op, conf)
    except Exception as e:                      #print a {"error": …} line on failure too
        out = {"error": "%s: %s" % (type(e).__name__, e)}
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
