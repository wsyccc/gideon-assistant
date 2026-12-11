# -*- coding: utf-8 -*-
"""Local service inventory: every running / boot-registered service must have an owner — no "orphan" services.

Four kinds are inventoried (read-only): crontab lines, user launchd (~/Library/LaunchAgents), pm2 processes, systemd --user services.
Each item gets an identity string: `cron:<full line>` / `launchd:<label>` / `pm2:<name>` / `systemd:<unit>`, then checked against:
1. config/services.toml (managed by Gideon, including external legacy personal services);
2. config/inventory.toml (not managed by Gideon but with a clear owner: dev-harness, system / vendor, third party).
No match → orphan; matched but `repo = "none"` (code not in any repo) → not in repo. `bin/gideon-dev deploy audit` exits 1 if anything is found.
"""
from __future__ import annotations

import fnmatch
import glob
import json
import os
import shutil
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .. import config as C
from . import deploy as D

import re

REPOS = ("gideon", "dev-harness", "vendor", "third-party", "none")
ENV_LINE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass(frozen=True)
class Owned:
    id: str
    host: str
    repo: str
    title: str
    matches: tuple[str, ...]
    note: str = ""


def load_owned(root: Path | None = None) -> list[Owned]:
    root = root or C.REPO_ROOT
    raw = tomllib.loads((root / "config" / "inventory.toml").read_text(encoding="utf-8")).get("owned", [])
    reg = C.load(root / "config", check_handlers=False)
    out, errs = [], []
    for o in raw:
        ow = Owned(id=o["id"], host=o["host"], repo=o["repo"], title=o["title"], matches=tuple(o["matches"]),
                   note=o.get("note", ""))
        if ow.repo not in REPOS:
            errs.append(f"{ow.id}: repo must be one of {REPOS}")
        if ow.host != "*" and reg.machine(ow.host) is None:
            errs.append(f"{ow.id}: host {ow.host} is not in machines.toml")
        if ow.repo == "none" and not ow.note:
            errs.append(f"{ow.id}: a service not in a repo must have a note (what the plan is)")
        out.append(ow)
    if errs:
        raise C.ConfigError("inventory.toml validation failed:\n  - " + "\n  - ".join(errs))
    return out


def _run(argv: list[str]) -> str:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        return p.stdout if p.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _pm2_bin() -> str:
    hits = sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/pm2")))
    return shutil.which("pm2") or (hits[-1] if hits else "")


def discover() -> list[str]:
    """Identity strings of every service on this host (read-only)."""
    ids = []
    for ln in _run(["crontab", "-l"]).splitlines():
        s = ln.strip()
        if s and not s.startswith("#") and not ENV_LINE.match(s):          # skip comments and env lines such as PATH=…
            ids.append("cron:" + s)
    la = Path(os.path.expanduser("~/Library/LaunchAgents"))
    if la.is_dir():
        ids += ["launchd:" + p.stem for p in sorted(la.glob("*.plist"))]
    pm2 = _pm2_bin()
    if pm2:
        try:
            ids += ["pm2:" + x["name"] for x in json.loads(_run([pm2, "jlist"]) or "[]")]
        except json.JSONDecodeError:
            pass
    if shutil.which("systemctl"):
        for ln in _run(["systemctl", "--user", "list-unit-files", "--type=service", "--state=enabled", "--no-legend"]).splitlines():
            if ln.split():
                ids.append("systemd:" + ln.split()[0])
    return ids


def gideon_identities(services: list[D.Service]) -> dict[str, str]:
    """Identity strings Gideon-managed services should present on this host → service id."""
    out = {}
    for s in services:
        if s.kind == "cron":
            out[f"cron:*# gideon:{s.id}"] = s.id
        elif s.kind == "launchd":
            out[f"launchd:{D.LABEL_PREFIX}{s.id}"] = s.id
        elif s.kind == "pm2":
            out[f"pm2:{s.id}"] = s.id
        for m in getattr(s, "matches", ()):           # external / legacy services: register their current identity
            out[m] = s.id
    return out


