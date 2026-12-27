# -*- coding: utf-8 -*-
"""swscan stage 7: for hosts that cannot carry a Gideon clone, the server pulls a software version inventory
over ssh, **read-only**, and compares it on the server side.
Kinds (`inventory` in config/swscan.toml [[fleet]]): linux (ubuntu4: dpkg / docker / pending apt security updates),
macos (friday: sw_vers / brew Cellar / node), dsm (Synology: DSM and package versions), unraid (OS / plugins /
container images), ha (core / OS / supervisor / add-ons / HACS; supervisor reports latest itself), router (ASUS
firmware; uses /bin/sh -c, so the command must be allowed by the router gate).
Report shape matches swscan.scan(): {envs: [], software: [{kind,name,version,where,owner,findings}], bad_sources}.
Matching = static advisories (config advisory, component=that kind) + OSV (HA core = PyPI homeassistant) + vendor
"update available" (low, not pushed).
Never installs or changes anything remotely; unreadable = raise, swscan_fleet.scan_host records ok=False (never "no
vulnerabilities"). autofix is always false; high-severity findings are pushed to the owner with pasteable upgrade
steps (finding.steps)."""
from __future__ import annotations

import calendar
import json
import os
import re
import shlex
import time
from pathlib import Path

from . import swscan as SW
from .swscan_sw import comp, match_component, parse_docker, parse_dpkg, parse_upgradable_security

NODE_DIR = Path(__file__).resolve().parents[1] / "node"

# The router gate (wifi-gate.sh) only accepts exact full-string matches: add this to the allowlist on the main router and both nodes (see docs/design/swscan-remote.md).
ROUTER_CMD = "/bin/sh -c 'nvram get buildno; echo ==E; nvram get extendno; echo ==P; nvram get productid'"

# Also read unattended-upgrades state (read-only) to decide whether an apt security package upgrades itself or needs
# the owner: all of APT::Periodic (Enable master switch + Unattended-Upgrade interval), configured black/whitelists,
# timer enabled/active, held packages (read failure reported separately), the allowed origins of the last run as
# expanded in the log (config only has ${distro_codename}), the last run's result (incl. failures), reboot pending.
# The log dir is root:adm 0750 and the ssh user is in adm; unreadable = origins unknown = not auto.
# Do not use `[ -f ] &&` (the whole command returns rc=1 when the file is missing).
UU_LOG = "/var/log/unattended-upgrades/unattended-upgrades.log"
UU_LOG_TAIL = 300   # one run is about 5-15 lines, 2-4 runs a day: 300 lines cover the past few days
UU_CMD = ("echo '==UU'; apt-config dump APT::Periodic 2>/dev/null; apt-config dump Unattended-Upgrade 2>/dev/null; "
          "echo timer=$(systemctl is-enabled apt-daily-upgrade.timer 2>/dev/null)/$(systemctl is-active apt-daily-upgrade.timer 2>/dev/null); "
          "if h=$(apt-mark showhold 2>/dev/null); then echo hold=$h; else echo hold-failed; fi; "
          f"grep -h 'Allowed origins are' {UU_LOG} 2>/dev/null | tail -1; "
          f"grep -h -E 'Packages that will be upgraded|No packages found|All upgrades installed|ERROR|upgrades failed' {UU_LOG} 2>/dev/null | tail -1; "
          "if [ -f /var/run/reboot-required ]; then echo reboot-required; fi; "
          # allowed origins come from the **current config** (Allowed-Origins / Origins-Pattern use ${distro_codename}, expanded with the local codename);
          # next / last trigger time of the timer (date -d to epoch; not called when empty / n/a, else `date -d ""` returns today 00:00);
          # log tail is prefixed `uulog: ` (kept apart from the "last run" criteria above); reasons are extracted from it if still not installed after a round.
          "echo codename=$(lsb_release -cs 2>/dev/null || (. /etc/os-release; echo $VERSION_CODENAME)); echo tz=$(date +%z); "
          "for p in NextElapseUSecRealtime LastTriggerUSec; do v=$(systemctl show -p $p --value apt-daily-upgrade.timer 2>/dev/null); "
          "s=; case \"$v\" in ''|n/a) ;; *) s=$(date -d \"$v\" +%s 2>/dev/null);; esac; echo \"$p=$s\"; done; "
          f"tail -n {UU_LOG_TAIL} {UU_LOG} 2>/dev/null | sed 's/^/uulog: /'")
