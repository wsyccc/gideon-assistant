# -*- coding: utf-8 -*-
"""swscan stage 2: more vulnerability sources + OSV severity. Everything goes through an injected
get(url) -> parsed JSON/text, so tests stay offline.
Sources: OSV details (severity = GHSA database_specific.severity, else CVSS v3 base score; withdrawn entries dropped),
CISA KEV (a CVE alias in the catalog -> critical), GHSA malware advisories (GitHub API, GITHUB_TOKEN raises the rate
limit), PyPI yanked releases, python.org patch releases (ftp listing), Go patch releases (go.dev/dl).
Every source failure lands in sources[].ok=False and is never treated as "no vulnerabilities"."""
from __future__ import annotations

import json
import math
import os
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .swscan import MAL_ACTION, pykey, vkey

OSV_VULN = "https://api.osv.dev/v1/vulns/"
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
GHSA_URL = "https://api.github.com/advisories?type=malware&ecosystem={eco}&per_page=100"
PYPI_URL = "https://pypi.org/pypi/{name}/{ver}/json"
PY_FTP = "https://www.python.org/ftp/python/"
GO_DL = "https://go.dev/dl/?mode=json"
RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}
YANK_BAD = re.compile(r"malware|malicious|compromis|backdoor|security|vulnerab|cve-", re.I)


