# -*- coding: utf-8 -*-
"""swscan stage 6: version checks and auto-upgrade for global software (CLIs and runtimes such as node / codex /
claude / gh / pm2).
Rule: "minor versions auto, major versions ask". A newer version within the same major = auto-upgrade (snapshot ->
upgrade -> read back version -> self-check -> roll back on failure -> notify); a changed major (node 24->26) is only
pushed to the owner for a decision, never upgraded. For 0.x, codex 0.163->0.165 keeps major 0 = minor, auto.
config/swscan.toml [global] says who may auto-upgrade (auto_hosts) and who is scan-only (scan_only_hosts; friday
only hosts models). [[global.tool]] has one entry per tool: probe / latest-version source / upgrade steps / rollback
steps / self-check. No upgrade steps = report only.
While dev-harness is awake, pm2 / node are report-only and upgraded by dev-harness: the pm2 daemon is shared by both sides and
dev-harness owns the full daemon-swap flow (pm2-node-migrate upgrade + lock ~/.pm2/dev-harness-mutate.lock); while it is awake this
module never runs any pm2 / node upgrade command, nor pm2 save. The rule lives in code (`DEV_HARNESS_OWNED` /
`dev_harness_owned`; an upgrade entry in config is ignored), action = handoff, listed in fleet's dev-harness handoff.
When dev-harness is dormant (`devharnesscut.dormant_reason`: dormancy marker / swscan.toml `[devharness] dormant` / retire_after expired) nobody else upgrades them:
node / pm2 then follow the same rule as other tools (same major auto, major pushed to Alex), upgrade steps in `[[global.tool]]` (one entry per host set, `hosts`);
steps with `pm2_mutate = true` (they swap the pm2 daemon) run entirely inside `pm2lock.mutate_lock`; no lock = no action this tick.
All commands are injected (run(argv, timeout)->(rc, out), timeout rc=124); tests never spawn processes."""
from __future__ import annotations

import fcntl
import json
import time
import re
import subprocess
import sys
import uuid
from pathlib import Path

from .. import devharnesscut
from .logship import state_root
from .swscan import vkey

STABLE = re.compile(r"(?<![\d.\-])v?(\d+\.\d+\.\d+)(?![\w.\-])")


def state_file() -> Path:
    return state_root() / "swscan" / "global.json"


