# -*- coding: utf-8 -*-
"""Runs on rusty (macOS, Homebrew): the brew side of hosts.pkg_upgrade. Severity and whether a human is needed are
decided on server in `connectors/hostupgrade.py`; this script does three things and prints one JSON line at the end:

- op=plan (`brew update` refreshes metadata only; errors it detects itself come back as plan_error = installed packages
  confirmed untouched, any other error makes the connector record unknown): installed version -> is another brew
  running -> installed inventory -> `brew update` (with HOMEBREW_DISABLE_LOAD_FORMULA: update-report skips rename /
  tap-move migrations and the pkgconf reinstall) -> re-read the inventory, changed = update_changed (connector records
  unknown, to a human) -> `brew outdated --json=v2` (formula / cask tables kept apart; target + outdated dependencies
  from `brew deps` that would be upgraded along) -> do the formulae to be touched have bottles (`brew --cache
  --formula`; none = source build, listed in source) -> in-use checks (payload's busy groups from config/swscan.toml
  `[[brew.busy]]`, pgrep only).
- op=apply: re-read outdated + deps; only if the packages and versions to be touched still exactly match the plan
  (`expect`), no source build, in-use checks still idle, and no other brew running right before start, run
  `brew upgrade --formula|--cask <pkg>` (HOMEBREW_NO_AUTO_UPDATE / NO_INSTALL_CLEANUP); otherwise changed, nothing
  done. Output goes to a log file, started in a new session (brew finishes even if ssh drops; no SIGHUP / SIGPIPE).
  Wait `timeout` seconds; **no kill on timeout**: report still-running brew processes and hang signs (a
  `sandbox_operation.rb` among this brew's descendants alive >= HANG_SECS = the known macOS 27.0.1 hang; other brews'
  processes do not count).
- op=read: read back the installed version.

⛔ Never install packages that were not installed (dependencies newly added by a new formula are installed along by
brew: plan lists them in new_deps, apply re-checks), never uninstall / cleanup, never kill processes, never run payload
commands other than pgrep.
brew is not on PATH for non-interactive ssh, so use absolute paths. System python3 (rusty 3.9.6): stdlib only, Python 3.8 syntax.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time

BINS = ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")
ENV = {"HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK": "1", "HOMEBREW_NO_ENV_HINTS": "1", "HOMEBREW_NO_COLOR": "1",
       "HOMEBREW_NO_INSTALL_CLEANUP": "1"}     # do not upgrade dependents along; no auto cleanup (old versions kept for troubleshooting)
PKG_RE = re.compile(r"^[a-z0-9][a-z0-9@._+-]{0,63}$")
HANG_PROC = "sandbox_operation.rb"     # hang signature: this child process stays in ps
TAIL = 4000
MIN_T, MAX_T = 30, 540                 # bounds of the total apply budget in seconds (pre-checks deducted too; the whole call must end within the Bash tool's 10 min)
MIN_WAIT = 10                          # if less than this remains after pre-checks, do not act (brew could not finish; would only be unknown)
HANG_SECS = 300                        # sandboxed extraction alive this long = hung (normal is seconds; mere presence would flag slow extractions)
# brew update refreshes metadata only: update-report checks this switch and returns before rename migrations
# (migrate_formula_rename / cask renames), tap-move migrations (which unlink, cleanup, install --cask) and the pkgconf
# reinstall (verified against Homebrew 7.0.19 cmd/update-report.rb). Skipped rename migrations are done by Homebrew
# itself when that package is actually upgraded / installed (upgrade.rb / install.rb call Migrator).
UPDATE_ENV = {"HOMEBREW_DISABLE_LOAD_FORMULA": "1"}


def _env(extra=None):
    e = dict(os.environ)
    e.update(ENV)
    e.update(extra or {})
    return e


def sh(argv, timeout=120, extra=None):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=_env(extra),
                           stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout
    except OSError as e:
        return 127, "", str(e)


def find_brew(exists=os.path.exists):
    return next((b for b in BINS if exists(b)), "")


def real_keg(opt):
    """opt link -> the keg directory it really points to (realpath). Kernel cannot resolve a directory (dangling; or
    `missing/..`, which realpath would fold literally) -> OSError."""
    dest = os.path.realpath(opt)
    if not (os.path.isdir(opt) and os.path.isdir(dest)):
        raise OSError("opt link dangling or missing: %s" % opt)
    return dest


def dep_active(brew, name, versions, resolve=real_keg):
    """In-use keg version of a dependency to be upgraded along: counts only if `<prefix>/opt/<name>` really resolves to
    an existing `.../<name>/<version>` directory whose version is in versions (installed kegs). The Cellar location is
    not pinned (`/opt/homebrew/Cellar`, Intel `/usr/local/Cellar` or `/usr/local/Homebrew/Cellar`); `../Cellar/<old
    name>/1.5` left by a rename migration and dangling links are not trusted. Unreadable / mismatch -> "" (the
    connector falls back to "every installed keg must pass"; ⛔ do not guess the highest here)."""
    short = name.rsplit("/", 1)[-1]
    try:
        dest = resolve(os.path.join(os.path.dirname(os.path.dirname(brew)), "opt", short)).rstrip("/")
    except OSError:
        return ""
    v = os.path.basename(dest)
    return v if v in versions and os.path.basename(os.path.dirname(dest)) == short else ""


def installed(brew, pkg, run=sh, readlink=os.readlink):
    """-> {"kind": formula|cask, "versions": [...], "active": version in use}; not installed -> kind "".
    `brew list --versions` includes unlinked old / new kegs; the one in use is what `<prefix>/opt/<pkg>` points to
    (keg-only formulae have it too); opt link unreadable (cask / error) -> active = "", the caller falls back to the highest."""
    for kind in ("formula", "cask"):
        rc, out, _ = run([brew, "list", "--" + kind, "--versions", pkg], 60)
        parts = out.split() if rc == 0 else []
        if len(parts) >= 2 and parts[0] == pkg:
            active = ""
            if kind == "formula":
                try:
                    active = os.path.basename(readlink(os.path.join(os.path.dirname(os.path.dirname(brew)), "opt", pkg)))
                except OSError:
                    active = ""
            return {"kind": kind, "versions": parts[1:], "active": active if active in parts[1:] else ""}
    return {"kind": "", "versions": [], "active": ""}


def etime_secs(s):
    """ps etime ([[D-]HH:]MM:SS) -> seconds; unrecognized = 0."""
    try:
        d = 0
        if "-" in s:
            dd, s = s.split("-", 1)
            d = int(dd)
        parts = [int(x) for x in s.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        h, m, sec = parts[-3:]
        return ((d * 24 + h) * 60 + m) * 60 + sec
    except ValueError:
        return 0


def _first_json(text):
    try:
        return json.JSONDecoder().raw_decode(text.lstrip())[0]
    except ValueError:
        return None


PS = ["ps", "-axo", "pid=,ppid=,etime=,command="]


def _brew_lines(out):
    return [ln.strip()[:240] for ln in out.splitlines() if "Homebrew/brew.rb" in ln or HANG_PROC in ln][:20]


def _brew_running(run):
    """brew processes already running on rusty (swscan / another session / unfinished after a previous timeout): ruby running Homebrew/brew.rb."""
    rc, out, _ = run(PS, 30)
    if rc != 0:                                             # unreadable = cannot confirm no other brew, assume one (caller refuses)
        return ["(ps failed rc=%s, cannot confirm whether another brew is running)" % rc]
    return _brew_lines(out)


def tree_hang(out, root):
    """Does root's descendant tree (along ppid, including root) in ps output (pid ppid etime command) contain a hung
    sandboxed extraction? Only this brew counts: another brew's (swscan / another session) sandbox process does not,
    however long it lives -- otherwise a human would be led to kill an upgrade that is not hung.
    ⛔ Do not use process group / session: Homebrew's SystemCommand uses pgroup and the sandbox fork calls setsid, so
    the children are not in brew's group. Descendants re-parented to launchd after an intermediate exit are missed
    (not flagged as hung; the result is still unknown, just without the "kill and hand over" guidance)."""
    rows, kids = {}, {}
    for ln in out.splitlines():
        f = ln.split(None, 3)
        if len(f) < 4 or not (f[0].isdigit() and f[1].isdigit()):
            continue
        rows[int(f[0])] = (f[2], f[3])
        kids.setdefault(int(f[1]), []).append(int(f[0]))
    seen, todo = set(), [root]
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        todo.extend(kids.get(pid, []))
    return any(HANG_PROC in rows[pid][1] and etime_secs(rows[pid][0]) >= HANG_SECS for pid in seen if pid in rows)


def check_busy(groups, names, run):
    """Run the in-use check groups relevant to names (pgrep only) -> [{pkgs, why, cmd, rc, out}]."""
    res = []
    for g in groups or []:
        hit = sorted(set(names) & set(str(x) for x in g.get("pkgs") or []))
        if not hit:
            continue
        cmd = [str(x) for x in g.get("cmd") or []]
        if not cmd or cmd[0] != "pgrep":                    # input whitelist: in-use checks may only use pgrep
            res.append({"pkgs": hit, "why": str(g.get("why") or ""), "cmd": cmd, "rc": -1, "out": "not pgrep, not run"})
            continue
        rc, out, _ = run(cmd, 30)
        res.append({"pkgs": hit, "why": str(g.get("why") or ""), "cmd": cmd, "rc": rc, "out": out.strip()[:300]})
    return res


def busy_now(results):
    """Same rule as swscan_brew._busy: rc=1 / rc=0 with no output = confirmed idle; otherwise in use or unconfirmable.
    -> description of the first busy group, or ""."""
    for b in results:
        if b["rc"] == 1 or (b["rc"] == 0 and not b["out"]):
            continue
        return "%s: %s (rc=%s)" % (", ".join(b["pkgs"]), b["why"] or "in use", b["rc"])
    return ""


def _entry(e):
    return {"current_version": str(e.get("current_version") or ""),
            "installed_versions": [str(v) for v in e.get("installed_versions") or []], "pinned": bool(e.get("pinned"))}


def _table(entries):
    """One section of the outdated JSON (formulae or casks) -> {name: entry}. ⛔ Do not merge both into one table: a
    formula and cask with the same name (docker, gcloud, ...) would overwrite each other's candidate version."""
    return dict((str(e["name"]), _entry(e)) for e in entries or [] if isinstance(e, dict) and e.get("name"))


