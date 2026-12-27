# -*- coding: utf-8 -*-
"""Software upgrade and vulnerability scanning, stage 0: discover local Python environments, tag ownership,
match advisories. No hard-coded paths: walk HOME for pyvenv.cfg (skipping node_modules / .git etc.) and read
*.dist-info in site-packages without spawning processes. A failing source (static advisories in config/swscan.toml,
OSV) is listed in the report (sources[].ok=False) and never treated as "no vulnerabilities"."""
from __future__ import annotations

import json
import os
import re
import tomllib
import urllib.request
from pathlib import Path

from .. import devharnesscut
from .swscan_company import COMPANY_OWNERS, drop_company

CONFIG = Path(__file__).resolve().parents[3] / "config" / "swscan.toml"
SKIP = {"node_modules", ".git", ".cache", "Library", ".npm", ".cargo", ".rustup", "site-packages", "__pycache__",
        "venv-backups"}   # venv-backups = dead pre-upgrade copies nobody imports; reporting them is noise
OSV_URL = "https://api.osv.dev/v1/querybatch"
OSV_MAX_BATCH = 500
# Action text for malicious versions; swscan_fix / swscan_fleet detect it via MAL_MARK (uninstall, never upgrade).
MAL_MARK = "Uninstall immediately"
MAL_ACTION = MAL_MARK + " (malicious version)"


def load_config(path: Path = CONFIG) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def vkey(v: str) -> tuple:
    """Good-enough version key: numeric segments compare as numbers, suffixes (rc/post...) as a tail; no deps."""
    out = []
    for part in re.split(r"[.\-+]", v):
        m = re.match(r"(\d+)(.*)", part)
        out.append((int(m.group(1)), m.group(2)) if m else (-1, part))
    return tuple(out)


_PY_VER = re.compile(r"v?(\d+(?:\.\d+)*)(?:[-_.]?(a|alpha|b|beta|c|rc|pre|preview)[-_.]?(\d*))?"
                     r"(?:(?:[-_.]?(?:post|rev|r)[-_.]?(\d*))|-(\d+))?(?:[-_.]?dev[-_.]?(\d*))?(?:\+[A-Za-z0-9.]+)?",
                     re.I)
_PRE_RANK = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}


def pykey(v: str) -> tuple | None:
    """PEP 440 version key: trailing .0 is insignificant (2.0 == 2.0.0), X.devN < X.aN < X.rcN < X < X.postN;
    the local segment (+xxx) is ignored. Unparseable = None (callers treat it as uncertain and do nothing)."""
    m = _PY_VER.fullmatch(v.strip())
    if not m:
        return None
    rel = [int(x) for x in m.group(1).split(".")]
    while len(rel) > 1 and rel[-1] == 0:
        rel.pop()
    pre_l, pre_n, post_a, post_b, dev = m.group(2), m.group(3), m.group(4), m.group(5), m.group(6)
    has_post = post_a is not None or post_b is not None
    if pre_l:
        pre = (0, _PRE_RANK[pre_l.lower()], int(pre_n or 0))
    elif dev is not None and not has_post:
        pre = (-1,)
    else:
        pre = (1,)
    post = int(post_a or post_b or 0) if has_post else -1
    return (tuple(rel), pre, post, (0, int(dev or 0)) if dev is not None else (1,))


def discover_envs(home: Path, max_depth: int = 5) -> list[Path]:
    """Return directories containing pyvenv.cfg (venv roots). Depth limit + skipped dirs keep the walk bounded."""
    found: list[Path] = []
    base_depth = len(home.parts)
    for root, dirs, files in os.walk(home, followlinks=False):
        if len(Path(root).parts) - base_depth >= max_depth:
            dirs[:] = []
        dirs[:] = [d for d in dirs if d not in SKIP]
        if "pyvenv.cfg" in files:
            found.append(Path(root))
            dirs[:] = []
    return sorted(found)


def packages(env: Path) -> dict[str, str]:
    """*.dist-info directory names in site-packages -> {normalized name: version}."""
    out: dict[str, str] = {}
    for sp in list(env.glob("lib/python*/site-packages")) + list(env.glob("Lib/site-packages")):
        for d in sp.glob("*.dist-info"):
            name, _, ver = d.name[: -len(".dist-info")].rpartition("-")
            if name:
                out[re.sub(r"[-_.]+", "-", name).lower()] = ver
    return out


def owner_of(env: Path | str, cfg: dict, kind: str = "") -> str:
    """Ownership comes from the owner rules in config/swscan.toml (first match wins); no match = default_owner."""
    s = str(env)
    for o in cfg.get("owner", []):
        if o.get("kind") and o["kind"] != kind:
            continue
        if o.get("match") and o["match"] not in s:
            continue
        return o["owner"]
    return cfg.get("default_owner", "personal")


def match_static(pkgs: dict[str, str], cfg: dict) -> list[dict]:
    hits = []
    for a in cfg.get("advisory", []):
        ver = pkgs.get(a["package"])
        if ver is None:
            continue
        if a["kind"] == "min_version" and vkey(ver) < vkey(a["fixed"]):
            hits.append({"id": a["id"], "package": a["package"], "version": ver, "severity": a["severity"],
                         "action": f"Upgrade {a['package']} >= {a['fixed']}", "source": a["source"], "fixed": a["fixed"]})
        elif a["kind"] == "malicious" and ver in a["versions"]:
            hits.append({"id": a["id"], "package": a["package"], "version": ver, "severity": a["severity"],
                         "action": f"Uninstall immediately: stop using this environment and remove {a['package']}=={ver}", "source": a["source"]})
    return hits


