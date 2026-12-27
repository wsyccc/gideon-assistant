# -*- coding: utf-8 -*-
"""Each expert owns its own code: who writes the code for a backlog item, who counts as a dev session, and which
files a domain expert may change.

Design decision: when an expert needs new functionality, that expert's own dev session writes the code (and using it is
dispatched to the same expert); gideon-dev only handles general / shared work. All criteria live here; dispatch (who
gets the item) and hooks (does the coordination gate allow it) both call this module instead of keeping copies:

- **Who gets it** (`agent_for_item`): kind=ops -> the domain expert on the item (no code written); other kinds: the
  item's expert is a domain expert (`mode=specialist`) and every attached feature card (`cards` + `feature`) is theirs
  -> them; expert is gideon-dev / gideon, or cards belong to someone else (cross-domain / shared code), or a card is
  unknown -> gideon-dev. With no cards, trust the item's expert; at write time the coordination gate backstops by path.
- **Which files a domain expert may change** (`foreign_files`): changed path -> matching feature cards (`paths` or the
  card's `tests`) -> card expert. Matching cards none of which are theirs -> blocked, the message points to
  `backlog add --expert <owner>` to split the work out; new files no card covers are allowed (the feature-card gate
  forces a card, with themselves as expert). `.claude/agents/` is gen output; domain experts never hand-write it
  (prevents deleting their own read pack to bypass the expert-reading gate).
  All in-repo write targets are checked, not just code dirs + config/. Gate files (`GATE_DIRS` / `gate_files`: hook
  config, rules/, git hooks, feature-card gate lists, pytest config) are hard-wired to gideon-dev regardless of cards;
  under `docs/` only gate files are checked.
  The expert registry `config/experts.toml` (`IDENTITY_FILES`: mode / tools / required reading) is hard-wired to
  gideon-dev. Shared registries split by entry (capabilities / notify / services..., entries carry expert / owner)
  only allow the expert's own entries (`regowner.check`). Agent call-site registrations / model-order exceptions
  (`regowner.FILE_OWNED`) carry no owner field; ownership is entry file -> feature card -> expert.
- **Who counts as a dev session** (`is_domain_dev`): `--agent gideon-dev` always; a domain expert session only when
  the `GIDEON_DEV_SESSION` env var dispatch sets for coding sessions equals this session id (hooks are claude's
  children and inherit it; an `export` inside the session cannot reach the hooks).
  `bin/gideon-dev ask` / ops sessions lack the marker -> read-only as before.
"""
from __future__ import annotations

import ast
import fnmatch
import glob
import os
import re
import stat
from collections import deque
from pathlib import Path
from typing import Callable, Iterable, Mapping

from .. import config as C
from . import regowner as RO

DEV_AGENT = "gideon-dev"
DEV_ENV = "GIDEON_DEV_SESSION"          # set to the session id when dispatch starts a coding (non-ops) session
OPS_KIND = "ops"
SPECIALIST = "specialist"
DEV_MODES = ("development", SPECIALIST)  # experts that may write code (gen emits a dev-procedure pointer for them)
GENERATED_DIRS = (".claude/agents/", ".agents/agents/")
#: Gate files: a domain dev session editing them could disable hooks or loosen gates (`disableAllHooks` in
#: settings.local.json, deleting a rule, adding its own files to uncovered.txt, changing collection via pytest.ini /
#: conftest.py), so ownership is **hard-wired** to gideon-dev regardless of feature cards: new uncovered files are blocked
#: too, and adding an overlapping card of one's own does not help. gideon-dev sessions skip this. Two layers:
#: (1) the tables below (no card reading, still block when cards are broken); (2) paths governed by hard-gate feature
#: cards (`GATE_CARDS`) and the card files themselves (`card_gate`).
GATE_DIRS = (".claude/", ".codex/", ".qwen/", ".agents/", "rules/", "githooks/")
#: The entry chain wired into all three CLIs' hook configs (`bin/gideon-dev hook ...` -> `bin/gideon-python`) is in
#: this layer too: recognized without reading cards.
GATE_ROOT_FILES = ("pyproject.toml", "setup.cfg", "tox.ini", ".python-version", "bin/gideon-dev", "bin/gideon-python")
#: File names that count at any directory depth: configs pytest 9 recognizes (`_pytest/config/findpaths.py`:
#: pytest.toml / .pytest.toml / pytest.ini / .pytest.ini, searched upward from the args' common ancestor) and
#: conftest.py (collection hooks can alter the whole pre-push test set).
GATE_BASENAMES = ("conftest.py", "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini")
#: Hard-gate feature cards: every card in the AGENTS.md hard-gate table (locked by
#: `test_gate_cards_cover_agents_md_hard_gate_table`) plus this gate, gate hardening, the headless gate, the
#: expert-reading gate, dev-review, and the hook entry dev-cli. Their paths (paths + tests; except under config/, where
#: shared registries are judged separately) and `docs/features/<id>.md` itself always belong to gideon-dev; otherwise a
#: domain session could add an overlapping card of its own, or delete paths from the card, and then edit gate code.
GATE_CARDS = frozenset({"rules-gate", "agy-hooks", "feature-cards", "shell-gate", "dispatch", "commit-gate", "push-gate",
                        "registry", "executor", "test-seal", "agents-runner", "runtime", "expert-dev", "gate-hardening",
                        "headless-gate", "expert-gate", "dev-review", "dev-cli",
                        "codex-dev",             # Codex dev-session identity credentials (devcred.py) / wrap-up gate
                        "gate-registry"})        # gate registry (config/gates.toml / gates.py)
