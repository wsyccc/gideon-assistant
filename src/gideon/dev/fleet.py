# -*- coding: utf-8 -*-
"""Machine capability snapshot (mirrors dev-harness's "fleet-capabilities" hard rule).

## Problem it solves
The "three machines" in `docs/dev/placement.md` (mac / rusty / server, `dev_clone = true` in `config/machines.toml`) were each
maintained by hand; whether a machine could run a job was memory — e.g. nobody knew Rusty's `.venv` was missing dependencies
(`bin/gideon-venv check` needed `ensure` rerun). `bin/gideon-dev fleet probe` really probes (locally for this host; over ssh for other dev_clone machines
with an `ssh` alias) whether python / venv / psql / adb / claude / codex are ready, and writes the in-repo snapshot
`docs/generated/fleet-capabilities.json`, so `fleet show` gives the picture at a glance before changing code.

## The machines can't always ssh to each other — the snapshot merges per machine instead of overwriting everything
The mac has no fixed address (`docs/dev/placement.md`: stops when the lid closes, DHCP), so its `ssh` in `machines.toml` is empty — a
`fleet probe` started on server/rusty **can't reach** the mac; that's the real network topology, not a defect here. So each `probe_fleet`
only updates "this host" + "machines with an `ssh` alias that were actually reached this time"; unreachable machines / those without an alias keep their previous
result (marked "possibly stale", never removed or invented). To refresh the mac entry, someone must run `fleet probe` on the mac itself.

## Criteria
- Only machines with `dev_clone = true` (`config/machines.toml`) are probed.
- This host (`hostid.host_id()` matches): run the probe script locally, no ssh.
- Other dev_clone machines: attempted only with an `ssh` field (`ssh -o BatchMode=yes -o ConnectTimeout=<N> <alias> <script>`);
  ssh rc=255 (unreachable) or script output missing required fields (truncated / interrupted by a shell error) counts as a failed probe; old data is not overwritten,
  only `last_probe_ok = False` + `error` are recorded.
- The venv criterion reuses each machine's existing `bin/gideon-venv check` (⛔ no duplicate criteria), run at the uniform clone path
  `~/Personal/Gideon` (`docs/dev/placement.md`).
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import config as C
from ..hostid import host_id

SCHEMA_VERSION = 3
SNAPSHOT_REL = "docs/generated/fleet-capabilities.json"
#: Uniform Gideon dev clone path on every machine (relative to $HOME; docs/dev/placement.md: "each machine's clone lives at ~/Personal/Gideon").
DEV_REPO_REL = "Personal/Gideon"
#: codex_hooks (schema 2): probed only when codex is installed (not installed = ""); the output of `codexhooks.status_line`
#: (trusted / untrusted / modified / mixed:… / error:… / none); criteria in `docs/features/codex-hook-trust.md`.
#: codex_session_hooks (schema 3): state read back after trusting a dispatch session dir (its own CODEX_HOME) the way dispatch does
#: (`codex-hooks oneline --session`): trusted / mixed:… / missing:… / error:… / empty (no codex or old code).
CAP_KEYS = ("python", "psql", "adb", "claude", "codex", "venv_ok", "venv_detail", "initdb", "codex_hooks",
            "codex_session_hooks")
#: old snapshots lack these keys → fill empty (= not yet probed under new code), ⛔ drop the record as broken (mac is unreachable; dropped = gone)
ADDED_KEYS = ("codex_session_hooks",)
SSH_TIMEOUT = 10

Run = Callable[..., subprocess.CompletedProcess]

#: Dirs where initdb/pg_ctl/postgres (PG server binaries; same kind of places as tests/pgtmp.py:NEEDED/find_bin — change both
#: together) may live: usually not on PATH (Debian packages put them in /usr/lib/postgresql/<ver>/bin,
#: off PATH), so like pgtmp.py we search candidate dirs, plus the user dir used for a source build on this host (server) without root.
_PG_SERVER_DIRS = (
    "$HOME/.local/opt/postgresql@16/bin", "$HOME/.local/opt/postgresql@17/bin",
    "/opt/homebrew/opt/postgresql@17/bin", "/opt/homebrew/opt/postgresql@16/bin",
    "/opt/homebrew/opt/postgresql@18/bin",
    "/usr/local/opt/postgresql@17/bin", "/usr/local/opt/postgresql@16/bin", "/usr/local/opt/postgresql@18/bin",
    "/usr/lib/postgresql/*/bin",
)

#: One read-only probe script run locally/remotely alike: one KEY=value per line, parsed verbatim, no python required on the other side.
_SCRIPT_TMPL = r"""
if command -v python3 >/dev/null 2>&1; then echo "PY=$(python3 --version 2>&1)"; else echo "PY="; fi
echo "PSQL=$(command -v psql 2>/dev/null)"
echo "ADB=$(command -v adb 2>/dev/null)"
echo "CLAUDE=$(command -v claude 2>/dev/null)"
echo "CODEX=$(command -v codex 2>/dev/null)"
if command -v codex >/dev/null 2>&1; then
  CH="$("$HOME/{repo_rel}/bin/gideon-dev" codex-hooks oneline 2>/dev/null | head -1)"
