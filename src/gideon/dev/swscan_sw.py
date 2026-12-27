# -*- coding: utf-8 -*-
"""swscan stage 1: inventory + vulnerability matching for software outside Python venvs.
Inventory: pyenv interpreters, global npm packages (nvm / system prefixes, package.json read directly), brew Cellar,
apt (dpkg + pending -security upgrades), docker container images, command probes (go / ollama / llama-server / node ...,
[[probe]] in config), certificate bundles (system ca-certificates; each venv's certifi is covered by the venv scan).
Commands always go through an injected run(argv)->(rc, stdout); OSV reuses the injected fetch. Tool not installed
(rc 127) = not inventoried, not a failure; installed but unreadable = sources[].ok=False, never "nothing there"."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from .. import devharnesscut
from .swscan import MAL_ACTION, OSV_MAX_BATCH, osv_http, vkey


def run_cmd(argv: list[str]) -> tuple[int, str]:
    if shutil.which(argv[0]) is None:
        return 127, ""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return p.returncode, p.stdout


def comp(kind: str, name: str, version: str, where: str, eco: str = "") -> dict:
    return {"kind": kind, "name": name, "version": version, "where": where, "ecosystem": eco}


def pyenv_interpreters(home: Path) -> list[dict]:
    return [comp("cpython", "python", d.name, str(d)) for d in sorted((home / ".pyenv" / "versions").glob("*"))
            if d.is_dir() and re.match(r"\d+\.\d+", d.name)]


def npm_globals(home: Path, prefixes: list[str]) -> list[dict]:
    roots = list((home / ".nvm" / "versions" / "node").glob("*/lib/node_modules")) + [Path(p) for p in prefixes]
    out = []
    for root in roots:
        for pj in list(root.glob("*/package.json")) + list(root.glob("@*/*/package.json")):
            try:
                j = json.loads(pj.read_text(encoding="utf-8"))
                out.append(comp("npm", j["name"], j["version"], str(root.parent.parent), "npm"))
            except (OSError, ValueError, KeyError):
                continue
    return out


def brew_cellar(cellars: list[str]) -> list[dict]:
    return [comp("brew", f.parent.name, f.name.split("_")[0], c) for c in cellars
            for f in sorted(Path(c).glob("*/*")) if f.is_dir()]


def parse_dpkg(text: str) -> list[dict]:
    return [comp("apt", p[0], p[1], "dpkg") for p in (ln.split() for ln in text.splitlines()) if len(p) == 2]


def parse_upgradable_security(text: str) -> list[dict]:
    """Lines of `apt list --upgradable` from a -security suite = pending security updates."""
    out = []
    for ln in text.splitlines():
        m = re.match(r"([^/\s]+)/(\S+) (\S+) .*\[upgradable from: (\S+)\]", ln)
        if m and "-security" in m.group(2):
            out.append({"id": f"APT-SECURITY-{m.group(1)}", "package": m.group(1), "version": m.group(4), "fixed": m.group(3),
                        "severity": "high", "source": "apt -security suite",
                        "action": f"sudo apt-get install --only-upgrade {m.group(1)}(→ {m.group(3)})"})
    return out


def parse_docker(text: str) -> list[dict]:
    out = []
    for ln in text.splitlines():
        if "\t" in ln:
            cname, image = ln.split("\t", 1)
            last = image.rsplit("/", 1)[-1]
            repo, tag = (image.rsplit(":", 1) if ":" in last else (image, "latest"))
            out.append(comp("docker", repo, tag, cname))
    return out


def run_probes(run, cfg: dict) -> tuple[list[dict], list[dict]]:
    comps, srcs = [], []
    for p in cfg.get("probe", []):
        rc, text = run(p["cmd"])
        if rc == 127:
            continue
        m = re.search(p["regex"], text) if rc == 0 else None
        if m:
            comps.append(comp(p.get("kind", "tool"), p["name"], m.group(1), " ".join(p["cmd"])))
        else:
            srcs.append({"name": f"probe({p['name']})", "ok": False, "error": f"rc={rc} could not read version"})
    return comps, srcs


def match_component(c: dict, cfg: dict) -> list[dict]:
    hits = []
    for a in cfg.get("advisory", []):
        if a.get("component") != c["kind"] or a["package"] != c["name"]:
            continue
        v = c["version"]
        if a["kind"] == "min_version_by_minor":
            fixed = a["fixed_by_minor"].get(".".join(v.split(".")[:2]))
        elif a["kind"] == "min_version":
            fixed = a["fixed"]
        else:
            fixed = None
        if fixed and vkey(v) < vkey(fixed):
            hits.append({"id": a["id"], "package": c["name"], "version": v, "severity": a["severity"],
                         "action": f"Upgrade {c['name']} to >= {fixed}", "source": a["source"]})
    return hits


def osv_npm(comps: list[dict], fetch=osv_http) -> tuple[dict[tuple, list[dict]], dict]:
    items = sorted({(c["name"], c["version"]) for c in comps if c["ecosystem"] == "npm"})
    found: dict[tuple, list[dict]] = {}
    try:
        for i in range(0, len(items), OSV_MAX_BATCH):
            chunk = items[i:i + OSV_MAX_BATCH]
            res = fetch([{"package": {"name": n, "ecosystem": "npm"}, "version": v} for n, v in chunk])
            if len(res) != len(chunk):
                raise ValueError(f"OSV returned {len(res)} results, expected {len(chunk)}")
            for (n, v), r in zip(chunk, res):
                for vuln in r.get("vulns", []):
                    mal = vuln["id"].startswith("MAL-")
                    found.setdefault((n, v), []).append({
                        "id": vuln["id"], "package": n, "version": v, "severity": "critical" if mal else "medium",
                        "action": MAL_ACTION if mal else "Upgrade after checking the advisory (npm update -g)", "source": "OSV(npm)"})
    except Exception as e:  # a source failure must be visible
        return {}, {"name": "OSV(npm)", "ok": False, "error": f"{type(e).__name__}: {e}"}
    return found, {"name": "OSV(npm)", "ok": True, "error": ""}


def scan_software(home: Path, cfg: dict, fetch=osv_http, run=run_cmd) -> dict:
    sw = cfg.get("software", {})
    comps = pyenv_interpreters(home) + npm_globals(home, sw.get("npm_prefixes", [])) + brew_cellar(sw.get("brew_cellars", []))
    sources: list[dict] = []
    company_skipped = 0
    for kind, argv, parse in (("apt", ["dpkg-query", "-W", "-f", "${Package} ${Version}\\n"], parse_dpkg),
                              ("docker", ["docker", "ps", "--format", "{{.Names}}\t{{.Image}}"], parse_docker)):
        rc, text = run(argv)
        if rc == 0:
            comps += parse(text)
        elif rc != 127:
            sources.append({"name": f"{kind}({argv[0]})", "ok": False, "error": f"rc={rc}"})
    pc, ps = run_probes(run, cfg)
    comps += pc
    sources += ps
    if devharnesscut.is_dormant(cfg):   # once dormant, don't even query OSV for the company's software components: drop them by owner first
        from .swscan import COMPANY_OWNERS, owner_of
        kept = [c for c in comps if owner_of(c["where"], cfg, c["kind"]) not in COMPANY_OWNERS]
        company_skipped, comps = len(comps) - len(kept), kept
    apt_hits: list[dict] = []
    rc, text = run(["apt", "list", "--upgradable"])
    if rc == 0:
        apt_hits = parse_upgradable_security(text)
    elif rc != 127:
        sources.append({"name": "apt(list --upgradable)", "ok": False, "error": f"rc={rc}"})
    osv, st = osv_npm(comps, fetch)
    sources.append(st)
    items = [{**c, "findings": match_component(c, cfg) + osv.get((c["name"], c["version"]), [])} for c in comps]
    if apt_hits:   # this host (server) also reads unattended-upgrades state (read only): who upgrades / next auto install (same as the ubuntu4 list)
        from .swscan_remote import UU_CMD, parse_unattended, sections, upg_suites, uu_reason
        urc, utext = run(["sh", "-c", UU_CMD])
        uu = parse_unattended(sections(utext).get("UU", "") if urc == 0 else "")
        # extract reasons now, drop the log tail: swscan --json / CLI output must not carry hundreds of raw log lines
        uu["reasons"] = {f["package"]: uu_reason(f["package"], uu) for f in apt_hits}
        uu.pop("log", None)
        items.append({**comp("apt", "(pending security updates)", str(len(apt_hits)), "apt"), "findings": apt_hits,
                      "_uu": {**uu, "suites": upg_suites(text)}})
    certs = [c["version"] for c in comps if c["kind"] == "apt" and c["name"] == "ca-certificates"]
    return {"components": items, "sources": sources, "ca_certificates": certs, "company_skipped": company_skipped}