GATE = "gate"                            # foreign_files owner marker: gate file
CARDS_BROKEN = "cards unreadable"        # foreign_files owner marker: feature cards unreadable, ownership undecidable
#: Directories that only go through the rules write gate, with no card ownership check (expert-dev.md criterion 3:
#: domain experts must be able to write their own docs / usage cards even where cards govern e.g. `docs/usage/`).
#: Gate files inside (budget.toml / uncovered.txt / gate cards...) are still blocked.
FREE_DIRS = ("docs/",)
#: Catch-all card: `registry` covers all registry files via config/** (capabilities / experts / services...). These are
#: shared by all experts (a domain expert adding a capability must edit them), so it does not count for ownership:
#: matched only by it = shared. Tables split by entry (entries carry expert / owner) are then checked per entry and
#: only the expert's own entries are allowed (`regowner.check`; previously the whole file was allowed, which let one
#: expert edit another's capabilities / scheduled jobs).
SHARED_CARDS = frozenset({"registry"})
SHARED_DIR = "config/"
#: Expert registry: who each expert is, mode (specialist / development), tools, required knowledge -- the source of
#: truth for session identity (`hooks._expert_ids`, `is_specialist`) and dispatch (`agent_for_item`). A domain session
#: editing it could switch its own mode to development or edit other experts' entries, so ownership is hard-wired to
#: gideon-dev regardless of cards (blocked even when cards are unreadable); targeting all of config/ counts too.
IDENTITY_FILES = ("config/experts.toml",)
IDENTITY = "identity"                    # foreign_files owner marker: expert registry
ENTRIES = "entries"                      # foreign_files owner marker: shared-registry entries not theirs (followed by regowner's reasons)
HARDLINK = "hardlink"                    # coord_gate owner marker: target has other hard links, the real file cannot be told by path
#: coord_gate owner marker: a shell command brings in a whole directory from outside the repo / an unrecognized source
#: (cp -r / mv / rsync / ln -s); whether it carries in conftest.py / pytest config (`GATE_BASENAMES`) cannot be told.
#: In-repo sources are judged by the file names in the source (`bashwrite._carried`).
NEW_TREE = "carried in"
UNKNOWN_OWNER = "unrecognized"
#: dispatch marked a coding session but the registry cannot tell which expert it is (hooks.dev_expert_of; broken
#: experts.toml, etc.): treated strictly as a domain dev session
UNKNOWN_EXPERT = "(unrecognized expert: registry unreadable)"
_GLOB_RE = re.compile(r"[*?\[{]")
_REGISTRY_SCAN_LIMIT = 2048          # max directory entries inspected for all globs in one shell command
_SCAN_SKIP = {".git", ".venv", "node_modules", "__pycache__", ".rules-gate", ".pytest_cache"}
#: What bad data raises while reading / matching cards (FeatureError / TOMLDecodeError are ValueError; wrong field
#: types -> TypeError / AttributeError)
_CARD_ERRORS = (ValueError, TypeError, KeyError, AttributeError, IndexError, OSError, RecursionError)


#: Missing list of the rule-fixture gate (source of truth `fixtures.MISSING_FILE`; importing it pulls in ratchet /
#: pushgate and adds ~80ms per hook call, so it is copied here and reconciled by
#: `test_gate_cards_cover_agents_md_hard_gate_table`).
FIXTURES_MISSING_FILE = "docs/features/rule-fixtures-missing.txt"


