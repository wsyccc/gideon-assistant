# -*- coding: utf-8 -*-
"""Generate agent-facing files from config/*.toml. Never hand-edit generated files — `gideon-dev gen --check` and tests go red.

Generates:
- `.claude/agents/<expert>.md`  Claude Code subagent definitions (expert duties, capabilities, knowledge sources, boundaries)
- `.agents/agents/<expert>.md`  Antigravity (agy) expert cards (same body; frontmatter carries the agy tool list, `_agy_tools`)
- `docs/generated/capabilities.md`  capability table (for humans)
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

from .. import config as C

HEADER = "<!-- Generated: run bin/gideon-dev gen after editing config/*.toml. Do not edit by hand. -->\n"


def _capability_card_id(c: C.Capability) -> str:
    """Feature card id owning this capability's handler code (= pointer to its usage doc); no handler or no covering card -> "".
    The expert index pack lists one "capability -> feature card" pointer per line from this, reusing expertgate.py instead of re-deciding ownership."""
    from . import expertgate as EG
    from . import features as F
    root = _ROOT[0]
    cache = _CARD_CACHE[-1] if _CARD_CACHE else None
    if cache is None:
        cards = F.load_cards(root)
    elif root in cache:
        cards = cache[root]
    else:
        cards = cache[root] = F.load_cards(root)
    card = EG.capability_card(c, cards, root)
    return card.id if card is not None else ""


#: Feature cards are read once per generation run (`generate` / `agent_files`): reading all cards per capability row made
#: `gen --check` take 30+ seconds; outside that scope (calling `expert_md` directly) cards are read fresh each time — no cross-call cache (cards change).
_CARD_CACHE: list[dict] = []


@contextmanager
def _cards_once():
    _CARD_CACHE.append({})
    try:
        yield
    finally:
        _CARD_CACHE.pop()


def _cap_line(c: C.Capability) -> str:
    ps = ", ".join(f"{p.name}{'' if p.required else '?'}:{p.type}" for p in c.params) or "none"
    what = c.title + (f" (note: {c.note})" if c.note else "")
    ptr = _capability_card_id(c)
    return f"| `{c.id}` | {c.status} | {c.kind} | {what.replace('|', '/')} | {ps} | {('`' + ptr + '`') if ptr else '—'} |"


_ROOT = [C.REPO_ROOT]

#: Dev-discipline pointer: identical for gideon-dev and every domain expert; the discipline itself lives only in docs/dev/dev-discipline.md.
#: Index packs have a 6KB cap (expertgate.INDEX_MAX_BYTES), so only a pointer goes here — never copy the discipline content in.
DEV_DISCIPLINE = "docs/dev/dev-discipline.md"
DEV_SECTION = (
    "## Dev discipline (same as gideon-dev)\n"
    # The graph-or-not page shares this line: the gideon-calendar index pack is only a few bytes under the 6KB cap, add no lines
    f"- First read `{DEV_DISCIPLINE}`, `docs/design/langgraph-start.md` (graph or not); change only code whose card expert is you, else `backlog add --expert <owner>`.\n"
)
NEW_CAP_LINE = "- Need a new capability -> hand it to gideon-dev to implement, test and verify live before registering it as enabled."     # for experts that cannot write code (gideon)


def can_develop(e: C.Expert) -> bool:
    from .devmode import DEV_MODES
    return e.mode in DEV_MODES


def _external_body(e: C.Expert) -> list[str]:
    """Index pack for an external-repo expert (mode=external): registry + that repo's expert card (`extrepo.card_text`, the same text injected via `--agents` at dispatch)."""
    from . import extrepo as EX
    try:
        spec = EX.for_expert(e.id, EX.load(_ROOT[0] / "config"))      # registry of the tree being rendered (verification runs in another worktree)
    except EX.ExtRepoError:
        spec = None
    lines = [HEADER.strip(), "", f"# {e.id} —— {e.title}", "", e.summary, ""]
    if e.owns:
        lines += ["## Owns", *[f"- {x}" for x in e.owns], ""]
    if e.not_owns:
        lines += ["## Does not own (hand off)", *[f"- {x}" for x in e.not_owns], ""]
    if spec is not None:
        lines += ["## How it works (registered in config/extrepos.toml; injected via `claude --agents` at dispatch)", "", EX.card_text(spec).rstrip(), ""]
    return lines