def osv_http(queries: list[dict]) -> list[dict]:
    req = urllib.request.Request(OSV_URL, data=json.dumps({"queries": queries}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["results"]


def osv_check(pkgs: dict[str, str], fetch=osv_http) -> tuple[list[dict], dict]:
    """Return (hits, source status). MAL- entries = malicious package -> critical; others medium
    (stage 2 refines severity)."""
    items = sorted(pkgs.items())
    hits: list[dict] = []
    try:
        for i in range(0, len(items), OSV_MAX_BATCH):
            chunk = items[i:i + OSV_MAX_BATCH]
            res = fetch([{"package": {"name": n, "ecosystem": "PyPI"}, "version": v} for n, v in chunk])
            if len(res) != len(chunk):
                raise ValueError(f"OSV returned {len(res)} results, expected {len(chunk)}")
            for (n, v), r in zip(chunk, res):
                for vuln in r.get("vulns", []):
                    vid = vuln["id"]
                    mal = vid.startswith("MAL-")
                    hits.append({"id": vid, "package": n, "version": v, "severity": "critical" if mal else "medium",
                                 "action": MAL_ACTION if mal else "Upgrade after checking the advisory", "source": "OSV"})
    except Exception as e:  # a source failure must be visible
        return [], {"name": "OSV", "ok": False, "error": f"{type(e).__name__}: {e}"}
    return hits, {"name": "OSV", "ok": True, "error": ""}


def live_get():
    from .swscan_src import http_get
    return http_get


def scan(home: Path, cfg: dict | None = None, fetch=osv_http, run=None, get=None) -> dict:
    """get=None skips the stage-2 extra sources (tests stay offline); the CLI passes swscan_src.http_get."""
    cfg = cfg or load_config()
    envs = []
    osv_state = {"name": "OSV", "ok": True, "error": ""}
    dormant = devharnesscut.is_dormant(cfg)
    skipped = 0
    for e in discover_envs(home):
        if dormant and owner_of(e, cfg) in COMPANY_OWNERS:   # dormant: no OSV lookup for company envs (no names / versions sent out; a failed query is not counted against the source)
            skipped += 1
            continue
        pk = packages(e)
        hits, st = osv_check(pk, fetch)
        if not st["ok"]:
            osv_state = st
        envs.append({"path": str(e), "owner": owner_of(e, cfg), "packages": len(pk), "pkgs": pk,
                     "findings": match_static(pk, cfg) + hits})
    from .swscan_sw import scan_software
    sw = scan_software(home, cfg, fetch, run) if run else scan_software(home, cfg, fetch)
    for c in sw["components"]:
        c["owner"] = owner_of(c["where"], cfg, c["kind"])
    sources = [{"name": "static(config/swscan.toml)", "ok": True, "error": ""}, osv_state] + sw["sources"]
    rep = {"envs": envs, "software": sw["components"], "ca_certificates": sw["ca_certificates"], "sources": sources,
           "bad_sources": [s["name"] for s in sources if not s["ok"]]}
    rep = drop_company(rep, cfg)   # dormant company repos are not scanned: drop before enrich (filtered earlier too; this catches strays)
    if dormant:
        rep["company_skipped"] = rep.get("company_skipped", 0) + skipped + sw.get("company_skipped", 0)
    if get is not None:
        from .swscan_src import enrich
        enrich(rep, get)
    for e in rep["envs"]:
        e.pop("pkgs", None)
    return rep


def severe(rep: dict) -> bool:
    fs = [f for e in rep["envs"] for f in e["findings"]] + [f for c in rep.get("software", []) for f in c["findings"]]
    return any(f["severity"] in ("critical", "high") for f in fs)


def summarize(rep: dict) -> str:
    lines = [f"Found {len(rep['envs'])} Python environments"]
    by: dict[str, int] = {}
    for e in rep["envs"]:
        by[e["owner"]] = by.get(e["owner"], 0) + sum(1 for f in e["findings"] if f["severity"] in ("critical", "high"))
    for c in rep.get("software", []):
        o = c.get("owner", "personal")
        by[o] = by.get(o, 0) + sum(1 for f in c["findings"] if f["severity"] in ("critical", "high"))
    lines.append("High-severity count by owner: " + ", ".join(f"{o} {n}" for o, n in sorted(by.items())))
    for e in rep["envs"]:
        lines.append(f"- {e['path']} [{e['owner']}] packages {e['packages']}")
        for f in e["findings"]:
            lines.append(f"    ⚠ {f['severity']} {f['id']} {f['package']}=={f['version']} → {f['action']}")
    sw = rep.get("software", [])
    lines.append(f"Other software: {len(sw)} items (pyenv/npm/brew/apt/docker/probes); system ca-certificates: {','.join(rep.get('ca_certificates', [])) or 'not found'}")
    for c in sw:
        for f in c["findings"]:
            lines.append(f"    ⚠ {f['severity']} {f['id']} {c['kind']}:{f['package']}=={f['version']}({c['where']}) [{c.get('owner', 'personal')}] → {f['action']}")
    for s in rep["sources"]:
        if not s["ok"]:
            lines.append(f"❌ Source failed: {s['name']}: {s['error']} (this does NOT mean no vulnerabilities)")
    return "\n".join(lines)
