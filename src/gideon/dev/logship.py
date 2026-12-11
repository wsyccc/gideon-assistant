# -*- coding: utf-8 -*-
"""Ship all logs / records to the Synology. Design doc: `docs/design/logship.md`.

Driven by two registries, nothing hardcoded elsewhere:
- `log` of each service in `config/services.toml` → `nas:~/logs/gideon/<host>/<service id>/<YYYY-MM>.log` (monthly);
- long-lived local files in `config/records.toml` (`kind = "record"` uploaded, `"cache"` not) → `nas:~/logs/gideon/<host>/<record id>/…`.

rsync only (no `ssh nas '<sh>'`, to avoid flooding the DSM login log; same as dev-harness nashub). Each round starts only two rsyncs: transfer, then verify.
Flow: service logs append their **new bytes** past a watermark into a local spool (`~/.local/state/gideon/logship/stage/<host>/<id>/<month>.log`),
record files are symlinked into the spool (.db gets a consistent SQLite backup snapshot), and the whole spool is rsynced to the Synology in one go.
Verify = a `rsync -n --checksum` dry run; landed only when there are no differences. Synology unavailable → the spool stays and is uploaded on recovery (the watermark only tracks spool appends, not uploads,
so nothing is lost or duplicated); only verified spool month files older than the current month are cleaned.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .. import config as C
from ..hostid import host_id

NAS_ROOT = "logs/gideon"          # relative to the ai_agent home directory on the Synology
NAS_TARGET = "nas"
KINDS = ("record", "cache")
RSYNC_SSH = "ssh -o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR"
SKIP_SUFFIX = (".lock", ".tmp", ".pyc")
#: Only in these source files does `state_dir() / "<name>"` point at the top level of the out-of-repo state root (elsewhere state_dir is a subdirectory)
TOP_LEVEL_STATE_FILES = ("src/gideon/agents/base.py", "src/gideon/dev/ask.py", "src/gideon/dev/backlogdb.py")

Runner = Callable[[list[str]], tuple[int, str, str]]


def state_root() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base)


def ship_dir() -> Path:
    return state_root() / "logship"


@dataclass(frozen=True)
class Record:
    id: str
    title: str
    owner: str
    writer: str
    paths: tuple[str, ...]
    kind: str
    host: str = "any"
    retention: str = ""
    note: str = ""


def load_records(root: Path | None = None) -> list[Record]:
    root = root or C.REPO_ROOT
    raw = tomllib.loads((root / "config" / "records.toml").read_text(encoding="utf-8")).get("record", [])
    C.check_required("records.toml", raw, ("id", "title", "owner", "writer", "path", "kind"))
    reg = C.load(root / "config", check_handlers=False)
    from . import deploy as D
    svc_ids = {s.id for s in D.load_services(root)}
    out, errs = [], []
    for r in raw:
        p = r["path"]
        rec = Record(id=r["id"], title=r["title"], owner=r["owner"], writer=r["writer"],
                     paths=(p,) if isinstance(p, str) else tuple(p), kind=r["kind"], host=r.get("host", "any"),
                     retention=r.get("retention", ""), note=r.get("note", ""))
        if rec.kind not in KINDS:
            errs.append(f"{rec.id}: kind must be one of {KINDS} (record is kept long-term, cache can be lost)")
        if rec.kind == "record" and not rec.retention:
            errs.append(f"{rec.id}: record requires retention (e.g. \"2y\")")
        if rec.host != "any" and reg.machine(rec.host) is None:
            errs.append(f"{rec.id}: host {rec.host} is not in machines.toml")
        if reg.expert(rec.owner) is None:
            errs.append(f"{rec.id}: owner {rec.owner} is not a registered expert")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", rec.id):
            errs.append(f"{rec.id}: id may only contain lowercase letters, digits, - _ .")
        if rec.id in svc_ids:
            errs.append(f"{rec.id}: clashes with a service id (both share the Synology <host>/<id>/ directory)")
        out.append(rec)
    ids = [r.id for r in out]
    errs += [f"duplicate record id: {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    if errs:
        raise C.ConfigError("records.toml validation failed:\n  - " + "\n  - ".join(errs))
    return out


def expand(pattern: str, root: Path | None = None, home: Path | None = None, use_env: bool = True) -> str:
    root = root or C.REPO_ROOT
    s = pattern.replace("{repo}", str(root))
    if s.startswith("~"):
        s = str(home or Path.home()) + s[1:]
    state = os.environ.get("GIDEON_STATE_DIR") if use_env else None
    if state:                                    # tests / isolation: the state root follows the environment variable
        s = s.replace(str(Path.home() if home is None else home) + "/.local/state/gideon", state)
    return s


def _glob(pattern: str) -> list[Path]:
    if any(c in pattern for c in "*?["):
        base = Path(pattern)
        parts = base.parts
        i = next(i for i, x in enumerate(parts) if any(c in x for c in "*?["))
        return sorted(Path(*parts[:i]).glob(str(Path(*parts[i:])))) if i else []
    p = Path(pattern)
    return [p] if p.exists() or p.is_symlink() else []


def service_logs(host: str, root: Path | None = None, home: Path | None = None) -> dict[str, Path]:
    """Service logs to ship from this host {service id: local path}; when two services share a log file only the first registered one ships it."""
    from . import deploy as D
    seen: dict[str, str] = {}
    out: dict[str, Path] = {}
    for sv in D.load_services(root):
        if sv.host != host or not sv.log:
            continue
        p = expand(sv.log, root, home)
        if p in seen:
            continue
        seen[p] = sv.id
        out[sv.id] = Path(p)
    return out


def _stale(p: Path) -> bool:
    """Old files past the Synology retention period are no longer uploaded (prevents re-upload after the scheduled cleanup deleted them as "missing")."""
    from .nasprune import expired
    try:
        return p.is_file() and expired(p.stat().st_mtime)
    except OSError:
        return False


def record_files(records: list[Record], host: str, root: Path | None = None, home: Path | None = None,
                 logs: dict[str, Path] | None = None) -> dict[str, list[Path]]:
    """{record id: [matched paths]} for kind=record entries belonging to this host. Earlier registry entries claim first (specific first, catch-alls last);
    files that are already a service log are not shipped twice."""
    claimed = {str(p) for p in (logs or {}).values()}
    out: dict[str, list[Path]] = {}
    for rec in records:
        if rec.host not in ("any", host):
            continue
        mine: list[Path] = []
        for pat in rec.paths:
            for p in _glob(expand(pat, root, home)):
                if str(p) in claimed:
                    continue
                claimed.add(str(p))
                if rec.kind == "record" and not p.name.endswith(SKIP_SUFFIX) and not _stale(p):
                    mine.append(p)
        if mine:
            out[rec.id] = mine
    return out


# ---------------------------------------------------------------- Registry completeness

def _covers(pattern: str, cand: str) -> bool:
    return fnmatch.fnmatchcase(cand, pattern) or pattern.startswith(cand.rstrip("/") + "/")


def covered(cand: Path, records: list[Record], logs: dict[str, Path], root: Path | None = None,
            home: Path | None = None, use_env: bool = True) -> bool:
    c = str(cand)
    if c in {str(p) for p in logs.values()}:
        return True
    for r in records:
        for pat in r.paths:
            e = expand(pat, root, home, use_env)
            if _covers(e, c) or any(fnmatch.fnmatchcase(str(a), e) for a in cand.parents):
                return True
    return False


def unregistered_on_disk(records: list[Record], host: str, root: Path | None = None,
                         home: Path | None = None) -> list[str]:
    """Unregistered entries at the top level of the local state root / repo `.rules-gate` (a new long-lived local file without registration shows up here)."""
    root = root or C.REPO_ROOT
    logs = service_logs(host, root, home)
    out = []
    for base in (state_root(), root / ".rules-gate"):
        if not base.is_dir():
            continue
        for p in sorted(base.iterdir()):
            if not covered(p, records, logs, root, home):
                out.append(str(p))
    return out


_STATE_LITERAL = re.compile(r"\.local/state/gideon/([A-Za-z0-9_][A-Za-z0-9_.\-]*)")
_GATE_LITERAL = re.compile(r"\.rules-gate/([A-Za-z0-9_][A-Za-z0-9_.\-]*)")
_PARENT_LITERAL = re.compile(r"state_root\(\)\.parent\s*/\s*\"([A-Za-z0-9_.\-]+)\"")
_TOP_LITERAL = re.compile(r"state_dir\(\)\s*/\s*\"([A-Za-z0-9_.\-]+)\"")


def source_state_names(root: Path) -> set[str]:
    """Scan source code for hardcoded state path literals; return "<name> under the state root" and "<name> under .rules-gate" (prefixed to distinguish).
    Tests require every name to be registered in records.toml (a new long-lived local file without registration → red)."""
    names: set[str] = set()
    for sub in ("src", "services"):
        for f in (root / sub).rglob("*.py"):
            rel = str(f.relative_to(root))
            if "/tests/" in rel or f.name.startswith("test_"):
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
            for m in _STATE_LITERAL.finditer(text):
                names.add("state:" + m.group(1).rstrip("."))
            for m in _GATE_LITERAL.finditer(text):
                names.add("gate:" + m.group(1).rstrip("."))
            for m in _PARENT_LITERAL.finditer(text):
                names.add("state:" + m.group(1))
            if rel in TOP_LEVEL_STATE_FILES:
                for m in _TOP_LITERAL.finditer(text):
                    names.add("state:" + m.group(1))
    return names


def unregistered_in_source(root: Path, records: list[Record], host_any: str = "") -> list[str]:
    home = Path("/__home__")
    out = []
    for n in sorted(source_state_names(root)):
        kind, name = n.split(":", 1)
        base = home / ".local/state/gideon" if kind == "state" else root / ".rules-gate"
        if not covered(base / name, records, {}, root, home, use_env=False):
            out.append(f"{base.relative_to(home) if kind == 'state' else '.rules-gate'}/{name}")
    return out


# ---------------------------------------------------------------- spool (service logs appended by watermark)

def _load_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_json(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def month_of(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")


def _recover(spool: Path, ent: dict) -> None:
    """A previous crash between "append to spool" and "write watermark": truncate bytes / month files in the spool beyond what the watermark records,
    then reread from the old watermark — no duplicates."""
    sizes = ent.get("sizes", {})
    if not spool.is_dir():
        return
    for f in spool.iterdir():
        if not f.is_file():
            continue
        want = sizes.get(f.name)
        if want is None:
            f.unlink()
        elif f.stat().st_size > want:
            with f.open("r+b") as fh:
                fh.truncate(want)


def append_new(sid: str, log: Path, spool_root: Path, offsets: dict, now: float) -> int:
    """Append the log's new bytes since the watermark to spool/<sid>/<current month>.log; return bytes appended. Rotation / truncation (inode changed or shrank) → from the start."""
    spool = spool_root / sid
    ent = offsets.setdefault(sid, {})
    _recover(spool, ent)
    try:
        st = log.stat()
    except OSError:
        return 0
    off = ent.get("offset", 0) if ent.get("ino") == st.st_ino and st.st_size >= ent.get("offset", 0) else 0
    if st.st_size == off:
        ent.update(ino=st.st_ino, offset=off)
        return 0
    with log.open("rb") as fh:
        fh.seek(off)
        data = fh.read(st.st_size - off)
    spool.mkdir(parents=True, exist_ok=True)
    dest = spool / f"{month_of(now)}.log"
    with dest.open("ab") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    sizes = dict(ent.get("sizes", {}))
    sizes[dest.name] = dest.stat().st_size
    ent.update(ino=st.st_ino, offset=off + len(data), sizes=sizes, path=str(log))
    return len(data)


