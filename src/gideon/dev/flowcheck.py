# -*- coding: utf-8 -*-
"""LangGraph hint (rule code.langgraph-for-flows; guide docs/design/langgraph-flows.md, machine gate).

commit-msg gate: a new / heavily changed staged function that looks like a multi-step flow and does not go through `gideon.adapters.flowgraph` → **blocked**
(it started as hint-only; before blocking, the false-positive rate was measured by replaying a week of real commits, see docs/design/langgraph-flows-notes.md). Each hit is logged to
`<git-common-dir>/gideon/flowcheck.jsonl` (one for all worktrees); `bin/gideon-dev graph flowcheck` gives the false-positive rate + replay.

Criteria (all code, no model):
1. Must-use list `MUST` (path → qualified function names, methods as `Class.method`): new, or changed lines (added + deleted) inside the function ≥ `BIG_CHANGE` → hint.
2. Other non-test .py functions under src/ services/ (except the not-needed list `SKIP`, whose `UNSKIP` files the inventory judged graph-worthy and are still scanned;
   MUST only lets through the functions it lists): new, or ≥ half and ≥ `BIG_CHANGE` lines changed,
   and flow-shaped — ≥ `FLOW_MIN_LINES` lines, calls ≥ `STEP_MIN` distinct step functions, and either ≥ `BRANCH_MIN` ifs that branch
   on earlier step results, or a tier-switch / retry loop (try around a call in a loop, or iterating chain / tier / attempt… with break / continue).
   Checker functions (name contains check / validate / preflight / problem(s)) and `NOT_FLOW` (judged not needed) skip the shape test; a nested function is not reported again if the outer one hit.
"Uses a graph" is judged per function (`_graph_names`): the body references a flowgraph import alias, a graph / function built with it at module level, or a name imported
from a module that **itself builds graphs with flowgraph** (thin shell handing off to a graph elsewhere, one hop only) → no hit; migrating one function does not exempt other big changes in the file.
Waivers: `Flowgraph: n/a — reason` (≥6 chars, false positive, logged as waived = numerator of the rate); `Flowgraph: 待迁移 bl-xxxxxxxx` (small fix, migration filed separately).
"""
from __future__ import annotations

import ast
import fnmatch
import json
import re
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

RULE = "code.langgraph-for-flows"
TRAILER = "Flowgraph"
LOG_REL = "gideon/flowcheck.jsonl"
FLOW_MIN_LINES, STEP_MIN, BRANCH_MIN, BIG_CHANGE = 50, 6, 4, 30   # 117 of 4049 existing functions (2.9%) in the repo matched the shape
#: the rule's must-use list (when written anew or heavily changed): main entry points of the big inventory (langgraph-inventory.md) items W0–W2 + the first one, doctor;
#: other graph-worthy ones go through the shape hint (those in SKIP dirs join UNSKIP); the rule line is bound by the global required-reading size, so not exhaustive
MUST = {
    "services/deals_kb/live.py": ("answer_flow", "run_job"),
    "src/gideon/dev/dispatch.py": ("Dispatcher._drive", "Dispatcher._leg_outcome", "Dispatcher._heal"),
    "src/gideon/idle/publish.py": ("step",),
    "src/gideon/doctor/run.py": ("process",),
    "src/gideon/core/executor.py": ("Executor.execute",),
    "src/gideon/ownerdecide.py": ("owner_decide", "handle_action"),
    "src/gideon/notifyfeishu.py": ("deliver",),
    "services/feishu_bot/gapwatch.py": ("propose",),
    "services/klasso_watch/watch.py": ("run",),
    "services/gmail_watch/watch.py": ("handle_one",),
    "services/gmail_watch/caldiff.py": ("process",),
    "services/feishu_bot/bot.py": ("_handle",),
    "src/gideon/gateway/agent.py": ("handle",),
    "src/gideon/gateway/say.py": ("say",),
    "src/gideon/idle/sell.py": ("handle",),
    "src/gideon/idle/keepalive.py": ("tick",),
    "src/gideon/idle/buyers.py": ("tick",),
    "src/gideon/agents/high.py": ("run_high",),
}
SKIP = (                                         # the rule's not-needed list + layers that are not flows
    "src/gideon/agents/*", "src/gideon/connectors/*", "src/gideon/core/*", "src/gideon/node/*",
    "src/gideon/adapters/*", "src/gideon/dev/*", "services/android_checkin/*", "tests/*",
    "src/gideon/inbox/*",                        # inventory page 2, not needed: for loop per source, linear watermark cursor (replay false positive)
)
#: functions inventory page 2 names as not needed but shaped like flows (pure rules / pure functions): no shape hint (MUST still applies)
NOT_FLOW = {"services/gmail_watch/caldiff.py": ("diff_calendar",),
            "services/home_network_monitor/bark_notify.py": ("dispatch",)}   # measured: import overhead, not migrated