def _expert_body(reg: C.Registry, e: C.Expert) -> list[str]:
    if e.mode == "external":
        return _external_body(e)
    caps = [c for c in reg.capabilities if c.expert == e.id]
    lines = [HEADER.strip(), "", f"# {e.id} —— {e.title}", "", e.summary, ""]
    if e.owns:
        lines += ["## Owns", *[f"- {x}" for x in e.owns], ""]
    if e.not_owns:
        lines += ["## Does not own (hand off)", *[f"- {x}" for x in e.not_owns], ""]
    if caps:
        lines += ["## Capabilities (single registry: config/capabilities.toml)", "",
                  "| Capability | Status | Kind | What it does | Params | Feature card |", "| --- | --- | --- | --- | --- | --- |",
                  *[_cap_line(c) for c in caps], "",
                  "Call via the executor `bin/gideon run <capability> k=v ...` (write capabilities add `--request-id`); "
                  "proposed = not implemented yet, don't pretend it works.", ""]
    if e.knowledge:
        lines += ["## Read these first", *[f"- {x}" for x in e.knowledge], ""]
    # Knowledge cards are not inlined: the source of truth is the DB; a knowledge add by any session must not make generated files stale and turn someone's pre-push red.
    lines += ["## Knowledge cards (in DB)",
              f"- list `bin/gideon-dev knowledge list --expert {e.id}`; recall `bin/gideon-dev knowledge recall <keywords> --expert {e.id}`",
              ""]
    lines += ["## Rules",
              "- Report only what you actually read; if you can't read it, say so.",
              "- Writes go through the executor with a request_id and are read back; unclear results are recorded as unknown — never re-run side effects.",
              "- Secrets (tokens, passwords) are never printed, written to files, or put in the conversation.",
              *([] if can_develop(e) else [NEW_CAP_LINE]), ""]
    if can_develop(e):
        lines += [DEV_SECTION]
    return lines


def expert_md(reg: C.Registry, e: C.Expert) -> str:
    desc = e.summary.replace("\n", " ")
    fm = ["---", f"name: {e.id}", f"description: {e.title}. {desc}"]
    if e.tools and e.tools != "*":
        fm.append(f"tools: {e.tools}")
    fm.append("---")
    return "\n".join([*fm, *_expert_body(reg, e)])


#: Full tool list for agy expert cards (`e.tools` is `*` or empty). Measured on agy 1.5.18: without `tools` in the
#: frontmatter `agy -p --agent gideon-dev` only gets read-only tools and `write_file` fails with `unknown tool`, so list them explicitly.
AGY_ALL_TOOLS = ("read_file", "write_file", "edit_file", "run_command", "manage_task", "invoke_subagent", "search_web")
#: Claude tool names (`tools` in `config/experts.toml`) -> agy tool names; unknown names are dropped (give less rather than more).
AGY_TOOL_MAP = {"Read": "read_file", "Write": "write_file", "Edit": "edit_file", "MultiEdit": "edit_file",
                "Bash": "run_command", "Agent": "invoke_subagent", "Task": "invoke_subagent",
                "WebSearch": "search_web"}
AGY_FALLBACK_TOOL = "read_file"


def _agy_tools(tools: str) -> list[str]:
    """`e.tools` (Claude notation, `*` or `"Bash, Read"`) -> agy tool list, deduplicated in `AGY_ALL_TOOLS` order; nothing maps -> read-only fallback."""
    t = (tools or "").strip()
    if not t or t == "*":
        return list(AGY_ALL_TOOLS)
    want = {AGY_TOOL_MAP[n] for n in (x.strip() for x in t.split(",")) if n in AGY_TOOL_MAP}
    return [x for x in AGY_ALL_TOOLS if x in want] or [AGY_FALLBACK_TOOL]


def agy_expert_md(reg: C.Registry, e: C.Expert) -> str:
    """Antigravity (agy) expert card (`.agents/agents/<id>.md`): supports `agy --agent <id>` and `invoke_subagent`."""
    desc = json.dumps(f"{e.title}. {e.summary}".replace("\n", " "), ensure_ascii=False)   # a JSON string = a valid YAML double-quoted string
    fm = ["---", f"name: {e.id}", f"description: {desc}", "mainAgent: true", "subagent: true",
          f"tools: [{', '.join(_agy_tools(e.tools))}]", "---"]
    return "\n".join([*fm, *_expert_body(reg, e)])


def capabilities_md(reg: C.Registry) -> str:
    lines = [HEADER, "# Capability table", "", "| Capability | Status | Kind | What it does | Params | Feature card |", "| --- | --- | --- | --- | --- | --- |"]
    for e in reg.experts:
        for c in reg.capabilities:
            if c.expert == e.id:
                lines.append(_cap_line(c))
    lines += ["", "Experts:", *[f"- **{e.id}** {e.title}: {e.summary}" for e in reg.experts], ""]
    return "\n".join(lines)