def sh_run(argv: list[str], timeout: int = 600) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as e:
        return 127, str(e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def major(v: str) -> int:
    return int(v.split(".")[0])


def parse_versions(text: str) -> list[str]:
    """Stable x.y.z versions found anywhere in the output (-rc / -beta excluded), deduplicated, ascending."""
    return sorted({m.group(1) for m in STABLE.finditer(text)}, key=vkey)


def classify(cur: str, new: str) -> str:
    """none / patch / minor / major (major only when the major changes; 0.163->0.165 is minor, auto)."""
    if vkey(new) <= vkey(cur):
        return "none"
    if major(new) != major(cur):
        return "major"
    a, b = cur.split("."), new.split(".")
    return "minor" if a[1] != b[1] else "patch"


def probe(tool: dict, run) -> str:
    rc, out = run(tool["probe"], 30)
    m = re.search(tool["regex"], out) if rc == 0 else None
    return m.group(1) if m else ""


def check_tool(tool: dict, run) -> dict:
    """{name, cur, latest, auto_to, ask_to, error}. auto_to = highest newer version within the same major; ask_to = latest of a higher major."""
    item = {"name": tool["name"], "cur": "", "latest": "", "auto_to": "", "ask_to": "", "error": ""}
    cur = probe(tool, run)
    if not cur:
        item["error"] = "current version unreadable (not installed or probe broken)"
        return item
    item["cur"] = cur
    rc, out = run(tool["latest"], 60)
    vs = parse_versions(out) if rc == 0 else []
    if not vs:
        item["error"] = f"latest version unreadable (rc={rc})"
        return item
    item["latest"] = vs[-1]
    same = [v for v in vs if major(v) == major(cur) and vkey(v) > vkey(cur)]
    if same:
        item["auto_to"] = same[-1]
    if major(vs[-1]) > major(cur):
        item["ask_to"] = vs[-1]
    return item


DEV_HARNESS_OWNED = frozenset({"pm2", "node"})   # shared pm2 daemon: dev-harness upgrades it via pm2-node-migrate, Gideon only reports
HANDOFF_DETAIL = "the pm2 daemon is shared; dev-harness upgrades it (their upgrade reminder + owner decision); Gideon does not touch it"


def dev_harness_owned(tool: dict) -> bool:
    """Matched by name (even if config omits it); `owner = "dev-harness"` can add more tools. This only says "dev-harness's by rule"; whether it still is
    when dev-harness is dormant is the caller's `dormant` check (plan_global / apply_one / brew planning all ask devharnesscut first)."""
    return tool.get("name") in DEV_HARNESS_OWNED or tool.get("owner") == "dev-harness"


def tool_for(g: dict, name: str, host: str) -> dict | None:
    """One tool may have per-host entries (pm2 is a systemd user unit on server, launchd on rusty, so daemon-swap steps differ): take the one whose hosts include
    this host, else the one without hosts."""
    cands = [t for t in g.get("tool", []) if t.get("name") == name]
    return next((t for t in cands if host in t.get("hosts", [])), None) or next((t for t in cands if not t.get("hosts")), None)


def plan_global(host: str, cfg: dict, run=sh_run) -> list[dict]:
    """0-2 items per tool: action = auto (may auto-upgrade) / ask (major, push only) / report (no upgrade steps) /
    scan_only (this host only scans) / handoff (pm2 / node owned by dev-harness: report only, any level, any host) / error.
    A tool with both a minor and a major update: auto first, plus a separate ask for the major. Missing + optional = skipped."""
    g = cfg.get("global", {})
    scan_only = host in g.get("scan_only_hosts", [])
    auto_ok = host in g.get("auto_hosts", []) and not scan_only
    dormant = devharnesscut.is_dormant(cfg, real=True)   # dev-harness dormant: pm2 / node no longer handed to it, normal rule below (rehearsal switch doesn't count: not real dormancy)
    out = []
    for tool in g.get("tool", []):
        if tool.get("hosts") and host not in tool["hosts"]:
            continue
        if tool is not tool_for(g, tool["name"], host):   # a host-specific entry replaces the generic one without hosts (else scanned and reported twice)
            continue
        c = check_tool(tool, run)
        base = {"name": c["name"], "cur": c["cur"], "host": host}
        if c["error"]:
            if c["cur"] or not tool.get("optional"):
                out.append({**base, "action": "error", "to": "", "level": "", "detail": c["error"]})
            continue
        if c["auto_to"] and tool.get("latest_only") and c["auto_to"] != c["latest"]:
            c["auto_to"] = ""   # the upgrade command only goes to latest (codex update); latest crosses a major -> no auto, ask only
        if dev_harness_owned(tool) and not dormant:
            out += [{**base, "action": "handoff", "to": to, "level": classify(c["cur"], to), "detail": HANDOFF_DETAIL}
                    for to in (c["auto_to"], c["ask_to"]) if to]
            continue
        if c["auto_to"]:
            act = "scan_only" if scan_only else ("auto" if auto_ok and tool.get("upgrade") else "report")
            out.append({**base, "action": act, "to": c["auto_to"], "level": classify(c["cur"], c["auto_to"]), "detail": ""})
        if c["ask_to"]:
            out.append({**base, "action": "scan_only" if scan_only else "ask", "to": c["ask_to"], "level": "major",
                        "detail": "major version, waiting for the owner"})
    return out


# ---------- upgrade ----------
def _steps(tool: dict, key: str, to: str, prev: str, run, tmo: int = 900) -> tuple[bool, str]:
    for st in tool.get(key, []):
        argv = [x.replace("{to}", to).replace("{prev}", prev) for x in st]
        rc, out = run(argv, tmo)
        if rc != 0:
            return False, f"{' '.join(argv)[:80]} rc={rc}: {out.strip()[-150:]}"
    return True, ""


# daemon not running = rc 3: calling jlist then would spawn an empty daemon, bypassing pm2-alex; stderr dropped: run merges both streams and a warning after the JSON breaks parsing
PM2_JLIST = 'kill -0 "$(cat "${PM2_HOME:-$HOME/.pm2}/pm2.pid" 2>/dev/null)" 2>/dev/null || exit 3; pm2 jlist 2>/dev/null'
PM2_DUMP = 'cat "${PM2_HOME:-$HOME/.pm2}/dump.pm2"'


def _pm2_apps(run) -> list[dict] | None:
    """Summary of services pm2 manages (modules excluded: not in the dump, the daemon starts them). Daemon not running = []; unreadable = None (≠ empty)."""
    from .pm2swap import parse_jlist, summarize_apps
    rc, out = run(["bash", "-c", PM2_JLIST], 60)
    if rc == 3:
        return []
    jl = parse_jlist(out) if rc == 0 else None
    return None if jl is None else summarize_apps([a for a in jl if not (a.get("pm2_env") or {}).get("pmx_module")])


def _pm2_save(run) -> tuple[str, dict[str, int]]:
    """A daemon swap relies on resurrecting the dump: save the process table first and read it back. Returns (why it failed or "", services online now {name: instances}).
    An empty table stops it too: a restart would restore the old dump and may start deleted services.
    No --force (an empty table would overwrite the dump); without it pm2 skips an empty table yet returns 0, so read the dump to check."""
    from .pm2swap import akey, dump_keys, online_counts
    apps = _pm2_apps(run)
    if not apps:
        return ("pm2 jlist cannot read the process table" if apps is None else "pm2 daemon not running or process table empty; needs a human"), {}
    rc, out = run(["pm2", "save"], 60)
    if rc != 0:
        return f"pm2 save rc={rc}: {out.strip()[-150:]}", {}
    rc, out = run(["bash", "-c", PM2_DUMP], 30)
    try:
        saved = sorted(dump_keys(json.loads(out))) if rc == 0 else None
    except (ValueError, TypeError):
        saved = None
    if saved != sorted(akey(a) for a in apps):
        return "dump does not match the process table after pm2 save (not really saved)", {}
    return "", online_counts(apps)


def _pm2_back(want: dict[str, int], run, tries: int = 6) -> tuple[str, bool]:
    """Read back after the daemon swap: previously online services must be present twice in a row with unchanged pid and restart count (a crash-looping one may look online once).
    Returns (what did not come back or "", could not read back to judge)."""
    from .pm2swap import missing, stable
    prev, bad = None, ""
    for i in range(tries if want else 0):
        if i:
            run(["sleep", "10"], 30)
        apps = _pm2_apps(run)
        lost = [] if apps is None else missing(want, apps)
        if lost:
            bad = f"services not back after restart: {','.join(lost)}"
        elif apps is not None and prev is not None:
            if stable(prev, apps, want):
                return "", False
            bad = "a service keeps restarting after the restart"
        prev = None if lost else apps
    return bad[:160], bool(want) and not bad


def apply_one(it: dict, tool: dict, g: dict, run=sh_run, *, dormant: bool = False, lock=None, still_dormant=None) -> dict:
    """status: fixed / rolled_back / failed / unknown. Read back version + self-check; on failure roll back (no rollback steps = report failure only).
    dormant = dev-harness dormant (caller decides); tool.pm2_mutate = this swaps the pm2 daemon: all inside the pm2 mutate lock, no lock = before_effect failure, retry next round;
    while waiting others may have touched pm2 / dev-harness may have woken: after locking re-read the version and re-check dormancy (still_dormant); mismatch = before_effect failure, never overwrite from a stale plan."""
    prev, to = it["cur"], it["to"]
    res = {"key": f"{it['host']}|global|{it['name']}|{prev}->{to}", "name": it["name"], "from": prev, "to": to,
           "host": it["host"], "level": it["level"]}
    if dev_harness_owned(tool) and not dormant:   # backstop: plan never marks it auto while dev-harness is awake; no path may then run a pm2 / node upgrade command
        return {**res, "status": "failed", "before_effect": True, "detail": HANDOFF_DETAIL}
    if probe(tool, run) != prev:
        return {**res, "status": "failed", "before_effect": True, "detail": "installed version does not match the scan; not touching it"}   # unreadable lands here too: retry next round
    if dev_harness_owned(tool) and still_dormant is not None and not still_dormant():   # cached dormancy of this round is stale (dev-harness awake again): touch neither node nor pm2
        return {**res, "status": "failed", "before_effect": True, "detail": "dev-harness is awake again; nothing done (node / pm2 go back to dev-harness)"}

    def body() -> tuple[bool, str]:
        ok, d = _steps(tool, "upgrade", to, prev, run)
        if not ok:
            return False, d
        got = probe(tool, run)
        if got != to:
            return False, f"read back {got or 'unreadable'} != {to}"
        for sc in tool.get("selfcheck", []):
            rc, out = run(sc, 120)
            if rc != 0:
                return False, f"self-check {' '.join(sc)[:60]} rc={rc}: {out.strip()[-120:]}"
        return _steps(tool, "post", to, prev, run)

    def attempt() -> dict:
        want: dict[str, int] = {}
        if tool.get("pm2_save"):
            why, want = _pm2_save(run)
            if why:   # neither software nor daemon touched: no rollback (it would restart the daemon and restore a stale dump)
                return {**res, "status": "failed", "before_effect": True, "detail": f"{why}; nothing done"}
        ok, detail = body()
        if ok:
            lost, blind = _pm2_back(want, run)
            if blind:   # cannot judge ≠ services lost: no rollback (it would restart the whole set again)
                return {**res, "status": "unknown", "after": probe(tool, run), "detail": f"{it['name']} {prev} -> {to} installed and restarted, but the process table cannot be read back; not rolled back; needs a human"}
            if lost:
                ok, detail = False, lost
        if ok:
            return {**res, "status": "fixed", "detail": f"{it['name']} {prev} → {to}"}
        if tool.get("rollback"):
            rok, rd = _steps(tool, "rollback", to, prev, run)
            back = probe(tool, run)
            lost, blind = _pm2_back(want, run)
            if blind:
                lost = "cannot read back the process table"
            if rok and back == prev and not lost:
                return {**res, "status": "rolled_back", "detail": f"{detail}; rolled back to {prev}"}
            return {**res, "status": "unknown", "after": back, "detail": f"{detail}; rollback also failed ({rd or lost or 'read back ' + back}); needs a human"}
        return {**res, "status": "failed", "detail": f"{detail}; no rollback steps for this tool; needs a human"}

    if not tool.get("pm2_mutate"):
        return attempt()
    from . import pm2lock
    try:
        with (lock or pm2lock.mutate_lock)(why=f"swscan {it['name']} {prev}->{to}") as got:
            if not got:
                return {**res, "status": "failed", "before_effect": True, "detail": f"{pm2lock.BUSY_TEXT}; nothing done this tick, retry next round"}
            if still_dormant is not None and not still_dormant():
                return {**res, "status": "failed", "before_effect": True, "detail": "dev-harness woke up while waiting for the lock; nothing done (pm2 goes back to dev-harness)"}
            if probe(tool, run) != prev:
                return {**res, "status": "failed", "before_effect": True, "detail": "installed version changed while waiting for the lock, does not match the scan; nothing done"}
            return attempt()
    except pm2lock.LockError as e:
        return {**res, "status": "failed", "before_effect": True, "detail": f"cannot open the pm2 mutate lock; nothing done: {e}"[:200]}


def default_swap(host: str) -> dict:
    """After a node upgrade, move the pm2 daemon onto the new node (pm2swap graph; only records "would swap" while procguard's mode doesn't act).
    The swap logs to stderr (never pollute the stdout of `swscan --json --global`)."""
    from . import procguard
    return procguard.swap_after_node(host, out=lambda *a: print(*a, file=sys.stderr))


def swap_result(host: str, swap_apply) -> dict:
    """pm2swap result → one global upgrade result (swapped→fixed / recovered→rolled_back / failed→unknown / others (untouched / observation / waiting for lock)→skipped, not pushed)."""
    try:
        res = swap_apply(host)
    except Exception as e:   # daemon swap blew up: side effects may have happened → unknown (no rerun)
        res = {"status": "failed", "detail": f"{type(e).__name__}: {e}", "from": "", "to": ""}
    st = {"swapped": "fixed", "recovered": "rolled_back", "failed": "unknown"}.get(res.get("status"), "skipped")
    return {"key": f"{host}|global|pm2-daemon|{res.get('from', '')}->{res.get('to', '')}", "name": "pm2-daemon", "status": st,
            "from": res.get("from", ""), "to": res.get("to", ""), "host": host, "detail": f"pm2 daemon Node swap: {res.get('status')} {res.get('detail', '')}"[:240]}


def run_global(host: str, cfg: dict, *, run=sh_run, path: Path | None = None, apply: bool = False,
               brew_plan=None, brew_apply=None, swap_apply=None) -> dict:
    """Plan one round; act only with apply=True (only auto items, only when host is in auto_hosts). A (host, tool,
    from->to) that was tried and failed is not retried.
    Returns {plan, results, asked}: asked = all items currently awaiting notice (major / scan-only / in use / brew error).
    "Notify once per item" is recorded by the pusher (fleet's push_global) after a successful push, never here: if the
    remote recorded it first and then ssh dropped / the push failed, the reminder would be lost forever."""
    g = cfg.get("global", {})
    path = path or state_file()
    if swap_apply is None and run is sh_run:   # only a real run (not a test-injected run) wires in moving the pm2 daemon to the new node
        swap_apply = default_swap
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(path.with_suffix(".lock"), "w")   # scheduled vs manual run: the later one only scans; two processes must never both decide "not tried" and upgrade twice
    owner = True
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        owner = apply = False   # no lock: read-only, does not even write the state file (would overwrite the holder's `started`)
    try:
        return _run_global_locked(host, cfg, g, path, run, apply, brew_plan, brew_apply, owner, swap_apply)
    finally:
        lock.close()


def _run_global_locked(host: str, cfg: dict, g: dict, path: Path, run, apply: bool, brew_plan, brew_apply, owner: bool = True,
                       swap_apply=None) -> dict:
    st = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    tried = st.get("tried", {})
    tainted: dict[str, str] = st.get("tainted", {})   # {dependency: version installed then}: a failed upgrade may have touched them
    taint_by: dict[str, str] = st.get("taint_by", {})   # {dependency: tried key of the upgrade that recorded it}
    # Tools with an unclear result (unknown / interrupted `started`) are held by "host|ns|name": that upgrade may have
    # moved it to a third version, which a tried lookup by installed version would miss. Value = version installed
    # afterwards (from readback); "" = unreadable, next run uses the then-installed version as baseline.
    # Installed == baseline -> never auto-upgraded; changed -> a human handled it, released.
    held: dict[str, str] = st.get("held", {})
    # Results acted on in the last RECENT_DAYS days (each with a unique rid) are returned every round and fleet
    # dedupes by rid: if ssh drops / fleet times out after an upgrade, the next round still delivers it
    # (at-least-once) instead of riding this stdout only once
    recent: list[dict] = [r for r in st.get("recent", []) if time.time() - r.get("ts", 0) < RECENT_DAYS * 86400]
    from . import swscan_brew as BR
    items = plan_global(host, cfg, run) + (brew_plan or BR.plan_brew)(host, cfg, run)   # stage 8: brew packages follow the same rule
    dormant = devharnesscut.is_dormant(cfg, real=True)
    results, asks = [], []

    def save() -> None:
        if not owner:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"tried": tried, "tainted": tainted, "taint_by": taint_by, "rebase": sorted(rebase), "held": held,
                                   "recent": recent}, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)

    def tried_key(ns: str, name: str, cur: str) -> str:
        """Same tool, same installed version, tried and failed = no further auto attempts whatever new target upstream
        ships (a different `to` must not bypass this); retried only after a human changed the version."""
        pre = f"{host}|{ns}|{name}|{cur}->"
        return next((k for k in tried if k.startswith(pre)), "")

    def keep(r: dict) -> None:
        recent.append({**r, "rid": f"{r['key']}@{time.time():.0f}#{uuid.uuid4().hex[:8]}", "ts": time.time()})   # unique per result

    # brew packages tried without success (failed / unknown / started), and the deps that failed upgrade may have
    # touched: packages depending on them are not upgraded this round, nor are they upgraded on their own -- brew
    # upgrade would retry them by proxy, and side effects with an unclear result are never re-run
    brew_items = {it["name"]: it for it in items if it.get("eco") == "brew"}
    brew_bad: set[str] = set()
    swap_bad = False   # pm2 daemon Node swap failed / just recovered: no pm2 software upgrade this round
    held_now: set[str] = set()   # host|ns|name held this round because of an unclear result
    for it in items:
        hk = f"{host}|{'brew' if it.get('eco') == 'brew' else 'global'}|{it['name']}"
        if hk not in held or not it.get("cur"):
            continue
        if not held[hk]:
            held[hk] = it["cur"]   # readback failed: use what is installed now as baseline, never mistaking that upgrade's change for human action
        if held[hk] == it["cur"]:
            held_now.add(hk)
            brew_bad.add(it["name"]) if it.get("eco") == "brew" else None
        else:
            held.pop(hk)   # release only on an observed version change; not in the plan = keep as is

    # A failed (or interrupted) brew upgrade may have touched its deps: before upgrading, deps (installed versions) are
    # persisted as tainted together with `started`, and cleared only on success; a dep whose installed version is
    # unchanged is never auto-upgraded (no re-running unclear side effects) until its version changes (human action)
    for it in brew_items.values():
        if tried_key("brew", it["name"], it["cur"]):
            brew_bad.add(it["name"])
    rebase = set(st.get("rebase", []))   # keys of upgrades that failed / were interrupted last round: they may have changed dep versions (readback may have failed too)
    for d, k in taint_by.items():   # -> re-baseline once at the current version, never treating that upgrade's change as "handled by a human"
        if (tried.get(k) == "started" or k in rebase) and d in brew_items and d in tainted:
            tainted[d] = brew_items[d]["cur"]
    rebase = {k for k in rebase if any(v == k and d not in brew_items for d, v in taint_by.items())}   # keys whose deps are not in this round's plan are kept for later
    for d, ver in list(tainted.items()):
        if d in brew_items and brew_items[d]["cur"] == ver:
            brew_bad.add(d)
        elif d in brew_items:   # release only on an observed version change; brew unreadable / no longer outdated = keep (harmless)
            tainted.pop(d)
            taint_by.pop(d, None)
    # leftover `started` no longer in the plan (likely upgraded, interrupted before recording): report unknown once for a human readback, never drop silently
    planned = {f"{host}|{'brew' if it.get('eco') == 'brew' else 'global'}|{it['name']}|{it['cur']}->{it['to']}" for it in items}
    for k, v in list(tried.items()) if apply else []:
        if v == "started" and k.startswith(host + "|") and k not in planned:
            tried[k] = "unknown"
            _, ns_, name, ft = k.split("|", 3)
            frm, to = ft.split("->", 1)
            keep({"key": k, "name": name, "eco": "brew" if ns_ == "brew" else "", "from": frm, "to": to, "status": "unknown",
                  "detail": "last auto-upgrade was interrupted and is no longer pending (probably upgraded); result not recorded, please read back"})
    for it in items:
        ns = "brew" if it.get("eco") == "brew" else "global"   # brew and the same-named global tool (gh) are tracked separately so they do not suppress each other
        if it["action"] in ("ask", "scan_only", "busy") or (ns == "brew" and it["action"] == "error"):
            asks.append(it)
        elif it["action"] == "auto" and apply and host in g.get("auto_hosts", []) and host not in g.get("scan_only_hosts", []):
            key = f"{host}|{ns}|{it['name']}|{it['cur']}->{it['to']}"
            old = tried_key(ns, it["name"], it["cur"])
            if old and tried[old] == "started":   # last upgrade interrupted midway (outer timeout / ssh drop): unclear, report unknown once (skipped is not pushed)
                tried[old] = "unknown"
                keep({"key": old, "name": it["name"], "eco": it.get("eco", ""), "from": it["cur"], "to": old.split("->", 1)[1],
                      "status": "unknown", "detail": "last auto-upgrade was interrupted, result unclear; needs a human (no automatic retry)"})
                continue
            hk = f"{host}|{ns}|{it['name']}"
            if not old and hk in held_now:
                results.append({"key": key, "name": it["name"], "status": "skipped",
                                "detail": f"last auto-upgrade result unclear; installed {it['cur']} is the version after it; left for a human (auto again only after a human changes the version)"})
                continue
            if old:
                results.append({"key": key, "name": it["name"], "status": "skipped", "detail": f"already tried automatically ({tried[old]}); left for a human"})
                continue
            if swap_bad and ns == "global" and it["name"] == "pm2":
                results.append({"key": key, "name": it["name"], "status": "skipped", "detail": "pm2 daemon swap failed / was just recovered / only recorded during observation this round: not upgrading pm2 (it would restart the daemon again), left to a human"})
                continue
            dep_bad = sorted(({it["name"]} | set(it.get("deps", []))) & brew_bad) if ns == "brew" else []
            if dep_bad:
                results.append({"key": key, "name": it["name"], "status": "skipped",
                                "detail": f"{','.join(dep_bad)} took part in an unsuccessful (failed / unknown) auto-upgrade; not retried by proxy, left for a human"})
                continue
            # fresh check right before acting (earlier upgrades may take long): target + outdated deps upgrade would drag along
            stale_deps = [d for d in it.get("deps", []) if d in brew_items]
            if ns == "brew" and (why := BR.busy_now(cfg.get("brew", {}), [it["name"], *stale_deps], run)):
                results.append({"key": key, "name": it["name"], "status": "skipped", "detail": why})
                continue
            pre = {d: brew_items[d]["cur"] for d in it.get("deps", []) if d in brew_items and d not in tainted} if ns == "brew" else {}
            tainted.update(pre)
            taint_by.update({d: key for d in pre})
            held[hk] = ""   # persisted with `started`: if interrupted, next run holds it at the then-installed version
            tried[key] = "started"   # persist first: killed by outer timeout / ssh drop = treated as tried (unclear) next run, never re-run
            save()
            try:
                r = ((brew_apply or BR.apply_brew)({**it, "dep_to": {d: brew_items[d]["to"] for d in stale_deps}}, cfg, run)
                     if ns == "brew" else apply_one(it, tool_for(g, it["name"], host), g, run, dormant=dormant,
                                          still_dormant=lambda: devharnesscut.is_dormant(cfg, real=True)))
            except Exception as e:   # side effects may have happened -> unknown, no retry
                r = {"key": key, "name": it["name"], "status": "unknown", "detail": f"{type(e).__name__}: {e}"[:200]}
            if r.get("status") == "unknown":
                held[hk] = r.get("after", "")
            else:
                held.pop(hk, None)
            if r.get("before_effect"):   # pre-check failed, nothing done: drop `started` / pre-recorded deps and retry next run; not an unclear result
                tried.pop(key, None)
                brew_bad.add(it["name"]) if ns == "brew" else None   # its dependents are not upgraded this round either (upgrade would touch it and bypass the check)
                for d in pre:
                    tainted.pop(d, None)
                    taint_by.pop(d, None)
            elif r["status"] != "fixed":
                tried[key] = r["status"]
                if ns == "brew":
                    brew_bad.add(it["name"])
                    brew_bad.update(pre)
                    rebase.add(key)   # next run re-baselines deps at their then-installed versions (readback may fail; `also` is not relied on)
            else:
                tried.pop(key, None)
                for d in pre:
                    tainted.pop(d, None)
                    taint_by.pop(d, None)
            keep(r)
            save()      # persist the node result first: the daemon swap takes minutes; an interruption must not turn the read-back node upgrade into "unknown"
            if r.get("status") == "fixed" and it["name"] == "node" and ns == "global" and swap_apply:
                sr = swap_result(host, swap_apply)    # node upgraded → move the pm2 daemon over in the same round (restore from the archive on failure); result goes into the same summary
                keep(sr)
                if sr["status"] != "fixed":
                    swap_bad = True                  # daemon not swapped / recovered once / only recorded "would swap" (observation): no pm2 software upgrade may touch it this round
                save()
    save()
    return {"plan": items, "results": results + recent, "asked": asks}