def link_records(files: dict[str, list[Path]], spool_root: Path) -> list[str]:
    """Record files are symlinked into the spool (rsync -L follows them); .db gets a consistent SQLite backup snapshot. Last round's symlinks are cleared first."""
    problems = []
    for rid, paths in files.items():
        d = spool_root / rid
        d.mkdir(parents=True, exist_ok=True)
        for old in d.iterdir():
            if old.is_symlink():
                old.unlink()
        for p in paths:
            dest = d / p.name
            try:
                if p.suffix == ".db" and p.is_file():
                    tmp = d / (p.name + ".snap")
                    src = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
                    dst = sqlite3.connect(tmp)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                        src.close()
                    os.replace(tmp, dest)
                else:
                    if dest.exists() and not dest.is_symlink():
                        dest.unlink()
                    dest.symlink_to(p)
            except (OSError, sqlite3.Error) as e:
                problems.append(f"{rid}/{p.name}: {e}")
    return problems


# ---------------------------------------------------------------- rsync

def rsync_runner() -> Runner:
    def run(args: list[str]) -> tuple[int, str, str]:
        p = subprocess.run(["rsync", "-e", RSYNC_SSH, *args], capture_output=True, text=True, timeout=1800)
        return p.returncode, p.stdout, p.stderr
    return run