def gate_files() -> tuple[str, ...]:
    """Individual gate files (no card reading); the feature-card gate budget / exemption lists come from features'
    constants (source of truth there; `_cards` imports it anyway)."""
    from . import features as F
    cards = tuple(f"{F.FEATURES_DIR}/{cid}.md" for cid in sorted(GATE_CARDS))
    return (*GATE_ROOT_FILES, F.BUDGET_FILE, F.UNCOVERED_FILE, FIXTURES_MISSING_FILE, *cards)


def probe(rel: str) -> str:
    """Shell glob / brace targets (bashwrite passes the raw text, `rm docs/features/*.txt`, `.{claude,codex}/x`): judge
    the whole directory containing the part before the wildcard (err on blocking); everything else unchanged."""
    m = _GLOB_RE.search(rel)
    if not m:
        return rel
    head = rel[:m.start()]
    return head.rsplit("/", 1)[0] + "/" if "/" in head else "./"


def is_gate(rel: str, root: Path | None = None) -> bool:
    """Layer (1) (no card reading): rel is a gate file / inside a gate dir / is a gate dir / named like a pytest config
    or conftest.py; or (directory as write target) the directory contains a gate dir / gate file (`rm -r docs`, repo root)."""
    r = rel.strip("/")
    files = gate_files()
    if rel.startswith(GATE_DIRS) or r in files or (r + "/") in GATE_DIRS or r.rsplit("/", 1)[-1] in GATE_BASENAMES:
        return True
    if not is_dir_target(rel, root):
        return False
    d = r + "/" if r not in ("", ".") else ""
    return any(g.startswith(d) for g in (*GATE_DIRS, *files)) or _has_gate_basename(Path(root or C.REPO_ROOT) / r)


def _has_gate_basename(top: Path) -> bool:
    """A directory (whole write target) has conftest.py / pytest config at any depth (`rm -r services/x` would delete / move it)."""
    for cur, dirs, names in os.walk(top):
        dirs[:] = [x for x in dirs if x not in _SCAN_SKIP]
        if any(n in GATE_BASENAMES for n in names):
            return True
    return False


def card_gate(rel: str, cards, root: Path | None = None) -> bool:
    """Layer (2): a hard-gate feature card (`GATE_CARDS`) governs this path (directory target: it contains such paths);
    config/ excluded (judged separately)."""
    if rel.startswith(SHARED_DIR):
        return False
    gate = [c for c in cards if c.id in GATE_CARDS]
    if any(c.matches(rel) or rel in c.tests for c in gate):
        return True
    if not is_dir_target(rel, root):
        return False
    d = rel.strip("/") + "/" if rel.strip("/") not in ("", ".") else ""
    return any(_literal_prefix(p).startswith(d) and not _literal_prefix(p).startswith(SHARED_DIR)
               for c in gate for p in (*c.paths, *c.tests))


def is_identity(rel: str, root: Path | None = None) -> bool:
    """rel is the expert registry, or (directory target) contains it (`mv config x`, `rm config/*.toml` -> config/ via `probe`)."""
    r = rel.strip("/").casefold()                # on case-insensitive disks Config/Experts.toml is the same file
    if r in IDENTITY_FILES:
        return True
    d = r + "/" if r not in ("", ".") else ""
    return is_dir_target(rel, root) and any(f.startswith(d) for f in IDENTITY_FILES)


def hardlinked(path: Path) -> bool:
    """Regular file with more than one hard link (`ln config/experts.toml /tmp/x` then write /tmp/x: outside the repo,
    the path alone cannot reveal it is the expert registry). Domain dev sessions are always blocked from writing such
    files; symlinks are resolved by `_repo_rel`, not handled here."""
    s = str(path)
    if _one_hardlinked(s):     # check the literal path first (`x[1].toml` may itself be the file name)
        return True
    if _GLOB_RE.search(s):     # raw shell glob / braces: any expansion with multiple links counts; braces widened to *
        pat = re.sub(r"\{[^}]*\}", "*", s)
        return any(_one_hardlinked(x) for x in glob.glob(pat, include_hidden=True))
    return False


def same_as_identity(path: Path) -> bool:
    """The write target is the expert registry file itself: identity reads experts.toml under `C.config_dir()` (which
    GIDEON_CONFIG_DIR may point outside the repo); compare by inode (catches hard links, case variants, symlinks), and
    by resolved casefolded path when the file does not exist."""
    for ident in {C.REPO_ROOT / IDENTITY_FILES[0], C.config_dir() / Path(IDENTITY_FILES[0]).name}:
        try:
            if os.path.exists(path) and ident.exists():
                if os.path.samefile(path, ident):
                    return True
            elif str(Path(path).resolve()).casefold() == str(ident.resolve()).casefold():
                return True
        except (OSError, ValueError):
            return True        # undecidable = block
    return False