RECENT_DAYS = 7
MAX_ASKS = 12   # max pending notices per push; the rest are not marked notified and go out next round (never truncate and call it pushed)


def ask_key(host: str, a: dict) -> str:
    k = f"{host}|{'brew:' if a.get('eco') == 'brew' else ''}{a['name']}|{a['to']}|{a['action']}"
    return k + (f"|{a.get('detail', '')[:60]}" if a["action"] == "error" else "")


BODY_MAX = 1500    # the push channel (Bark) truncates at 1500 chars: keep the body within it rather than be cut silently
ASK_BUDGET = 900   # max chars for pending notices; what does not fit is not marked notified and goes out next round


# Push text below (titles / line labels) is read by the owner on the phone: Chinese by design.
def ask_line(a: dict) -> str:
    e = "brew " if a.get("eco") == "brew" else ""
    return (f"[ask] {e}{a['name']} {a['cur']} → {a['to']}(大版本,回复我「升」才动)" if a["action"] == "ask" else
            f"[在用没升] {e}{a['name']} {a['cur']} → {a['to']}({a['detail'][:80]})" if a["action"] == "busy" else
            f"[出错] {e}{a['name']}:{a['detail'][:120]}(本轮 brew 没扫成,不等于没新版)" if a["action"] == "error" else
            f"[只扫不升] {e}{a['name']} {a['cur']} → {a['to']}(该机只当模型载体,报给 dev-harness)")