#: checker functions (gates and validators never use graphs) skip the shape test: ending `_check` / `_problem(s)`, starting `validate_`, or named check / validate /
#: preflight. Only the start / end of the name counts (matching any part would let flows like run_checks / health_check_loop / preflight_and_deploy through)
CHECKER_RE = re.compile(r"^_?(?:check|validate|preflight)$|^_?validate_|_(?:check|problems?)$")
#: by file name (never whole path: fnmatch * crosses /, `*gate*.py` once skipped the whole gateway/ dir as a gate). Gates by exact name only:
#: a `*gate*` substring would swallow non-gates like aggregate / delegate / navigate; *gate.py in dev/ is already skipped by dir, a new gate elsewhere just gets one waivable hint
SKIP_NAMES = ("cli.py", "*render*.py", "gate.py", "gates.py", "gatecheck.py", "test_*.py")
#: files in SKIP dirs the inventory judged graph-worthy (langgraph-inventory.md page 1): shape hint applies
UNSKIP = (
    "src/gideon/agents/high.py", "src/gideon/connectors/school_day.py", "src/gideon/connectors/hostupgrade.py",
    "src/gideon/connectors/musepopup.py", "src/gideon/connectors/musechat.py",   # musechat: _ready's self-heal ladder
    "src/gideon/dev/swscan_global.py", "src/gideon/dev/dispatchhost.py",
    "src/gideon/dev/ask.py", "services/android_checkin/auto_checkin/autocheckin/alex_agent.py",
    "src/gideon/mcpgw/cli.py",                   # _alert_send fallback chain (main still skipped via ENTRY_NAMES)
)
ENTRY_NAMES = frozenset({"main", "_main", "cli"})   # command-line entries = thin shells, no graph
TRIVIAL = frozenset("""print len str int float bool dict list set tuple sorted min max any all sum isinstance range
enumerate zip get append extend join format strip lstrip rstrip split items keys values update setdefault pop add
startswith endswith lower upper replace copy log _log info debug warning error exception now isoformat
search match sub findall compile dumps loads read_text write_text exists open close encode decode""".split())
LOOP_NAME_RE = re.compile(r"chain|tier|attempt|retr|tries|fallback|backend|round|step", re.I)



#: index of common parts for the start-of-work graph check: the dispatch prompt (step 1 of `dispatch.PROMPT`) and
#: `docs/design/langgraph-start.md` both come from this table, `tests/test_flowcheck.py` reconciles (module / guide must exist).
#: (name, module src/gideon/<m>.py or backlog id while being built, guide); once built, change column 2 to the module and add the guide.
KIT = (
    ("generic decision node", "decidegraph", "docs/design/decide-graph.md"),
    ("escalation fallback subgraph", "agents/ladder", "docs/design/langgraph-ladder.md"),
    ("executor write graph", "core/writeflow", "docs/design/executor-writeflow.md"),
    ("PG checkpointer", "adapters/graphpg", "docs/design/graph-checkpoint.md"),
    ("course change subgraph", "bl-840b083a", ""),
)
START_DOC = "docs/design/langgraph-start.md"


def kit_line() -> str:
    """One-line common-parts index (same for dispatch prompt / guide)."""
    out = []
    for name, mod, doc in KIT:
        out.append(f"{name} `{mod}` (being built, don't write another before it lands)" if mod.startswith("bl-") else f"{name} `{mod}` (`{doc}`)")
    return "、".join(out)


def start_step() -> str:
    """The start-of-work graph check sentence after step 1 of the dispatch task."""
    return (f"**Before designing, decide whether to use a graph** (`{START_DOC}`): ≥3 steps with a branch / tier switch / retry / waiting for a decision / resume → use a graph; prefer one when possible, "
            f"no justification needed; the done evidence says 「用图:<graph name>」 or 「不用图:<reason>」. Reuse the common parts first: {kit_line()}.")


@dataclass
class Hint:
    path: str
    func: str
    line: int
    kind: str           # must | shape
    why: str
    new: bool = False   # new function (the deferred-migration waiver only covers small fixes to existing MUST functions)
    touched: int = 0    # changed lines (deferred migration is capped by DEFER_MAX)


def _callee(c: ast.Call) -> str:
    f = c.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _targets(t: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(t) if isinstance(n, ast.Name)}


