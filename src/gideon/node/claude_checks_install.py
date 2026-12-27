# -*- coding: utf-8 -*-
"""Install / verify the global Claude checks, runs on the **target machine**'s own /usr/bin/python3 (friday / rusty / server / mac).

Reads: `~/.local/share/gideon/claude-checks/`, `~/.claude*/settings.json`, broken.log.
Does: `status` only looks (version, integrity, whether both settings files hook it / disable all hooks; an intact copy runs the violation samples via the commands that should be hooked);
`apply` writes the new version → switches `current` only after it passes its self-test → backs up, then one atomic settings write (replace the dev-harness entry, add missing ones)
→ reads back with the written commands, restores if that fails. ⛔ Touches no unregistered hooks or other settings; ⛔ samples are only fed to the check scripts, never executed.
"""
from __future__ import annotations

import base64
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

GIDEON_BUNDLE = {}  # gideon:bundle   the controller swaps in {relative path: base64} over stdin
KEEP_RELEASES = 3
SAMPLE_TIMEOUT = 15                    # the hook timeout given in settings is 10s
ALARM_MARK = "Gideon global check"


def home():
    return os.path.expanduser("~")


def version_of(files):
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(rel.encode() + b"\0" + hashlib.sha256(files[rel]).digest())
    return h.hexdigest()[:12]


def read_release(path):
    """release directory -> {relative path: bytes}; `__pycache__` excluded."""
    out = {}
    for base, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for n in names:
            p = os.path.join(base, n)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, path)] = fh.read()
    return out


def load_registry(release):
    spec = importlib.util.spec_from_file_location("gd_checks_registry", os.path.join(release, "registry.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(mod)
    return mod


def load_shipped(files):
    """The registry shipped with the request (used when the installed one is gone / altered, ⛔ never import altered code)."""
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "registry.py"), "wb") as fh:
            fh.write(files["registry.py"])
        return load_registry(tmp)


def purge_caches(release):
    """Bytecode caches are not hashed: delete them before checking, so what runs is compiled from the verified source."""
    for base, dirs, _names in os.walk(release):
        for d in [d for d in dirs if d == "__pycache__"]:
            shutil.rmtree(os.path.join(base, d), ignore_errors=True)
            dirs.remove(d)


def intact(release):
    """Directory name (`<content hash>` or `<content hash>-<n>`) matches the content."""
    return version_of(read_release(release)) == os.path.basename(release).split("-")[0]


# ---------------------------------------------------------------- settings

def _matcher(value):
    return "*" if value in (None, "", "*") else value


def is_legacy(command, legacy):
    c = (command or "").strip()
    return c == legacy or (" " not in c and os.path.basename(c) in (legacy, legacy + ".py"))


def is_ours(reg, command, name):
    return reg.MARK in (command or "") and ('"$r" %s;' % name) in command


def merge(reg, settings, host):
    """-> new settings (pure function): each check has exactly one of ours in each of its (event, matcher) slots; the dev-harness entry in the same slot is replaced in place."""
    out = copy.deepcopy(settings)
    hooks = out.setdefault("hooks", {})
    for item in reg.checks_for(host):
        desired = {"type": "command", "command": reg.command_for(item)}
        if item["timeout"] is not None:
            desired["timeout"] = item["timeout"]
        for event, matcher in item["slots"]:
            blocks = hooks.setdefault(event, [])
            same = [b for b in blocks if _matcher(b.get("matcher")) == _matcher(matcher)]
            placed = False
            for block in same:
                kept = []
                for h in block.get("hooks") or []:
                    cmd = h.get("command")
                    if is_ours(reg, cmd, item["name"]) or is_legacy(cmd, item["legacy"]):
                        if not placed:
                            kept.append(dict(desired))
                            placed = True
                        continue
                    kept.append(h)
                block["hooks"] = kept
            if not placed:
                if same:
                    same[0].setdefault("hooks", []).append(dict(desired))
                else:
                    blocks.append({"matcher": matcher, "hooks": [dict(desired)]})
        for event in list(hooks):
            hooks[event] = [b for b in hooks[event] if b.get("hooks")]
    return out