@dataclass
class Audit:
    host: str
    gideon: dict[str, str]
    owned: dict[str, Owned]
    orphans: list[str]
    residue: list = field(default_factory=list)      # leftovers of retired labels (Residue), see "Retired services" at the end

    @property
    def untracked(self) -> list[tuple[str, Owned]]:
        return [(i, o) for i, o in self.owned.items() if o.repo == "none"]

    @property
    def ok(self) -> bool:
        return not self.orphans and not self.untracked and not self.residue


def audit(host: str, found: list[str], root: Path | None = None, residue: list | None = None) -> Audit:
    """residue: result of find_residue() (including "still loaded"); if omitted, leftovers are derived only from plists in found."""
    services = [s for s in D.load_services(root) if s.host == host]
    owned = [o for o in load_owned(root) if o.host in (host, "*")]
    gid = gideon_identities(services)
    retired = {lb: rt.id for rt in load_retired(root) if rt.host == host for lb in rt.labels}
    res = Audit(host=host, gideon={}, owned={}, orphans=[])
    if residue is None:
        residue = [Residue(label=i[8:], batch=retired[i[8:]], plist=Path("~", LA_DIR, f"{i[8:]}.plist"), loaded=False)
                   for i in found if i.startswith("launchd:") and i[8:] in retired]
    res.residue = list(residue)
    for ident in found:
        if ident.startswith("launchd:") and ident[8:] in retired:      # retired leftovers are reported separately, neither orphan nor owned
            continue
        g = next((sid for pat, sid in gid.items() if fnmatch.fnmatchcase(ident, pat)), None)
        if g:
            res.gideon[ident] = g
            continue
        o = next((o for o in owned if any(fnmatch.fnmatchcase(ident, m) for m in o.matches)), None)
        if o:
            res.owned[ident] = o
        else:
            res.orphans.append(ident)
    return res


# ---------------- Retired services ----------------
# Retire = bootout + move the plist out of LaunchAgents (⛔ never delete; rollback moves it back and bootstraps).
# Lesson from bootout-without-move: on a console re-login launchd reloaded every leftover plist in LaunchAgents,
# and an old usbwatch grabbed the phone → disconnect Bark alerts. So audit treats "retired label's plist still in LaunchAgents / still loaded" as a must-fix problem.
LA_DIR = "Library/LaunchAgents"                 # relative to HOME
RETIRED_DIR = ".local/state/launchd-retired"    # relative to HOME; one subdirectory per batch (= the [[retired]] id)
RETIRED_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
LABEL_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass(frozen=True)
class Retired:
    id: str                    # batch name, also the directory name under ~/.local/state/launchd-retired/<id>/
    host: str
    title: str
    labels: tuple[str, ...]    # exact launchd labels (no wildcards: retiring bootouts them)
    retired_on: str
    note: str = ""


def _owned_patterns(root: Path, host: str) -> list[str]:
    raw = tomllib.loads((root / "config" / "inventory.toml").read_text(encoding="utf-8")).get("owned", [])
    return [m for o in raw if o["host"] in (host, "*") for m in o["matches"]]