BOTTLE_T = 30                          # per brew command when checking bottles (measured 0.4-2.2 s); in apply also capped by the remaining budget


def _tab_forces_source(e):
    """The installed keg's install receipt makes `brew upgrade` build from source again: installed with options
    (upgrade keeps them), or not poured from a bottle (including --build-bottle builds). Not installed (new
    dependency) = empty installed."""
    return any(not isinstance(i, dict) or i.get("used_options") or i.get("poured_from_bottle") is not True
               for i in e.get("installed") or [])


def no_bottle(brew, names, run=sh, left=None):
    """Formulae that `brew upgrade` would install / upgrade from source -> (names, error string). Judged entirely from
    Homebrew's own output (verified on rusty):
    - `brew --cache --formula [--build-from-source] <names...>` prints one file to download per argument, in order.
      The default (pour) run gives `[<sha256>--]<name>--<version>.<tag>.bottle[.N].tar.gz`; with no applicable bottle
      both runs give the same source archive. A bottle requires both: the two lines differ and the default line has
      bottle shape (⛔ the file name alone is not enough: a tap's source URL can look like a bottle). The source run
      goes first: if a `brew update` in between drops the bottle, the later default line is the new source archive,
      so a stale bottle path cannot slip through.
    - `brew --cache` ignores installed kegs: the installer also decides by the tab (`_tab_forces_source`), read via
      `brew info --json=v2 --formula`.
    Line count / order mismatch or name mismatch -> all treated as source builds (block more, not less). A source build
    installs / upgrades build dependencies that `brew deps` omits by default. left: reading of apply's remaining budget
    (seconds); each command's timeout is deducted from it, and if insufficient it errors (nothing done)."""
    if not names:
        return [], ""
    no_upd = {"HOMEBREW_NO_AUTO_UPDATE": "1"}
    got = []
    for args in (["--cache", "--formula", "--build-from-source"], ["--cache", "--formula"], ["info", "--json=v2", "--formula"]):
        t = BOTTLE_T if left is None else min(BOTTLE_T, int(left()))
        if t < 5:
            return [], "not enough budget left to check bottles"
        rc, out, err = run([brew] + args + list(names), t, no_upd)
        if rc != 0:
            return [], "brew %s unreadable, cannot confirm whether it would build from source (rc=%s): %s" % (
                " ".join(args[:2]), rc, (err or out).strip()[-300:])
        got.append(out)
    build, pour = [[x.strip() for x in o.splitlines() if x.strip()] for o in got[:2]]
    info = _first_json(got[2])
    if not isinstance(info, dict) or not isinstance(info.get("formulae"), list):
        return [], "brew info --json=v2 unreadable, cannot confirm whether it would build from source"
    src = []
    for i, n in enumerate(names):
        short = n.rsplit("/", 1)[-1]
        pat = r"^(?:[0-9a-f]{64}--)?" + re.escape(short) + r"--[^/]+\.bottle(?:\.\d+)?\.tar\.gz$"
        tabs = [e for e in info["formulae"] if isinstance(e, dict) and (e.get("full_name") == n or e.get("name") == short)]
        if not (len(pour) == len(build) == len(names) and pour[i] != build[i]
                and re.match(pat, os.path.basename(pour[i])) and tabs and not any(_tab_forces_source(e) for e in tabs)):
            src.append(n)
    return src, ""