else
  CH=""
fi
echo "CODEX_HOOKS=$CH"
if command -v codex >/dev/null 2>&1; then
  CS="$("$HOME/{repo_rel}/bin/gideon-dev" codex-hooks oneline --session 2>/dev/null | head -1)"
else
  CS=""
fi
echo "CODEX_SESSION_HOOKS=$CS"
V="$HOME/{repo_rel}/bin/gideon-venv"
if [ -x "$V" ]; then FULL="$("$V" check 2>&1)"; RC=$?; else FULL="missing $V"; RC=127; fi
echo "VENV_RC=$RC"
echo "VENV_MSG=${{FULL%%$'\n'*}}"
INITDB=""
for d in {pg_dirs}; do
  if [ -x "$d/initdb" ] && [ -x "$d/pg_ctl" ] && [ -x "$d/postgres" ]; then INITDB="$d"; break; fi
done
echo "INITDB=$INITDB"
""".strip()

_FIELD_RE = re.compile(r"^([A-Z_]+)=(.*)$")
_REQUIRED_FIELDS = ("PY", "PSQL", "ADB", "CLAUDE", "CODEX", "CODEX_HOOKS", "CODEX_SESSION_HOOKS", "VENV_RC", "VENV_MSG",
                    "INITDB")


@dataclass(frozen=True)
class ProbeOutcome:
    ok: bool
    error: str = ""
    capabilities: dict | None = None
    raw: str = ""


def build_script(repo_rel: str = DEV_REPO_REL) -> str:
    return _SCRIPT_TMPL.format(repo_rel=repo_rel, pg_dirs=" ".join(f'"{d}"' for d in _PG_SERVER_DIRS))


def parse_fields(stdout: str) -> dict | None:
    """Script output → capability dict; any required field missing (truncated / ssh interrupted) → None (callers treat as failure; nothing persisted)."""
    got: dict[str, str] = {}
    for line in stdout.splitlines():
        m = _FIELD_RE.match(line)
        if m:
            got[m.group(1)] = m.group(2)
    if not all(k in got for k in _REQUIRED_FIELDS):
        return None
    return {"python": got["PY"] or None, "psql": bool(got["PSQL"]), "adb": bool(got["ADB"]),
            "claude": bool(got["CLAUDE"]), "codex": bool(got["CODEX"]),
            "venv_ok": got["VENV_RC"] == "0", "venv_detail": got["VENV_MSG"],
            "initdb": bool(got["INITDB"]), "codex_hooks": got["CODEX_HOOKS"],
            "codex_session_hooks": got["CODEX_SESSION_HOOKS"]}


def probe_target(run: Run, *, alias: str | None, repo_rel: str = DEV_REPO_REL,
                  timeout: int = SSH_TIMEOUT) -> ProbeOutcome:
    """Empty `alias` = run the script locally; non-empty = ssh to that alias and run the same script (all fields in one round trip)."""
    script = build_script(repo_rel)
    argv = (["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}", alias, script]
            if alias else ["bash", "-c", script])
    try:
        # + 105: the script runs codex-hooks twice — default home, one query ≤ 20+5s; session dir asks the hash and reads back, each maybe retried once = up to 4 × (10+5)s
        # (a query timeout still waits 5s on terminate); plus the ssh handshake and the rest
        cp = run(argv, capture_output=True, text=True, timeout=timeout + 105)
    except subprocess.TimeoutExpired:
        return ProbeOutcome(ok=False, error="timeout")
    except OSError as e:
        return ProbeOutcome(ok=False, error=f"{type(e).__name__}: {e}"[:200])
    if alias and cp.returncode == 255:
        return ProbeOutcome(ok=False, error=f"ssh unreachable (rc=255): {(cp.stderr or '').strip()[:200]}")
    caps = parse_fields(cp.stdout)
    if caps is None:
        return ProbeOutcome(ok=False, error="output missing required fields, could not parse (truncated or interrupted)", raw=cp.stdout[:500])
    return ProbeOutcome(ok=True, capabilities=caps, raw=cp.stdout)


def _iso(now: float | None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def _empty_entry() -> dict:
    return {"last_probe_attempt": None, "last_probe_ok": None, "last_seen": None,
            "probed_from": None, "capabilities": None, "error": ""}


def _entry_well_formed(e) -> bool:
    """Is a machine record shaped correctly (field set + capabilities either None or with every CAP_KEYS key).
    `load_snapshot` uses it to drop broken entries (self-healing; doesn't propagate into render / probe_fleet's `dict(prev)`);
    `problems()` uses it to report exactly which machine's record is broken."""
    if not isinstance(e, dict) or set(e) != set(_empty_entry()):
        return False
    caps = e.get("capabilities")
    return caps is None or (isinstance(caps, dict) and set(caps) == set(CAP_KEYS))