def shape(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict:
    """{lines, steps, result_ifs, retry}: function length, distinct step functions called, ifs branching on step results, whether there is a tier-switch / retry loop."""
    steps = {_callee(n) for n in ast.walk(fn) if isinstance(n, ast.Call)} - TRIVIAL - {""}
    results: set[str] = set()
    for n in ast.walk(fn):
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and isinstance(n.value, ast.Call):
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                results |= _targets(t)
    result_ifs = sum(1 for n in ast.walk(fn) if isinstance(n, (ast.If, ast.IfExp)) and _names(n.test) & results)
    retry = False
    for n in ast.walk(fn):
        if not isinstance(n, (ast.For, ast.While)):
            continue
        calls = any(isinstance(x, ast.Call) for x in ast.walk(n))
        trys = any(isinstance(x, ast.Try) for x in ast.walk(n))
        jumps = any(isinstance(x, (ast.Break, ast.Continue)) for x in ast.walk(n))
        named = isinstance(n, ast.For) and bool(LOOP_NAME_RE.search(ast.unparse(n.iter) + ast.unparse(n.target)))
        retry = retry or (calls and (trys or (named and jumps)))
    return {"lines": (fn.end_lineno or fn.lineno) - fn.lineno + 1, "steps": len(steps),
            "result_ifs": result_ifs, "retry": retry}


def flowlike(s: dict) -> str:
    """Flow-shaped → reason; else → ""."""
    if s["lines"] < FLOW_MIN_LINES or s["steps"] < STEP_MIN:
        return ""
    if s["result_ifs"] >= BRANCH_MIN or (s["retry"] and s["result_ifs"] >= 1):
        return (f"{s['lines']} lines / {s['steps']} step functions / {s['result_ifs']} branches on results"
                + (" / tier-switch or retry loop" if s["retry"] else ""))
    return ""


def _tree(src: str | None) -> ast.Module | None:
    try:
        return ast.parse(src) if src is not None else None
    except SyntaxError:                          # syntax errors are another gate's job
        return None


def _defs(tree: ast.Module | None) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """{qualified name: function node} (methods = Class.method; nested = outer.inner)."""
    out: dict = {}

    def walk(node: ast.AST, prefix: str) -> None:
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = f"{prefix}{ch.name}"
                if not isinstance(ch, ast.ClassDef):
                    out[q] = ch
                walk(ch, q + ".")
            else:
                walk(ch, prefix)
    if tree is not None:
        walk(tree, "")
    return out


def _refs(node: ast.AST, names: set[str]) -> bool:
    """Whether node references names: plain names via Name; dotted ones (module path imported without alias) via Attribute chain prefix."""
    plain = {x for x in names if "." not in x}
    dotted = tuple(x for x in names if "." in x)
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and n.id in plain:
            return True
        if dotted and isinstance(n, ast.Attribute) and (ast.unparse(n) + ".").startswith(tuple(d + "." for d in dotted)):
            return True
    return False


def _flowgraph_aliases(tree: ast.Module) -> set[str]:
    """Names under which this file imports flowgraph directly (aliases / dotted paths without alias)."""
    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            mod = n.module or ""
            if mod.endswith("adapters.flowgraph") or (mod == "flowgraph" and n.level):
                names |= {a.asname or a.name for a in n.names}
            elif mod.endswith("adapters") or (mod == "" and n.level):
                names |= {a.asname or a.name for a in n.names if a.name == "flowgraph"}
        elif isinstance(n, ast.Import):          # no alias = dotted path (gideon.adapters.flowgraph.X), never treat all of gideon as a graph
            names |= {a.asname or a.name for a in n.names if a.name.endswith("adapters.flowgraph")}
    return names


Reader = Callable[[str], "str | None"]


def _module_files(mod: str, level: int, path: str) -> list[str]:
    """Imported module → possible files in the repo (relative imports by path's package; absolute only gideon.* → src/, services.*)."""
    parts = [x for x in (mod or "").split(".") if x]
    if level:
        base = Path(path).parent
        for _ in range(level - 1):
            base = base.parent
        if not parts:
            return [f"{base.as_posix()}/__init__.py"]
        stem = base.joinpath(*parts).as_posix()
    elif parts and parts[0] == "gideon":
        stem = Path("src", *parts).as_posix()
    elif parts and parts[0] == "services":
        stem = Path(*parts).as_posix()
    else:
        return []
    return [f"{stem}.py", f"{stem}/__init__.py"]


def _module_level(tree: ast.Module) -> list[ast.AST]:
    """Module-level import statements (including those in if / try), not inside functions / classes."""
    out: list[ast.AST] = []

    def walk(node: ast.AST) -> None:
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.Import, ast.ImportFrom)):
                out.append(ch)
            elif not isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                walk(ch)
    walk(tree)
    return out


