# -*- coding: utf-8 -*-
"""swscan stage 4: local auto-remediation of high-severity findings = upgrade -> readback -> self-check ->
rollback on failure -> record (the fleet run sends the notification).
Only the safe move: `pip install -U <the hit package>` (to whatever compatible version pip resolves; never force the
advisory's version, never touch unrelated packages). Malicious versions are removed with `pip uninstall -y` (no rollback).
Only owners whitelisted in config `[autofix]`; environments where another package pins the vulnerable one (constraint
excludes the fixed version) and dev-harness environments are report-only.
Each action: snapshot -> change -> readback (version changed + rescan no longer reports the id) -> self-check
(no new `pip check` conflicts + configured self-check command) -> otherwise roll back to the snapshot.
A finding that failed once is never retried automatically (recorded as `tried`); it is left for a human.
Commands and rescans are injected; tests spawn no processes."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

from . import swscan as SW
from .logship import state_root

SEVERE = ("critical", "high")
DONE = ("fixed", "removed")


def state_file() -> Path:
    return state_root() / "swscan" / "fix.json"


def sh_run(argv: list[str], timeout: int = 600) -> tuple[int, str]:
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def finding_key(host: str, env_path: str, f: dict) -> str:
    return f"{host}|{env_path}|{f['id']}|{f['package']}|{f['version']}"


def _norm(n: str) -> str:
    return re.sub(r"[-_.]+", "-", n).lower()


def _one(ver: str, clause: str) -> bool | None:
    """Does ver satisfy one clause (==/!=/<=/>=/</>/~=/===, incl. ==X.*; PEP 440 via `SW.pykey`)? Unparseable = None."""
    m = re.fullmatch(r"\s*(===|==|!=|<=|>=|~=|<|>)\s*([A-Za-z0-9_.+\-*!]+)\s*", clause)
    if not m:
        return None
    op, v = m.groups()
    if op == "===":
        return ver == v
    a = SW.pykey(ver)
    if a is None:
        return None
    if v.endswith(".*"):
        if op not in ("==", "!=") or not re.fullmatch(r"\d+(\.\d+)*", v[:-2]):
            return None
        pre = [int(x) for x in v[:-2].split(".")]   # keep prefix zeros: ==2.0.* must not accept 2.1
        rel = list(a[0]) + [0] * len(pre)
        hit = rel[:len(pre)] == pre
        return hit if op == "==" else not hit
    b = SW.pykey(v)
    if b is None:
        return None
    if op == "~=":
        parts = v.split("+")[0].split(".")
        if len(parts) < 2 or not all(x.isdigit() for x in parts[:-1]):
            return None
        return a >= b and _one(ver, "==" + ".".join(parts[:-1]) + ".*") is True
    return {"==": a == b, "!=": a != b, "<=": a <= b, ">=": a >= b, "<": a < b, ">": a > b}[op]


def satisfies(ver: str, spec: str) -> bool | None:
    """Does ver satisfy every comma-separated clause? Any unparseable clause = None."""
    res = [_one(ver, c) for c in spec.split(",") if c.strip()]
    return None if None in res else all(res)


def _caps(fixed: str, spec: str) -> bool:
    """Does the spec block the fixed version and everything after it? Only upper-bound clauses (< <= == === ~= ==X.*)
    that reject the fixed version, or unparseable ones, block. Lower bounds (> >= a single !=; !=X.* excluding a
    range does not count) are always satisfiable by a newer version (fixed in 2.9.2, requires >=2.9.3: upgrade)."""
    for c in (c for c in spec.split(",") if c.strip()):
        m = re.fullmatch(r"\s*~=\s*(\d+(?:\.\d+)+)\s*", c)
        if m:   # ~=2.9.3 = >=2.9.3 (lower, never blocks) + ==2.9.* (upper): fixed in 2.9.2 -> 2.9.3+ still fixes
            c = "==" + m.group(1).rsplit(".", 1)[0] + ".*"
        if re.match(r"\s*(>=|>|!=)(?!=)", c) and not c.strip().endswith(".*") and _one(fixed, c) is not None:
            continue
        hit = _one(fixed, c)
        if hit is False and _above_prefix(fixed, c):
            continue
        if hit is not True:
            return True
    return False


def _above_prefix(fixed: str, c: str) -> bool:
    """Every version in ==X.* is newer than the fix (fixed in 2.8.9, ~=2.9.3 -> 2.9.*): still fixable, not blocking."""
    m = re.fullmatch(r"\s*==\s*(\d+(?:\.\d+)*)\.\*\s*", c)
    a = SW.pykey(fixed)
    if not m or a is None:
        return False
    pre = [int(x) for x in m.group(1).split(".")]
    return (list(a[0]) + [0] * len(pre))[:len(pre)] < pre


def _env_pyver(sp: Path) -> str:
    """lib/pythonX.Y holding site-packages -> "X.Y"; unrecognized = ""."""
    m = re.fullmatch(r"python(\d+\.\d+)t?", sp.parent.name)
    return m.group(1) if m else ""


def _env_fullver(env: Path, pyver: str) -> str:
    """Full Python version of the env: pyvenv.cfg version / version_info, or the pyenv path versions/X.Y.Z;
    must match pyver's major.minor; unrecognized = ""."""
    raw = []
    try:
        cfg = (env / "pyvenv.cfg").read_text(encoding="utf-8", errors="replace")
        raw += re.findall(r"(?m)^\s*version(?:_info)?\s*=\s*(\S+)\s*$", cfg)
    except OSError:
        pass
    raw += re.findall(r"versions/([^/]+)(?:/|$)", str(env))
    lv = {"alpha": "a", "beta": "b", "candidate": "rc"}
    for v in raw:   # keep pre-releases as-is (3.15.0rc1 != 3.15.0); skip anything unrecognized
        m = re.fullmatch(r"(\d+\.\d+\.\d+)\.(final|alpha|beta|candidate)\.(\d+)", v)
        if m:
            v = m.group(1) + ("" if m.group(2) == "final" else lv[m.group(2)] + m.group(3))
        if re.fullmatch(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?", v) and pyver and v.startswith(pyver + "."):
            return v
    return ""


def _applies(marker: str, extras: set[str], pyver: str, fullver: str = "") -> bool:
    """Does the environment marker apply in this env? Evaluated with the current interpreter (fix runs locally, so
    platform variables are local) but with the env's own python_version / python_full_version; evaluated once per
    in-use extra. Unparseable / not evaluable / needs a full version the env lacks / uses implementation_version
    = conservatively applies."""
    if not marker.strip():
        return True
    try:
        from packaging import markers as PM
    except ImportError:   # no packaging: conservative
        return True
    try:
        mk = PM.Marker(marker)
    except ValueError:   # InvalidMarker: unparseable, conservative
        return True
    if "implementation_version" in marker or ("python_full_version" in marker and not fullver):
        return True   # env's full version unknown (patch level may differ even if major.minor match): conservative
    env = {"python_version": pyver} if pyver else {}
    if fullver:
        env["python_full_version"] = fullver   # implementation_version (PyPy etc. != language version) is not guessed
    try:
        return any(mk.evaluate({**env, "extra": e}) for e in ("", *sorted(extras)))
    except (ValueError, PM.UndefinedEnvironmentName):   # not comparable / missing variable: conservative
        return True


def _split_req(line: str) -> tuple[str, str, str] | None:
    """Requires-Dist line -> (name, spec, marker); unrecognized name = None."""
    body = line.split(":", 1)[1]
    req, _, marker = body.partition(";")
    m = re.match(r"\s*([A-Za-z0-9_.\-]+)\s*(?:\[[^\]]*\])?\s*\(?\s*([^)]*)", req)
    return (m.group(1), m.group(2).strip(), marker.strip()) if m else None


def _installed_extras(reqs: list[tuple[str, str, str]], have: set[str], want: str, pyver: str, fullver: str = "") -> set[str]:
    """Which extras of this package may be in use, so their constraints count (pip check ignores extras): an extra
    counts if any of its deps other than the vulnerable package is installed (partial installs may be in use);
    an extra with no other deps cannot be judged and counts too. Only when all other deps are absent does it not."""
    q = r"""["']([^"']+)["']"""
    names = {e for _n, _s, mk in reqs for e in re.findall(rf"extra\s*==\s*{q}", mk) + re.findall(rf"{q}\s*==\s*extra\b", mk)}
    out = set()
    for e in names:
        own = [_norm(n) for n, _s, mk in reqs
               if mk and _applies(mk, {e}, pyver, fullver) and not _applies(mk, set(), pyver, fullver)]
        others = [n for n in own if n != want]
        if not others or any(n in have for n in others):
            out.add(e)
    return out


def requirements_on(env: Path, pkg: str) -> list[tuple[str, str]]:
    """Constraints on pkg from other packages' METADATA Requires-Dist that apply in this env: [(name, spec)], spec may
    be empty. Markers for other platforms / Pythons do not count; an extra only stops counting when all its other
    deps are absent."""
    out = []
    want = _norm(pkg)
    for sp in env.glob("lib/python*/site-packages"):
        pyver = _env_pyver(sp)
        fullver = _env_fullver(env, pyver)
        dists = [d for d in sp.glob("*.dist-info") if (d / "METADATA").is_file()]
        have = {_norm(d.name.removesuffix(".dist-info").rsplit("-", 1)[0]) for d in dists}
        for d in dists:
            lines = (d / "METADATA").read_text(encoding="utf-8", errors="replace").splitlines()
            reqs = [r for r in (_split_req(x) for x in lines if x.startswith("Requires-Dist:")) if r]
            if not any(_norm(n) == want for n, _s, _m in reqs):
                continue
            extras = _installed_extras(reqs, have, want, pyver, fullver)
            for name, spec, marker in reqs:
                if _norm(name) == want and _applies(marker, extras, pyver, fullver):
                    out.append((d.name.removesuffix(".dist-info").rsplit("-", 1)[0], spec))
    return out


def pinned_by(env: Path, pkg: str, fixed: str = "") -> list[str]:
    """Whose constraints block the upgrade.
    With a known fixed version: pinned only if a constraint excludes it (==old, <fixed, !=fixed...) or is
    unparseable; a fixed version inside the range (pymongo needs dnspython<3.0.0,>=2.7.0, fixed in 2.9.2) upgrades.
    Without one: conservative, any ==/<=/</~= upper bound counts as pinned."""
    out = []
    for who, spec in requirements_on(env, pkg):
        blocks = _caps(fixed, spec) if fixed else bool(re.search(r"(==|<=|<[^=]|~=)", spec + " "))
        if blocks and not any(o.startswith(who + " ") for o in out):
            out.append(f"{who} requires {pkg}{spec}")
    return out


def upgrade_target(env: Path, pkg: str) -> str:
    """Target for pip install -U, carrying every constraint other packages declare. pip ignores installed packages'
    constraints, so a bare `-U pkg` overshoots the cap (3.x while pymongo needs <3.0.0 -> pip check conflict ->
    rollback); with the constraints it lands on the highest in-range version, which includes the fix."""
    specs = sorted({c.strip() for _who, spec in requirements_on(env, pkg) for c in spec.split(",") if c.strip()})
    return pkg + ",".join(specs)


def plan(host: str, rep: dict, cfg: dict) -> list[dict]:
    """One {key, env, f, owner, action(upgrade|uninstall|skip), reason} per critical/high finding."""
    ac = cfg.get("autofix", {})
    owners = set(ac.get("owners", []))
    skip_paths = ac.get("skip_paths", [])
    out = []
    for e in rep.get("envs", []):
        for f in e.get("findings", []):
            if f["severity"] not in SEVERE:
                continue
            item = {"key": finding_key(host, e["path"], f), "env": e["path"], "f": f, "owner": e["owner"],
                    "action": "uninstall" if SW.MAL_MARK in f.get("action", "") else "upgrade", "reason": ""}
            if e["owner"] not in owners:
                item.update(action="skip", reason=f"owner {e['owner']} is not on the autofix whitelist (dev-harness etc. go through handoff)")
            elif any(s in e["path"] for s in skip_paths):
                item.update(action="skip", reason="environment is in autofix.skip_paths (report only)")
            elif item["action"] == "upgrade" and (pins := pinned_by(Path(e["path"]), f["package"], f.get("fixed", ""))):
                item.update(action="skip", reason="pinned, report only: " + "; ".join(pins[:3]))
            out.append(item)
    return out


def _conflicts(py: str, run) -> set[str]:
    _rc, out = run([py, "-m", "pip", "check"])
    return {ln.strip() for ln in out.splitlines() if ln.strip() and "No broken requirements" not in ln}


def _selfcheck(env: str, cfg: dict, run) -> str:
    """Return the failure reason; "" = passed. Self-check commands match by env path substring; {env} is expanded."""
    for sc in cfg.get("autofix", {}).get("selfcheck", []):
        if sc["match"] in env:
            argv = [x.replace("{env}", env) for x in sc["cmd"]]
            rc, out = run(argv)
            if rc != 0:
                return f"self-check {' '.join(argv)[:80]} rc={rc}: {out.strip()[-150:]}"
    return ""


def _rollback(py: str, changed: dict[str, str], run) -> None:
    run([py, "-m", "pip", "install", *[f"{k}=={v}" for k, v in sorted(changed.items())]])


def upgrade_meta(it: dict, new_ver: str) -> dict:
    """Structured facts attached to a successful upgrade, for the dev-harness handoff (swscan_handoff)."""
    f = it["f"]
    return {"env": it["env"], "package": f["package"], "severity": f["severity"], "from": f["version"],
            "to": new_ver, "advisory": f["id"]}


def apply_one(it: dict, cfg: dict, run=sh_run, packages=SW.packages, recheck=None) -> dict:
    """Execute one item. status: fixed / removed / rolled_back / failed / unknown."""
    env, f = it["env"], it["f"]
    py, pkg = f"{env}/bin/python", f["package"]
    before = packages(Path(env))
    if before.get(_norm(pkg)) != f["version"]:
        return {"key": it["key"], "status": "failed",
                "detail": f"installed version {before.get(_norm(pkg))} differs from reported {f['version']}; not touching"}
    base_conf = _conflicts(py, run)
    if it["action"] == "uninstall":
        rc, _out = run([py, "-m", "pip", "uninstall", "-y", pkg])
        gone = _norm(pkg) not in packages(Path(env))   # readback
        return {"key": it["key"], "status": "removed" if gone else "unknown",
                "detail": f"pip uninstall rc={rc}; readback: {'removed' if gone else 'still present, outcome unknown'}"}
    rc, out = run([py, "-m", "pip", "install", "-U", upgrade_target(Path(env), pkg)])
    after = packages(Path(env))
    changed = {k: v for k, v in before.items() if after.get(k) != v}
    if rc != 0:
        if changed:   # partially changed: roll back to the snapshot
            _rollback(py, changed, run)
            return {"key": it["key"], "status": "rolled_back", "detail": f"pip install rc={rc}: {out.strip()[-150:]}; rolled back"}
        return {"key": it["key"], "status": "failed", "detail": f"pip install rc={rc}: {out.strip()[-200:]}"}
    new_ver = after.get(_norm(pkg))
    if new_ver == f["version"]:
        return {"key": it["key"], "status": "failed", "detail": "version unchanged (pip found no newer compatible version; probably pinned)"}
    new_conf = _conflicts(py, run) - base_conf
    why = ("new pip check conflicts: " + "; ".join(sorted(new_conf)[:3])) if new_conf else _selfcheck(env, cfg, run)
    if why:
        _rollback(py, changed, run)
        return {"key": it["key"], "status": "rolled_back", "detail": why + "; rolled back " + ",".join(sorted(changed)[:5])}
    if recheck is not None and f["id"] in recheck(env):
        return {"key": it["key"], "status": "failed",
                "detail": f"{f['id']} still matches after upgrading to {new_ver} (compatible version lacks the fix); "
                          "self-check passed so the upgrade is kept; needs a human"}
    return {"key": it["key"], "status": "fixed", "detail": f"{pkg} {f['version']} → {new_ver}",
            **upgrade_meta(it, new_ver)}


def fix_local(host: str, rep: dict, cfg: dict | None = None, *, run=sh_run, packages=SW.packages, recheck=None,
              path: Path | None = None) -> list[dict]:
    """Remediate per plan; a finding that already failed is not retried. Returns results (incl. skipped) for
    the summary / notification."""
    cfg = cfg or SW.load_config()
    path = path or state_file()
    tried = (json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}).get("tried", {})
    results = []
    by_pkg: dict[tuple, dict] = {}
    for it in plan(host, rep, cfg):
        if it["action"] == "skip":
            results.append({"key": it["key"], "status": "skipped", "detail": it["reason"]})
            continue
        if it["key"] in tried:
            results.append({"key": it["key"], "status": "skipped", "detail": f"already tried automatically ({tried[it['key']]}); left for a human"})
            continue
        grp = (it["env"], it["f"]["package"], it["f"]["version"])
        if grp in by_pkg:   # several advisories on the same env+package+version: one upgrade covers all
            first = by_pkg[grp]
            r = {**first, "key": it["key"], "advisory": it["f"]["id"], "severity": it["f"]["severity"]}
            if r["status"] in DONE and recheck is not None and it["f"]["id"] in recheck(it["env"]):
                r = {"key": it["key"], "status": "failed",
                     "detail": "advisory still matches after upgrade (compatible version lacks the fix); needs a human"}
        else:
            try:
                r = apply_one(it, cfg, run, packages, recheck)
            except Exception as e:   # one crash must not sink the run; side effects may have happened -> unknown, no retry
                r = {"key": it["key"], "status": "unknown", "detail": f"{type(e).__name__}: {e}"[:200]}
            by_pkg[grp] = r
        if r["status"] not in DONE:
            tried[it["key"]] = r["status"]
        results.append(r)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"tried": tried}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(path)
    return results


def default_recheck(cfg: dict, fetch=SW.osv_http):
    def rc(env: str) -> set[str]:
        pk = SW.packages(Path(env))
        return {h["id"] for h in SW.match_static(pk, cfg) + SW.osv_check(pk, fetch)[0]}
    return rc


def fixed_keys(results: list[dict]) -> set[str]:
    return {r["key"] for r in results if r["status"] in DONE}


def fix_text(results: list[dict]) -> tuple[str, str]:
    done = [r for r in results if r["status"] in DONE]
    bad = [r for r in results if r["status"] in ("rolled_back", "failed", "unknown")]
    title = f"🛠 Vulnerability auto-remediation: {len(done)} done, {len(bad)} not done"
    return title, "\n".join(f"[{r['status']}] {r['key']} — {r['detail']}" for r in done + bad)[:1500]


def rid_of(results: list[dict]) -> str:
    return "swscanfix-" + hashlib.sha256("|".join(sorted(r["key"] + r["status"] for r in results)).encode()).hexdigest()[:16]