def ride_along(brew, pkg, kind, run=sh, resolve=real_keg, left=None):
    """What `brew upgrade <pkg>` would touch -> {target: target's outdated entry or None, deps: {outdated dependency
    upgraded along: entry}, new: [dependencies to be newly installed], source: [formulae built from source],
    source_error: could not tell about source builds, error: error string}. Shared by plan and apply.
    - Dependencies = the new formula's dependencies (including added ones) ∪ installed dependencies (cask: `deps
      --cask`); local formulae only (no auto update).
    - formula / cask tables kept apart: the target is looked up by its own kind; dependencies always as formulae --
      `brew deps` (including `--cask`) lists only formula dependencies (verified with Homebrew 7.0.19: veracrypt's
      `depends_on cask: macfuse` is not listed). Should some version list a cask name: absent from the formula table =
      not upgraded along, absent from `brew list --formula` = goes to new, `no_bottle` errors on it -> nothing done
      (block more, not less). A cask target depending on a same-name formula that would be touched -> keys collide,
      error (nothing done).
    - Dependency entries carry active = the in-use keg the opt link really points to (`dep_active`, "" if unreadable).
    - source: formulae among target / ride-along / new that would build from source (`no_bottle`); `brew deps` omits
      build dependencies by default and a source build installs / upgrades them along. Only checked when the target is
      outdated; failures go to source_error (⛔ not error: a request with a target already reached must return
      already; the connector checks it later)."""
    res = {"target": None, "deps": {}, "new": [], "source": [], "source_error": "", "error": ""}
    no_upd = {"HOMEBREW_NO_AUTO_UPDATE": "1"}
    rc, out, err = run([brew, "outdated", "--json=v2", "--greedy"], 120, no_upd)   # greedy: also list auto-updating casks
    data = _first_json(out) if rc in (0, 1) else None      # rc=1 when something is outdated (verified)
    if not isinstance(data, dict):
        return dict(res, error="brew outdated unreadable (rc=%s): %s" % (rc, (err or out).strip()[-300:]))
    formulae, casks = _table(data.get("formulae")), _table(data.get("casks"))
    deps = set()
    for args in ([["deps", "--cask", pkg]] if kind == "cask" else [["deps", pkg], ["deps", "--installed", pkg]]):
        rc, out, err = run([brew] + args, 120, no_upd)
        if rc != 0:
            return dict(res, error="brew %s unreadable (rc=%s): %s" % (" ".join(args), rc, err.strip()[-300:]))
        deps.update(x.strip() for x in out.split() if x.strip())
    rc, out, err = run([brew, "list", "--formula", "-1"], 60, no_upd)
    if rc != 0:
        return dict(res, error="brew list unreadable (rc=%s): %s" % (rc, err.strip()[-300:]))
    have = set(x.strip() for x in out.split())
    if kind == "cask" and pkg in deps and (pkg in formulae or pkg not in have):
        return dict(res, error="dependency %s has the same name as the target (the formula would be upgraded / newly "
                               "installed along); cannot tell which one brew upgrade would touch" % pkg)
    deps.discard(pkg)
    ride = dict((d, dict(formulae[d], active=dep_active(brew, d, formulae[d]["installed_versions"], resolve)))
                for d in sorted(deps) if d in formulae)
    new = sorted(d for d in deps if d not in have)          # dependencies added by the new formula, not yet installed: upgrade installs them along
    target = (casks if kind == "cask" else formulae).get(pkg)
    source, err = [], ""
    if target:                                              # target not outdated = no action (already), skip the check so its failure cannot block
        source, err = no_bottle(brew, ([pkg] if kind != "cask" else []) + sorted(ride) + new, run, left)
    return dict(res, target=target, deps=ride, new=new, source=source, source_error=err)


