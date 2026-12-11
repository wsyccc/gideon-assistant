# -*- coding: utf-8 -*-
"""Feature cards + reading budget. Docs: docs/dev/features.md.

One short card per feature, `docs/features/<id>.md` (TOML frontmatter wrapped in `+++`):

    +++
    id = "relay"                                   # = file name
    title = "Rate-limit relay"
    summary = "one sentence"
    expert = "gideon-dev"                          # owning expert (an id registered in config/experts.toml)
    paths = ["src/gideon/dev/relay.py"]            # code governed by this card (glob, ** spans dirs)
    design = ["docs/design/relay.md"]              # detailed design docs (read on demand, not in the read pack)
    tests = ["tests/test_relay.py"]                # optional
    +++
    Body: entry points, where the key rules live, what to watch out for when changing it.

- Every card must name its owning expert (`expert`): who is responsible for this behavior, not who wrote the code
  (gideon-dev writes most code). Syntactically only a non-empty string is required; whether the expert is really
  registered is checked against `config/experts.toml` by `unregistered_experts()` (run by `bin/gideon-dev features check`
  and the commit gate) — kept out of `parse_card` so card parsing doesn't depend on the global registry singleton and
  fake-repo tests aren't affected.

- Changing a file matched by a card's paths -> the write gate requires reading the card first (`rules.required_for`
  merges cards into the required list, shared by Claude / Codex / Qwen); open backlog items attached to matched cards are
  also required reading (`backlog.py` `cards` field) but don't count against the budget (see over_budget).
- Read pack = AGENTS.md + REVIEW_GUIDE.md + global rules + matching path rules + matching cards; the read pack of any code
  file must be <= budget (`docs/features/budget.toml`, initial INITIAL_BUDGET; raising it requires ceiling_reason).
- Every code file under src/ services/ bin/ is covered by at least one card; temporarily uncovered files may only be listed in uncovered.txt, which only shrinks.
"""
from __future__ import annotations

import fnmatch
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

FEATURES_DIR = "docs/features"
BUDGET_FILE = FEATURES_DIR + "/budget.toml"
UNCOVERED_FILE = FEATURES_DIR + "/uncovered.txt"
CARD_MAX_BYTES = 3_000
INITIAL_BUDGET = 24_000            # initial reading budget (sized for Qwen's context); raising it requires ceiling_reason in budget.toml
DESIGN_DOC_MAX_BYTES = 8_000       # per-page cap for docs/design; split the page when exceeded
CODE_ROOTS = ("src", "services", "bin")
CODE_SUFFIXES = (".py", ".js", ".cjs", ".mjs", ".sh")
SKIP_PARTS = {"__pycache__", "node_modules", ".venv", ".pytest_cache"}
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class FeatureError(ValueError):
    pass


def glob_match(rel: str, pattern: str) -> bool:
    if "**" in pattern:
        rx = re.escape(pattern).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
        return re.fullmatch(rx, rel) is not None
    return fnmatch.fnmatchcase(rel, pattern)


@dataclass(frozen=True)
class Card:
    id: str
    title: str
    summary: str
    expert: str                                # owning expert (an id in config/experts.toml)
    path: str                                  # relative to repo root
    paths: tuple[str, ...]
    design: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    body: str = field(default="", repr=False)

    def matches(self, rel: str) -> bool:
        return any(glob_match(rel, g) for g in self.paths)

    @property
    def docs(self) -> tuple[str, ...]:
        """Changing behavior governed by this card: updating any one of these counts as syncing the docs."""
        return (self.path, *self.design)


def parse_card(root: Path, p: Path) -> Card:
    rel = str(p.relative_to(root))
    text = p.read_text(encoding="utf-8")
    m = re.match(r"\A\+\+\+\n(.*?)\n\+\+\+\n?(.*)\Z", text, re.S)
    if not m:
        raise FeatureError(f"{rel}: missing +++ TOML frontmatter")
    try:
        fm = tomllib.loads(m.group(1))
    except tomllib.TOMLDecodeError as e:
        raise FeatureError(f"{rel}: frontmatter is not valid TOML: {e}") from e
    for k in ("id", "title", "summary", "expert", "paths", "design"):
        if not fm.get(k):
            raise FeatureError(f"{rel}: missing field {k}")
    if not _ID_RE.match(fm["id"]) or p.stem != fm["id"]:
        raise FeatureError(f"{rel}: id may only use lowercase letters / digits / -, and must equal the file name")
    if not isinstance(fm["expert"], str):
        raise FeatureError(f"{rel}: expert must be a string")
    for k in ("paths", "design", "tests"):
        if not isinstance(fm.get(k, []), list):
            raise FeatureError(f"{rel}: {k} must be a list")
    for d in [*fm["design"], *fm.get("tests", [])]:
        if not (root / d).exists():
            raise FeatureError(f"{rel}: points to missing {d}")
    return Card(id=fm["id"], title=fm["title"], summary=fm["summary"], expert=fm["expert"], path=rel,
                paths=tuple(fm["paths"]), design=tuple(fm["design"]), tests=tuple(fm.get("tests", ())),
                body=m.group(2).strip())


