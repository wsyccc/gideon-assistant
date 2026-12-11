# -*- coding: utf-8 -*-
"""swscan stage 3: one daily round on the server runs `swscan --json` on each host over ssh, aggregates into
fleet.json, and pushes new critical/high findings via Bark (with pasteable commands). Host list = config/swscan.toml
[[fleet]]. Remote not installed / unreachable = ok=False for that host, reported as such; an optional host (mac)
being unreachable only drops it from the heartbeat and does not count as a failure."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import time
from pathlib import Path

from . import swscan as SW
from .logship import state_root

SEVERE = ("critical", "high")


def fleet_file() -> Path:
    return state_root() / "swscan" / "fleet.json"


def sh_run(argv: list[str], timeout: int = 900) -> tuple[int, str]:
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout if p.stdout.strip() else p.stderr


def sh_run_in(argv: list[str], stdin: str | None = None, timeout: int = 120) -> tuple[int, str]:
    p = subprocess.run(argv, input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout if p.stdout.strip() else p.stderr


def _inventory_ssh(m: dict) -> dict:
    """Router ssh args (key path) live in ssh_json (not in the repo), host appended at the end; other hosts use the ssh field directly."""
    if m.get("ssh_json"):
        base = json.loads(Path(m["ssh_json"]).expanduser().read_text())["argv"]
        return {**m, "ssh": [*base, m["host"]]}
    return m


def scan_host(m: dict, run=sh_run, local_scan=None, fixer=None, global_runner=None, remote_run=None, fetch=None, cfg=None) -> dict:
    """{ok, error, report}. Remote rc=1 only means high-severity findings / source failures; the JSON is still valid.
    m.inventory = host that cannot carry a clone: the server pulls a read-only version inventory over ssh and compares
    on the server (swscan_remote, report only)."""
    sync = None
    try:
        if m.get("inventory"):
            from . import swscan_remote as RM
            return {"ok": True, "error": "", "report": RM.scan_remote(_inventory_ssh(m), remote_run or sh_run_in, cfg or SW.load_config(),
                                                                       **({"fetch": fetch} if fetch else {}))}
        if m.get("local"):
            rep = (local_scan or (lambda: SW.scan(Path.home(), get=SW.live_get())))()
            if m.get("autofix"):
                rep["fix"] = fixer(m["id"], rep) if fixer else _default_fix(m["id"], rep)
            if global_runner or local_scan is None:   # fake scan injected without a global_runner = a test: do not run the real one (network / subprocesses)
                rep["global"] = (global_runner or _default_global)(m["id"], bool(m.get("autofix")))
            return {"ok": True, "error": "", "report": rep}
        ssh = [os.path.expanduser(x) for x in m["ssh"]]
        repo = m.get("repo", "~/Personal/Gideon")
        sync = sync_clone(ssh, repo, run) if m.get("autopull") else None   # stage 8: catch up with main first instead of scanning with stale code
        trusted = sync is None or sync["ok"]   # sync failed (dirty / behind / broken venv) = code unverified: scan only, no actions
        flags = (" --fix" if m.get("autofix") else (" --global-apply" if m.get("global_apply") else "")) if trusted else ""
        cmd = f"cd {repo} && bin/gideon-dev swscan --json --global{flags}"
        rc, out = run([*ssh, cmd], **({"timeout": 3600} if flags else {}))   # the first brew upgrade round can take long
        start = 0 if out.startswith("{\n") else out.find("\n{\n") + 1   # top-level JSON `{` is on its own line; argparse usage lines do not count
        if start <= 0 and not out.startswith("{\n"):
            return {"ok": False, "error": f"rc={rc} no swscan JSON (remote clone too old / not installed?): {out.strip()[-200:]}", "report": None, "sync": sync}
        return {"ok": True, "error": "", "report": json.loads(out[start:]), "sync": sync}
    except Exception as e:  # one host failing does not sink the round; any sync result is still returned (so sync alerts are not swallowed)
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300], "report": None, "sync": sync}


SYNC_SH = r"""cd {repo} || {{ echo "SYNC no-repo - -1"; exit 3; }}
b=$(git rev-parse --abbrev-ref HEAD)
git fetch -q origin main || {{ echo "SYNC fetch-failed $b -1"; exit 6; }}
n() {{ git rev-list --count HEAD..origin/main; }}
[ "$b" = main ] || {{ echo "SYNC branch $b $(n)"; exit 4; }}
[ -z "$(git status --porcelain -uno)" ] || {{ echo "SYNC dirty $b $(n)"; exit 5; }}
before=$(git rev-parse HEAD)
git merge --ff-only -q origin/main || {{ echo "SYNC ff-failed $b $(n)"; exit 6; }}
after=$(git rev-parse HEAD)
# local main has commits origin/main lacks = not running main's code, untrusted (even if ff succeeded and behind is 0)
[ "$(git rev-list --count origin/main..HEAD)" = 0 ] || {{ echo "SYNC ahead $b $(n) $before $after"; exit 6; }}
# deps changed, or the venv itself is invalid (after a failed ensure the code is already new; diff alone is not enough) -> ensure, then check
if {{ [ "$before" != "$after" ] && git diff --name-only "$before" "$after" | grep -qxE '\.python-version|requirements-dev\.txt|requirements-runtime\.txt'; }} || ! bin/gideon-venv check >/dev/null 2>&1; then
  {{ bin/gideon-venv ensure >/dev/null 2>&1 && bin/gideon-venv check >/dev/null 2>&1; }} || {{ echo "SYNC venv-failed $b $(n) $before $after"; exit 7; }}