def _registry_path_forms(path: Path) -> set[Path]:
    # Data writes follow symlinks; move / delete may also replace the registry file or a parent directory entry.
    forms = {path.absolute()}
    try:
        forms.add(path.resolve())
        forms.add(path.parent.resolve() / path.name)
    except (OSError, RuntimeError, ValueError):
        pass
    return forms


def _registry_dependencies(path: Path) -> set[Path]:
    """The registry path plus every directory entry crossed while resolving it. Deleting an intermediate link or
    directory also breaks the registry."""
    forms = _registry_path_forms(path)
    absolute = path.absolute()
    current = Path(absolute.anchor)
    pending = deque(absolute.parts[1:])
    hops = 0
    while pending:
        part = pending.popleft()
        if part == "..":
            current = current.parent
            continue
        entry = current / part
        forms.add(entry)          # must reach dir before resolving dir/..
        try:
            link = entry.readlink()
        except (OSError, ValueError):
            current = entry
            continue
        hops += 1
        if hops >= 40:          # the kernel also caps symlink hops per path
            break
        if link.is_absolute():
            current = Path(link.anchor)
            pending.extendleft(reversed(link.parts[1:]))
        else:
            pending.extendleft(reversed(link.parts))
    return forms


def _inode(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except (OSError, ValueError):
        return None
    return st.st_dev, st.st_ino


def _registry_glob_targets(paths: set[Path]) -> tuple[set[Path], set[tuple[Path, str]]] | None:
    """Collect literal shell targets, expanded files, and (directory, name pattern) pairs that may create new files."""
    targets = set(paths)
    name_patterns: set[tuple[Path, str]] = set()
    scanned = 0
    for path in paths:
        raw = str(path)
        if not _GLOB_RE.search(raw):
            continue
        if re.search(r"\{[^}]*[/{]", raw) or "**" in path.parts:
            return None                    # cross-directory braces and recursive globs are undecidable
        pattern = Path(re.sub(r"\{[^{}]*\}", "*", raw))
        parents = [Path(pattern.anchor)]
        for i, part in enumerate(pattern.parts[1:], start=1):
            if not _GLOB_RE.search(part):
                parents = [parent / part for parent in parents]
                continue
            if any(mark in part for mark in ("[^", "[:", "[.", "[=")):
                part = "*"                 # Bash negated groups and POSIX classes / collation: widen
            if i == len(pattern.parts) - 1:
                # When cp / mv land by source file name, the glob may match a registry not created yet.
                name_patterns.update((form, part) for parent in parents for form in _registry_path_forms(parent))
            matches = []
            for parent in parents:
                try:
                    with os.scandir(parent) as entries:
                        for entry in entries:
                            scanned += 1
                            if scanned > _REGISTRY_SCAN_LIMIT:
                                return None
                            if fnmatch.fnmatchcase(entry.name, part):
                                matches.append(Path(entry.path))
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except (OSError, ValueError):
                    return None
            parents = matches
        targets.update(parents)
    return targets, name_patterns


def _covers_registry(forms: set[Path], dependencies: set[Path], name_patterns: set[tuple[Path, str]]) -> bool:
    return (not forms.isdisjoint(dependencies)
            or any(fnmatch.fnmatchcase(dep.name, pattern) for parent, pattern in name_patterns
                   for dep in dependencies if dep.parent == parent))


def _fold_path(path: Path) -> Path:
    return Path(str(path).casefold())


def registry_targets(paths: Iterable[Path], *, expand_globs: bool) -> dict[str, list[Path]] | None:
    """Find known registries by real path or inode, keeping the logical config/ name. None = shell globs undecidable."""
    targets = set(paths)
    if not targets:
        return {}
    name_patterns = set()
    if expand_globs:
        expanded = _registry_glob_targets(targets)
        if expanded is None:
            return None
        targets, name_patterns = expanded
    forms = {form for path in targets for form in _registry_path_forms(path)}
    inodes = {_inode(path) for path in targets} - {None}
    folded_forms = {_fold_path(form) for form in forms}
    folded_patterns = {(_fold_path(parent), pattern.casefold()) for parent, pattern in name_patterns}
    hits: dict[str, list[Path]] = {}
    folded_hits: dict[str, list[Path]] = {}
    for directory in dict.fromkeys((C.REPO_ROOT / "config", C.config_dir())):
        for rel in sorted(RO.OWNED_FILES | RO.FILE_OWNED.keys()):
            registered = directory / Path(rel).name
            inode = _inode(registered)
            dependencies = _registry_dependencies(registered)
            if inode in inodes or _covers_registry(forms, dependencies, name_patterns):
                hits.setdefault(rel, []).append(registered)
            elif _covers_registry(folded_forms, {_fold_path(p) for p in dependencies}, folded_patterns):
                folded_hits.setdefault(rel, []).append(registered)
    # Case folding is a fallback for aliases; it must not let an empty same-named table in another dir replace an exact hit.
    return folded_hits | hits


def _one_hardlinked(path: str) -> bool:
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink > 1


def _registry():
    """Identity looks only at the expert registry: the full `C.registry()` also validates capability handlers, so a
    domain session registering a capability whose handler is not written yet would become an "unrecognized expert"."""
    try:
        return C.Registry(experts=C.load_experts(), capabilities=(), machines=(), actors=())
    except (C.ConfigError, OSError):
        return None


def is_specialist(expert: str | None, reg=None) -> bool:
    reg = reg if reg is not None else _registry()
    e = reg.expert(expert) if (reg is not None and expert) else None
    return bool(e and e.mode == SPECIALIST)


def is_domain_dev(expert: str | None, session_id: str, env: Mapping[str, str] | None = None, reg=None) -> bool:
    """Domain expert dev session: expert is a specialist and the DEV_ENV set by dispatch equals this session id."""
    env = os.environ if env is None else env
    sid = str(session_id or "")
    return bool(sid) and env.get(DEV_ENV, "") == sid and is_specialist(expert, reg)


def _cards(root: Path | None = None):
    from . import features as F
    return F.load_cards(root or C.REPO_ROOT)


def _shared_skip(card, rel: str) -> bool:
    """Cards ignored for ownership: everything under `docs/` (rules write gate only); the catch-all card only under
    config/ (shared registries), while other code it governs (config.py, gen.py) still belongs to it; for registries
    whose entries derive ownership from their file (`RO.FILE_OWNED`: agent call sites, model-order exceptions) no card
    counts for the whole file, only per entry (otherwise domain sessions could not register their own call sites, and
    an overlapping card could claim the whole file)."""
    return (rel.startswith(FREE_DIRS) or (card.id in SHARED_CARDS and rel.startswith(SHARED_DIR))
            or rel.casefold() in RO.FILE_OWNED)


def _literal_prefix(pattern: str) -> str:
    return re.split(r"[*?\[]", pattern, maxsplit=1)[0]


def owners_of(rel: str, cards) -> set[str]:
    """Which experts own this repo-relative path (matching card paths, or listed in a card's tests). Empty = uncovered."""
    return {c.expert for c in cards if not _shared_skip(c, rel) and (c.matches(rel) or rel in c.tests)}


def file_entry_owners(rel: str, cards, root: Path | None = None, *, code_only: bool = False) -> set[str]:
    """Who owns a registry entry's `file` (`RO.FILE_OWNED` tables decide entry ownership by it): generated output /
    gate files / expert registry -> gideon-dev; otherwise the matching card's expert. Capability implementations are
    matched against card paths, same as gen's usage pointers."""
    if rel.startswith(GENERATED_DIRS) or is_gate(rel, root) or is_identity(rel, root) or card_gate(rel, cards, root):
        return {DEV_AGENT}
    if code_only:
        from .features import cards_for
        return {c.expert for c in cards_for(cards, rel)}
    return owners_of(rel, cards)


def _capability_code_issue(ref: str, expert: str, cards, root: Path,
                           nonregular: frozenset[str]) -> str:
    """Check ownership and the local function declaration using gen's module resolution, without executing the module."""
    from .expertgate import handler_module_path

    rel = handler_module_path(ref, root)
    path = Path(rel)
    if any(p.as_posix() in nonregular or (root / p).is_symlink() for p in (*path.parents, path)):
        return f"{rel} contains a symlink or submodule; code ownership undecidable"
    owners = file_entry_owners(rel, cards, root, code_only=True)
    if owners != {expert}:
        reason = f"owned by {', '.join(sorted(owners))}" if owners else "not covered by any feature card"
        return f"{rel} {reason}; the capability implementation must belong to {expert}"
    source = root / path
    try:
        if not source.is_file():
            return f"{rel} has no regular implementation file"
        body = ast.parse(source.read_bytes(), filename=rel).body
    except (OSError, SyntaxError, ValueError, RecursionError):
        return f"{rel} implementation unreadable"
    name = ref.split(":", 1)[1]
    declarations = [node for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == name]
    if not declarations:
        return f"{rel} must declare {name} in the module itself"
    if len(declarations) != 1 or declarations[0].decorator_list or _rebinds(body, declarations[0]):
        return f"{rel}: {name} may be rebound"
    return ""


def _rebinds(body: list[ast.stmt], declaration: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Look for module-level redefinitions, assignments and imports. Names local to functions / classes have their own scope."""
    name = declaration.name
    nodes = list(body)
    while nodes:
        node = nodes.pop()
        if node is declaration:
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == name:
                return True
        elif isinstance(node, ast.alias) and (node.asname or node.name.split(".", 1)[0]) in (name, "*"):
            return True
        elif isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
            return True
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name == name:
            return True
        elif isinstance(node, ast.MatchMapping) and node.rest == name:
            return True
        else:
            nodes.extend(ast.iter_child_nodes(node))
    return False


def dir_owners(rel: str, cards) -> set[str]:
    """Whole directory as write target (`mv config x`, `rm -r services/foo`): any card-governed path inside counts."""
    d = rel.strip("/") + "/" if rel.strip("/") not in ("", ".") else ""
    out = set()
    for c in cards:
        for pat in (*c.paths, *c.tests):
            sub = _literal_prefix(pat)
            if sub.startswith(d) and not _shared_skip(c, sub):
                out.add(c.expert)
    return out


def is_dir_target(rel: str, root: Path | None = None) -> bool:
    return rel.endswith("/") or rel.strip("/") in ("", ".") or (Path(root or C.REPO_ROOT) / rel).is_dir()


def foreign_files(expert: str, rels: Iterable[str], cards=None, root: Path | None = None,
                  edits: Mapping[str, Mapping] | None = None, literal: bool = False,
                  registry_paths: Mapping[str, list[Path]] | None = None, *,
                  code_root: Path | None = None,
                  nonregular_code_paths: frozenset[str] = frozenset()) -> list[tuple[str, tuple[str, ...]]]:
    """Files domain expert `expert` may not change -> [(relative path, owners...)]; generated dirs are marked "gen",
    gate files GATE.
    literal=True: rels are literal paths from git (dispatch backstop `landcheck`); ⛔ do not fold globs into
    directories (`x[edge].py` is not a glob).
    rels are all in-repo write targets: uncovered paths are allowed, under `docs/` only gate files are checked.
    Directory target: counts if it contains any path governed by someone else's card (`dir_owners`); file: counts
    only if none of the matching cards is theirs.
    Card-free checks (generated output, layer (1) gate files) run first, then cards are read. Unreadable cards (bad
    format / referenced file missing) -> gate files still blocked, `docs/` allowed (to fix cards), everything else
    undecidable -> blocked (CARDS_BROKEN), instead of the exception escaping to the hook's fail-open wrapper.
    The expert registry (`IDENTITY_FILES`) is blocked without reading cards; per-entry registries under config/ use
    `edits` (rel -> the single-file write tool's tool_input; absent = shell / patch write, content unknown) to see
    which entries changed (`regowner.check`).
    registry_paths: logical registry name recognized by the coordination gate -> every real path that table is read
    from (may be outside the repo).
    code_root: landcheck's post-change code tree; nonregular_code_paths marks links and submodules in that tree (the
    temp dir only holds placeholders).
    If any hard-gate card (`GATE_CARDS`) is missing (deleted / renamed; `load_cards` only reads existing files), treat
    it like unreadable cards (`missing_gate_cards`): gate code governed only by that card would lose layer (2). Applies
    both to cards read from disk and to cards passed by the caller (the dispatch backstop passes the start-of-work version)."""
    out, rest = [], []
    for rel in rels:
        p = rel if literal else probe(rel)
        gen_dir = any(g.startswith(p.strip("/") + "/") for g in GENERATED_DIRS) if p.strip("/") else True
        if p.startswith(GENERATED_DIRS) or (gen_dir and is_dir_target(p, root)):
            out.append((rel, ("gen",)))
        elif is_gate(p, root) or (not literal and rel.rstrip("/").rsplit("/", 1)[-1] in GATE_BASENAMES):
            # Last segment is a gate file name: block even when a parent dir name contains a literal `[` / `*`
            # (`services/x[1]/conftest.py`); folding to the parent dir as a glob would only scan existing files and miss it
            out.append((rel, (GATE,)))
        elif is_identity(p, root):
            out.append((rel, (IDENTITY,)))
        else:
            rest.append((rel, p))
    if not rest:
        return out
    broken = [(rel, (CARDS_BROKEN,)) for rel, p in rest if not p.startswith(FREE_DIRS)]
    try:
        cards = _cards() if cards is None else cards
        if missing_gate_cards(cards):
            return out + broken
        def code_issue(ref: str) -> str:
            return _capability_code_issue(ref, expert, cards, code_root or root or C.REPO_ROOT,
                                          nonregular_code_paths)

        return out + _card_hits(expert, rest, cards, root, edits or {}, registry_paths or {}, code_issue)
    except _CARD_ERRORS:   # broken cards (format / field types / missing referenced file; TypeError included): block
        return out + broken


def missing_gate_cards(cards) -> list[str]:
    """Ids in `GATE_CARDS` missing from these cards. `load_cards` only reads existing `*.md` under docs/features/, so a
    deleted / renamed hard-gate card (`dispatch.md` -> `dispatch.md.bak`) silently disappears and `card_gate` treats the
    rest as complete, leaving gate code governed only by it (dispatch.py, commitgate.py...) without layer (2). Card
    files are layer (1) gate files (`gate_files`) that domain sessions cannot write, but a deletion via a script is
    invisible to hooks, and the card may already be gone on the main version the work started from."""
    return sorted(GATE_CARDS - {c.id for c in cards})


def _card_hits(expert: str, rest: list[tuple[str, str]], cards, root: Path | None,
               edits: Mapping[str, Mapping], registry_paths: Mapping[str, list[Path]],
               code_issue: Callable[[str], str]) -> list[tuple[str, tuple[str, ...]]]:
    out = []
    for rel, p in rest:
        if card_gate(p, cards, root):
            out.append((rel, (GATE,)))
            continue
        paths = registry_paths.get(rel)
        if not paths and is_dir_target(p, root):
            other = (owners_of(p, cards) | dir_owners(p, cards)) - {expert}
            if other:
                out.append((rel, tuple(sorted(other))))
            continue
        own = owners_of(p, cards)
        if own and expert not in own:
            out.append((rel, tuple(sorted(own))))
        elif p.casefold().startswith(SHARED_DIR) and p.casefold().endswith(".toml"):
            bad = tuple(dict.fromkeys(reason for path in paths or (None,)
                                      for reason in _entry_hits(expert, p, root, edits.get(rel), cards, path=path,
                                                                code_issue=code_issue)))
            if bad:
                out.append((rel, (ENTRIES, *bad)))
    return out


def _entry_hits(expert: str, rel: str, root: Path | None, edit: Mapping | None, cards=(),
                *, path: Path | None = None, code_issue: Callable[[str], str] | None = None) -> tuple[str, ...]:
    """.toml under config/: after the cards are theirs or absent (only the catch-all registry card), check per entry
    (even when the card is theirs: an overlapping card cannot claim others' entries); for `RO.FILE_OWNED` tables entry
    ownership derives from the entry's file (`file_entry_owners`)."""
    f = path if path is not None else Path(root or C.REPO_ROOT) / rel
    try:
        if not stat.S_ISREG(f.stat().st_mode):
            return (RO.BROKEN,)
        current = f.read_text(encoding="utf-8")
    except FileNotFoundError:
        current = None
    except (OSError, UnicodeDecodeError):
        return (RO.BROKEN,)
    return RO.check(expert, current, edit, rel, lambda x: file_entry_owners(x, cards, root), code_issue=code_issue)


def foreign_message(expert: str, hits: list[tuple[str, tuple[str, ...]]]) -> str:
    lines = [f"⛔ Gideon domain dev gate: you are the {expert} dev session and may only change your own domain's code"
             f" (feature card expert={expert}); these are not yours:"]
    for rel, own in hits[:6]:
        if own == ("gen",):
            lines.append(f"  - {rel} (gen output: edit config/*.toml, then run `bin/gideon-dev gen`)")
        elif own == (GATE,) and rel.strip("/") in ("", "."):
            lines.append(f"  - {rel} (whole repo: whole-tree changes such as git apply / am / revert / cherry-pick /"
                         " stash pop / reset to another commit, or the repo root as target -- it contains gate files;"
                         " to change your own domain's files, write literal paths)")
        elif own == (GATE,):
            lines.append(f"  - {rel} (gate file: hook config / rules / git hooks / gate feature cards and the code they"
                         f" govern / pytest config; owned by {DEV_AGENT} regardless of feature cards; see devmode.GATE_*;"
                         " globs are judged by the whole directory before the wildcard, write literal paths for other files)")
        elif own == (IDENTITY,):
            lines.append(f"  - {rel} (expert registry: who each expert is, mode, tools, required reading -- source of"
                         f" truth for session identity and dispatch; owned by {DEV_AGENT} regardless of feature cards;"
                         " targeting all of config/ counts too; to change your own entry, split an item to gideon-dev)")
        elif own[:1] == (ENTRIES,) and rel.casefold() in RO.FILE_OWNED:
            more = " …" if len(own) > 5 else ""
            lines.append(f"  - {rel} (ownership checked per entry: an entry belongs to whoever owns its file (feature"
                         f" card expert); you may only add / change / delete entries whose file belongs to {expert};"
                         f" chain_exceptions only opens cloud_first, qwen_first belongs to {DEV_AGENT};"
                         f" rejected: {'; '.join(own[1:5])}{more})")
        elif own[:1] == (ENTRIES,):
            more = " …" if len(own) > 5 else ""
            lines.append(f"  - {rel} (shared registry, ownership checked per entry: you may only add / change / delete"
                         f" entries with expert / owner = {expert}; rejected: {'; '.join(own[1:5])}{more})")
        elif own == (NEW_TREE,):
            lines.append(f"  - {rel} (whole directory carried in from outside the repo / an unrecognized source"
                         " (cp -r / mv / rsync / ln -s; variable source names, missing sources and symlinks count):"
                         " whether it brings in conftest.py / pytest config (gate files) is undecidable, so blocked;"
                         " copy file by file with literal paths (cp /tmp/x/a.py /tmp/x/b.py <dir>/); in-repo source"
                         " directories are judged by their file names, not blocked wholesale; see bashwrite._carried)")
        elif own == (HARDLINK,):
            lines.append(f"  - {rel} (has other hard links; the file really written cannot be told by path; domain dev"
                         " sessions do not write multi-link files, write the original file by its literal path)")
        elif own == (CARDS_BROKEN,):
            lines.append(f"  - {rel} (feature cards unreadable, ownership undecidable: fix the broken card under"
                         " docs/features/ first -- docs/ is not blocked; if a hard-gate card is missing"
                         f" (devmode.GATE_CARDS, deleted / renamed) that is a gate file: split an item to {DEV_AGENT} to restore it)")
        elif own == (UNKNOWN_OWNER,):
            lines.append(f"  - {rel} (cannot tell where it writes, ownership undecidable: use Write / Edit with a literal"
                         " path, or hard-code the target path in the same command)")
        else:
            lines.append(f"  - {rel} (owned by {', '.join(own)})")
    lines += ["Split work on code owned by another expert / gideon-dev (dispatcher, gates, runner, shared libraries) to them:",
              "  bin/gideon-dev backlog add --title '...' --kind feature --expert <owner> --auto",
              "Record the new item id in this item's evidence; continue your own domain's part as usual."
              " Logic: src/gideon/dev/devmode.py; doc: docs/design/expert-dev.md"]
    return "\n".join(lines)


def agent_for_item(it, cards=None, reg=None) -> str:
    """Who works on this backlog item (dispatch's only criterion, see module doc). Cards / registry unreadable ->
    conservatively gideon-dev.
    Attached cards = `cards` + `feature` (`feature` only counts if it is a card id; usually it is a feature_list PA-xxx,
    ignored); unknown ids in `cards` -> gideon-dev.
    - Item expert is a domain expert: all cards theirs (or none) -> them; someone else's card -> gideon-dev
      (cross-domain / shared code).
    - Item expert is not a domain expert (usually the default gideon-dev): all cards belong to one domain expert ->
      them (dispatch by card ownership); otherwise -> gideon-dev."""
    if it.kind == OPS_KIND:
        return it.expert
    reg = reg if reg is not None else _registry()
    own = it.expert if is_specialist(it.expert, reg) else None
    ids = list(getattr(it, "cards", []) or [])
    feat = str(getattr(it, "feature", "") or "")
    if not ids and not feat:
        return own or DEV_AGENT
    try:
        cards = _cards() if cards is None else cards
    except (ValueError, OSError, KeyError):   # broken cards (FeatureError is ValueError) / unreadable: prefer gideon-dev over misrouting
        return DEV_AGENT
    by_id = {c.id: c for c in cards}
    if feat in by_id and feat not in ids:
        ids.append(feat)
    if not ids:
        return own or DEV_AGENT
    if any(cid not in by_id for cid in ids):
        return DEV_AGENT                  # unknown card
    owners = {by_id[cid].expert for cid in ids}
    if len(owners) != 1:
        return DEV_AGENT                  # cross-domain
    (who,) = owners
    if own:
        return own if who == own else DEV_AGENT    # domain expert's item carries someone else's card (shared code / other domain)
    return who if is_specialist(who, reg) else DEV_AGENT
