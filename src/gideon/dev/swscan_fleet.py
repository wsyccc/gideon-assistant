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

from .. import devharnesscut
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
            annotate_local_apt(m["id"], rep)   # server's own apt security packages also get "who upgrades" (same as the ubuntu4 list)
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
                            "where": e["path"], "owner": e["owner"], "severity": f["severity"], "kind": "pip",
                            "pkg": f["package"], "ver": f["version"], "fixed": f.get("fixed", ""),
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
                            "kind": c["kind"], "pkg": f["package"], "ver": f["version"], "fixed": f.get("fixed", ""),
                            **{k: f[k] for k in ("who", "why", "uu") if f.get(k)},
                            "pkg_key": (host, c["kind"], f["package"], f["version"]), "pkg_label": f"{c['kind']}:{f['package']}=={f['version']}",
                            "text": f"{f['id']} {c['kind']}:{f['package']}=={f['version']} → {f['action']}", "cmd": cmd})
    return out


def annotate_local_apt(host: str, rep: dict) -> None:
    """unattended state `_uu` from server's local scan (swscan_sw) → write who / steps / uu onto apt high-severity findings (same criteria as the ubuntu4 list)."""
    from . import swscan_remote as RM
    for c in rep.get("software", []):
        uu = c.pop("_uu", None)
        if c.get("kind") == "apt" and uu is not None:
            RM.annotate_apt(host, c, uu)


AUTO = "自动升"      # state values below appear in the owner push: Chinese by design
WAIT_GRACE = 3 * 3600        # when "last trigger" can't be read: still there this long past the recorded next auto update = one round passed
WAIT_NO_TIMER = 26 * 3600    # even "next" unreadable: assume daily; still there 26h after first seen = one round passed


def _iv_days(uu: dict) -> int:
    """APT::Periodic::Unattended-Upgrade interval (days): "1" / "always" / unreadable = 1. The timer fires daily; unattended installs nothing until the interval is up."""
    iv = str(uu.get("interval") or "1")
    return int(iv) if iv.isdigit() and int(iv) > 1 else 1


def hold_for_unattended(cur: dict, prev: dict, now: float, stale: set = frozenset(),
                        alerted: set = frozenset()) -> tuple[dict, set]:
    """apt security packages unattended-upgrades will install (who=自动升) are not pushed as high severity when first seen, marked 等系统自动更新;
    still there after one round (timer last fired after first seen + (interval-1) days, or past the recorded next time + (interval-1) days + WAIT_GRACE)
    → becomes 要 Alex with the reason from the log. Returns (new wait state {key: {host, first, next, escalated?, why?}}, keys still waiting this round).
    Writes state / wait_until or who / why / reason / steps onto findings in place. Keys no longer present are dropped (installed / version changed).
    stale = hosts whose scan failed / apt list unread this round (old or no result): their wait records stay and keep waiting,
    ⛔ escalating on old data. Already escalated / pushed (alerted) ⛔ go back to waiting (the text would contradict the earlier alert)."""
    from .swscan_remote import when
    state = {k: w for k, w in prev.items() if w.get("host") in stale}
    waiting = set()
    for k, f in cur.items():
        w0 = prev.get(k)
        if f.get("who") != AUTO and not w0:
            continue
        uu = f.get("uu") or {}
        w = dict(w0 or {"host": f["host"], "first": now, "next": uu.get("next")})
        w.setdefault("host", f["host"])
        extra = (_iv_days(uu) - 1) * 86400
        lt, la = uu.get("last_trigger"), uu.get("last_at")
        # a round passed = a result line appeared in the log after first seen (unattended really finished; timer fired but still running / interval not up don't count);
        # fall back to the timer's last trigger only when the log time is unreadable
        ran = bool(la and la > w["first"]) if "last_at" in uu else bool(lt and lt > w["first"] + extra)
        due = (w["next"] + extra + WAIT_GRACE) if w.get("next") else (w["first"] + extra + WAIT_NO_TIMER)
        if w.get("escalated") or k in alerted or (f["host"] not in stale and (ran or now >= due)):
            if not w.get("why"):
                w["why"] = (f"系统自动更新 {when(la or lt)} 跑过了还没装上" if ran
                            else "上次已提醒你手动装,还没装上" if f["host"] in stale or now < due
                            else f"到了该自动更新的时间({when(w['next'] + extra)})还没装上" if w.get("next")
                            else "等了一天还没自动装上")
            w["escalated"] = True
            if f.get("who") == AUTO:   # already rewritten when an old result is reused: don't change again
                f["who"], f["reason"], f["why"] = "要 Alex", uu.get("reason", ""), w["why"]
                f["steps"] = f"{w['why']};在 {f['host']} 上跑:sudo apt-get install --only-upgrade {shlex.quote(_pkg(f))}"
        elif f.get("who") == AUTO:
            waiting.add(k)
            f["state"], f["wait_until"] = "等系统自动更新", (w["next"] + extra) if w.get("next") else None
        state[k] = w
    return state, waiting