# `upg_rc=` records apt list's own exit code (later commands mask it in the overall rc); non-zero = listing failed, never "no pending security updates".
LINUX_CMD = ("dpkg-query -W -f '${Package} ${Version}\\n'; echo '==DOCKER'; docker ps --format '{{.Names}}\\t{{.Image}}' 2>/dev/null; "
             "echo '==UPG'; apt list --upgradable 2>/dev/null; echo \"upg_rc=$?\"; " + UU_CMD)
MACOS_CMD = ("sw_vers -productVersion; echo '==BREW'; for d in /opt/homebrew/Cellar/*; do echo \"$(basename $d) $(ls $d | tail -1)\"; done; "
             "echo '==NODE'; ~/.local/bin/node --version 2>/dev/null")
DSM_CMD = ("grep '^productversion=' /etc.defaults/VERSION; echo '==PKG'; for p in /var/packages/*; do "
           "echo \"$(basename $p) $(sed -n 's/^version=.\\(.*\\).$/\\1/p' $p/INFO)\"; done")
UNRAID_CMD = ("cat /etc/unraid-version; echo '==PLG'; for f in /boot/config/plugins/*.plg; do "
              "echo \"$(basename $f .plg) $(grep -o '<!ENTITY version *\"[^\"]*\"' $f | head -1 | cut -d'\"' -f2)\"; done; "
              "echo '==DOCKER'; docker ps --format '{{.Names}}\\t{{.Image}}' 2>/dev/null")


def sections(out: str) -> dict[str, str]:
    """Split into sections on lines that are exactly `==NAME`; the first section is HEAD."""
    cur, buf, res = "HEAD", [], {}
    for ln in out.splitlines():
        m = re.fullmatch(r"==(\w+)", ln.strip())
        if m:
            res[cur] = "\n".join(buf)
            cur, buf = m.group(1), []
        else:
            buf.append(ln)
    res[cur] = "\n".join(buf)
    return res


def name_ver(text: str) -> list[tuple[str, str]]:
    return [(p[0], p[1]) for p in (ln.split() for ln in text.splitlines()) if len(p) >= 2]


def _ver(text: str, rx: str = r"(\d+(?:\.\d+)*)") -> str:
    m = re.search(rx, text)
    return m.group(1) if m else ""


def _need(secs: dict, *names: str) -> str | None:
    miss = [n for n in names if n not in secs]
    return f"output missing sections {miss} (command denied or truncated)" if miss else None


_UU_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (\w+) (.+)$")


def config_allowed(text: str, codename: str) -> list[str] | None:
    """Allowed origins of the current config → suite (archive) names. Allowed-Origins is "origin:archive"; Origins-Pattern uses a= / archive= / suite=
    (codename= only counts by codename). ${distro_codename} expands to the local codename; no codename / no entry = None (fall back to the log).
    Compares suite names only, not origin (apt list gives only the suite): a third-party source with the same suite name counts as allowed (known limit, docs/design/swscan.md)."""
    if not codename:
        return None
    out: list[str] = []
    for v in re.findall(r'^Unattended-Upgrade::Allowed-Origins:: "([^"]*)";', text, re.M):
        v = v.replace("${distro_codename}", codename)
        if ":" in v:
            out.append(v.rsplit(":", 1)[1])
    for v in re.findall(r'^Unattended-Upgrade::Origins-Pattern:: "([^"]*)";', text, re.M):
        kv = dict(x.split("=", 1) for x in v.replace("${distro_codename}", codename).split(",") if "=" in x)
        a = next((kv[k] for k in ("a", "archive", "suite") if kv.get(k)), "") or next((kv[k] for k in ("n", "codename") if kv.get(k)), "")
        if a:
            out.append(a)
    return out or None


def _epoch(text: str, key: str) -> float | None:
    m = re.search(rf"^{key}=(\d+)$", text, re.M)
    return float(m.group(1)) if m else None