def inspect(reg, settings, host):
    """-> (missing ["name@event:matcher"], names of dev-harness legacy entries still hooked)."""
    missing, legacy = [], set()
    # type not command, or async (Claude does not wait for its block result) = not hooked
    entries = [(ev, _matcher(b.get("matcher")), h.get("command") if h.get("type") == "command"
                and not h.get("async") and not h.get("asyncRewake") else None)
               for ev, blocks in (settings.get("hooks") or {}).items() for b in blocks for h in b.get("hooks") or []]
    for item in reg.checks_for(host):
        want = reg.command_for(item)
        for event, matcher in item["slots"]:
            if not any(e == event and m == _matcher(matcher) and c == want for e, m, c in entries):
                missing.append("%s@%s:%s" % (item["name"], event, matcher))
        if any(is_legacy(c, item["legacy"]) for _, _, c in entries):
            legacy.add(item["legacy"])
    return missing, sorted(legacy)


def settings_paths(reg):
    return [os.path.join(home(), d, "settings.json") for d in reg.CONFIG_DIRS if os.path.isdir(os.path.join(home(), d))]


def read_bytes(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def parse_settings(path, raw):
    data = {} if raw is None else json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("%s is not a JSON object" % path)
    return data


class Changed(Exception):
    """Found right before writing that someone else just changed the file."""


def write_atomic(path, data, expect):
    """Swap in `data` only if the content is still `expect` (None = the file does not exist yet)."""
    real = os.path.realpath(path)
    fd, tmp = tempfile.mkstemp(prefix=".settings-", dir=os.path.dirname(real))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if os.path.exists(real):
            shutil.copymode(real, tmp)
        if read_bytes(real) != expect:
            raise Changed("%s is being changed by another program" % path)
        os.replace(tmp, real)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ---------------------------------------------------------------- violation samples

def selftest(reg, host, release):
    """Each check actually runs via its settings command: violation samples must be blocked, allow samples must pass without reporting broken. -> list of failures.

    ⛔ Uses a temp home (with `current` pointing at the copy under test): records from broken samples must not mix into the real sessions' broken.log.
    """
    failed = []
    with tempfile.TemporaryDirectory() as tmp:
        transcript, empty = os.path.join(tmp, "sub.jsonl"), os.path.join(tmp, "empty.jsonl")
        with open(transcript, "w") as fh:
            fh.write("gdcheck01\n")
        open(empty, "w").close()
        fake = os.path.join(tmp, "home")
        root = os.path.join(fake, reg.ROOT_REL)
        os.makedirs(root)
        os.symlink(release, os.path.join(root, "current"))
        for item in reg.checks_for(host):
            argv = ["/bin/sh", "-c", reg.command_for(item)]
            for kind in ("bad", "ok"):
                for payload, env in item[kind]:
                    body = json.dumps(payload).replace("@TRANSCRIPT", transcript).replace("@EMPTY", empty)
                    # clean environment: bypass variables in the controller process must not let samples through
                    full = dict({"HOME": fake, "PATH": os.environ.get("PATH") or "/usr/bin:/bin",
                                 "PYTHONDONTWRITEBYTECODE": "1"}, **env)
                    try:
                        r = subprocess.run(argv, input=body, capture_output=True, text=True, env=full,
                                           timeout=SAMPLE_TIMEOUT)
                    except (OSError, subprocess.SubprocessError) as e:
                        failed.append("%s:%s sample did not run %s" % (item["name"], kind, type(e).__name__))
                        continue
                    blocked = r.returncode == 2 or '"decision": "block"' in r.stdout
                    broken = ALARM_MARK in r.stdout
                    if broken or blocked != (kind == "bad") or r.returncode not in (0, 2):
                        failed.append("%s:%s sample %s (rc=%d %s)" % (
                            item["name"], "violation" if kind == "bad" else "allow",
                            "reported the check broken" if broken else "not blocked" if kind == "bad" else "wrongly blocked",
                            r.returncode, (r.stderr or "").strip()[-160:]))
    return sorted(set(failed))


def broken_since(reg, since):
    """-> the latest line per kind (check, reason) since `since`; merged by kind, ⛔ not truncated by count (would drop older kinds)."""
    out = {}
    try:
        with open(os.path.join(home(), reg.STATE_REL, "broken.log"), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                head = line.split(" ", 1)[0]
                if head.isdigit() and int(head) >= since:
                    out[line[len(head):].strip()[:200]] = line.strip()[:200]
    except FileNotFoundError:
        pass
    return list(out.values())


# ---------------------------------------------------------------- install / verify

def status(files, host, since=0):
    want = version_of(files)
    root = os.path.join(home(), ".local/share/gideon/claude-checks")
    current = os.path.join(root, "current")
    out = {"host": host, "want": want, "version": "", "intact": False, "dirs": {}, "failed": [], "broken": []}
    started = int(time.time())
    try:
        reg = load_shipped(files)
        release = os.path.realpath(current) if os.path.isdir(current) else ""
        if release:
            purge_caches(release)
            out["version"] = os.path.basename(release).split("-")[0]
            out["intact"] = intact(release)
            if out["intact"]:                  # the installed copy may be the previous version: check it by its own registry, so an upgrade is not a gap
                reg = load_registry(release)
        out["broken"] = broken_since(reg, since)
        out["at"] = started                    # local clock; given only on a successful read, the next round continues from here
        for path in settings_paths(reg):
            settings = parse_settings(path, read_bytes(path))
            missing, legacy = inspect(reg, settings, host)
            out["dirs"][os.path.basename(os.path.dirname(path))] = {
                "missing": missing, "legacy": legacy, "disabled": settings.get("disableAllHooks") is True}
        if out["intact"]:                      # ⛔ an altered copy is not executed
            out["failed"] = selftest(reg, host, release)
    except Exception as e:  # being unreadable is itself a finding
        out["failed"] = ["cannot check: %s: %s" % (type(e).__name__, str(e)[:160])]
    return out


def place_release(root, files):
    """-> a release directory matching `files`. ⛔ Never touch existing directories (live hooks point at them): write another beside a broken one."""
    version = version_of(files)
    releases = os.path.join(root, "releases")
    os.makedirs(releases, exist_ok=True)
    n = 0
    while True:
        final = os.path.join(releases, version if not n else "%s-%d" % (version, n))
        if not os.path.lexists(final):
            break
        if os.path.isdir(final) and intact(final):
            return final
        n += 1
    tmp = tempfile.mkdtemp(prefix=".new-", dir=releases)
    for rel, data in files.items():
        p = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(data)
        os.chmod(p, 0o755 if rel.startswith("bin" + os.sep) else 0o644)
    os.chmod(tmp, 0o755)
    os.rename(tmp, final)
    return final


def point(root, target):
    tmp = os.path.join(root, ".current-%d" % os.getpid())
    os.symlink(target, tmp)
    os.replace(tmp, os.path.join(root, "current"))


def rewrite(reg, path, host, stamp, out):
    """One settings file: read and compute fresh, back up, swap only if unchanged. -> (old, new) content or None (no change needed)."""
    for attempt in (1, 2):
        old = read_bytes(path)                             # settings someone just changed must not be overwritten
        settings = parse_settings(path, old)
        new = merge(reg, settings, host)
        if new == settings:
            return None
        data = (json.dumps(new, ensure_ascii=False, indent=2) + "\n").encode()
        if old is not None:
            backup = "%s.bak-gideon-checks-%s" % (path, stamp)
            shutil.copy2(os.path.realpath(path), backup)
            out["backups"].append(backup)
        try:
            write_atomic(path, data, old)
            return old, data
        except Changed:
            if attempt == 2:
                raise
    return None


def rollback(reg, root, previous, done):
    """-> notes on what could not be restored. Restores only what is still ours; later changes by others are not overwritten."""
    left = []
    for path, old, data in done:
        try:
            if read_bytes(path) != data:
                left.append("%s was changed again after install, not restored (see the backup)" % path)
            elif old is None:
                os.unlink(os.path.realpath(path))           # if it was a dangling symlink, the symlink itself stays
            else:
                write_atomic(path, old, data)
        except (OSError, Changed) as e:
            left.append("%s not restored: %s" % (path, e))
    if previous:
        point(root, previous)
    elif not any(reg.MARK.encode() in (read_bytes(p) or b"") for p in settings_paths(reg)):
        try:
            os.unlink(os.path.join(root, "current"))       # no settings point at it, back to not installed
        except FileNotFoundError:
            pass
    return left


def apply(files, host, now):
    root = os.path.join(home(), ".local/share/gideon/claude-checks")
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, ".lock"), "w") as lock:       # a run still going after a disconnect must not overlap the next install
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"host": host, "changed": False, "backups": [], "error_detail": [], "result": "another install is still running"}
        return _apply(root, files, host, now)