def dest_of(host: str, sub: str = "") -> str:
    return f"{NAS_TARGET}:{NAS_ROOT}/{host}/{sub}"


def mismatches(out: str) -> list[str]:
    """Lines in `rsync -n --checksum -i` output for files that would be transferred (>f…) = missing / different on the Synology."""
    return [ln.split(None, 1)[1] for ln in out.splitlines() if ln.startswith(">f") and " " in ln]


def _strip_host(names: list[str], host: str) -> list[str]:
    return [n[len(host) + 1:] if n.startswith(host + "/") else n for n in names]


def push(spool_root: Path, host: str, run: Runner) -> tuple[bool, str, list[str]]:
    """One transfer + verify. Returns (transfer ok, error, relative paths that differ on verify)."""
    # The Synology's rsync 3.1.2 has no --mkpath: use -R (--relative) + "/./" so it creates the <host>/<id>/ levels itself;
    # the target is just nas:logs/gideon/ (parent logs/ already exists on the Synology)
    src = f"{spool_root.parent}/./{host}/"
    dst = f"{NAS_TARGET}:{NAS_ROOT}/"
    base = ["-rLtR", "--exclude=*.snap", "--exclude=*.tmp"]
    rc, _, err = run([*base, src, dst])
    if rc != 0:
        return False, f"rsync transfer failed rc={rc}: {err.strip()[:300]}", []
    rc, out, err = run([*base, "-n", "--checksum", "-i", src, dst])
    if rc != 0:
        return False, f"rsync verify failed rc={rc}: {err.strip()[:300]}", []
    return True, "", _strip_host(mismatches(out), host)