def _pkg(i: dict) -> str:
    """Package name; findings written by old versions into fleet.json have no pkg / kind, take it from pkg_label (`kind:pkg==ver` or `pkg==ver`)."""
    return i.get("pkg") or i.get("pkg_label", "?").split(":", 1)[-1].split("==", 1)[0]


def _apt_sec(i: dict) -> bool:
    """apt "pending security update" (APT-SECURITY-*): only these get apt-get --only-upgrade; static advisories / OSV hits on dpkg components keep their action."""
    return i.get("kind") == "apt" and "|APT-SECURITY-" in i.get("key", "")


def _plainline(x: str) -> str:
    return x.replace("`", "")


def _label(i: dict) -> str:
    if _apt_sec(i):
        return f"{i['pkg']} {i['ver']}→{i['fixed']}" if i.get("fixed") else f"{i['pkg']} {i['ver']}"
    if i.get("kind") == "pip":
        return f"{i['pkg'].replace('_', '-')}=={i['ver']}"   # PEP 503: underscore = hyphen; underscored names would be treated as jargon by the plain-language gate
    return f"{i['pkg']} {i['ver']}" if i.get("pkg") else i["pkg_label"]


def alert_text(items: list[dict], machines: dict, total: int | None = None, waiting: list[dict] = ()) -> tuple[str, str]:
    """Title + body pushed to Alex (written per host, so it's clear which machine). Chinese by design.
    The body is written directly in the three parts the plain-language gate (plainout.problem) accepts: 结论 / 发生了什么 (per host: package current→fixed, first 5 + total) /
    要你做什么 (one copyable command line per host; apt merged per host) + one detail line (advisory ids, commands with paths, reasons from the auto-update log)
    -- if it passes it is sent verbatim, ⛔ rewritten into "on the server" / "nothing for you to do". Same (host, package, version) across envs / advisories is merged.
    waiting = packages waiting for the system auto update (not pushed as high; one mention with host and next time). total = all high-severity findings currently needing a human."""
    from .swscan_remote import when
    hosts: dict[str, dict] = {}
    for i in items:
        h = hosts.setdefault(i["host"], {"groups": {}, "crit": False})
        g = h["groups"].setdefault(tuple(i["pkg_key"]), {"items": [], "envs": set(), "sev": "high"})   # read back from fleet.json it is a list
        g["items"].append(i)
        g["envs"].add(i["where"])
        if i["severity"] == "critical":
            g["sev"] = h["crit"] = "critical"
    order = sorted(hosts, key=lambda x: (not hosts[x]["crit"], -len(hosts[x]["groups"]), x))
    npkg = sum(len(h["groups"]) for h in hosts.values())
    crit = any(h["crit"] for h in hosts.values())
    per = " · ".join(f"{x} {len(hosts[x]['groups'])} 个" for x in order)
    tot = f"(共 {total} 条)" if total and total != len(items) else ""
    title = f"{'🚨' if crit else '⚠️'} 软件漏洞:新增 {len(items)} 条高危 / {npkg} 个包({per}){tot}(swscan)"
    what, todo, detail = [], [], []
    for x in order:
        gs = sorted(hosts[x]["groups"].values(), key=lambda g: (g["sev"] != "critical", -len(g["envs"])))
        labels = []
        for g in gs:
            i, ids = g["items"][0], sorted({j["text"].split(" ", 1)[0] for j in g["items"]})
            labels.append(_label(i) + (" 严重" if g["sev"] == "critical" else "")
                          + (f"({len(ids)} 条公告 · {len(g['envs'])} 个环境)" if len(g["envs"]) > 1 or len(ids) > 1 else ""))
            if not _apt_sec(i):
                detail.append(f"{x} {_pkg(i)}:{', '.join(ids[:3])}{'…' if len(ids) > 3 else ''}")
        whys = sorted({g["items"][0].get("why", "") for g in gs if _apt_sec(g["items"][0])} - {""})
        auto_why = [w for w in whys if "自动更新" in w or "自动装上" in w]
        what.append(f"{x}:{'、'.join(labels[:5])}" + (f" 等共 {len(labels)} 个" if len(labels) > 5 else "")
                    + (f";{auto_why[0]}" if auto_why else ";系统自动更新不会装它们(原因见细节)" if whys else ""))
        for w in whys:
            if w not in auto_why:
                detail.append(f"{x} 不会自动装:{w}")
            elif w != auto_why[0]:
                detail.append(f"{x} 另有包:{w}")
        for r in sorted({g["items"][0].get("reason", "") for g in gs} - {""}):
            detail.append(f"{x} 自动更新日志:{r}")
        apt = sorted({_pkg(g["items"][0]) for g in gs if _apt_sec(g["items"][0])})
        if apt:
            todo.append(f"在 {x} 上跑:sudo apt-get install --only-upgrade {' '.join(shlex.quote(p) for p in apt)}")
        cmds, names, steps = [], [], []
        for g in gs:
            i = g["items"][0]
            if _apt_sec(i):
                continue
            if i.get("steps"):
                steps.append(f"在 {x} 上升级 {_pkg(i)}:{_plainline(i['steps']).replace('<包>', _pkg(i))}")
            else:
                names.append(_pkg(i).replace("_", "-") + ("(恶意版本,卸载)" if "uninstall" in i.get("cmd", "") else ""))
                m = machines.get(x, {})
                for j in g["items"]:
                    if j["cmd"]:
                        cmds.append(j["cmd"] if m.get("local") else " ".join(shlex.quote(a) for a in m.get("ssh", [])) + " " + shlex.quote(j["cmd"]))
        if steps:
            todo.append(";".join(steps[:3]) + (f" 等共 {len(steps)} 项" if len(steps) > 3 else ""))
        if names:
            todo.append(f"在 {x} 上处理 {'、'.join(names[:5])}" + (f" 等共 {len(names)} 个" if len(names) > 5 else "")
                        + ("(整行命令在细节里)" if cmds else ""))
            cmds = list(dict.fromkeys(cmds))
            detail += cmds[:6] + ([f"…另 {len(cmds) - 6} 条命令"] if len(cmds) > 6 else [])
    if waiting:
        wh: dict[str, list] = {}
        for f in waiting:
            wh.setdefault(f["host"], []).append(f)
        what.append("另有 " + ";".join(f"{x} {len({_pkg(f) for f in fs})} 个包等系统自动更新(下次约 {when(fs[0].get('wait_until'))})"
                                         for x, fs in sorted(wh.items())) + ",这些不用你管,没装上会再提醒")
    head = "、".join(f"{x} {len(hosts[x]['groups'])} 个" for x in order) + f"软件包有{'严重' if crit else '高危'}漏洞,要你手动升级"
    if len(head) > 80:
        head = f"{len(order)} 台机器共 {npkg} 个软件包有{'严重' if crit else '高危'}漏洞,要你手动升级"
    todo = todo or [f"在 {x} 上升级上面这些包" for x in order]
    det = "细节:" + ";".join(detail) if detail else ""
    if 1 + len(what) + len(todo) + bool(det) <= 8:   # plain-language gate allows ≤ 8 lines: one line per host if it fits, else join each part into one line
        body = [f"结论:{head}", "发生了什么:" + "\n".join(what), "要你做什么:" + "\n".join(todo)]
    else:
        body = [f"结论:{head}", "发生了什么:" + ";".join(what), "要你做什么:" + ";".join(todo)]
    return title, "\n".join(body + ([det] if det else []))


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
            rep = SW.drop_company(r["report"], cfg, now=now)   # dormant: no company repos / services (the remote clone may not know it is dormant, so server filters again)
            hosts[hid] = {"ok": True, "ts": now, "error": "", "bad_sources": rep.get("bad_sources", []),
                          "findings": severe_findings(hid, rep), "envs": len(rep.get("envs", [])),
                          "software": len(rep.get("software", [])), "fix": rep.get("fix", []),
                          "global": rep.get("global", {"plan": [], "results": [], "asked": []}),
                          "brew": sorted(f"{c['name']} {c['version']}" for c in rep.get("software", []) if c.get("kind") == "brew")}
        else:  # on failure keep the last good result (ts = last success); never read as "no vulnerabilities"
            old = dict(prev.get("hosts", {}).get(hid, {}))
            if devharnesscut.is_dormant(cfg, now=now):   # when reusing the last good result, drop old company high-severity items too (else an undelivered company alert is re-pushed)
                from .swscan import COMPANY_OWNERS
                old["findings"] = [f for f in old.get("findings", []) if f.get("owner") not in COMPANY_OWNERS]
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
    # apt security packages unattended will install wait one round first (not pushed as high); only still-present ones are pushed for a human
    stale = {hid for hid, h in hosts.items() if not h["ok"] or any(b.startswith("apt(") for b in h.get("bad_sources", []))}
    apt_wait, waiting = hold_for_unattended(cur, prev.get("apt_wait", {}), now, stale, alerted)
    act = {k: f for k, f in cur.items() if k not in waiting}
    new_items = sorted((f for k, f in act.items() if k not in alerted), key=lambda f: f["severity"] != "critical")
    pushed = ""
    if new_items:
        title, body = alert_text(new_items, machines, len(act), [cur[k] for k in sorted(waiting)])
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
    rep = {"ts": now, "hosts": hosts, "global_pushed": gl_pushed, "global_state": gl_state, "global_seen": seen, "health": health, "health_pushed": health_pushed, "alerted": sorted(alerted), "pushed": pushed, "fix_pushed": fix_pushed, "new": len(new_items),
           "apt_wait": apt_wait, "waiting": len(waiting)}
    if handoff is not None:   # stage 5: successful upgrades go to the dev-harness handoff entry + a heartbeat each round; a crash there does not sink the summary
        try:
            rep["handoff"] = handoff(ho_hosts, cfg, now)
        except Exception as e:
            rep["handoff"] = {"error": f"{type(e).__name__}: {e}"[:200]}
    if handoff is not None and "error" not in (rep.get("handoff") or {}) and not (rep.get("handoff") or {}).get("retired"):
        seen_ho.update(fresh_ho)   # ones skipped as dormant / retired are not recorded as handed off: dormancy is reversible, they must be submitted when dev-harness wakes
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
        wt = [f for f in h.get("findings", []) if f.get("state") == "等系统自动更新"] if h["ok"] else []
        if wt:
            from .swscan_remote import when
            lines.append(f"  {len(wt)} packages waiting for the system auto update (next about {when(wt[0].get('wait_until'))}): " + ", ".join(sorted(_pkg(f) for f in wt)))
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
                     f"dev-harness handoff: skipped (dev-harness dormant / retired: {ho.get('why', '')}), {ho.get('upgraded', 0)} upgrades this round not handed off, {ho.get('pending_left', 0)} pending ones parked, not re-reported"
                     + (f"; new pm2 / node: {', '.join(ho['owned'])}" if ho.get("owned") else "") if ho.get("retired") else
                     f"dev-harness handoff: sent {ho['sent']}, done {len(ho['done'])} retry {len(ho['retry'])} invalid {len(ho['invalid'])} "
                     f"broken entry {len(ho['broken'])}; heartbeat {ho['heartbeat'] or 'not sent'}"
                     + (f"; upgraded by dev-harness (Gideon does not touch): {', '.join(ho['owned'])}" if ho.get("owned") else ""))
    if rep.get("health_pushed"):
        lines.append(f"self-health alert push: {rep['health_pushed']}")
    lines.append(f"new findings {rep['new']}, waiting for auto update {rep.get('waiting', 0)}, push {rep['pushed'] or 'none'}")
    return "\n".join(lines)