def fit_asks(fresh: list[dict]) -> list[dict]:
    """Pending notices that fit in one push by count (MAX_ASKS) and chars (ASK_BUDGET); at least one."""
    shown, used = [], 0
    for a in fresh[:MAX_ASKS]:
        n = len(ask_line(a)) + 1
        if shown and used + n > ASK_BUDGET:
            break
        shown.append(a)
        used += n
    return shown


def global_text(host: str, rep: dict, more: int = 0) -> tuple[str, str]:
    """Body <= BODY_MAX: pending notices first (already cut by fit_asks); action results after, overflow noted as "N more in fleet.log" (full text in fleet.json)."""
    done = [r for r in rep["results"] if r["status"] == "fixed"]
    bad = [r for r in rep["results"] if r["status"] in ("rolled_back", "failed", "unknown")]
    asks = rep["asked"]
    title = f"🧰 全局软件[{host}]:自动升 {len(done)} / 未成 {len(bad)} / 待拍板/待告知 {len(asks) + more}"
    lines = [ask_line(a) for a in asks]
    if more:
        lines.append(f"…另 {more} 条待告知下轮接着推")
    res = bad + done
    for k, r in enumerate(res):
        ln = f"[{r['status']}] {r['name']} — {r['detail'][:160]}"
        tail = f"…另 {len(res) - k} 条结果见 server 的 swscan/fleet.log(每条逐行)"
        if len("\n".join(lines + [ln, tail])) > BODY_MAX:
            lines.append(tail)
            break
        lines.append(ln)
    return title, "\n".join(lines)