fi
echo "SYNC ok $b $(n) $before $after"
"""


def sync_clone(ssh: list[str], repo: str, run) -> dict:
    """Bring the remote clone up to origin/main (same criteria as autosync: ff only on main with a clean tracked tree;
    venv ensure when deps changed). Returns {ok, status, behind, pulled, head, detail}. ok = pulled and no longer
    behind; unreachable / unrecognized output = status=error.
    Never resets or discards changes: dirty / not on main / cannot ff are only reported; run_fleet pushes them to the owner."""
    try:
        rc, out = run([*ssh, SYNC_SH.format(repo=repo)], timeout=1800)
    except Exception as e:
        rc, out = 255, f"{type(e).__name__}: {e}"
    line = next((ln for ln in reversed(out.splitlines()) if ln.startswith("SYNC ")), "")
    p = line.split()
    if len(p) < 4:
        return {"ok": False, "status": "error", "behind": -1, "pulled": False, "head": "",
                "detail": f"rc={rc} sync script returned no result: {out.strip()[-160:]}"}
    status, behind = p[1], int(p[3]) if p[3].lstrip("-").isdigit() else -1
    before, after = (p[4], p[5]) if len(p) >= 6 else ("", "")
    return {"ok": status == "ok" and behind == 0, "status": status, "behind": behind, "pulled": bool(before) and before != after,
            "head": (after or before)[:8], "branch": p[2],
            "detail": {"ok": "up to date with main" + (f" ({before[:8]}->{after[:8]})" if before != after else ""),
                       "dirty": "uncommitted changes in the worktree, not pulled", "branch": f"not on main (on {p[2]}), not pulled",
                       "ff-failed": "cannot fast-forward (diverged local commits?)", "ahead": "local main has commits origin/main lacks",
                       "fetch-failed": "git fetch failed",
                       "venv-failed": "venv invalid and bin/gideon-venv ensure cannot fix it", "no-repo": f"{repo} does not exist"}.get(status, status)
                      + (f", {behind} commits behind origin/main" if behind > 0 else "")}


def _default_fix(host: str, rep: dict) -> list[dict]:
    from . import swscan_fix as FX
    cfg = SW.load_config()
    return FX.fix_local(host, rep, cfg, recheck=FX.default_recheck(cfg))


def _default_global(host: str, apply: bool) -> dict:
    from . import swscan_global as GL
    return GL.run_global(host, SW.load_config(), apply=apply)


def _upgrade_cmd(f: dict, env: str) -> str:
    pkg = f["package"]
    if SW.MAL_MARK in f.get("action", ""):   # malicious-version marker set by swscan / swscan_sw / swscan_src actions
        return f"{env}/bin/python -m pip uninstall -y {shlex.quote(pkg)}"
    return f"{env}/bin/python -m pip install -U {shlex.quote(pkg)}"


def severe_findings(host: str, rep: dict) -> list[dict]:
    """Flatten critical/high into {key, host, where, severity, text, cmd}; cmd is a remediation command runnable on that host.
    Findings already auto-remediated (rep['fix'] fixed/removed) no longer count, so they are not pushed again."""
    from .swscan_fix import fixed_keys
    done = fixed_keys(rep.get("fix", []))
    out = []
    for e in rep.get("envs", []):
        for f in e.get("findings", []):
            if f["severity"] in SEVERE and f"{host}|{e['path']}|{f['id']}|{f['package']}|{f['version']}" not in done:
                out.append({"key": f"{host}|{e['path']}|{f['id']}|{f['package']}|{f['version']}", "host": host,
                            "where": e["path"], "owner": e["owner"], "severity": f["severity"],
                            "pkg_key": (host, f["package"], f["version"]), "pkg_label": f"{f['package']}=={f['version']}",
                            "text": f"{f['id']} {f['package']}=={f['version']}({e['owner']}) → {f['action']}",
                            "cmd": _upgrade_cmd(f, e["path"])})
    for c in rep.get("software", []):
        for f in c.get("findings", []):
            if f["severity"] in SEVERE:
                cmd = f"sudo apt-get install --only-upgrade {shlex.quote(f['package'])}" if c["kind"] == "apt" else ""
                steps = f.get("steps", "")
                out.append({"steps": steps, "key": f"{host}|{c['kind']}|{c['where']}|{f['id']}|{f['package']}|{f['version']}",
                            "host": host, "where": c["where"], "owner": c.get("owner", "personal"), "severity": f["severity"],
                            "pkg_key": (host, c["kind"], f["package"], f["version"]), "pkg_label": f"{c['kind']}:{f['package']}=={f['version']}",
                            "text": f"{f['id']} {c['kind']}:{f['package']}=={f['version']} → {f['action']}", "cmd": cmd})
    return out


def alert_text(items: list[dict], machines: dict, total: int | None = None) -> tuple[str, str]:
    """Merge by (host, package, version): a package hit in many envs takes one line stating env and advisory counts;
    first 8 packages + totals. total = all current high-severity findings (incl. already pushed), so the title reads
    "N new / M total" (avoids flooding, e.g. a first mac round with ~1000 findings).
    Title and lines are read by the owner on the phone: Chinese by design."""
    groups: dict[tuple, dict] = {}
    for i in items:
        g = groups.setdefault(i["pkg_key"], {"items": [], "envs": set(), "sev": "high", "cmd": i["cmd"], "host": i["host"], "steps": i.get("steps", "")})
        g["items"].append(i)
        g["envs"].add(i["where"])
        if i["severity"] == "critical":
            g["sev"] = "critical"
    ordered = sorted(groups.values(), key=lambda g: (g["sev"] != "critical", -len(g["envs"])))
    crit = any(g["sev"] == "critical" for g in ordered)
    tot = f"(共 {total} 条)" if total and total != len(items) else ""
    title = f"{'🚨' if crit else '⚠️'} 软件漏洞:新增 {len(items)} 条高危 / {len(ordered)} 个包{tot}(swscan)"
    lines = []
    for g in ordered[:8]:
        first = g["items"][0]
        ids = sorted({i["text"].split(" ", 1)[0] for i in g["items"]})
        lines.append(f"[{g['host']}] {first['pkg_label']} {g['sev']} {len(ids)} 条公告 · {len(g['envs'])} 个环境({ids[0]}{'…' if len(ids) > 1 else ''})")
        if g["steps"]:   # report-only hosts (inventory): human-readable upgrade steps instead of an ssh command
            lines.append("  升级步骤:" + g["steps"])
        elif g["cmd"] and len(g["envs"]) == 1:
            m = machines.get(g["host"], {})
            lines.append("  " + (g["cmd"] if m.get("local") else " ".join(shlex.quote(x) for x in m.get("ssh", [])) + " " + shlex.quote(g["cmd"])))
    if len(ordered) > 8:
        lines.append(f"…另 {len(ordered) - 8} 个包见 fleet.json")
    return title, "\n".join(lines)


def run_fleet(cfg: dict | None = None, *, run=sh_run, local_scan=None, fixer=None, global_runner=None, push=None, path: Path | None = None,
              now: float | None = None, handoff=None, remote_run=None, fetch=None) -> dict:
    """Scan all hosts -> write fleet.json -> push new findings (each once; pushed again if it reappears after a fix).
    One round at a time (fleet.lock): if scheduled and manual runs collide, the later one errors out, so two rounds
    never overwrite each other's fleet.json or act twice."""
    import fcntl
    path = path or fleet_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError(f"another swscan --fleet round is running ({path.with_suffix('.lock')}); skipping this one") from None
        return _run_fleet_locked(cfg, path, run, local_scan, fixer, global_runner, push, now, handoff, remote_run, fetch)