def _imported_graph_names(scopes: list[ast.AST], path: str, read: Reader | None, wanted: set[str],
                          cache: dict[str, set[str]] | None = None) -> set[str]:
    """Names imported in scopes (module-level imports + candidate function + this file's top-level functions it calls) from other modules that point to a graph **in that module**
    (that module's `_graph_names`: graphs built with flowgraph / functions using them): a thin shell handing work to a graph elsewhere
    (`notifyfeishu.deliver` → `notifydeliver.run`) = uses a graph. Constants / unrelated helpers from the same module don't count.
    Module aliases are recorded as dotted `alias.graph` (`_refs` matches by prefix). One hop; only imports binding names in wanted are resolved (each module's source read once)."""
    if read is None or not wanted:
        return set()
    cache = {} if cache is None else cache

    def gnames(files: list[str]) -> set[str]:
        for f in files:
            if f not in cache:
                t = _tree(read(f))
                cache[f] = _graph_names(t) if t is not None and _flowgraph_aliases(t) else set()
            if cache[f]:
                return cache[f]
        return set()

    out: set[str] = set()
    for n in (x for s in scopes for x in ast.walk(s)):
        if isinstance(n, ast.ImportFrom):
            names = [a for a in n.names if a.name != "*" and (a.asname or a.name) in wanted]
            if not names:
                continue
            parent = gnames(_module_files(n.module or "", n.level, path))
            for a in names:
                bound = a.asname or a.name
                if a.name in parent:                     # from graph_module import graph / graph-using function
                    out.add(bound)
                sub = gnames(_module_files(f"{n.module}.{a.name}" if n.module else a.name, n.level, path))
                out |= {f"{bound}.{g}" for g in sub}     # from package import graph_module as M → M.graph
        elif isinstance(n, ast.Import):
            for a in n.names:
                if (a.asname or a.name.split(".")[0]) in wanted:
                    out |= {f"{a.asname or a.name}.{g}" for g in gnames(_module_files(a.name, 0, path))}
    return out


def _locals(fn: ast.AST) -> set[str]:
    """Names bound by assignment / parameters in the function: same name as an imported graph = local shadowing, does not count."""
    out = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))}
    out |= {a.arg for a in ast.walk(fn) if isinstance(a, ast.arg)}
    return out


def _graph_names(tree: ast.Module, seed: set[str] | frozenset = frozenset()) -> set[str]:
    """Names in this file that point to a graph: flowgraph import aliases (+ seed: names imported from other graph modules), plus module-level
    variables / functions / classes referencing them (transitively until stable)."""
    names = _flowgraph_aliases(tree) | set(seed)
    while names:
        grow = set()
        for st in tree.body:
            if _refs(st, names):
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    grow.add(st.name)
                elif isinstance(st, (ast.Assign, ast.AnnAssign)):
                    for t in (st.targets if isinstance(st, ast.Assign) else [st.target]):
                        grow |= _targets(t)
        if grow <= names:
            break
        names |= grow
    return names


