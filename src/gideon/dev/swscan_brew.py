# -*- coding: utf-8 -*-
"""swscan stage 8: brew packages follow the same "minor versions auto, major versions ask" rule as global software.
Runs on the host that runs `swscan --global` (rusty via fleet ssh; brew is not on the non-interactive ssh PATH, so
brew is called by absolute path).
- plan: `brew update` -> `brew outdated --json=v2` (formulae only); same major (first numeric field equal, incl. the
  _N revision) = auto, major changed = ask (each target version asked once, via global.json asked), pinned = report;
  a "new" version that is not newer than the installed one (openssl@3 3.6.4 vs 3.5.9) is ignored.
- Dependency gate: `brew upgrade X` also upgrades X's outdated dependencies; if any of them is cross-major / pinned /
  not auto, X drops to report (handled together with that dependency) -- a minor upgrade must never drag a major
  upgrade in. HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1 stops brew from upgrading packages that depend on X.
- In-use gate: packages registered in config [[brew.busy]] (colima / lima / docker / tmux ...) run a check command
  first; rc=0 with output = in use -> not upgraded (busy, reported once per version, NOT recorded as tried, retried
  next run).
- apply: snapshot `brew list --versions` -> `brew upgrade <pkg>` -> read back the package version == target;
  rc!=0 and version unchanged = failed; rc=0 but readback mismatch = unknown (never re-run); other packages that
  changed along the way go into `also` (reported with the handoff). brew has no reliable rollback: failures are only
  reported.
All commands are injected (run(argv, timeout)->(rc, out)); tests never spawn processes."""
from __future__ import annotations

import json
import os
import re

from .. import devharnesscut
from . import swscan_global as SG

ENV = ["env", "HOMEBREW_NO_AUTO_UPDATE=1", "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1", "HOMEBREW_NO_ENV_HINTS=1"]


STAGE = {"alpha": 0, "beta": 1, "pre": 2, "rc": 3}   # 1.2-alpha1 < 1.2-beta1 < 1.2-rc1 < 1.2
PRE = re.compile(r"[-._~]?(alpha|beta|rc|pre)\.?(\d*)", re.I)