# ---------------------------------------------------------------- One round

@dataclass
class Report:
    host: str
    appended: dict
    linked_problems: list
    ok: bool
    error: str
    unverified: list
    live_unverified: list
    pruned: list
    unregistered: list

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def ship(*, host: str | None = None, root: Path | None = None, home: Path | None = None, run: Runner | None = None,
         now: float | None = None, dry_run: bool = False) -> Report:
    import time
    host = host or host_id()
    now = time.time() if now is None else now
    run = run or rsync_runner()
    spool_root = ship_dir() / "stage" / host
    spool_root.mkdir(parents=True, exist_ok=True)
    state_file = ship_dir() / "offsets.json"
    offsets = _load_json(state_file)
    logs = service_logs(host, root, home)
    records = load_records(root)
    appended = {}
    for sid, p in logs.items():
        n = append_new(sid, p, spool_root, offsets, now)
        if n:
            appended[sid] = n
    if not dry_run:
        _save_json(state_file, offsets)       # persist the watermark right after appending (not rolled back on upload failure: the spool is the upload queue)
    files = record_files(records, host, root, home, logs)
    prob = link_records(files, spool_root)
    unreg = unregistered_on_disk(records, host, root, home)
    if dry_run:
        return Report(host, appended, prob, True, "", [], [], [], unreg)
    ok, err, bad = push(spool_root, host, run)
    if ok and bad:                            # retransfer differences once (record files changing mid-transfer is common)
        ok, err, bad = push(spool_root, host, run)
    live = [b for b in bad if b.split("/", 1)[0] in files]
    bad = [b for b in bad if b not in live]
    pruned = []
    if ok:
        cur = month_of(now)
        for sid in logs:
            ent = offsets.get(sid, {})
            for name in list(ent.get("sizes", {})):
                rel = f"{sid}/{name}"
                if name < f"{cur}.log" and rel not in bad and (spool_root / rel).exists():
                    (spool_root / rel).unlink()
                    ent["sizes"].pop(name)
                    pruned.append(rel)
        _save_json(state_file, offsets)
        _ship_readme(root, run)
    return Report(host, appended, prob, ok and not bad, err or (f"verify mismatch: {bad}" if bad else ""),
                  bad, live, pruned, unreg)


