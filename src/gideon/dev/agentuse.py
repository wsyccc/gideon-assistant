# -*- coding: utf-8 -*-
"""Agent call-site registry gate. Design decision: gideon-dev's most basic, hardest gate — solve with code whatever code
can solve; only then use an agent, and the agent comes with hard gates too. This module turns that gate into machine rules:

- `call_sites(root)`: scan `.py` files under `src/` and `services/` (excluding tests and the definition files under
  agents/ themselves) for `Call` nodes whose name contains `run_agent` — covering `run_agent(...)`, the alias
  `run_agent_fn(...)` and module-prefixed `AR.run_agent(...)` (the same trick as `tests/test_agent_gate.py::python_spawns`).
  Plus `DIRECT_BYPASS_FILES`: old files that already justified "bypassing runner" in `tests/test_agent_gate.py::ALLOW`
  but still "hand a whole flow to an agent" rather than "start a dev session" (currently only alex_agent.py) — that gate
  covers "goes through runner or not", this one covers "why use an agent, how is its output checked"; both must be registered.
- `load_uses(root)` / `problems(root)`: read `config/agent_uses.toml`; missing registrations, too-short (boilerplate)
  fields, entries pointing at missing files, or stale entries for files that no longer call an agent are all red.
  `tests/test_agent_uses.py` runs `problems()`.
- `call_sites_in_text(text)`: decides whether a piece of Python source text (not a file on disk) has call sites, for
  `commitgate.py` to tell "does this commit turn a file from 'no agent calls' into 'calls an agent'" — commits adding
  call sites must carry an `Agent-Use: <id>` trailer; merely touching an existing call site doesn't require reclaiming.

Docs: `docs/design/agent-use-registry.md`.
"""
from __future__ import annotations

import ast
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

RUNTIME_ROOTS = ("src", "services")
USES_FILE = "config/agent_uses.toml"
REQUIRED_FIELDS = ("code_part", "agent_part", "why_not_code", "output_check", "fallback")
MIN_FIELD_CHARS = 10

#: Definition file of the unified call entry — `run_agent` is defined here; not a "call site".
DEFINITION_FILES = {
    "src/gideon/agents/runner.py",
    "src/gideon/agents/structured.py",
    "src/gideon/agents/base.py",
    "src/gideon/agents/claude.py",
    "src/gideon/agents/codex.py",
    "src/gideon/agents/creds.py",
    "src/gideon/agents/__init__.py",
    "src/gideon/dev/agentuse.py",
}

#: Old files that already justified "bypassing runner" in tests/test_agent_gate.py::ALLOW but still hand a whole flow to
#: an agent (not starting a dev session) — recognized explicitly by path here, since they don't call `run_agent` and the AST scan can't find them.
DIRECT_BYPASS_FILES = {
    "services/android_checkin/auto_checkin/autocheckin/alex_agent.py",
}


#: a call name containing one of these = uses an agent (`run_structured` = wants a structured result; still run_agent inside)
CALL_MARKS = ("run_agent", "run_structured")


class AgentUseError(ValueError):
    pass


@dataclass(frozen=True)
class Use:
    id: str
    file: str
    code_part: str
    agent_part: str
    why_not_code: str
    output_check: str
    fallback: str
    label: str = ""                    # Chinese by design: feature name on the model panel
    level: str = ""                    # which level's model order (agents/modelprefs.LEVELS)
    tier: str = ""                     # which model group (defaults to level)
    order: tuple[str, ...] = ()        # order hard-coded in code (panel marks it as an exception)


def _runtime_files(root: Path):
    for d in RUNTIME_ROOTS:
        base = root / d
        if not base.is_dir():
            continue
        for p in base.rglob("*.py"):
            rel = p.relative_to(root).as_posix()
            if "__pycache__" in rel or "/tests/" in f"/{rel}":
                continue
            if p.name.startswith("test_") or p.name == "conftest.py":
                continue
            yield rel, p