def fs_links(d):
    """Each entry under directory d -> "link target@inode of the real target directory" (same-version reinstall = new
    directory, new inode); directory missing = {}. Failure to list raises OSError (caller treats it as unreadable)."""
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return {}
    out = {}
    for n in sorted(names):
        path = os.path.join(d, n)
        try:
            dest = os.readlink(path)
        except OSError:
            dest = "(not a link)"
        try:
            ino = str(os.stat(path).st_ino)
        except OSError:
            ino = "dangling"
        out[n] = dest + "@" + ino
    return out


def inventory(brew, run=sh, links=fs_links):
    """Installed inventory -> {key: value}; unreadable -> None. Read before and after `brew update` and compared:
    `brew list --formula|--cask --versions` (changes on rename migrations, old-version cleanup, casks installed along)
    + links under `<prefix>/opt` and `<prefix>/var/homebrew/linked` (change on unlink, migration, reinstall)."""
    inv = {}
    for kind in ("formula", "cask"):
        rc, out, _ = run([brew, "list", "--" + kind, "--versions"], 60, {"HOMEBREW_NO_AUTO_UPDATE": "1"})   # measured 0.2-0.3 s
        if rc != 0:
            return None
        for ln in out.splitlines():
            f = ln.split()
            if f:
                inv["%s %s" % (kind, f[0])] = " ".join(f[1:])
    prefix = os.path.dirname(os.path.dirname(brew))
    for sub in ("opt", os.path.join("var", "homebrew", "linked")):
        try:
            got = links(os.path.join(prefix, sub))
        except OSError:
            return None
        inv.update(("%s/%s" % (sub, n), v) for n, v in got.items())
    return inv


