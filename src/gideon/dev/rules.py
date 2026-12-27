# -*- coding: utf-8 -*-
"""Development rules: one rule per file (`rules/<domain>/<id>.md`), agent-agnostic (shared by Claude Code / Codex / Qwen).

File format: TOML frontmatter (wrapped in `+++`) + body.

    +++
    id = "runtime.venv-only"
    title = "Only use the repo .venv Python"
    trigger = "global"            # global = read once per session before writing code; path = read only when touching files matching paths
    paths = []                    # globs when trigger = "path" (relative to repo root, ** spans dirs)
    enforcement = "machine"       # machine = code / tests enforce it; judgment = relies on being read and followed
    enforced_by = ["bin/gideon-python", "tests/test_runtime.py"]
    summary = "one sentence, goes into the AGENTS.md rules section"
    +++
    Body: why, how, counter-examples.

Write gate (`gideon-dev hook pre-write`): before writing a repo file, AGENTS.md, REVIEW_GUIDE.md, all global rules and
the path rules matching that file must have been read. "Read" = a receipt (`.rules-gate/<session>.json`, recording file
sha256; a changed rule must be re-read). Receipt sources: Claude's Read tool on that file (PostToolUse), or any agent
running `bin/gideon-dev rules read … --session <session>` / `bin/gideon-dev context --files … --session <session>`. The
required list also includes matching feature cards (features.py).
The required pack holds only rules and feature cards (gate slimming): open backlog items attached to those cards
(backlog.py `cards` field) ⛔ are no longer required reading (dozens per card made one rule change require reading
dozens of files); the `context` pack only ends with their count and how to look (`open_backlog_hint`), no blocking.
"""
from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .. import config as C
from . import features as F

RULES_DIR = "rules"
ALWAYS_READ = ("AGENTS.md", "REVIEW_GUIDE.md")
TRIGGERS = ("global", "path")
ENFORCEMENTS = ("machine", "judgment")
GATE_DIR = ".rules-gate"
PRE_EDIT = "pre-edit:"             # receipt prefix marking "read the then-current version right before writing" (hooks._note_fresh_before_edit)
HINT_IDS = 6                       # max ids listed per card in the open-backlog hint
INDEX_START, INDEX_END = "<!-- rules:global:start -->", "<!-- rules:global:end -->"


class RuleError(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    trigger: str
    summary: str
    path: Path                       # relative to repo root
    paths: tuple[str, ...] = ()
    enforcement: str = "judgment"
    enforced_by: tuple[str, ...] = ()
    body: str = field(default="", repr=False)

    def matches(self, rel: str) -> bool:
        return self.trigger == "path" and any(_glob(rel, g) for g in self.paths)


_glob = F.glob_match


def parse_rule_text(rel: Path, text: str) -> Rule:
    """Same parsing as `parse_rule` without touching disk — used by `rulestrength.py` to parse `git show <rev>:<path>`
    content from a historical git rev (that version of the rule file is not in the worktree, so no `Path` can be passed to
    `parse_rule`)."""
    m = re.match(r"\A\+\+\+\n(.*?)\n\+\+\+\n?(.*)\Z", text, re.S)
    if not m:
        raise RuleError(f"{rel}: missing +++ TOML frontmatter")
    try:
        fm = tomllib.loads(m.group(1))
    except tomllib.TOMLDecodeError as e:
        raise RuleError(f"{rel}: frontmatter is not valid TOML: {e}") from e
    for k in ("id", "title", "trigger", "summary"):
        if not fm.get(k):
            raise RuleError(f"{rel}: missing field {k}")
    if fm["trigger"] not in TRIGGERS:
        raise RuleError(f"{rel}: trigger must be one of {TRIGGERS}")
    if fm["trigger"] == "path" and not fm.get("paths"):
        raise RuleError(f"{rel}: trigger=path requires paths")
    if fm.get("enforcement", "judgment") not in ENFORCEMENTS:
        raise RuleError(f"{rel}: enforcement must be one of {ENFORCEMENTS}")
    if fm.get("enforcement") == "machine" and not fm.get("enforced_by"):
        raise RuleError(f"{rel}: machine rules must set enforced_by (which code / test enforces it)")
    domain = rel.parts[1] if len(rel.parts) > 2 else ""
    if not fm["id"].startswith(domain + "."):
        raise RuleError(f"{rel}: id must start with the directory name {domain}.")
    if rel.stem != fm["id"]:
        raise RuleError(f"{rel}: file name must equal the id")
    return Rule(id=fm["id"], title=fm["title"], trigger=fm["trigger"], summary=fm["summary"], path=rel,
                paths=tuple(fm.get("paths", ())), enforcement=fm.get("enforcement", "judgment"),
                enforced_by=tuple(fm.get("enforced_by", ())), body=m.group(2).strip())


def parse_rule(root: Path, p: Path) -> Rule:
    return parse_rule_text(p.relative_to(root), p.read_text(encoding="utf-8"))


def load_rules(root: Path | None = None) -> list[Rule]:
    root = root or C.REPO_ROOT
    rules = [parse_rule(root, p) for p in sorted((root / RULES_DIR).glob("*/*.md"))]
    ids = [r.id for r in rules]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        raise RuleError(f"duplicate rule ids: {sorted(dup)}")
    for r in rules:
        for e in r.enforced_by:
            if not (root / e.split("::")[0]).exists():
                raise RuleError(f"{r.path}: enforced_by points to missing {e}")
    return rules


def required_for(root: Path, rules: list[Rule], rel_files: list[str], *,
                 cards: list | None = None) -> list[tuple[str, str]]:
    """Files that must be read before writing these files -> [(relpath, why)]: AGENTS / REVIEW_GUIDE, global rules, matching path rules, matching feature cards.
    ⛔ Open backlog items attached to the cards are not included (see `open_backlog_hint`)."""
    need: dict[str, str] = {}
    for f in ALWAYS_READ:
        need[f] = "required reading for every session before writing code"
    for r in rules:
        if r.trigger == "global":
            need[str(r.path)] = f"global rule {r.id}"
    for rel in rel_files:
        for r in rules:
            if r.matches(rel):
                need[str(r.path)] = f"{r.id} (because you are changing {rel})"
    cards = F.load_cards(root) if cards is None else cards      # budget stats load once and pass it in; don't re-read and re-parse per file
    for rel in rel_files:
        for c in F.cards_for(cards, rel):
            need.setdefault(c.path, f"feature card {c.id} (because you are changing {rel})")
    return list(need.items())


def open_backlog_hint(root: Path, rel_files: list[str], cards: list | None = None) -> str:
    """Matching cards still have open backlog items → a one-line hint (count + how to look); none → "". Hint only, not required reading, not blocking.
    Reads only the local cache (backlog.open_items_for_card), never connects to the DB."""
    from . import backlog as BL
    cards = F.load_cards(root) if cards is None else cards
    ids = dict.fromkeys(c.id for rel in rel_files for c in F.cards_for(cards, rel))
    hits = []
    for cid in ids:
        items = BL.open_items_for_card(root, cid)
        if items:
            shown = " ".join(it.id for it in items[:HINT_IDS]) + (" …" if len(items) > HINT_IDS else "")
            hits.append(f"{cid}: {len(items)} ({shown})")
    if not hits:
        return ""
    return "Open backlog items on these cards (not required reading; `bin/gideon-dev backlog show <id>` as needed): " + "; ".join(hits)


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else ""


class Receipts:
    def __init__(self, root: Path, session: str):
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session or "no-session")
        self.root = root
        self.path = root / GATE_DIR / f"{safe}.json"
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError):
            self.data = {}

    def mark(self, rel: str, digest: str | None = None) -> None:
        """digest: sha256 of the content the caller actually read (codex-post compares against the output it saw); default = read the file on disk now.
        Hooks of one session run concurrently (Codex runs several reads in parallel): take a file lock, re-read and merge
        under the lock, rename atomically; never overwrite wholesale from a stale snapshot (a later hook would erase earlier receipts)."""
        import fcntl
        import os
        val = digest if digest is not None else sha(self.root / rel)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                cur = json.loads(self.path.read_text())
            except (OSError, json.JSONDecodeError):
                cur = {}
            cur = cur if isinstance(cur, dict) else {}
            cur[rel] = val
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=0))
            os.replace(tmp, self.path)
            self.data = cur

    def has(self, rel: str) -> bool:
        return bool(self.data.get(rel)) and self.data[rel] == sha(self.root / rel)