def _upgrade(e):
    """Old-schema records lacking only `ADDED_KEYS` → fill empty (not probed under new code); other gaps returned as is for `_entry_well_formed` to reject."""
    caps = e.get("capabilities") if isinstance(e, dict) else None
    if isinstance(caps, dict) and set(CAP_KEYS) - set(caps) <= set(ADDED_KEYS):
        return {**e, "capabilities": {**{k: "" for k in ADDED_KEYS}, **caps}}
    return e


def _merge_entry(prev: dict, outcome: ProbeOutcome, *, probed_from: str, now: float | None) -> dict:
    entry = dict(prev)
    entry["last_probe_attempt"] = _iso(now)
    entry["last_probe_ok"] = outcome.ok
    if outcome.ok:
        entry["last_seen"] = entry["last_probe_attempt"]
        entry["probed_from"] = probed_from
        entry["capabilities"] = outcome.capabilities
        entry["error"] = ""
    else:
        entry["error"] = outcome.error
    return entry


def snapshot_path(root: Path) -> Path:
    return root / SNAPSHOT_REL


def load_snapshot(root: Path) -> dict:
    """Read the in-repo snapshot; missing file, invalid JSON, or a top level that isn't "an object with machines" → empty snapshot (no crash).
    It's a generated artifact; if it crashes it can't self-heal — the next `fleet probe` must still run, so treating it as never probed beats crashing.
    `problems()` (the drift-test criterion) doesn't use this; it must report exactly how it's broken rather than swallow it here."""
    p = snapshot_path(root)
    if not p.is_file():
        return {"schema": SCHEMA_VERSION, "machines": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"schema": SCHEMA_VERSION, "machines": {}}
    if not isinstance(data, dict) or not isinstance(data.get("machines"), dict):
        return {"schema": SCHEMA_VERSION, "machines": {}}
    # A single machine record is malformed (not the whole JSON, just this entry): drop it as never probed; ⛔ don't pass a malformed
    # dict along — probe_fleet's `dict(prev)` and render()'s field access assume well-formed entries.
    clean = {mid: e for mid, e in ((m, _upgrade(x)) for m, x in data["machines"].items()) if _entry_well_formed(e)}
    return {**data, "machines": clean}


def save_snapshot(root: Path, data: dict) -> None:
    p = snapshot_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def probe_fleet(root: Path, *, run: Run = subprocess.run, self_id: str | None = None,
                 now: float | None = None, registry: C.Registry | None = None) -> dict:
    """Probe the machines reachable this round and merge with the existing in-repo snapshot (unreachable ones kept as is). Not persisted; the caller decides whether to save_snapshot."""
    registry = registry or C.load()
    self_id = self_id or host_id()
    existing = load_snapshot(root).get("machines", {})
    machines: dict[str, dict] = {}
    for m in registry.machines:
        if not m.dev_clone:
            continue
        prev = existing.get(m.id) or _empty_entry()
        if m.id == self_id:
            outcome = probe_target(run, alias=None)
        elif m.ssh:
            outcome = probe_target(run, alias=m.ssh)
        else:
            machines[m.id] = prev            # unreachable (no fixed address / ssh alias): kept as is, nothing invented
            continue
        machines[m.id] = _merge_entry(prev, outcome, probed_from=self_id, now=now)
    return {"schema": SCHEMA_VERSION, "machines": machines}