def parse_unattended(text: str) -> dict:
    """UU section → {enabled, why, interval, timer, last, allowed, hold, blacklist, whitelist, reboot, next, last_trigger, log}.
    The host auto-installs (enabled) only if all hold: APT::Periodic readable; Enable switch not "0"; Unattended-Upgrade interval not "0" / empty
    ("1" / "2" / "always" all count); timer enabled + active; hold list readable; allowed origins readable (current config Allowed-Origins / Origins-Pattern
    expanded with the local codename first, the expanded ones in the last run's log only if unreadable); last run's result is
    "All upgrades installed / No packages found" (failure = failure; only "Packages that will be upgraded" without a result = not finished).
    `why` names the first missing condition. Per-package origin / hold / black/whitelist checks are in apt_steps. `why` texts end up in the owner-facing steps line: Chinese by design.
    next / last_trigger = next / last trigger of apt-daily-upgrade.timer (epoch, None if unreadable); last_at = time of the latest result sentence (epoch,
    converted with the host's time zone; = unattended really finished a run; a timer trigger with the interval not up / still running has none); log = log tail (for uu_reason)."""
    per = dict(re.findall(r'^APT::Periodic::([\w-]+) "([^"]*)";', text, re.M))
    lists = {k: re.findall(rf'^Unattended-Upgrade::Package-{k}:: "([^"]*)";', text, re.M) for k in ("Blacklist", "Whitelist")}
    m = re.search(r"^timer=([^/\s]*)/(\S*)", text, re.M)
    en, act = (m.group(1), m.group(2)) if m else ("", "")
    m = re.search(r"^hold=(.*)$", text, re.M)
    hold = m.group(1).split() if m else None
    m = re.search(r"^codename=(\S*)$", text, re.M)
    cfg_allowed = config_allowed(text, m.group(1) if m else "")
    allowed, last, state, last_at = None, "", "", None
    m = re.search(r"^tz=([+-])(\d\d)(\d\d)$", text, re.M)   # log times are host-local; unreadable zone = UTC
    off = (1 if not m or m.group(1) == "+" else -1) * (int(m.group(2)) * 3600 + int(m.group(3)) * 60 if m else 0)
    for ln in text.splitlines():
        if not (r := _UU_LINE.match(ln.strip())):
            continue
        msg = r.group(3).strip()
        if msg.startswith("Allowed origins are:"):
            allowed = re.findall(r"a=([^,\s]+)", msg)
            continue
        st = _uu_state(r.group(2), msg)
        if st:   # only these result sentences count as "the last run's result"
            last, state = f"{r.group(1)} {msg[:100]}", st
            last_at = calendar.timegm(time.strptime(r.group(1), "%Y-%m-%d %H:%M:%S")) - off
    if cfg_allowed is not None:
        allowed = cfg_allowed
    iv = per.get("Unattended-Upgrade", "0")
    checks = ((not per, "读不到 APT::Periodic 配置"), (per.get("Enable", "1") == "0", "APT::Periodic::Enable 关了"),
              (iv in ("", "0"), "APT::Periodic::Unattended-Upgrade 没开"),
              (en not in ("enabled", "enabled-runtime") or act != "active", f"apt-daily-upgrade.timer 是 {en or '?'}/{act or '?'}"),
              (hold is None, "读不到 apt-mark hold 清单"), (allowed is None, "读不到放行的源(配置和最近一跑日志都没有)"),
              (state == "failed", "最近一次自动装失败"), (state == "planned", "最近一跑只有安装计划、没有装完的结果"),
              (state == "", "读不到最近一跑的结果"))
    why = next((w for bad, w in checks if bad), "")
    return {"enabled": not why, "why": why, "interval": iv, "timer": f"{en}/{act}", "last": last, "allowed": allowed or [],
            "allowed_from": "config" if cfg_allowed is not None else "log",
            "hold": hold or [], "blacklist": lists["Blacklist"], "whitelist": lists["Whitelist"],
            "reboot": re.search(r"^reboot-required$", text, re.M) is not None,
            "last_at": last_at, "next": _epoch(text, "NextElapseUSecRealtime"), "last_trigger": _epoch(text, "LastTriggerUSec"),
            "log": [ln[7:] for ln in text.splitlines() if ln.startswith("uulog: ")]}


def _uu_state(level: str, msg: str) -> str:
    return ("failed" if level == "ERROR" or "upgrades failed" in msg else
            "planned" if msg.startswith("Packages that will be upgraded") else
            "done" if msg.startswith(("All upgrades installed", "No packages found")) else "")