def _run_fleet_locked(cfg, path: Path, run, local_scan, fixer, global_runner, push, now, handoff, remote_run, fetch) -> dict:
    cfg = cfg or SW.load_config()
    machines = {m["id"]: m for m in cfg.get("fleet", [])}
    prev = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    now = time.time() if now is None else now
    hosts: dict[str, dict] = {}
    for hid, m in machines.items():
        r = scan_host(m, run, local_scan, fixer, global_runner, remote_run, fetch, cfg)
        if r["ok"]:
            rep = r["report"]
            hosts[hid] = {"ok": True, "ts": now, "error": "", "bad_sources": rep.get("bad_sources", []),
                          "findings": severe_findings(hid, rep), "envs": len(rep.get("envs", [])),
                          "software": len(rep.get("software", [])), "fix": rep.get("fix", []),
                          "global": rep.get("global", {"plan": [], "results": [], "asked": []}),
                          "brew": sorted(f"{c['name']} {c['version']}" for c in rep.get("software", []) if c.get("kind") == "brew")}
        else:  # on failure keep the last good result (ts = last success); never read as "no vulnerabilities"
            old = prev.get("hosts", {}).get(hid, {})
            hosts[hid] = {"ts": 0, "findings": [], "envs": 0, "software": 0, "bad_sources": [], **old,
                          "ok": False, "error": r["error"], "optional": bool(m.get("optional"))}
        hosts[hid]["sync"] = r.get("sync")
    # Remotes return the last 7 days of action results every round (at-least-once): dedupe by rid. Push and handoff
    # keep separate `seen` sets -- push records once handled (failed pushes go to pending); a crashed handoff records
    # nothing, so next round re-sends only this batch to handoff without pushing it again
    seen, seen_ho = ({k: v for k, v in prev.get(n, {}).items() if now - v < 30 * 86400} for n in ("global_seen", "global_seen_handoff"))
    ho_hosts: dict[str, dict] = {}
    fresh_ho: dict[str, float] = {}
    for hid, h in hosts.items():
        gl = h.get("global") if h.get("ok") else None
        if not gl or not gl.get("results"):
            ho_hosts[hid] = h
            continue
        allr = gl["results"]
        ho_res = [r for r in allr if not r.get("rid") or r["rid"] not in seen_ho]
        ho_hosts[hid] = {**h, "global": {**gl, "results": ho_res}}
        fresh_ho.update({r["rid"]: now for r in ho_res if r.get("rid")})
        gl["results"] = [r for r in allr if not r.get("rid") or r["rid"] not in seen]
        seen.update({r["rid"]: now for r in gl["results"] if r.get("rid")})
    alerted = set(prev.get("alerted", []))
    cur = {f["key"]: f for h in hosts.values() for f in h["findings"]}
    new_items = sorted((f for k, f in cur.items() if k not in alerted), key=lambda f: f["severity"] != "critical")
    pushed = ""
    if new_items:
        title, body = alert_text(new_items, machines, len(cur))
        if push is None:
            from .. import notifyclient
            push = notifyclient.push
        # rid includes the body: the same keys with a new body (total changed) must not hit "request_id already used for another request"
        rid = "swscan-" + hashlib.sha256(("|".join(sorted(f["key"] for f in new_items)) + title + body).encode()).hexdigest()[:16]
        pushed = push(title, body, "swscan.risk", rid)
        if pushed in ("succeeded", "unknown"):   # unknown: do not re-run side effects
            alerted |= {f["key"] for f in new_items}
    alerted &= set(cur)
    fixes = [r for h in hosts.values() if h["ok"] for r in h.get("fix", []) if r["status"] != "skipped"]
    fix_pushed = ""
    if fixes:   # notify once about remediations actually performed this round (skipped not pushed; failed findings stay in the alert above)
        from . import swscan_fix as FX
        if push is None:
            from .. import notifyclient
            push = notifyclient.push
        ft, fb = FX.fix_text(fixes)
        fix_pushed = push(ft, fb, "swscan.risk", FX.rid_of(fixes))
    if push is None and any(h.get("global", {}).get("asked") or h.get("global", {}).get("results") for h in hosts.values()):
        from .. import notifyclient
        push = notifyclient.push
    from . import swscan_global as GL
    gl_state = dict(prev.get("global_state", {}))
    if gl_state.get("pending") and push is None:
        from .. import notifyclient
        push = notifyclient.push
    gl_pushed = GL.push_global(hosts, push, gl_state, now)   # stages 6/8: global-software results + pending notices, one push per host; notified / failed state kept in fleet.json
    health, health_pushed = health_alerts(machines, hosts, prev.get("health", {}), now, push)
    rep = {"ts": now, "hosts": hosts, "global_pushed": gl_pushed, "global_state": gl_state, "global_seen": seen, "health": health, "health_pushed": health_pushed, "alerted": sorted(alerted), "pushed": pushed, "fix_pushed": fix_pushed, "new": len(new_items)}
    if handoff is not None:   # stage 5: successful upgrades go to the dev-harness handoff entry + a heartbeat each round; a crash there does not sink the summary
        try:
            rep["handoff"] = handoff(ho_hosts, cfg, now)
        except Exception as e:
            rep["handoff"] = {"error": f"{type(e).__name__}: {e}"[:200]}
    if handoff is not None and "error" not in (rep.get("handoff") or {}):
        seen_ho.update(fresh_ho)
    rep["global_seen_handoff"] = seen_ho
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return rep