def changed_lines(diff: str) -> dict[int, int]:
    """`git diff -U0` → {new-version line number: change weight}: 1 per new-side line, old-side deleted / replaced counts go to the nearest new-side line
    (replacing 15 lines = 30 changed; pure deletions count too)."""
    out: dict[int, int] = {}
    for m in re.finditer(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", diff, re.M):
        old_n = int(m.group(1)) if m.group(1) is not None else 1
        start = int(m.group(2))
        n = int(m.group(3)) if m.group(3) is not None else 1
        for ln in range(start, start + n):
            out[ln] = out.get(ln, 0) + 1
        if old_n:
            at = start + n - 1 if n else start
            out[at] = out.get(at, 0) + old_n
    return out


def skipped(path: str) -> bool:
    """Whether in the not-needed layer (before UNSKIP): dirs by whole path, gates / rendering / CLI / tests by file name."""
    return (any(fnmatch.fnmatch(path, g) for g in SKIP)
            or any(fnmatch.fnmatch(Path(path).name, g) for g in SKIP_NAMES))


def file_hints(path: str, new_src: str, old_src: str | None, changed: dict[int, int] | set[int],
               read: Reader | None = None) -> list[Hint]:
    """Hints for one file (pure function, tests feed source directly). changed: result of `changed_lines` (a set = weight 1 per line).
    read(repo path) → source of the same version / None: to recognize graphs imported from other modules (omitted = only direct flowgraph use)."""
    weights = changed if isinstance(changed, dict) else dict.fromkeys(changed, 1)
    tree = _tree(new_src)
    if tree is None:
        return []
    must = MUST.get(path, ())
    skip_file = skipped(path) and path not in UNSKIP
    graph = _graph_names(tree)
    old = set(_defs(_tree(old_src)))
    not_flow = NOT_FLOW.get(path, ())
    hints = []
    for q, fn in _defs(tree).items():
        is_must = q in must                      # qualified name: same-named method of another class / nested function don't count (would be wrongly passed in SKIP dirs)
        if (skip_file and not is_must) or _refs(fn, graph):
            continue
        end = fn.end_lineno or fn.lineno
        touched = sum(w for ln, w in weights.items() if fn.lineno <= ln <= end)
        new = q not in old
        if is_must:
            if new or touched >= BIG_CHANGE:
                hints.append(Hint(path, q, fn.lineno, "must", f"on the rule's must-use list, {'new' if new else f'{touched} lines changed'}", new, touched))
            continue
        if fn.name in ENTRY_NAMES or q in not_flow or CHECKER_RE.search(fn.name):
            continue
        if not (new or (touched >= BIG_CHANGE and touched * 2 >= end - fn.lineno + 1)):
            continue
        why = flowlike(shape(fn))
        if why:
            hints.append(Hint(path, q, fn.lineno, "shape", ("new, " if new else f"{touched} lines changed, ") + why, new, touched))
    if hints and read is not None:                # then check "handed to a graph in another module": read imported sources only for candidates
        defs = _defs(tree)
        top = {st.name: st for st in tree.body if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        module_imports = _module_level(tree)
        cache: dict[str, set[str]] = {}

        def uses_graph(fn: ast.AST) -> bool:
            # import scope: module level + the candidate itself + this file's top-level functions / classes it calls (one more hop); local imports in other functions don't count
            # (A imports a same-named run from a graph module locally, while B uses a module-level run from elsewhere)
            helpers = [top[n] for n in _names(fn) & set(top)]
            scopes = [*module_imports, fn, *helpers]
            wanted = _names(fn).union(*(_names(x) for x in helpers))
            seed = _imported_graph_names(scopes, path, read, wanted, cache)
            graph = _graph_names(tree, seed)
            mine = _locals(fn)
            return _refs(fn, {g for g in graph if g.split(".", 1)[0] not in mine})
        hints = [h for h in hints if not uses_graph(defs[h.func])]
    # a nested function is not reported again when the outer one hit (one flow = one entry); if a merged nested one is new → the outer counts as new too (deferral must not
    # let a new flow through via the outer function)
    by = {h.func: h for h in hints}
    out = []
    for h in hints:
        parent = next((by[o] for o in by if h.func.startswith(o + ".")), None)
        if parent is None:
            out.append(h)
        elif h.new:
            parent.new = True
    return out


def _git(root: Path, *args: str) -> str | None:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def hints(root: Path, changes: list[tuple[str, str]]) -> list[Hint]:
    """Hints for all non-test src/ services/ .py in the staging area (`commitgate.staged`'s [(status, path)])."""
    from .commitgate import _staged_renames
    was = {new: old for old, new in _staged_renames(root).items()}   # rename: take old source from the old path, pass both sides to diff
    out: list[Hint] = []
    for st, p in changes:
        if st not in "AMR" or not p.endswith(".py") or not p.startswith(("src/", "services/")):
            continue
        new_src = _git(root, "show", f":{p}")
        if new_src is None:
            continue
        before = was.get(p, p)
        old_src = None if st == "A" else _git(root, "show", f"HEAD:{before}")
        diff = _git(root, "diff", "--cached", "-U0", "-M", "--", *dict.fromkeys([before, p])) or ""
        out += file_hints(p, new_src, old_src, changed_lines(diff) if old_src is not None else {},
                          read=lambda f: _git(root, "show", f":{f}"))
    return out


def record(root: Path, found: list[Hint], session: str, waived: str, kept: list[Hint] | None = None) -> None:
    """Log (for the false-positive rate). kept = entries the waiver does not cover and are still blocked (logged waived=""), default = all logged as waived.
    No git dir → not logged (the verdict itself is unaffected)."""
    common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common or not found:
        return
    log = Path(common.strip()) / LOG_REL
    log.parent.mkdir(parents=True, exist_ok=True)
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    still = {id(h) for h in kept or ()}
    with log.open("a", encoding="utf-8") as fh:
        for h in found:
            fh.write(json.dumps({"at": at, "session": session, **asdict(h), "waived": "" if id(h) in still else waived},
                                ensure_ascii=False) + "\n")


DEFER_RE = re.compile(r"^Flowgraph:\s*待迁移\s*(bl-[0-9a-f]{8})\b", re.M | re.I)
DEFER_TAG = "待迁移 "


def waiver(msg: str) -> str:
    """Waivers in the commit message: `Flowgraph: n/a — reason` (≥6 chars, false positive) → reason; `Flowgraph: 待迁移 bl-xxxxxxxx` (the must-use / shape-hit
    function only got a small fix, migration filed separately) → 「待迁移 bl-…」; neither → "". The ledger stores this string; stats split false positive / deferred by prefix."""
    from .commitgate import trailer
    why = trailer(msg, TRAILER)
    if why:
        return why
    m = DEFER_RE.search(msg or "")
    return f"{DEFER_TAG}{m.group(1)}" if m else ""


DEFER_MAX = 120    # deferral only covers small fixes: more changed lines than this in one function = a rewrite, migrate now


def backlog_open(item_id: str) -> bool | None:
    """Check 「待迁移 bl-…」: item exists and not closed → True; found but closed / not found → False; cannot tell (DB unreachable…) → None."""
    from . import backlog as B
    try:
        it = B.Backlog().get(item_id)
    except B.BacklogError:
        return False
    except Exception:
        return None
    return it.status in B.ACTIVE


@dataclass
class Verdict:
    found: list[Hint]
    kept: list[Hint]          # not covered by the waiver, still blocked
    waiver: str               # waiver string from the commit message (none / not accepted → "")
    problems: list[str]


def verdict(root: Path, changes: list[tuple[str, str]], msg: str,
            item_open: Callable[[str], bool | None] = backlog_open) -> Verdict:
    """Verdict of the commit-msg gate (blocking; it used to only hint), no logging (the caller calls `record` only after the other gates pass).
    New / heavily changed multi-step flow without a graph → one block reason; a recognized waiver → not blocked."""
    found = hints(root, changes)
    if not found:
        return Verdict([], [], "", [])
    why, note = waiver(msg), ""
    if why.startswith(DEFER_TAG):
        # 「待迁移 bl-…」 only covers small fixes (≤ DEFER_MAX lines) to existing MUST functions; the item must exist and not be closed
        bid = why[len(DEFER_TAG):]
        state = item_open(bid)
        if state is not True:
            note = (f"\n    ⚠ waiver `{TRAILER}: {why}` not accepted: "
                    + ("backlog item not found or closed" if state is False else "cannot check the backlog DB (unreachable), not accepted this time, commit again later"))
            why = ""
            kept = found
        else:
            kept = [h for h in found if h.new or h.kind != "must" or h.touched > DEFER_MAX]
    else:
        kept = [] if why else found
    if not kept:
        return Verdict(found, [], why, [])
    rows = "\n".join(f"      - {h.path}::{h.func} (line {h.line}): {h.why}" for h in kept[:8])
    return Verdict(found, kept, why, [
        f"LangGraph gate ({RULE}): these new / heavily changed functions look like multi-step flows not written as graphs via gideon.adapters.flowgraph:\n{rows}{note}"
        f"\n    → it is a flow: rewrite as a graph per docs/design/langgraph-flows.md (check the start-of-work common parts first);"
        f"\n      not a flow (false positive): add `{TRAILER}: n/a — <reason>` to the commit message;"
        f"\n      a must-use function only got a small fix (≤{DEFER_MAX} lines) and a still-open migration item exists: add `{TRAILER}: 待迁移 bl-xxxxxxxx`"])


def problems(root: Path, changes: list[tuple[str, str]], msg: str, session: str = "",
             item_open: Callable[[str], bool | None] = backlog_open) -> list[str]:
    """Judge + log (standalone use; the commit gate uses `verdict` and `record`s only after the other gates pass)."""
    v = verdict(root, changes, msg, item_open)
    record(root, v.found, session, v.waiver, v.kept)
    return v.problems


# ---------- false-positive rate: ledger stats + history replay (`bin/gideon-dev graph flowcheck`) ----------

def ledger_stats(rows: list[dict]) -> dict:
    """Ledger rows → {hints, waived_na, deferred, fixed}: same session and function counted once, latest wins (waived after a block / migrated both are final);
    false-positive rate = waived_na / hints (n/a = false positive, deferred excluded). fixed = not waived (migrated after a block / ignored in hint days)."""
    last: dict[tuple, str] = {}
    for r in rows:
        # commits without a session id (human in a terminal) are unrelated: count each by time, never merge into one "session"
        key = r.get("session", "") or f"@{r.get('at', '')}"
        last[(key, r.get("path", ""), r.get("func", ""))] = r.get("waived", "") or ""
    vals = list(last.values())
    deferred = sum(1 for v in vals if v.startswith(DEFER_TAG))
    na = sum(1 for v in vals if v and not v.startswith(DEFER_TAG))
    return {"hints": len(vals), "waived_na": na, "deferred": deferred, "fixed": len(vals) - na - deferred}


def read_ledger(root: Path) -> list[dict]:
    common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    log = Path(common.strip()) / LOG_REL if common else None
    if log is None or not log.exists():
        return []
    out = []
    for ln in log.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


def _name_status(z: str) -> list[tuple[str, str, str]]:
    """`--name-status -z` output → [(status letter, old path, new path)] (-z: non-ASCII / spaced paths not escaped or split)."""
    toks, out, i = z.split("\0"), [], 0
    while i + 1 < len(toks) and toks[i]:
        code = toks[i][:1]
        if code in "RC" and i + 2 < len(toks):
            out.append((code, toks[i + 1], toks[i + 2]))
            i += 3
        else:
            out.append((code, toks[i + 1], toks[i + 1]))
            i += 2
    return out


def commit_hints(root: Path, sha: str) -> list[Hint]:
    """What an existing commit would have hit under this gate (replay; same file_hints as the staging check, sources read at that commit)."""
    out: list[Hint] = []
    for code, before, p in _name_status(_git(root, "diff-tree", "--no-commit-id", "-r", "-M", "--name-status", "-z", sha) or ""):
        if code not in "AMR" or not p.endswith(".py") or not p.startswith(("src/", "services/")):
            continue
        new_src = _git(root, "show", f"{sha}:{p}")
        if new_src is None:
            continue
        old_src = None if code == "A" else _git(root, "show", f"{sha}^:{before}")
        diff = _git(root, "diff", "-U0", "-M", f"{sha}^", sha, "--", *dict.fromkeys([before, p])) or ""
        out += file_hints(p, new_src, old_src, changed_lines(diff) if old_src is not None else {},
                          read=lambda f: _git(root, "show", f"{sha}:{f}"))
    return out


def replay(root: Path, since: str = "7 days ago", rev: str = "origin/main") -> list[tuple[str, str, Hint]]:
    """Replay non-merge commits on rev since `since` → [(short sha, title, hits)]. To estimate the false-positive rate before the ledger has a week, and compare after tuning."""
    shas = (_git(root, "log", "--no-merges", f"--since={since}", "--format=%H%x1f%s", rev) or "").splitlines()
    out = []
    for ln in shas:
        sha, _, subj = ln.partition("\x1f")
        out += [(sha[:8], subj, h) for h in commit_hints(root, sha)]
    return out


# ---------- the graph receipt of backlog done ----------
#: A feature / bug item touching non-test .py under src/ services/ needs 「用图:<graph>」 or 「不用图:<reason ≥6 chars>」 in evidence;
#: the receipt starts a clause (preceded by start / ; / , / 、 / space: 「调用图:」「没用图:」 don't count), runs to the next ; / newline.
#: Graph names only from modules that build with flowgraph (`graph_index`): classes / module variables may be bare (PushFlow), functions need the module (notifydeliver.run),
#: the module name itself counts (any whole word once passed, e.g. 「用图:run」「用图:none」). One criterion, called by `backlog done`.
# Chinese by design: receipt / waiver syntax parsed from evidence and commit messages (待迁移, 用图:, 不用图:).
_HEAD = r"(?:^|[;；\n,，、\s])"
USE_RE = re.compile(_HEAD + r"用图\s*[:：]([^;；\n]*)")
NOUSE_RE = re.compile(_HEAD + r"不用图\s*[:：]([^;；\n]*)")
DONE_KINDS = ("feature", "bug")
NOUSE_MIN = 6
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")
RECEIPT_HINT = ("「用图:<graph>」 (the <!-- flowgraph:notify-push --> name in a guide, a graph-building module notifyflow, or module.function notifydeliver.run)"
                " or 「不用图:<reason, ≥6 chars>」 (criteria docs/design/langgraph-start.md)")


def flow_code(path: str) -> bool:
    """Whether this path counts as flow code: non-test .py under src/ services/."""
    return (path.startswith(("src/", "services/")) and path.endswith(".py")
            and not fnmatch.fnmatch(Path(path).name, "test_*.py") and "/tests/" not in path)


def item_files(root: Path, item_id: str, shas: list[str], rev: str = "origin/main") -> list[str] | None:
    """Files this item touched: commits in evidence ∪ commits on rev whose message carries the item id; git error → None (cannot tell)."""
    found = _git(root, "log", "--format=%H", "-F", f"--grep={item_id}", rev) if item_id else ""
    if found is None:
        return None
    files: set[str] = set()
    for sha in dict.fromkeys([*shas, *found.split()]):
        # -z: non-ASCII / spaced paths not escaped or split; -m: merge commits also list changes against each parent
        out = _git(root, "diff-tree", "--no-commit-id", "-r", "-m", "--name-only", "-z", "--root", sha)
        if out is None:
            return None
        files |= {f for f in out.split("\0") if f}
    return sorted(files)


def receipt_problem(evidence: str, kind: str, files: list[str] | None, name_exists: Callable[[str], bool]) -> str:
    """"" = pass; otherwise the rejection reason. files = None (cannot tell what changed) is checked as if flow code changed (never treat unknown as fine)."""
    if kind not in DONE_KINDS:
        return ""
    if files is not None and not any(flow_code(f) for f in files):
        return ""
    why = ""
    for m in NOUSE_RE.finditer(evidence or ""):
        if len(re.sub(r"\s+", "", m.group(1))) >= NOUSE_MIN:
            return ""
        why = f"「不用图:」 needs a reason (≥{NOUSE_MIN} chars)"
    for m in USE_RE.finditer(evidence or ""):
        if any(name_exists(n) for n in IDENT_RE.findall(m.group(1))):
            return ""
        why = why or f"「用图:{m.group(1).strip()[:40]}」 names no known graph (not found in modules that build with flowgraph)"
    head = "src/ services/ code changed but this feature / bug item's evidence has no graph receipt"
    return f"{why}: write {RECEIPT_HINT}" if why else f"{head}; write {RECEIPT_HINT}"


GRAPH_FILES_RE = r"adapters(\.| import )flowgraph|import flowgraph|from \.flowgraph"


DOC_MARK_RE = re.compile(r"<!--\s*flowgraph:([A-Za-z0-9_.\-]+)\s*-->")
STEM_MIN = 6


def graph_index(sources: dict[str, str], doc_names: set[str] | frozenset = frozenset()) -> Callable[[str], bool]:
    """Returns the graph-name check. Bare names only: guide graph markers (`<!-- flowgraph:notify-push -->`, the names `doc_problem` reconciles),
    graph-building module names (notifyflow), classes in them pointing to a graph (HighFlow); `module.name` accepts any graph-pointing name in that module (notifyflow.build_app,
    notifydeliver.run). Bare function / variable names (run, app) and flowgraph import aliases (FG) don't count (too common, 「用图:run」 once passed).
    sources = {path: source} (modules that build graphs with flowgraph)."""
    bare: set[str] = set(doc_names)
    qual: set[str] = set()
    for path, src in sources.items():
        t = _tree(src)
        if t is None or not _flowgraph_aliases(t):
            continue
        p = Path(path)
        stem, parent = (p.stem, p.parent.name) if p.name != "__init__.py" else (p.parent.name, p.parent.parent.name)
        names = _graph_names(t) - _flowgraph_aliases(t)
        classes = {st.name for st in t.body if isinstance(st, ast.ClassDef)}
        if not names:                # modules that only import flowgraph without building a graph don't count as graph names
            continue
        # bare module names only when long enough (run in doctor/run.py, high in agents/high.py are too common); short ones as package.module (doctor.run)
        bare |= (names & classes) | ({stem} if len(stem) >= STEM_MIN else set())
        qual |= {f"{stem}.{n}" for n in names} | {f"{parent}.{stem}"}

    def known(token: str) -> bool:
        parts = token.split(".")
        return token in bare or (len(parts) >= 2 and ".".join(parts[-2:]) in qual)
    return known


def graph_sources(root: Path, rev: str = "origin/main") -> dict[str, str]:
    """.py under src/ services/ importing flowgraph at rev → source."""
    r = subprocess.run(["git", "-C", str(root), "grep", "-l", "-z", "-E", GRAPH_FILES_RE, rev, "--", "src/*.py", "services/*.py"],
                       capture_output=True, text=True)
    out: dict[str, str] = {}
    for hit in (r.stdout or "").split("\0"):
        path = hit.split(":", 1)[1] if hit.startswith(f"{rev}:") else ""
        if path and not fnmatch.fnmatch(Path(path).name, "test_*.py") and (src := _git(root, "show", f"{rev}:{path}")):
            out[path] = src
    return out


def graph_doc_names(root: Path, rev: str = "origin/main") -> set[str]:
    """Graph names marked `<!-- flowgraph:<name> -->` in docs/design at rev whose name also appears quoted in some .py under src / services / tests
    (doc_problem needs it passed): a marker only in a guide with no graph to reconcile doesn't count."""
    r = subprocess.run(["git", "-C", str(root), "grep", "-h", "-o", "-E", r"<!--[[:space:]]*flowgraph:[^ >]+[[:space:]]*-->",
                        rev, "--", "docs/design/*.md"], capture_output=True, text=True)
    marks = {m.group(1) for m in DOC_MARK_RE.finditer(r.stdout or "")} - {"…"}
    if not marks:
        return set()
    pats = [x for n in sorted(marks) for x in ("-e", f'"{n}"', "-e", f"'{n}'")]
    r = subprocess.run(["git", "-C", str(root), "grep", "-h", "-o", "-F", *pats, rev, "--",
                        "src/*.py", "services/*.py", "tests/*.py"], capture_output=True, text=True)
    return {ln.strip("\"'") for ln in (r.stdout or "").splitlines()} & marks


def done_problem(root: Path, item_id: str, kind: str, evidence: str, shas: list[str], rev: str = "origin/main") -> str:
    """For `backlog done` (after donelanded verified commits and fetched): missing graph receipt → rejection reason."""
    if kind not in DONE_KINDS:
        return ""
    files = item_files(root, item_id, shas, rev)
    if files is not None and not any(flow_code(f) for f in files):
        return ""
    return receipt_problem(evidence, kind, files, graph_index(graph_sources(root, rev), graph_doc_names(root, rev)))