def load_cards(root: Path) -> list[Card]:
    d = root / FEATURES_DIR
    if not d.is_dir():
        return []
    return [parse_card(root, p) for p in sorted(d.glob("*.md")) if p.name != "README.md"]


def cards_for(cards: list[Card], rel: str) -> list[Card]:
    return [c for c in cards if c.matches(rel)]


def unregistered_experts(cards: list[Card], reg) -> list[str]:
    """A card's expert must be an id registered in `config/experts.toml` (every feature needs an owning expert).
    `reg` is a `gideon.config.Registry` (duck-typed, only `.expert(id)` is used) — passed in rather than calling
    `C.registry()` here so `parse_card`/`load_cards` don't depend on the global registry singleton, and fake-repo tests
    (the `repo` fixture in `tests/test_features.py`) aren't affected by the real experts.toml or lru_cache call order."""
    return [f"{c.path}: expert {c.expert!r} is not registered" for c in cards if reg.expert(c.expert) is None]


def is_code(rel: str) -> bool:
    parts = rel.split("/")
    if parts[0] not in CODE_ROOTS or SKIP_PARTS & set(parts):
        return False
    return parts[0] == "bin" and len(parts) == 2 or rel.endswith(CODE_SUFFIXES)


def code_files(root: Path) -> list[str]:
    out = []
    for top in CODE_ROOTS:
        base = root / top
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file():
                rel = str(p.relative_to(root))
                if is_code(rel):
                    out.append(rel)
    return sorted(out)


def uncovered(root: Path, cards: list[Card] | None = None) -> list[str]:
    cards = load_cards(root) if cards is None else cards
    return [f for f in code_files(root) if not cards_for(cards, f)]


def allowed_uncovered(root: Path) -> set[str]:
    p = root / UNCOVERED_FILE
    if not p.exists():
        return set()
    return {ln.strip() for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")}


@dataclass(frozen=True)
class Budget:
    max_bytes: int
    ceiling_reason: str = ""


def load_budget(root: Path) -> Budget:
    p = root / BUDGET_FILE
    if not p.exists():
        return Budget(INITIAL_BUDGET)
    fm = tomllib.loads(p.read_text(encoding="utf-8"))
    b = Budget(int(fm.get("max_bytes", INITIAL_BUDGET)), str(fm.get("ceiling_reason", "")).strip())
    if b.max_bytes > INITIAL_BUDGET and len(b.ceiling_reason) < 10:
        raise FeatureError(f"{BUDGET_FILE}: max_bytes raised to {b.max_bytes} (> initial {INITIAL_BUDGET}); "
                           "ceiling_reason must be set too (why it truly must be raised, >= 10 chars)")
    return b


def pack_bytes(root: Path, need: list[tuple[str, str]]) -> int:
    return sum((root / f).stat().st_size for f, _ in need if (root / f).is_file())


def pack_sizes(root: Path) -> list[tuple[str, int]]:
    """Read-pack bytes per code file (largest first). Attached backlog items are NOT counted: the number of open items
    changes all the time and must not make this static doc-size budget float — the budget covers only AGENTS / REVIEW_GUIDE / rules / cards."""
    from . import rules as RL
    rules = RL.load_rules(root)
    cards = load_cards(root)
    out = []
    for f in code_files(root):
        need = RL.required_for(root, rules, [f], with_backlog=False, cards=cards)
        out.append((f, pack_bytes(root, need)))
    return sorted(out, key=lambda x: -x[1])


def over_budget(root: Path) -> list[tuple[str, int]]:
    """Code files whose read pack exceeds the budget -> [(file, bytes)]; this is the red condition."""
    limit = load_budget(root).max_bytes
    return [(f, n) for f, n in pack_sizes(root) if n > limit]


NEAR_RATIO = 0.9                   # warn (not red) at <10% headroom: one more global rule could push a swath of files over budget


def near_budget(root: Path) -> list[tuple[str, int]]:
    """Code files whose read pack is at 90%-100% of the budget (warning list, not red); over-budget ones belong to over_budget."""
    limit = load_budget(root).max_bytes
    return [(f, n) for f, n in pack_sizes(root) if limit * NEAR_RATIO < n <= limit]


def render_pack(root: Path, rel_files: list[str]) -> tuple[str, list[str]]:
    """A ready-made read pack for agents without write-gate hooks, e.g. Qwen -> (text, files in the pack)."""
    from . import rules as RL
    need = RL.required_for(root, RL.load_rules(root), rel_files)
    cards = load_cards(root)
    total, limit = pack_bytes(root, need), load_budget(root).max_bytes
    head = [f"# Read pack: {' '.join(rel_files)}", f"{len(need)} files, {total} bytes (budget {limit})", ""]
    head += [f"- {f} —— {why}" for f, why in need]
    design = sorted({d for f in rel_files for c in cards_for(cards, f) for d in c.design})
    if design:
        head += ["", "Read on demand (not in the pack): " + ", ".join(design)]
    from . import findings as FD                 # the feature's past pitfalls: not counted against the budget, no receipts
    if note := FD.note_for(root, rel_files):
        head += ["", note]
    body = [f"\n===== {f} =====\n{(root / f).read_text(encoding='utf-8')}" for f, _ in need if (root / f).is_file()]
    return "\n".join(head) + "\n" + "".join(body), [f for f, _ in need]