def render(snapshot: dict) -> str:
    lines = [f"schema={snapshot.get('schema')}"]
    for mid, e in sorted(snapshot.get("machines", {}).items()):
        caps = e.get("capabilities")
        if caps is None:
            lines.append(f"- {mid}: never probed"
                         + (f" (last attempt {e['last_probe_attempt']} failed: {e.get('error')})"
                            if e.get("last_probe_attempt") else ""))
            continue
        ok = e.get("last_probe_ok")
        stale = "" if ok else f"  ⚠ last re-probe failed ({e.get('last_probe_attempt')}): {e.get('error')}"
        hooks = caps.get("codex_hooks") or ""
        hooks_warn = (f"  ⚠ Codex does not trust this repo's hooks (codex_hooks={hooks}): codex exec silently skips hooks;"
                      " fix: docs/features/codex-hook-trust.md" if hooks not in ("", "trusted", "none") else "")
        # Empty value has two causes: codex not installed, or installed but that machine's bin/gideon-dev lacks the codex-hooks subcommand (old code;
        # it appears after a pull and re-probe) — when codex=True, don't claim "not installed".
        hooks_shown = hooks or ("(codex-hooks unjudgeable, re-probe pending)" if caps["codex"] else "(codex not installed)")
        sess = caps.get("codex_session_hooks") or ""
        sess_shown = sess or ("(re-probe pending)" if caps["codex"] else "(codex not installed)")
        sess_warn = (f"  ⚠ Codex hooks in the dispatch session dir don't read back as trusted (codex_session_hooks={sess}): dispatch won't start codex,"
                     " see docs/design/codex-hook-trust-mechanism.md, dispatch sessions section" if sess not in ("", "trusted") else "")
        lines.append(f"- {mid}: probed at {e.get('last_seen')} (from {e.get('probed_from')}) "
                     f"python={caps['python']} venv_ok={caps['venv_ok']}({caps['venv_detail']}) "
                     f"psql={caps['psql']} adb={caps['adb']} claude={caps['claude']} codex={caps['codex']} "
                     f"initdb={caps['initdb']} codex_hooks={hooks_shown} codex_session_hooks={sess_shown}"
                     f"{stale}{hooks_warn}{sess_warn}")
    return "\n".join(lines)


def problems(root: Path, registry: C.Registry | None = None) -> list[str]:
    """For the drift test: do the in-repo snapshot's format / machine set still match the code's criteria and machines.toml?"""
    registry = registry or C.load()
    want = {m.id for m in registry.machines if m.dev_clone}
    p = snapshot_path(root)
    if not p.is_file():
        return [f"no snapshot file: {SNAPSHOT_REL} (run bin/gideon-dev fleet probe once)"]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return [f"{SNAPSHOT_REL} is not valid JSON: {e}"]
    if not isinstance(data, dict):
        return [f"{SNAPSHOT_REL} top level is not an object (it is {type(data).__name__})"]
    errs = []
    if data.get("schema") != SCHEMA_VERSION:
        errs.append(f"schema={data.get('schema')!r}, code requires {SCHEMA_VERSION} (rerun fleet probe)")
    machines = data.get("machines")
    if not isinstance(machines, dict):
        return errs + [f"{SNAPSHOT_REL}: machines is not an object"]
    got = set(machines)
    if got != want:
        errs.append(f"{SNAPSHOT_REL} machines {sorted(got)} don't match the dev_clone machines in machines.toml {sorted(want)}")
    for mid, e in machines.items():
        if not isinstance(e, dict) or set(e) != set(_empty_entry()):
            errs.append(f"{mid}: fields are not {sorted(_empty_entry())}")
            continue
        caps = e.get("capabilities")
        if caps is not None and not (isinstance(caps, dict) and set(caps) == set(CAP_KEYS)):
            errs.append(f"{mid}.capabilities fields are not {sorted(CAP_KEYS)}")
    return errs