def _apply(root, files, host, now):
    out = {"host": host, "changed": False, "backups": [], "error_detail": []}
    release = place_release(root, files)
    reg = load_registry(release)
    bad = selftest(reg, host, release)
    if bad:
        out["error_detail"] = bad
        out["result"] = "new version failed its self-test, nothing was switched"
        return out
    paths = settings_paths(reg)
    if not paths:
        out["result"] = "no .claude / .claude_all directory, nowhere to hook"
        return out
    for path in paths:                                     # all must parse before touching anything
        parse_settings(path, read_bytes(path))
    current = os.path.join(root, "current")
    previous = os.path.realpath(current) if os.path.isdir(current) else ""
    stamp = time.strftime("%Y%m%d%H%M%S", time.localtime(now))
    done = []
    try:
        if previous != os.path.realpath(release):
            point(root, release)
            out["changed"] = True
        for path in paths:
            changed = rewrite(reg, path, host, stamp, out)
            if changed:
                done.append((path,) + changed)
                out["changed"] = True
        after = status(files, host, since=int(now))
        problems = after["failed"] + [m for d in after["dirs"].values() for m in d["missing"]]
        if after["version"] != after["want"] or not after["intact"]:
            problems.append("current is not the copy just installed")
        if len(after["dirs"]) != len(paths):
            problems.append("not all settings were read")
        result = "read-back failed, restored"
    except Exception as e:  # any error mid-install must roll back
        problems = ["%s: %s" % (type(e).__name__, str(e)[:200])]
        result = "error mid-install, restored"
    if problems:
        left = rollback(reg, root, previous, done)
        out.update(result=result, error_detail=problems + left, changed=bool(left))
        return out
    prune(root)
    out["result"] = "ok"
    return out


def prune(root):
    releases = os.path.join(root, "releases")
    keep = os.path.realpath(os.path.join(root, "current"))
    dirs = sorted((os.path.join(releases, d) for d in os.listdir(releases)), key=os.path.getmtime, reverse=True)
    for d in [d for d in dirs if os.path.realpath(d) != keep][KEEP_RELEASES - 1:]:
        shutil.rmtree(d, ignore_errors=True)


def main(argv):
    req = json.loads(base64.b64decode(argv[0]))
    op, host = req.get("op"), req.get("host")
    if op not in ("status", "apply") or not isinstance(host, str) or not host.isalnum():
        raise ValueError("bad arguments")
    files = {rel: base64.b64decode(data) for rel, data in GIDEON_BUNDLE.items()}
    if not files or any(os.path.isabs(r) or ".." in r.split(os.sep) for r in files):
        raise ValueError("no check files supplied, or a path escapes the directory")
    if op == "apply":
        return apply(files, host, float(req.get("now") or time.time()))
    return status(files, host, int(req.get("since") or 0))


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1:]), ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"error": "%s: %s" % (type(e).__name__, str(e)[:300])}, ensure_ascii=False))
        sys.exit(1)