FAIL_DAYS = 2   # a host failing this many consecutive (UTC) days -> push the owner (once per failure streak)


def health_alerts(machines: dict, hosts: dict, prev: dict, now: float, push) -> tuple[dict, str]:
    """Stage 8: failures must not live only in fleet.log. (1) a non-optional host failing FAIL_DAYS days in a row;
    (2) an autopull host's clone not caught up with main (dirty / not on main / cannot ff / broken venv / unreachable).
    Each pushed once (per failure streak / per stuck state), reset on recovery. Returns (new health state, push result).
    Push not succeeded (not succeeded/unknown) = not recorded, pushed again next round.
    Alert lines are read by the owner on the phone: Chinese by design."""
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    health, lines, marks = {}, [], []
    for hid, m in machines.items():
        h, st = hosts[hid], dict(prev.get(hid, {}))
        if h["ok"] or m.get("optional"):
            st.pop("fail_days", None), st.pop("fail_alerted", None)
        else:
            prev_days = st.get("fail_days", [])
            yday = time.strftime("%Y-%m-%d", time.gmtime(now - 86400))
            if prev_days and prev_days[-1] not in (day, yday):   # gap (no runs / successes in between) = restart the count; not consecutive
                prev_days, st["fail_alerted"] = [], False
            st["fail_days"] = sorted(set(prev_days) | {day})
            if len(st["fail_days"]) >= FAIL_DAYS and not st.get("fail_alerted"):
                lines.append(f"[{hid}] 巡检连续 {len(st['fail_days'])} 天失败(自 {st['fail_days'][0]}):{h['error'][-200:]}")
                marks.append((hid, "fail_alerted", True))
        sy = h.get("sync")
        if sy is not None and not sy["ok"]:
            sig = f"{sy['status']}|{sy['head']}|{sy['behind']}"
            if st.get("clone_sig") != sig:
                lines.append(f"[{hid}] Gideon clone 没跟上 main:{sy['detail']}。修:ssh {hid} 'cd {m.get('repo', '~/Personal/Gideon')} && git status'")
                marks.append((hid, "clone_sig", sig))
        elif sy is not None:
            st.pop("clone_sig", None)
        health[hid] = st
    pushed = ""
    if lines:
        if push is None:
            from .. import notifyclient
            push = notifyclient.push
        body = "\n".join(lines)
        pushed = push(f"⚠️ swscan 巡检自身出问题:{len(lines)} 项", body, "swscan.risk",
                      "swscanhealth-" + hashlib.sha256((day + body + f"{now:.0f}").encode()).hexdigest()[:16])   # includes the time: a same-day retry after a failure is not a replay
        if pushed in ("succeeded", "unknown"):
            for hid, k, v in marks:
                health[hid][k] = v
    return health, pushed