def catalog_md(reg: C.Registry, root: Path) -> str:
    """Config-sourced part of the capability catalog (the runtime-injected version adds the stored secret names). The catalog body itself is Chinese by design (it is Qwen's prompt, see gateway/capcatalog.py)."""
    from ..gateway import capcatalog as CC
    cfg = root / "config"
    from .. import usagecards as U
    body = CC.render(reg, CC.load_sources(cfg), CC.load_services(cfg), None, cards=U.load(root))
    return f"{HEADER}# Gideon capability catalog (injected by code into every Qwen call; sourced from config/*.toml, stored credential names added at runtime)\n\n{body}\n"


def _agent_outputs(reg: C.Registry, root: Path) -> dict[Path, str]:
    out = {root / ".claude" / "agents" / f"{e.id}.md": expert_md(reg, e) for e in reg.experts}
    out.update({root / ".agents" / "agents" / f"{e.id}.md": agy_expert_md(reg, e) for e in reg.experts})
    return out


def agent_files(root: Path) -> dict[str, str]:
    """What the expert index packs (`.claude/agents/`, `.agents/agents/`) **should** look like given the registry and feature
    cards under root: repo-relative path -> full text. Dispatch verification computes this on a temp tree (`landcheck`): capability handlers are not imported (tree code never runs); `_ROOT` temporarily points there and is restored afterwards."""
    reg = C.load(root / "config", check_handlers=False)
    old = _ROOT[0]
    _ROOT[0] = root
    try:
        with _cards_once():
            return {p.relative_to(root).as_posix(): t for p, t in _agent_outputs(reg, root).items()}
    finally:
        _ROOT[0] = old


def gate_outputs(root: Path) -> dict[Path, str]:
    """Gate table (`gates.py`) -> the gate section of AGENTS.md + docs/generated/gates.md. No config/gates.toml or AGENTS.md
    (temp repo root in tests) -> generate nothing. Unreadable registry -> ConfigError (same path as config validation); whether
    pointers are right (card / check / file exists) is tested by `gates.reconcile`, not here (temp roots only copy config/)."""
    from . import gates as G
    agents = root / "AGENTS.md"
    if not (root / G.GATES_FILE).is_file() or not agents.is_file():
        return {}
    try:
        reg = G.load(root)
        return {agents: G.apply_agents(agents.read_text(encoding="utf-8"), G.render_agents_block(reg)),
                root / G.DOC_OUT: G.render_doc(reg, root)}
    except G.GateError as e:
        raise C.ConfigError(str(e)) from e


def _gate_block_onto(cur: str, want: str) -> str:
    from . import gates as G
    block = G.GATES_START + want.split(G.GATES_START, 1)[1].split(G.GATES_END, 1)[0] + G.GATES_END
    return G.apply_agents(cur, block)


def outputs(reg: C.Registry, root: Path) -> dict[Path, str]:
    out = _agent_outputs(reg, root)
    out[root / "docs" / "generated" / "capabilities.md"] = capabilities_md(reg)
    out[root / "docs" / "generated" / "gideon-catalog.md"] = catalog_md(reg, root)
    out.update(gate_outputs(root))
    return out


def generate(root: Path | None = None, *, check: bool = False) -> list[Path]:
    """Write (or only check) generated files -> list of files that differ / were rewritten. Check mode also reports stray gideon-*.md."""
    root = root or C.REPO_ROOT
    old = _ROOT[0]
    _ROOT[0] = root
    try:                                             # restore afterwards, else after generate(tmp) in a test, expert_md in the same process looks for cards under tmp
        reg = C.load(root / "config")
        with _cards_once():
            want = outputs(reg, root)
    finally:
        _ROOT[0] = old
    drift = []
    for path, text in want.items():
        cur = path.read_text(encoding="utf-8") if path.exists() else None
        if path == root / "AGENTS.md" and cur is not None:
            text = _gate_block_onto(cur, text)       # replace only the gate section; keep the rest as just read (don't overwrite concurrent edits with an older snapshot)
        if cur != text:
            drift.append(path)
            if not check:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
    for agents in (root / ".claude" / "agents", root / ".agents" / "agents"):
        if agents.is_dir():
            for p in agents.glob("gideon*.md"):
                if p not in want:
                    drift.append(p)
                    if not check:
                        p.unlink()
    return drift