def inv_diff(pre, post):
    """Difference between two inventories -> (one-line description (up to 8 items), touched package names); equal = ("", [])."""
    if post is None:
        return "cannot read the installed inventory after brew update; cannot confirm it left installed packages alone", []
    keys = sorted(k for k in set(pre) | set(post) if pre.get(k) != post.get(k))
    show = ["%s: %s → %s" % (k, pre.get(k, "(none)") or "(empty)", post.get(k, "(none)") or "(empty)") for k in keys[:8]]
    names = sorted(set(re.split(r"[ /]", k)[-1] for k in keys))     # "formula foo" / "opt/foo" / "var/homebrew/linked/foo"
    return "; ".join(show) + ("… %d items in total" % len(keys) if len(keys) > 8 else ""), names


def plan(p, run=sh, brew="", readlink=os.readlink, resolve=real_keg, links=fs_links):
    """Installed version, running brews, the target and outdated dependencies upgraded along (`brew upgrade` upgrades
    outdated dependencies too), in-use checks. `brew update` changed installed packages (update_changed +
    update_touched) -> stop; the caller records unknown and hands over to a human. Errors detected here are always
    plan_error (before update, or after update with the inventory verified unchanged): the caller records failed."""
    brew = brew or find_brew()
    if not brew:
        return {"plan_error": "brew not found (%s)" % " / ".join(BINS)}
    pkg = p["pkg"]
    inst = installed(brew, pkg, run, readlink)
    res = {"brew": brew, "kind": inst["kind"], "versions": inst["versions"], "active": inst["active"], "outdated": None,
           "deps": {}, "new_deps": [], "source": [], "source_error": "", "busy": [], "running": [], "update_changed": "",
           "update_touched": []}
    if not inst["kind"]:
        return res
    res["running"] = _brew_running(run)
    if res["running"]:
        return res                                          # another brew running: no update, no judging; caller refuses
    pre = inventory(brew, run, links)
    if pre is None:
        return {"plan_error": "cannot read the installed inventory (brew list / opt links); brew update not run"}
    rc, _, err = run([brew, "update", "--quiet"], 300, UPDATE_ENV)
    res["update_changed"], res["update_touched"] = inv_diff(pre, inventory(brew, run, links))
    if res["update_changed"]:                               # a failed update may have half-changed things: compare first, then check rc
        return res
    if rc == 124:                                           # timeout only killed brew's shell; git / update-report may still run
        return {"error": "brew update timed out (children may still be running and changing things); result unknown"}
    if rc != 0:
        return {"plan_error": "brew update failed (rc=%s): %s" % (rc, err.strip()[-300:])}
    again = installed(brew, pkg, run, readlink)             # opt switched between the first version read and the inventory (invisible to both inventories)
    if again != inst:
        return {"plan_error": "installed version of %s changed during plan (%s → %s); stopped" % (pkg, inst, again)}
    r = ride_along(brew, pkg, inst["kind"], run, resolve)
    if r["error"]:
        return {"plan_error": r["error"]}
    res.update(outdated=r["target"], deps=r["deps"], new_deps=r["new"], source=r["source"], source_error=r["source_error"])
    res["busy"] = check_busy(p.get("busy"), set([pkg]) | set(res["deps"]) | set(res["new_deps"]), run)
    return res