def push_global(hosts: dict, push, state: dict | None = None, now: float | None = None) -> list[str]:
    """Each fleet round: per host with action results (skipped excluded) or not-yet-notified pending items -> one swscan.risk push.
    state (stored in fleet.json; the caller passes and saves it): asked = keys notified successfully (recorded only on
    push success; keys no longer present are cleared, so they are notified again if they reappear);
    pending = bodies of action results that failed to push, retried next round."""
    import hashlib
    st = state if state is not None else {}
    asked, pending = st.setdefault("asked", {}), st.setdefault("pending", {})
    out = []
    for k, (t, b, rid) in sorted(pending.items()):   # retry action results that failed to push last round first
        res = push(t, b, "swscan.risk", f"{rid}-{int(now or time.time())}")   # new rid per retry: reusing it would replay the first failed receipt from the executor
        out.append(res)
        if res in ("succeeded", "unknown"):
            pending.pop(k)
    for hid, h in hosts.items():
        if not h.get("ok"):
            continue
        gl = h.get("global") or {}
        cur = {ask_key(hid, a): a for a in gl.get("asked", [])}
        for k in [k for k in asked if k.startswith(hid + "|") and k not in cur]:
            asked.pop(k)
        fresh = [a for k, a in cur.items() if k not in asked]
        shown = fit_asks(fresh)
        acted = [r for r in gl.get("results", []) if r["status"] != "skipped"]
        if not (acted or shown):
            continue
        t, b = global_text(hid, {"results": acted, "asked": shown}, len(fresh) - len(shown))
        # rid includes the time: a notice that disappears and reappears (asked cleared) must really push, not be treated as a replay
        rid = "swscanglobal-" + hashlib.sha256((hid + t + b + str(int(now or time.time()))).encode()).hexdigest()[:16]
        res = push(t, b, "swscan.risk", rid)
        out.append(res)
        if res in ("succeeded", "unknown"):
            asked.update({ask_key(hid, a): a.get("cur", "") for a in shown})
        elif acted:   # pending notices stay un-notified and go out next round anyway; only action results are stored for retry
            t2, b2 = global_text(hid, {"results": acted, "asked": []})
            pending[f"{hid}#{rid}"] = [t2, b2, rid + "r"]
    return out