# ---------------------------------------------------------------- README index / find

def readme_text(root: Path | None = None) -> str:
    from . import deploy as D
    svs = D.load_services(root)
    recs = load_records(root)
    L = ["# Gideon log and record index", "",
         "> Auto-generated (`bin/gideon-dev logs readme`), ⛔ do not edit. Source of truth: the Gideon repo's `config/services.toml` and `config/records.toml`.", "",
         "Layout: `<host>/<program id>/…`. Service logs are one file per month (`YYYY-MM.log`); record files keep their names.",
         "Upload: `gideon-dev logs ship` (per-host scheduled job logship-<host>), rsync only, verified with `--checksum`.",
         "Retention: records default to 2 years (periodic cleanup by nasprune; dry-run by default, real deletes only with `armed=true` in `config/nasprune.toml`).",
         "Locate by program id: `bin/gideon-dev logs find <id>`.", "",
         "## Service logs (from services.toml)", "",
         "| Program id | Written on | Description | Writer (command) | Owner expert | Local path |", "| --- | --- | --- | --- | --- | --- |"]
    for s in svs:
        if s.log:
            L.append(f"| `{s.id}` | {s.host} | {s.title} | `{s.command or s.kind}` | {s.owner} | `{s.log}` |")
    L += ["", "## Record files (from records.toml)", "",
          "| Record id | Kind | Host | Description | Writer | Retention | Owner expert |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for r in recs:
        if r.kind == "record":
            L.append(f"| `{r.id}` | record | {r.host} | {r.title} | {r.writer} | {r.retention} | {r.owner} |")
    L += ["", "## Local caches not uploaded (losable / contain secrets)", ""]
    L += [f"- `{r.id}`:{r.title}" for r in recs if r.kind == "cache"]
    return "\n".join(L) + "\n"


def _ship_readme(root: Path | None, run: Runner) -> None:
    d = ship_dir() / "readme"
    d.mkdir(parents=True, exist_ok=True)
    (d / "README.md").write_text(readme_text(root), encoding="utf-8")
    run(["-t", str(d / "README.md"), f"{NAS_TARGET}:{NAS_ROOT}/README.md"])


def find(query: str, root: Path | None = None) -> list[dict]:
    """Locate by program id (exact match first, else substring): Synology directory + local path + writer."""
    from . import deploy as D
    rows = []
    for s in D.load_services(root):
        if s.log:
            rows.append({"id": s.id, "kind": "service-log", "host": s.host, "title": s.title, "owner": s.owner,
                         "writer": s.command or s.kind, "local": s.log,
                         "nas": f"{NAS_TARGET}:{NAS_ROOT}/{s.host}/{s.id}/"})
    for r in load_records(root):
        if r.kind == "record":
            rows.append({"id": r.id, "kind": "record", "host": r.host, "title": r.title, "owner": r.owner,
                         "writer": r.writer, "local": list(r.paths), "retention": r.retention,
                         "nas": f"{NAS_TARGET}:{NAS_ROOT}/{r.host if r.host != 'any' else '<host>'}/{r.id}/"})
    exact = [r for r in rows if r["id"] == query]
    return exact or [r for r in rows if query in r["id"] or query in r["title"]]


def list_remote(row: dict, run: Runner | None = None) -> str:
    run = run or rsync_runner()
    host = row["nas"].split(f"{NAS_ROOT}/", 1)[1].split("/", 1)[0]
    if host.startswith("<"):
        return "(records are split by host; use `ls` on nas:logs/gideon/<host>/)"
    rc, out, err = run(["--list-only", row["nas"]])
    return out if rc == 0 else f"(cannot list: rc={rc} {err.strip()[:200]})"