def uu_reason(pkg: str, uu: dict) -> str:
    """When still not installed after a round, extract the reason from the unattended-upgrades log tail: the latest run with a result sentence, its result,
    lines mentioning the package (kept back / conffile / dependency…) and WARNING / ERROR lines; no log = say it can't be read."""
    runs: list[list[tuple[str, str, str]]] = []
    for ln in uu.get("log", []):
        if not (r := _UU_LINE.match(ln.strip())):
            continue
        if "Starting unattended upgrades script" in r.group(3) or not runs:
            runs.append([])
        runs[-1].append((r.group(1)[:16], r.group(2), r.group(3).strip()))
    run = next((x for x in reversed(runs) if any(_uu_state(lv, msg) for _, lv, msg in x)), None)
    if not run:
        return "读不到 unattended-upgrades 日志里最近一跑的结果" + (f"(上次:{uu['last']})" if uu.get("last") else "")
    word = re.compile(rf"(?<![\w.+-]){re.escape(pkg)}(?![\w.+-])")
    res = next(f"{t} {msg[:90]}" for t, lv, msg in reversed(run) if _uu_state(lv, msg))
    extra = [msg[:120] for _, lv, msg in run if (word.search(msg) and not msg.startswith("Packages that will be upgraded"))
             or lv in ("WARNING", "ERROR")][:2]
    planned = any(msg.startswith("Packages that will be upgraded") and word.search(msg) for _, _, msg in run)
    return (f"自动更新 {res}" + ("(它在那一跑的安装计划里,但没装上)" if planned else "(那一跑没把它算作可自动装的包)")
            + "".join(f";日志:{x}" for x in extra))


def upg_suites(text: str) -> dict[str, list[str]]:
    """apt list --upgradable -> {pkg: [suites of the candidate version ...]} (`libexpat1/jammy-updates,jammy-security ...`)."""
    return {m.group(1): m.group(2).split(",") for ln in text.splitlines() if (m := re.match(r"([^/\s]+)/(\S+) ", ln))}


def _matches(pkg: str, pats: list[str]) -> bool:
    """unattended-upgrades Package-Blacklist / Whitelist entries are regexes (anchored at the package name start); invalid ones compare literally."""
    for p in pats:
        try:
            if re.match(p, pkg):
                return True
        except re.error:
            if p == pkg:
                return True
    return False