def load_retired(root: Path | None = None) -> list[Retired]:
    root = root or C.REPO_ROOT
    raw = tomllib.loads((root / "config" / "inventory.toml").read_text(encoding="utf-8")).get("retired", [])
    reg = C.load(root / "config", check_handlers=False)
    out, errs = [], []
    for r in raw:
        rt = Retired(id=r["id"], host=r["host"], title=r["title"], labels=tuple(r["labels"]),
                     retired_on=r["retired_on"], note=r.get("note", ""))
        if not RETIRED_ID.match(rt.id):
            errs.append(f"{rt.id}: retired id may only contain lowercase letters, digits and - (it is the plist destination dir name)")
        if reg.machine(rt.host) is None:
            errs.append(f"{rt.id}: host {rt.host} is not in machines.toml (retirement must name a specific machine, no *)")
        if not rt.labels:
            errs.append(f"{rt.id}: labels must not be empty")
        errs += [f"{rt.id}: label {lb!r} must be an exact label (no wildcards / paths)" for lb in rt.labels if not LABEL_OK.match(lb)]
        out.append(rt)
    ids = [r.id for r in out]
    errs += [f"duplicate retired id: {i}" for i in {i for i in ids if ids.count(i) > 1}]
    # A retired label must not also be registered as in use (services.toml / [[owned]]): deploy apply would bootout a live service
    services = D.load_services(root)
    for rt in out:
        pats = list(gideon_identities([s for s in services if s.host == rt.host])) + _owned_patterns(root, rt.host)
        for lb in rt.labels:
            hit = next((p for p in pats if fnmatch.fnmatchcase("launchd:" + lb, p)), None)
            if hit:
                errs.append(f"{rt.id}: label {lb} is retired but still registered as in use ({hit}); pick one")
    if errs:
        raise C.ConfigError("inventory.toml [[retired]] validation failed:\n  - " + "\n  - ".join(errs))
    return out


@dataclass(frozen=True)
class Residue:
    label: str
    batch: str
    plist: Path | None         # leftover plist in LaunchAgents (None if absent)
    loaded: bool               # still loaded in launchd

    def fix_hint(self) -> str:
        dest = f"~/{RETIRED_DIR}/{self.batch}/"
        mv = f" && mkdir -p {dest} && mv ~/{LA_DIR}/{self.label}.plist {dest}" if self.plist else ""
        return (f"bin/gideon-dev deploy apply (auto bootout and move), or by hand: "
                f"launchctl bootout gui/$(id -u)/{self.label}{mv}")


def _launchctl_loaded(label: str) -> bool:
    if not shutil.which("launchctl"):
        return False
    p = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True)
    return p.returncode == 0


def find_residue(host: str, root: Path | None = None, *, home: Path | None = None,
                 is_loaded=None) -> list[Residue]:
    """Leftovers of retired labels on this host (read-only): plist still in LaunchAgents, or still loaded in launchd."""
    home = home or Path(os.path.expanduser("~"))
    is_loaded = is_loaded or _launchctl_loaded
    out = []
    for rt in load_retired(root):
        if rt.host != host:
            continue
        for lb in rt.labels:
            p = home / LA_DIR / f"{lb}.plist"
            plist = p if p.exists() else None
            loaded = is_loaded(lb)
            if plist or loaded:
                out.append(Residue(label=lb, batch=rt.id, plist=plist, loaded=loaded))
    return out


def retire(res: Residue, *, home: Path | None = None, run=subprocess.run, is_loaded=None,
           stamp: str | None = None) -> str:
    """Retire one leftover: bootout → move plist to ~/.local/state/launchd-retired/<batch>/ (⛔ never delete) → read back. Returns one result line."""
    home = home or Path(os.path.expanduser("~"))
    is_loaded = is_loaded or _launchctl_loaded
    if res.loaded:
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{res.label}"], capture_output=True, text=True)
    moved = ""
    if res.plist and res.plist.exists():
        dest_dir = home / RETIRED_DIR / res.batch
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / res.plist.name
        if dest.exists():                                   # batch already has a same-named copy (moved before, then put back): keep both, never overwrite
            dest = dest_dir / f"{res.plist.name}.{stamp or time.strftime('%Y%m%dT%H%M%S')}"
        shutil.move(str(res.plist), str(dest))
        moved = f", plist moved to {dest}"
    still_plist = (home / LA_DIR / f"{res.label}.plist").exists()
    still_loaded = is_loaded(res.label)
    if still_plist or still_loaded:
        why = "plist still in LaunchAgents" if still_plist else "still loaded"
        return f"⚠ launchd retire {res.label}: readback mismatch ({why}){moved}"
    return f"launchd retire {res.label}: booted out{moved} (readback: not in LaunchAgents, not loaded)"