def http_get(url: str):
    h = {"User-Agent": "gideon-swscan", "Accept": "application/json, text/html"}
    if "api.github.com" in url and os.environ.get("GITHUB_TOKEN"):
        h["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=30) as r:
        body = r.read().decode("utf-8", "replace")
    try:
        return json.loads(body)
    except ValueError:
        return body


def cvss3_score(vec: str) -> float | None:
    """CVSS v3.x base score (v3 only; v2/v4 or unparseable -> None)."""
    if not vec.startswith("CVSS:3"):
        return None
    m = dict(p.split(":", 1) for p in vec.split("/")[1:] if ":" in p)
    try:
        av = {"N": .85, "A": .62, "L": .55, "P": .2}[m["AV"]]
        ac = {"L": .77, "H": .44}[m["AC"]]
        changed = m["S"] == "C"
        pr = {"N": .85, "L": .68 if changed else .62, "H": .5 if changed else .27}[m["PR"]]
        ui = {"N": .85, "R": .62}[m["UI"]]
        cia = {"H": .56, "L": .22, "N": 0}
        iss = 1 - (1 - cia[m["C"]]) * (1 - cia[m["I"]]) * (1 - cia[m["A"]])
    except KeyError:
        return None
    imp = 7.52 * (iss - .029) - 3.25 * (iss - .02) ** 15 if changed else 6.42 * iss
    if imp <= 0:
        return 0.0
    base = 1.08 * (imp + 8.22 * av * ac * pr * ui) if changed else imp + 8.22 * av * ac * pr * ui
    return math.ceil(min(base, 10) * 10 - 1e-9) / 10


def band(score: float) -> str:
    return "critical" if score >= 9 else "high" if score >= 7 else "medium" if score >= 4 else "low"


def osv_severity(v: dict) -> str | None:
    s = str(v.get("database_specific", {}).get("severity", "")).lower()
    s = {"moderate": "medium"}.get(s, s)
    if s in RANK:
        return s
    for e in v.get("severity", []):
        sc = cvss3_score(e.get("score", ""))
        if sc is not None:
            return band(sc)
    return None


def osv_fixed(d: dict, pkg: str, ver: str) -> str:
    """Fixed version of the affected range that contains the installed version (affected[].ranges[].events:
    introduced..fixed, PEP 440). With several maintenance branches only the containing range counts
    (2.11.0 -> 2.11.1, not another branch's 2.10.3). Not found = ""."""
    want, cur = norm(pkg), pykey(ver)
    if cur is None:
        return ""
    hits = []
    for a in d.get("affected", []):
        if norm(str(a.get("package", {}).get("name", ""))) != want:
            continue
        for r in a.get("ranges", []):
            if r.get("type") not in ("ECOSYSTEM", "SEMVER"):
                continue
            lo = None
            for e in r.get("events", []):
                if "introduced" in e:
                    lo = None if (k := pykey(str(e["introduced"]))) is None else k
                elif e.get("fixed") and lo is not None:
                    hi = pykey(str(e["fixed"]))
                    if hi is not None and lo <= cur < hi:
                        hits.append((hi, str(e["fixed"])))
                    lo = None
    return min(hits)[1] if hits else ""


def refine_osv(findings: list[dict], get) -> tuple[list[dict], list[dict]]:
    """Add severity to OSV hits / drop withdrawn ones / raise KEV hits to critical. Returns (kept findings, source statuses)."""
    ids = sorted({f["id"] for f in findings if str(f["source"]).startswith("OSV") and not f["id"].startswith("MAL-")})
    if not ids:
        return findings, []
    detail: dict[str, dict] = {}
    errs: list[str] = []

    def one(i):
        try:
            return i, get(OSV_VULN + i)
        except Exception as e:
            return i, e
    with ThreadPoolExecutor(8) as ex:
        for i, d in ex.map(one, ids):
            if isinstance(d, dict):
                detail[i] = d
            else:
                errs.append(f"{i}: {type(d).__name__}")
    st_osv = {"name": "OSV(details/severity)", "ok": not errs, "error": "; ".join(errs[:3]) + (f" and {len(errs) - 3} more" if len(errs) > 3 else "")}
    cves = {a for d in detail.values() for a in d.get("aliases", []) if a.startswith("CVE-")}
    kev: set[str] = set()
    sts = [st_osv]
    if cves:
        try:
            kev = {x["cveID"] for x in get(KEV_URL)["vulnerabilities"]}
            sts.append({"name": "CISA KEV", "ok": True, "error": ""})
        except Exception as e:
            sts.append({"name": "CISA KEV", "ok": False, "error": f"{type(e).__name__}: {e}"})
    out = []
    for f in findings:
        d = detail.get(f["id"])
        if d is None:
            out.append(f)
            continue
        if d.get("withdrawn"):
            continue
        g = dict(f)
        if fx := osv_fixed(d, f["package"], f["version"]):
            g["fixed"] = fx
        sev = osv_severity(d)
        if sev:
            g["severity"] = sev
        hit = sorted(set(d.get("aliases", [])) & kev)
        if hit:
            g.update(severity="critical", kev=hit, source="OSV+CISA KEV", action=f"Exploited in the wild ({','.join(hit)}): upgrade now")
        elif g["severity"] in ("high", "critical"):
            g["action"] = "High severity: upgrade soon (check the advisory for the fixed version)"
        out.append(g)
    return out, sts


def in_range(ver: str, rng: str) -> bool:
    """GHSA vulnerable_version_range, e.g. '>= 1.0, < 2.0' / '= 1.2' / '<= 3'; empty = all versions."""
    rng = (rng or "").strip()
    if not rng:
        return True
    for part in (p.strip() for p in rng.split(",")):
        m = re.match(r"(>=|<=|>|<|=)\s*(\S+)", part)
        if not m:
            return False
        op, b = m.groups()
        a, b = vkey(ver), vkey(b)
        if not {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "=": a == b}[op]:
            return False
    return True


def norm(n: str) -> str:
    return re.sub(r"[-_.]+", "-", n).lower()


def ghsa_malware(pkgs: dict[str, set], get) -> tuple[dict[tuple, list[dict]], dict]:
    """pkgs: {'pip': {(name, ver)}, 'npm': {...}} -> hits on GHSA malware advisories (latest 100 per ecosystem only)."""
    found: dict[tuple, list[dict]] = {}
    try:
        for eco, items in pkgs.items():
            if not items:
                continue
            by: dict[str, list] = {}
            for a in get(GHSA_URL.format(eco=eco)):
                for v in a.get("vulnerabilities", []):
                    by.setdefault(norm(v["package"]["name"]), []).append((a, v))
            for n, ver in items:
                for a, v in by.get(norm(n), []):
                    if in_range(ver, v.get("vulnerable_version_range", "")):
                        found.setdefault((eco, n, ver), []).append({
                            "id": a["ghsa_id"], "package": n, "version": ver, "severity": "critical",
                            "action": MAL_ACTION + " [GHSA malware]", "source": "GHSA(malware)"})
    except Exception as e:
        return {}, {"name": "GHSA(malware)", "ok": False, "error": f"{type(e).__name__}: {e}"}
    return found, {"name": "GHSA(malware)", "ok": True, "error": ""}


def pypi_yanked(pairs: set, get) -> tuple[dict[tuple, dict], dict]:
    found: dict[tuple, dict] = {}
    errs: list[str] = []

    def one(p):
        try:
            d = get(PYPI_URL.format(name=p[0], ver=p[1]))
            urls = d.get("urls") or []
            info = d.get("info", {})
            if (urls and all(u.get("yanked") for u in urls)) or info.get("yanked"):
                return p, {"reason": info.get("yanked_reason") or (urls[0].get("yanked_reason") if urls else "") or ""}
            return p, None
        except Exception as e:
            if getattr(e, "code", None) == 404:  # local/private package not on PyPI: not a failure
                return p, None
            errs.append(f"{p[0]}=={p[1]}: {type(e).__name__}")
            return p, None
    with ThreadPoolExecutor(8) as ex:
        for p, r in ex.map(one, sorted(pairs)):
            if r is not None:
                found[p] = r
    st = {"name": "PyPI(yanked)", "ok": not errs, "error": "; ".join(errs[:3]) + (f" and {len(errs) - 3} more" if len(errs) > 3 else "")}
    return found, st


def yanked_finding(name: str, ver: str, y: dict) -> dict:
    bad = bool(YANK_BAD.search(y["reason"]))
    return {"id": f"PYPI-yanked-{name}-{ver}", "package": name, "version": ver, "severity": "high" if bad else "medium",
            "action": f"Release yanked by its author ({y['reason'] or 'no reason given'}); move to a non-yanked version",
            "source": "PyPI(yanked)"}


def latest_patches(get) -> tuple[dict[str, dict[str, str]], list[dict]]:
    """{'cpython': {'3.15': '3.15.1'}, 'go': {'1.27': '1.27.3'}} + source statuses."""
    out: dict[str, dict[str, str]] = {"cpython": {}, "go": {}}
    sts = []
    try:
        for v in re.findall(r'href="(\d+\.\d+\.\d+)/"', get(PY_FTP)):
            m = ".".join(v.split(".")[:2])
            if vkey(v) > vkey(out["cpython"].get(m, "0")):
                out["cpython"][m] = v
        if not out["cpython"]:
            raise ValueError("no versions parsed from the python.org listing")
        sts.append({"name": "python.org(patch releases)", "ok": True, "error": ""})
    except Exception as e:
        sts.append({"name": "python.org(patch releases)", "ok": False, "error": f"{type(e).__name__}: {e}"})
    try:
        for r in get(GO_DL):
            v = r["version"].removeprefix("go")
            m = ".".join(v.split(".")[:2])
            if r.get("stable") and vkey(v) > vkey(out["go"].get(m, "0")):
                out["go"][m] = v
        sts.append({"name": "go.dev(patch releases)", "ok": True, "error": ""})
    except Exception as e:
        sts.append({"name": "go.dev(patch releases)", "ok": False, "error": f"{type(e).__name__}: {e}"})
    return out, sts


def stale_finding(c: dict, latest: str) -> dict:
    return {"id": f"{c['kind'].upper()}-patch-{c['version']}", "package": c["name"], "version": c["version"], "severity": "medium",
            "action": f"Newer patch release {latest} in the same minor line (official patch releases usually carry "
                      f"security fixes); upgrade to >= {latest}", "source": "official releases (python.org/go.dev)"}


def enrich(rep: dict, get) -> None:
    """Enrich rep in place: severity / KEV / GHSA / yanked / patch releases; source statuses go into rep['sources'].
    envs[i]['pkgs'] is the temporary {package: version} map scan() leaves for us (scan removes it afterwards)."""
    srcs = rep["sources"]
    holders = rep["envs"] + rep["software"]
    pkgs_py = {(n, v) for e in rep["envs"] for n, v in e.get("pkgs", {}).items()}
    npm = {(c["name"], c["version"]) for c in rep["software"] if c.get("ecosystem") == "npm"}
    allf = [f for h in holders for f in h["findings"]]
    refined, sts = refine_osv(allf, get)
    keep = {id(f): g for f, g in zip(allf, refined)} if len(refined) == len(allf) else None
    if keep is not None:
        for h in holders:
            h["findings"] = [keep[id(f)] for f in h["findings"]]
    else:  # some withdrawn hits were dropped: map back by (id, package, version)
        key = {(f["id"], f["package"], f["version"]): f for f in refined}
        for h in holders:
            h["findings"] = [key[k] for f in h["findings"] if (k := (f["id"], f["package"], f["version"])) in key]
    srcs += sts
    gh, st = ghsa_malware({"pip": pkgs_py, "npm": npm}, get)
    srcs.append(st)
    yk, st = pypi_yanked(pkgs_py, get)
    srcs.append(st)
    latest, sts = latest_patches(get)
    srcs += sts

    def add(h, f):
        if all(x["id"] != f["id"] for x in h["findings"]):
            h["findings"].append(f)
    for e in rep["envs"]:
        for n, v in e.get("pkgs", {}).items():
            for f in gh.get(("pip", n, v), []):
                add(e, f)
            if (n, v) in yk:
                add(e, yanked_finding(n, v, yk[(n, v)]))
    for c in rep["software"]:
        for f in gh.get(("npm", c["name"], c["version"]), []):
            add(c, f)
        lat = latest.get(c["kind"], {}).get(".".join(c["version"].split(".")[:2]))
        if lat and vkey(c["version"]) < vkey(lat):
            add(c, stale_finding(c, lat))
    rep["bad_sources"] = [s["name"] for s in srcs if not s["ok"]]
    for h in holders:
        h["findings"].sort(key=lambda f: -RANK.get(f["severity"], 0))