def _tail(path):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - TAIL))
            return fh.read().decode("utf-8", "replace")
    except OSError as e:
        return "(log unreadable: %s)" % e


def dev_harness_says_dormant(paths):
    """A dev-harness marker on this machine explicitly says dormant (`dormant` is boolean true; same test as devharnesscut on server, unreadable = awake).
    Only files named dormancy.json are read."""
    for path in paths:
        if os.path.basename(str(path)) != "dormancy.json":
            continue
        try:
            with open(os.path.expanduser(str(path)), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("dormant") is True:
            return True
    return False


def apply(p, run=sh, popen=subprocess.Popen, brew="", clock=time.time, resolve=real_keg):
    """Fresh read before acting (no auto update): the "target + outdated dependencies upgraded along" and their versions
    must exactly match the plan (`expect`), the dependencies' installed / in-use kegs must match the plan
    (`expect_kegs`, the basis for severity), and in-use kegs are checked once more right before start;
    anything extra / missing / changed = nothing done (changed)."""
    brew = brew or find_brew()
    if not brew:
        return {"error": "brew not found"}
    start = clock()
    t = min(MAX_T, max(MIN_T, int(p.get("timeout") or 420)))
    kind = "--cask" if p.get("cask") else "--formula"
    expect = dict((str(k), str(v)) for k, v in (p.get("expect") or {}).items())
    r = ride_along(brew, p["pkg"], "cask" if p.get("cask") else "formula", run, resolve,
                   left=lambda: t - (clock() - start) - MIN_WAIT)   # bottle-check timeouts come out of the remaining budget (leaving time to wait for brew)
    if r["error"]:
        return {"changed": r["error"] + "; nothing done", "after": installed(brew, p["pkg"], run)}
    target, deps, new = r["target"], r["deps"], r["new"]
    now = dict((d, e["current_version"]) for d, e in deps.items())
    if target:
        now[p["pkg"]] = target["current_version"]
    if now != expect:                                       # versions changed, unplanned ride-along dependency appeared / target no longer outdated
        diff = ["%s now %s ≠ plan %s" % (n, now.get(n, "none"), expect.get(n, "none"))
                for n in sorted(set(now) | set(expect)) if now.get(n) != expect.get(n)]
        return {"changed": "; ".join(diff), "after": installed(brew, p["pkg"], run)}
    if new != sorted(str(x) for x in p.get("expect_new") or []):
        return {"changed": "new dependencies to be installed are now %s ≠ plan %s" % (new, p.get("expect_new") or []),
                "after": installed(brew, p["pkg"], run)}
    if r["source_error"] or r["source"]:                    # plan only allows all-bottle upgrades; another brew update swapped formulae
        why = r["source_error"] or "would now build from source: %s (installs / upgrades build dependencies along)" % ", ".join(r["source"])
        return {"changed": why + "; nothing done", "after": installed(brew, p["pkg"], run)}
    kegs = dict((d, {"active": e["active"], "installed": e["installed_versions"]}) for d, e in deps.items())
    plan_kegs = p.get("expect_kegs") or {}
    if kegs != plan_kegs:                                   # dependency opt link / installed kegs changed after plan: severity basis invalid
        diff = ["%s now %s ≠ plan %s" % (d, kegs.get(d), plan_kegs.get(d))
                for d in sorted(set(kegs) | set(plan_kegs)) if kegs.get(d) != plan_kegs.get(d)]
        return {"changed": "dependency installed / in-use kegs changed: " + "; ".join(diff), "after": installed(brew, p["pkg"], run)}
    why = busy_now(check_busy(p.get("busy"), set([p["pkg"]]) | set(expect) | set(new), run))   # may have started after plan
    if why:
        return {"changed": "in-use recheck before start: " + why + "; nothing done", "after": installed(brew, p["pkg"], run)}
    if _brew_running(run):                                  # right before start: also catches brews started during the re-read / in-use checks
        return {"changed": "another brew is running right before start (or cannot confirm); nothing done",
                "after": installed(brew, p["pkg"], run)}
    moved = [d for d in sorted(deps) if dep_active(brew, d, deps[d]["installed_versions"], resolve) != deps[d]["active"]]
    if moved:                                               # after ps: also sees links switched by a brew that started and exited before it
        return {"changed": "dependency in-use keg changed right before start (%s); nothing done" % ", ".join(moved),
                "after": installed(brew, p["pkg"], run)}
    marks = p.get("dev_harness_markers") or []                   # node / pm2: this machine must read dormancy too, server's copy may be stale
    if marks and not dev_harness_says_dormant(marks):
        why = "cannot read the dev-harness dormancy marker on rusty (swscan.toml [devharness] marker_files), treating it as awake (node / pm2 belong to it); nothing done"
        return {"changed": why, "after": installed(brew, p["pkg"], run)}
    wait = t - (clock() - start)                            # pre-checks count against the budget so the whole call stays within the caller's ssh timeout
    if wait < MIN_WAIT:
        return {"changed": "pre-checks used %d s, not enough left to wait for brew; nothing done" % (t - wait),
                "after": installed(brew, p["pkg"], run)}
    fd, log = tempfile.mkstemp(prefix="gideon-upgrade-", suffix=".log")
    started = time.strftime("%Y-%m-%d %H:%M:%S")             # on a hang handoff, lets the human confirm the pid was not reused (ps -o lstart=)
    try:
        proc = popen([brew, "upgrade", kind] + (["--greedy"] if p.get("cask") else []) + [p["pkg"]], stdout=fd,
                     stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True, env=_env({"HOMEBREW_NO_AUTO_UPDATE": "1"}))
    except BaseException as e:                              # failed to start: do not leave the temp log behind
        _close(fd)
        _unlink(log)
        if isinstance(e, OSError):                          # fork / exec failed: brew never started
            return {"changed": "failed to start brew upgrade (%s); nothing done" % e, "after": installed(brew, p["pkg"], run)}
        raise
    _close(fd)                                              # brew started: the child has its own copy, a close error does not affect it (⛔ not "nothing done")
    try:
        rc = proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        rc = None
    tail = _tail(log)
    res = {"rc": rc, "timed_out": rc is None, "log_tail": tail, "running": [], "hang": False, "log": "", "pid": proc.pid,
           "started": started}
    if rc is None:                                          # no kill on timeout: keep the log for humans, report running processes
        prc, out, _ = run(PS, 30)
        res["running"] = _brew_lines(out) if prc == 0 else ["(ps failed rc=%s, cannot list running processes)" % prc]
        res["hang"] = prc == 0 and tree_hang(out, proc.pid)   # only this brew's descendants
        res["log"] = log
    else:
        _unlink(log)
    res["after"] = installed(brew, p["pkg"], run)
    return res


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _close(fd):
    try:
        os.close(fd)
    except OSError:
        pass


def main(argv):
    p = json.loads(base64.b64decode(argv[1]).decode())
    pkg = str(p.get("pkg") or "")
    if not PKG_RE.match(pkg):
        return {"error": "invalid package name: %r" % pkg[:80]}
    op = p.get("op")
    if op == "plan":
        return plan(p)
    if op == "apply":
        return apply(p)
    if op == "read":
        brew = find_brew()
        return {"installed": installed(brew, pkg)} if brew else {"error": "brew not found"}
    return {"error": "unknown op: %r" % op}


def run_main(argv):
    """Even on failure print just one line {"error": ...} (the caller decides failed / unknown from it); bad input
    (base64 / JSON), subprocess and file errors are all caught here."""
    try:
        return main(argv)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, subprocess.SubprocessError) as e:
        return {"error": type(e).__name__ + ": " + str(e)[:200]}


if __name__ == "__main__":
    print(json.dumps(run_main(sys.argv), ensure_ascii=False))