def ok_overall(rep: dict) -> bool:
    """A non-optional host failing = failure (feeds service-health); an unreachable optional host (mac) does not count."""
    return all(h["ok"] or h.get("optional") for h in rep["hosts"].values())


def summarize(rep: dict) -> str:
    lines = []
    for hid, h in rep["hosts"].items():
        if h["ok"]:
            lines.append(f"{hid}: ok envs {h['envs']} software {h['software']} high {len(h['findings'])}"
                         + (f" failed sources {h['bad_sources']}" if h["bad_sources"] else ""))
        else:
            lines.append(f"{hid}: ❌ {h['error']}" + (" (optional, not a failure)" if h.get("optional") else ""))
        if h.get("sync"):
            lines.append(f"  clone sync: {'ok' if h['sync']['ok'] else '❌'} {h['sync']['detail']}")
        if h["ok"] and h.get("brew"):
            lines.append(f"  brew ({len(h['brew'])}): " + ", ".join(h["brew"]))
        gl = (h.get("global") or {}) if h["ok"] else {}
        for it in gl.get("plan", []):
            if it.get("eco") == "brew" and it["action"] != "auto":
                lines.append(f"  brew pending [{it['action']}] {it['name']} {it['cur']} → {it['to']} {it.get('detail', '')}".rstrip())
        for r in gl.get("results", []):
            lines.append(f"  global upgrade [{r['status']}] {r['name']} — {r['detail']}")
    for hid, h in rep["hosts"].items():
        for r in h.get("fix", []):
            lines.append(f"  autofix [{r['status']}] {r['key']} — {r['detail']}")
    ho = rep.get("handoff")
    if ho:
        lines.append(f"dev-harness handoff: {ho['error']}" if "error" in ho else
                     f"dev-harness handoff: sent {ho['sent']}, done {len(ho['done'])} retry {len(ho['retry'])} invalid {len(ho['invalid'])} "
                     f"broken entry {len(ho['broken'])}; heartbeat {ho['heartbeat'] or 'not sent'}"
                     + (f"; upgraded by dev-harness (Gideon does not touch): {', '.join(ho['owned'])}" if ho.get("owned") else ""))
    if rep.get("health_pushed"):
        lines.append(f"self-health alert push: {rep['health_pushed']}")
    lines.append(f"new findings {rep['new']}, push {rep['pushed'] or 'none'}")
    return "\n".join(lines)