def when(ts: float | None) -> str:
    """epoch → "12-18 06:09 UTC"; unreadable → 「下一轮」."""
    return time.strftime("%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "下一轮"


def apt_steps(hid: str, pkg: str, uu: dict, suites: list[str]) -> tuple[str, str, str]:
    """Who upgrades an apt -security package + one human-readable sentence (host, package, full command). suites = suites of the package's candidate version.
    Returns (who, steps, why): who = 「自动升」 (unattended will install, fleet waits a round first) / 「要 Alex」; why = why it won't auto-install. Owner-facing push text: Chinese by design."""
    cmd = f"在 {hid} 上跑:sudo apt-get install --only-upgrade {shlex.quote(pkg)}"
    note = ((f"(上次:{uu['last']})" if uu.get("last") else "")
            + (";该机待重启(有已装的更新要重启才生效)" if uu.get("reboot") else ""))
    why = next((w for bad, w in (
        (bool(uu.get("why")), uu.get("why", "")),
        (not set(suites) & set(uu.get("allowed", [])), f"它来自 {','.join(suites) or '?'},不在放行的源里"),
        (pkg in uu.get("hold", []), "这个包被 apt-mark hold"),
        (_matches(pkg, uu.get("blacklist", [])), "这个包在 unattended 黑名单里"),
        (bool(uu.get("whitelist")) and not _matches(pkg, uu["whitelist"]), "这个包不在 unattended 白名单里")) if bad), "")
    if not why:
        every = "每天" if uu.get("interval") in ("1", "always") else f"每 {uu.get('interval')} 天"
        return ("自动升", f"等系统自动更新:{hid} 的 unattended-upgrades {every}自动装 -security 更新(下次约 {when(uu.get('next'))}){note};"
                f"过了一轮还没装上再提醒你手动装 —— {cmd}", "")
    return "要 Alex", f"{hid} 的 unattended-upgrades 不会自动装它({why}){note};{cmd}", why


def annotate_apt(hid: str, comp: dict, uu: dict) -> None:
    """Write who / steps / why / uu (next / last trigger, why not installed) onto the high-severity findings of an apt "pending security update" component;
    shared by the remote list (scan_remote) and server itself (swscan_fleet.scan_host). uu = parse_unattended + suites."""
    for f in comp.get("findings", []):
        if f["severity"] in ("critical", "high"):
            f["who"], f["steps"], f["why"] = apt_steps(hid, f["package"], uu, uu.get("suites", {}).get(f["package"], []))
            f["uu"] = {"next": uu.get("next"), "last_trigger": uu.get("last_trigger"), "interval": uu.get("interval"), "last_at": uu.get("last_at"),
                       "reason": uu.get("reasons", {}).get(f["package"]) or uu_reason(f["package"], uu)}


def inv_linux(out: str) -> list[dict]:
    s = sections(out)
    if (e := _need(s, "DOCKER", "UPG")):
        raise ValueError(e)
    if (m := re.search(r"^upg_rc=(\d+)$", s["UPG"], re.M)) and m.group(1) != "0":
        raise ValueError(f"apt list --upgradable failed rc={m.group(1)} (pending security updates unreadable; not treated as none)")
    comps = parse_dpkg(s["HEAD"]) + parse_docker(s["DOCKER"])
    if not any(c["kind"] == "apt" for c in comps):
        raise ValueError("dpkg listing is empty")
    upg = parse_upgradable_security(s["UPG"])
    if upg:   # same component name as swscan_sw.scan_software
        comps.append({**comp("apt", "(pending security updates)", str(len(upg)), "apt"), "findings": upg,
                      "_uu": {**parse_unattended(s.get("UU", "")), "suites": upg_suites(s["UPG"])}})
    return comps


def inv_macos(out: str) -> list[dict]:
    s = sections(out)
    if (e := _need(s, "BREW", "NODE")) or not s["HEAD"].strip():
        raise ValueError(e or "sw_vers produced no output")
    comps = [comp("macos", "macOS", s["HEAD"].strip(), "sw_vers")]
    comps += [comp("brew", n, v.split("_")[0], "/opt/homebrew/Cellar") for n, v in name_ver(s["BREW"])]
    if (nv := _ver(s["NODE"])):
        comps.append(comp("tool", "node", nv, "~/.local/bin/node"))
    return comps


def inv_dsm(out: str) -> list[dict]:
    s = sections(out)
    ver = _ver(s["HEAD"], r'productversion="?([\d.]+)')
    if not ver or (e := _need(s, "PKG")):
        raise ValueError(e or "DSM version unreadable")
    return [comp("dsm", "DSM", ver, "/etc.defaults/VERSION")] + [comp("dsm-pkg", n, v, "/var/packages") for n, v in name_ver(s["PKG"])]


def inv_unraid(out: str) -> list[dict]:
    s = sections(out)
    ver = _ver(s["HEAD"], r'version="?([\d.]+)')
    if not ver or (e := _need(s, "PLG", "DOCKER")):
        raise ValueError(e or "Unraid version unreadable")
    return ([comp("unraid", "Unraid OS", ver, "/etc/unraid-version")]
            + [comp("unraid-plugin", n, v, "/boot/config/plugins") for n, v in name_ver(s["PLG"])] + parse_docker(s["DOCKER"]))


def inv_ha(out: str) -> list[dict]:
    i = 0 if out.startswith("{") else out.rfind("\n{") + 1
    d = json.loads(out[i:])
    if d.get("error"):
        raise ValueError(d["error"])
    if not (d.get("core") or {}).get("version"):
        raise ValueError(f"HA core version unreadable: {d.get('errors')}")
    comps = []
    for kind, name, r in (("ha-core", "Home Assistant Core", d["core"]), ("ha-os", "Home Assistant OS", d.get("os")),
                          ("ha-supervisor", "Supervisor", d.get("supervisor"))):
        if r and r.get("version"):
            comps.append({**comp(kind, name, r["version"], "supervisor"), "_latest": r.get("latest"), "_update": r.get("update")})
    for a in d.get("addons", []):
        comps.append({**comp("ha-addon", a["slug"], a["version"] or "", "supervisor"), "_latest": a.get("latest"), "_update": a.get("update")})
    comps += [comp("hacs", c["name"], c["version"], "/config/custom_components") for c in d.get("custom", [])]
    return comps


def inv_router(out: str) -> list[dict]:
    s = sections(out)
    if (e := _need(s, "E", "P")):
        raise ValueError(e)
    build, ext, pid = s["HEAD"].strip(), s["E"].strip(), s["P"].strip()
    if not build:
        raise ValueError("nvram buildno unreadable")
    return [comp("router-fw", pid or "router", f"{build}.{ext}" if ext else build, "nvram buildno.extendno")]


KINDS = {  # inventory -> (remote command / None = run a node script via stdin, parser)
    "linux": (LINUX_CMD, inv_linux), "macos": (MACOS_CMD, inv_macos), "dsm": (DSM_CMD, inv_dsm),
    "unraid": (UNRAID_CMD, inv_unraid), "ha": (None, inv_ha), "router": (ROUTER_CMD, inv_router),
}

STEPS = {  # pasteable upgrade steps pushed to the owner on high severity (steps only, never automated); Chinese by design
    "dsm": "DSM 网页 → 控制面板 → 更新和还原 → 立即更新",
    "dsm-pkg": "DSM 网页 → 套件中心 → 该套件 → 更新",
    "unraid": "Unraid 网页 → Tools → Update OS(升前先备份 /boot)",
    "unraid-plugin": "Unraid 网页 → Plugins → Check for Updates → Update",
    "ha-core": "HA 网页 → 设置 → 系统 → 更新 → Core;或 `ha core update`",
    "ha-os": "HA 网页 → 设置 → 系统 → 更新 → Operating System;或 `ha os update`",
    "ha-supervisor": "`ha supervisor update`",
    "ha-addon": "HA 网页 → 设置 → 加载项 → 该加载项 → 更新",
    "hacs": "HA 网页 → HACS → 该集成 → Update",
    "router-fw": "华硕路由器网页 → 管理 → 固件升级(AiMesh:先升主路由再升节点)",
    "docker": "在该机上 `docker pull <镜像> && docker compose up -d`(Unraid:Docker 页 Update)",
    "macos": "系统设置 → 通用 → 软件更新", "brew": "`brew upgrade <包>`", "apt": "`sudo apt-get install --only-upgrade <包>`",
}


def vendor_update(c: dict) -> list[dict]:
    if c.get("_update") and c.get("_latest"):
        return [{"id": f"VENDOR-UPDATE-{c['name']}", "package": c["name"], "version": c["version"], "severity": "low",
                 "action": f"Vendor has a newer version {c['_latest']}", "source": "supervisor version_latest"}]
    return []


def scan_remote(m: dict, run, cfg: dict, fetch=SW.osv_http) -> dict:
    """m = a [[fleet]] entry (with inventory / ssh). run(argv, stdin)->(rc, out). Unreadable / unparseable -> raise."""
    kind = m["inventory"]
    cmd, parse = KINDS[kind]
    ssh = [os.path.expanduser(x) for x in m["ssh"]]
    if cmd is None:   # node script via stdin (as in connectors/_remote: no model-assembled remote commands)
        rc, out = run([*ssh, "python3 -"], (NODE_DIR / "ha_versions.py").read_text(encoding="utf-8"))
    else:
        rc, out = run([*ssh, cmd], None)
    if rc == 255 or (rc != 0 and not out.strip()):   # 255 = ssh itself failed
        raise RuntimeError(f"ssh rc={rc} (unreachable / refused): {out.strip()[-120:]}")
    if "denied-command" in out:
        raise RuntimeError("router gate denied: ROUTER_CMD is not in the wifi-gate.sh allowlist (see docs/design/swscan-remote.md)")
    comps = parse(out)
    sources = [{"name": f"inventory({kind})", "ok": True, "error": ""}]
    for c in comps:
        c.setdefault("findings", [])
        c["owner"] = "system"   # owner category, same values as config/swscan.toml
        c["findings"] += match_component(c, cfg) + vendor_update(c)
        if c["kind"] == "ha-core":
            hits, st = SW.osv_check({"homeassistant": c["version"]}, fetch)
            c["findings"] += [{**h, "action": "Upgrade HA Core after checking the advisory", "source": "OSV(PyPI homeassistant)"} for h in hits]
            if not st["ok"]:
                sources.append(st)
        uu = c.pop("_uu", None)
        for f in c["findings"]:
            if f["severity"] in ("critical", "high"):
                f["steps"] = STEPS.get(c["kind"], "")
        if c["kind"] == "apt" and uu is not None:   # pending security update: state host, package and who upgrades it
            annotate_apt(m["id"], c, uu)
        c.pop("_latest", None)
        c.pop("_update", None)
    return {"envs": [], "software": comps, "ca_certificates": [], "sources": sources,
            "bad_sources": [s["name"] for s in sources if not s["ok"]]}