def call_sites_in_text(text: str) -> bool:
    """Does this source text contain a Name / Attribute reference whose name contains the substring run_agent (parse failure = no).

    Not only `Call` nodes: dependency injection for tests as in `services/home_network_monitor/triage.py::process()`
    (`def process(..., agent=run_agent, ...)`, actually calling `agent(task)`) counts too — `run_agent` as a default
    parameter value in a signature is a `Name` node, not a `Call`. Import statements (`from x import run_agent`) aren't
    misread: `ast.ImportFrom` names are string `alias`es producing no `Name`/`Attribute` nodes; string literals are
    `Constant`s and comments aren't in the AST at all — none of them trip this rule."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and any(m in n.id for m in CALL_MARKS):
            return True
        if isinstance(n, ast.Attribute) and any(m in n.attr for m in CALL_MARKS):
            return True
    return False


def call_sites(root: Path) -> set[str]:
    """Files (relative paths) in the repo that currently "use an agent to do work"; the registry gate reconciles against this list."""
    found = set()
    for rel, p in _runtime_files(root):
        if rel in DEFINITION_FILES:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if call_sites_in_text(text):
            found.add(rel)
    found |= {f for f in DIRECT_BYPASS_FILES if (root / f).is_file()}
    return found


def load_uses(root: Path) -> list[Use]:
    path = root / USES_FILE
    if not path.is_file():
        return []
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    out = []
    for row in data.get("use", []):
        out.append(Use(
            id=str(row.get("id", "")),
            file=str(row.get("file", "")),
            code_part=str(row.get("code_part", "")),
            agent_part=str(row.get("agent_part", "")),
            why_not_code=str(row.get("why_not_code", "")),
            output_check=str(row.get("output_check", "")),
            fallback=str(row.get("fallback", "")),
            label=str(row.get("label", "")),
            level=str(row.get("level", "")),
            tier=str(row.get("tier", "")),
            order=tuple(str(x) for x in row.get("order") or ()),
        ))
    return out


def field_problems(use: Use) -> list[str]:
    """Empty or too-short fields (<MIN_FIELD_CHARS chars, boilerplate like "yes" / "n/a") are red."""
    bad = []
    for f in REQUIRED_FIELDS:
        v = getattr(use, f).strip()
        if len(v) < MIN_FIELD_CHARS:
            bad.append(f"{use.id or '(no id)'}.{f} is empty or too short (<{MIN_FIELD_CHARS} chars, looks like boilerplate): {v!r}")
    return bad


def panel_problems(use: Use) -> list[str]:
    """Fields the model panel needs: Chinese name + level (else the feature is invisible / shows an internal id); tier / order must be registered values."""
    from ..agents.modelprefs import ENGINE_LABELS, LEVELS
    who, bad = use.id or "(no id)", []
    if not re.search(r"[\u4e00-\u9fff]", use.label):
        bad.append(f"{who}.label must be a Chinese feature name (shown on the model panel, ⛔ internal ids): {use.label!r}")
    if use.level not in LEVELS:
        bad.append(f"{who}.level must be one of {' / '.join(LEVELS)}: {use.level!r}")
    if use.tier and use.tier not in {x.tier for x in LEVELS.values()}:
        bad.append(f"{who}.tier unknown: {use.tier!r}")
    if set(use.order) - set(ENGINE_LABELS):
        bad.append(f"{who}.order has unknown engines: {list(use.order)}")
    return bad


def duplicate_ids(uses: list[Use]) -> list[str]:
    """Ids appearing more than once in the registry (after domain sessions edit entries individually, two entries of one
    expert reusing an id would let the later one silently override the earlier when the commit gate claims by id)."""
    seen: dict[str, int] = {}
    for u in uses:
        if u.id:
            seen[u.id] = seen.get(u.id, 0) + 1
    return sorted(i for i, n in seen.items() if n > 1)


def problems(root: Path) -> list[str]:
    """Registry gate: new code bypassing the registry, too-short / boilerplate fields, entries pointing at missing files or files no longer calling an agent -> red."""
    uses = load_uses(root)
    out: list[str] = []
    seen_files: dict[str, str] = {}
    dup = duplicate_ids(uses)
    if dup:
        out.append(f"duplicate ids in {USES_FILE} (`Agent-Use: <id>` must identify one entry): " + ", ".join(dup))
    for u in uses:
        if not u.id:
            out.append(f"config/agent_uses.toml has an entry without id (file={u.file!r})")
            continue
        if u.file in seen_files:
            out.append(f"{u.file} is registered twice ({seen_files[u.file]} and {u.id}); register each file once")
        else:
            seen_files[u.file] = u.id
        if not u.file or not (root / u.file).is_file():
            out.append(f"{u.id} registers file={u.file!r}, which doesn't exist; delete or fix it")
        out += field_problems(u) + panel_problems(u)
    labels = [u.label for u in uses if u.label]
    if dup_labels := sorted({x for x in labels if labels.count(x) > 1}):
        out.append(f"duplicate Chinese feature names in {USES_FILE} (indistinguishable on the panel): " + ", ".join(dup_labels))
    found = call_sites(root)
    unregistered = sorted(found - set(seen_files))
    if unregistered:
        out.append("these places use an agent but aren't registered (add an entry to config/agent_uses.toml; "
                    "code_part/agent_part/why_not_code/output_check/fallback are all required): " + ", ".join(unregistered))
    stale = sorted(f for f in seen_files if f not in found)
    if stale:
        out.append("these entries no longer call an agent; remove them from config/agent_uses.toml: " + ", ".join(stale))
    return out