def unread(root: Path, session: str, rel_files: list[str]) -> list[tuple[str, str]]:
    rec = Receipts(root, session)
    return [(f, why) for f, why in required_for(root, load_rules(root), rel_files) if not rec.has(f)]


def render_index(rules: list[Rule]) -> str:
    lines = ["<!-- Generated: bin/gideon-dev rules gen. Do not edit by hand. -->", "", "# Rules index", "",
             "| id | Trigger | Enforcement | Summary |", "| --- | --- | --- | --- |"]
    for r in rules:
        trig = r.trigger if r.trigger == "global" else "path: " + ", ".join(f"`{g}`" for g in r.paths)
        lines.append(f"| [`{r.id}`]({r.path.relative_to(RULES_DIR)}) | {trig} | {r.enforcement} | {r.summary} |")
    return "\n".join(lines) + "\n"


def render_global_block(rules: list[Rule]) -> str:
    lines = [INDEX_START, ""]
    for r in rules:
        if r.trigger == "global":
            lines.append(f"- `{r.id}` — {r.title} → `{r.path}`")  # titles only: summaries and bodies are in the read pack anyway; repeating them costs budget
    lines += ["", INDEX_END]
    return "\n".join(lines)


def generate(root: Path | None = None, *, check: bool = False) -> list[Path]:
    root = root or C.REPO_ROOT
    rules = load_rules(root)
    drift: list[Path] = []
    idx = root / RULES_DIR / "INDEX.md"
    want = render_index(rules)
    if (idx.read_text(encoding="utf-8") if idx.exists() else None) != want:
        drift.append(idx)
        if not check:
            idx.write_text(want, encoding="utf-8")
    agents = root / "AGENTS.md"
    text = agents.read_text(encoding="utf-8")
    if INDEX_START not in text or INDEX_END not in text:
        raise RuleError("AGENTS.md is missing the rules section markers")
    a, rest = text.split(INDEX_START, 1)
    _, b = rest.split(INDEX_END, 1)
    new = a + render_global_block(rules) + b
    if new != text:
        drift.append(agents)
        if not check:
            agents.write_text(new, encoding="utf-8")
    return drift


def patch_files(patch: str) -> list[str]:
    """Files touched by Codex apply_patch text, including rename targets (`*** Move to:`; recognizing only source paths
    would let a rename move a file of one's own domain over a protected target)."""
    return re.findall(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+)$", patch, re.M)