def _nums(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def bkey(v: str) -> tuple:
    """brew version sort key: main numeric fields (3.11.15 -> 3,11,15; 2026-10-20 -> 2026,10,20) -> pre-release
    (alpha<beta<pre<rc<final) -> letter suffix (3.5 < 3.5a < 3.5b; tmux letters are final releases) -> brew revision
    `_N` last (3.5a_1 < 3.5b; 78.3 < 78.3_1)."""
    rev = 0
    m_rev = re.match(r"^(.*)_(\d+)$", v)
    if m_rev:
        v, rev = m_rev.group(1), int(m_rev.group(2))
    m = PRE.search(v)
    if m:
        return (_nums(v[:m.start()]), 0, STAGE[m.group(1).lower()], int(m.group(2) or 0), _nums(v[m.end():]), (), rev)
    return (_nums(v), 1, 0, 0, (), tuple(re.findall(r"(?<=\d)([a-z])(?![a-z])", v)), rev)


def bmajor(v: str) -> int | None:
    k = _nums(v)
    return k[0] if k else None


def find_brew(bcfg: dict, exists=os.path.exists) -> str:
    return next((b for b in bcfg.get("bin", []) if exists(os.path.expanduser(b))), "")


def _brew(brew: str, *args: str) -> list[str]:
    return [*ENV, brew, *args]


def listing(brew: str, run) -> dict[str, str]:
    """{pkg: version} from `brew list --formula --versions` (highest when several are installed). Unreadable = {}."""
    rc, out = run(_brew(brew, "list", "--formula", "--versions"), 120)
    res = {}
    for ln in out.splitlines() if rc == 0 else []:
        p = ln.split()
        if len(p) >= 2:   # with several versions installed the output is unsorted (seen: ca-certificates 2026-09-25 2026-08-13 2026-10-20 2026-05-14)
            res[p[0]] = max(p[1:], key=bkey)
    return res


def _busy(bcfg: dict, name: str, run, cache: dict) -> str:
    """In use -> reason; not in use / not registered -> "". Each check command runs once per round.
    Criterion (pgrep / tmux ls convention): rc=1 = confirmed idle; rc=0 with output = in use; anything else
    (127 not installed, timeout, permissions ...) = cannot confirm, treated as in use."""
    for g in bcfg.get("busy", []):
        if name in g.get("pkgs", []):
            k = json.dumps(g["cmd"])
            if k not in cache:
                cache[k] = run([os.path.expanduser(x) for x in g["cmd"]], 30)
            rc, out = cache[k]
            if rc == 1 or (rc == 0 and not out.strip()):
                continue
            return (f"{g.get('why', 'in use')}; retry next run" if rc == 0
                    else f"cannot confirm whether in use ({' '.join(g['cmd'])[-40:]} rc={rc}); retry next run")
    return ""


def busy_now(bcfg: dict, names: list[str], run) -> str:
    """Fresh check right before acting (no plan-time cache): colima / tmux may have started since planning.
    names = [target package, outdated dependencies that upgrade would drag along ...]; checking only the target is not
    enough, since a dependency that started after planning would still be upgraded."""
    cache: dict = {}
    for n in dict.fromkeys(names):
        if why := _busy(bcfg, n, run, cache):
            return why if n == names[0] else f"dependency {n}: {why}"
    return ""


def plan_brew(host: str, cfg: dict, run, exists=os.path.exists) -> list[dict]:
    """Items shaped like swscan_global.plan_global (plus eco='brew'): action = auto / ask / report / busy / scan_only /
    handoff (node / pm2 go to dev-harness) / error. No brew installed = []."""
    bcfg = cfg.get("brew", {})
    dormant = devharnesscut.is_dormant(cfg, real=True)
    brew = find_brew(bcfg, exists)
    if not brew:
        return []
    g = cfg.get("global", {})
    scan_only = host in g.get("scan_only_hosts", [])
    auto_ok = host in g.get("auto_hosts", []) and not scan_only
    base = {"eco": "brew", "host": host}
    rc, out = run(_brew(brew, "update", "--quiet"), 600)
    if rc != 0:
        return [{**base, "name": "brew", "cur": "", "action": "error", "to": "", "level": "",
                 "detail": f"brew update rc={rc}: {out.strip()[-120:]}"}]
    rc, out = run(_brew(brew, "outdated", "--json=v2"), 300)
    try:
        # Decode only the first JSON object: the runner appends stderr (brew Warnings), so json.loads on the whole output fails
        forms = json.JSONDecoder().raw_decode(out[out.index("{"):])[0]["formulae"] if rc == 0 else None
    except (ValueError, KeyError):
        forms = None
    if forms is None:
        return [{**base, "name": "brew", "cur": "", "action": "error", "to": "", "level": "", "detail": f"brew outdated unreadable (rc={rc})"}]
    # Software registered in [[global.tool]] (node / pm2 / gh ...) is governed by the global-software rules
    # (pause / self-check / pm2 flow); its brew build must not bypass them via auto-upgrade
    items, never = [], set(bcfg.get("never_auto", [])) | {t["name"] for t in g.get("tool", [])}
    for f in forms:
        name, to = f["name"], f.get("current_version", "")
        cur = max(f.get("installed_versions") or [""], key=bkey)   # same rule as listing: highest of several versions
        if not cur or not to or bkey(to) <= bkey(cur):
            continue
        it = {**base, "name": name, "cur": cur, "to": to, "detail": ""}
        if name.split("@")[0] in SG.DEV_HARNESS_OWNED:   # brew node / node@22 / pm2 are also upgraded by dev-harness
            if dormant:   # dev-harness is dormant: nobody takes it, but brew swapping node touches the pm2 daemon's node, so auto-upgrade only goes via [[global.tool]]; just report here
                items.append({**it, "action": "report", "level": "", "detail": "brew node / pm2: reported only, not auto-upgraded (changing the daemon's node goes through the node / pm2 upgrade steps in swscan.toml)"})
            else:
                items.append({**it, "action": "handoff", "level": "", "detail": SG.HANDOFF_DETAIL})
        elif f.get("pinned"):
            items.append({**it, "action": "report", "level": "", "detail": "pinned, left alone"})
        elif bmajor(cur) is None or bmajor(cur) != bmajor(to):
            items.append({**it, "action": "scan_only" if scan_only else "ask", "level": "major", "detail": "major version, waiting for the owner"})
        else:
            lvl = "patch" if _nums(cur)[:2] == _nums(to)[:2] else "minor"
            act = "scan_only" if scan_only else ("auto" if auto_ok and name not in never else "report")
            items.append({**it, "action": act, "level": lvl,
                          "detail": "registered as not auto-upgraded (never_auto / governed by global-software rules)" if name in never else ""})
    # Dependency gate + in-use gate, iterated to a fixed point: downgraded packages (busy / report) also join `held`,
    # so packages depending on them are not upgraded either (upgrade would drag them along)
    cache: dict = {}
    deps: dict[str, set[str] | None] = {}
    for it in items:
        if it["action"] == "auto":
            why = _busy(bcfg, it["name"], run, cache)
            if why:
                it.update(action="busy", detail=why)
    changed = True
    while changed:
        changed = False
        held = {i["name"] for i in items if i["action"] != "auto"}
        for it in items:
            if it["action"] != "auto":
                continue
            if it["name"] not in deps:
                # Dependencies of the new formula (`brew deps X` reads the current formula = the target version,
                # including newly added deps) union those of the installed version
                rc, out = run(_brew(brew, "deps", it["name"]), 120)
                rc2, out2 = run(_brew(brew, "deps", "--installed", it["name"]), 120)
                deps[it["name"]] = set(out.split()) | set(out2.split()) if rc == 0 and rc2 == 0 else None
            d = deps[it["name"]]
            it["deps"] = sorted(d or [])   # used by run_global: deps that failed last / this round are not retried by proxy
            if d is None:   # unreadable deps = error (pushed); never a silent report that keeps it un-upgraded forever
                it.update(action="error", detail=f"{it['cur']} -> {it['to']}: brew deps unreadable, not upgrading")
                changed = True
            elif d & held:
                it.update(action="report", detail=f"dependency {','.join(sorted(d & held))} cannot auto-upgrade "
                                                  "(cross-major / pinned / in use / not auto); handled together with it")
                changed = True
    return items


def formula_now(brew: str, names: list[str], run) -> dict[str, str] | None:
    """Re-read, right before acting, the version each formula would install {pkg: stable[_revision]} (same form as
    outdated's current_version; e.g. icu4c@78 = 78.3 + revision 1). Unreadable = None. The command carries
    HOMEBREW_NO_AUTO_UPDATE, so it reads exactly the local formula `brew upgrade` is about to install."""
    rc, out = run(_brew(brew, "info", "--json=v2", *names), 120)
    try:
        forms = json.JSONDecoder().raw_decode(out[out.index("{"):])[0]["formulae"] if rc == 0 else None
    except (ValueError, KeyError):
        return None
    if forms is None:
        return None
    res = {}
    for f in forms:
        v, rev = (f.get("versions") or {}).get("stable") or "", f.get("revision") or 0
        for n in {f.get("name"), f.get("full_name")} - {None}:
            res[n] = f"{v}_{rev}" if v and rev else v
    return res


def apply_brew(it: dict, cfg: dict, run, exists=os.path.exists) -> dict:
    """status: fixed / failed / unknown / skipped (formula changed after planning; nothing done). Reads back the
    target version; also = other packages that changed along the way [{name, from, to}].
    it["dep_to"] = {outdated dependency upgrade will drag along: planned version} (filled by run_global): their
    formulae must also still be at the planned version before acting."""
    brew = find_brew(cfg.get("brew", {}), exists)
    prev, to, name = it["cur"], it["to"], it["name"]
    res = {"key": f"{it['host']}|brew|{name}|{prev}->{to}", "name": name, "eco": "brew", "from": prev, "to": to,
           "host": it["host"], "level": it["level"], "also": []}
    before = listing(brew, run)
    if before.get(name) == to:   # an earlier package's upgrade this round already pulled it up (it is a dependency)
        return {**res, "status": "fixed", "detail": f"brew {name} {prev} -> {to} (already upgraded along with an earlier package; read back)"}
    if before.get(name) != prev:
        return {**res, "status": "failed", "before_effect": True,   # nothing done: not recorded as tried, dependents not blamed
                "detail": f"installed version {before.get(name) or 'unreadable'} does not match scanned {prev}; not touching it"}
    # brew upgrade cannot pin a version: it installs whatever the formula says at run time. If the formula moved
    # after planning (5.8.4 -> 6.0) that could cross a major, so re-read and require == plan.
    # Deps that were already latest at plan time (in it["deps"], installed, not in dep_to): their formula must not be
    # newer than installed either, or upgrade would pull them up unreviewed.
    if "deps" in it:   # the formula may change its deps without a version bump: no unreviewed deps allowed
        rc, out = run(_brew(brew, "deps", name), 120)
        if rc != 0:
            return {**res, "status": "failed", "before_effect": True, "detail": "brew deps unreadable, cannot verify dependencies; not touching it"}
        if extra := sorted(set(out.split()) - set(it["deps"])):
            return {**res, "status": "skipped", "before_effect": True,
                    "detail": f"dependencies changed after planning (added {','.join(extra)}); not touching it, re-plan next run"}
    want = {name: to, **it.get("dep_to", {})}
    keep_at = {d: before[d] for d in it.get("deps", []) if d in before and d not in want}
    now = formula_now(brew, [*want, *keep_at], run)
    if now is None:
        return {**res, "status": "failed", "before_effect": True, "detail": "brew info unreadable, cannot verify the version to install; not touching it"}
    moved = [f"{n} {now.get(n) or 'unreadable'} != planned {v}" for n, v in want.items() if now.get(n) != v]
    moved += [f"dependency {d} formula {now.get(d) or 'unreadable'} newer than installed {v}" for d, v in keep_at.items()
              if not now.get(d) or bkey(now[d]) > bkey(v)]
    if moved:   # nothing done, not pushed (skipped); next run re-classifies against the new formula (asks if cross-major)
        return {**res, "status": "skipped", "before_effect": True,
                "detail": f"formula changed after planning ({'; '.join(moved)}); not touching it, re-plan next run"}
    rc, out = run(_brew(brew, "upgrade", name), 1800)
    after = listing(brew, run)
    got = after.get(name, "")
    res["also"] = [{"name": n, "from": before.get(n, ""), "to": v} for n, v in sorted(after.items())
                   if n != name and before.get(n) != v]
    also = ("; also changed: " + ", ".join(f"{a['name']} {a['from'] or 'new'}->{a['to']}" for a in res["also"])) if res["also"] else ""
    # Between the check and the upgrade another process may still update the formula (brew cannot lock versions):
    # an installed package read back at an unplanned version = unknown, never success.
    # Any unplanned change to an already-installed package counts (incl. concurrently added deps, deps that were
    # already latest); newly installed ones (empty from) do not.
    off = [f"{a['name']} {a['from']}->{a['to']}" for a in res["also"] if a["from"] and a["to"] != want.get(a["name"])]
    if off:   # whether or not the target upgraded: a dependency is now at an unreviewed version, never fixed / failed
        return {**res, "status": "unknown", "after": got,
                "detail": f"brew {name} {prev} -> {to}, but dependencies moved to unplanned versions ({', '.join(off)}); needs a human{also}"}
    if got == to:
        return {**res, "status": "fixed", "detail": f"brew {name} {prev} -> {to} (read back){also}"}
    if rc != 0 and got == prev:
        return {**res, "status": "failed", "detail": f"brew upgrade {name} rc={rc}: {out.strip()[-150:]}; version still {prev}{also}"}
    return {**res, "status": "unknown", "after": got,
            "detail": f"brew upgrade {name} rc={rc}, read back {got or 'unreadable'} != {to}; needs a human{also}"}
