# -*- coding: utf-8 -*-
"""Gate table (gate simplification: "too many gates"): `config/gates.toml` is the only registry of every gate on the Gideon development side.

- Generation: `render_agents_block` → AGENTS.md gate table (between GATES_START / GATES_END), `render_doc` → docs/generated/gates.md
  (with each gate's check list, pending merges, gate / line counts); hooked into `gen.generate`, drift checked with the other generated files.
- Reconcile (`reconcile`, used by tests/test_gates.py and `bin/gideon-dev gate list`): an unregistered new gate turns red --
  (1) hook events `hookrecovery.EVENTS` match [events] one to one; (2) files under githooks/ match [githooks] one to one;
  (3) gate ids of the block ledger `denyledger.GATES` are all in some gate's `ledger` (and registered ids must exist);
  (4) strings in src/gideon/dev starting with "(⛔ )(Gideon )... gate:" (the gate name of a block message) are all recognized by some gate's `heads`;
  (5) registered heads really appear in the source, "file::function" of checks exists, cards exist, modules aren't claimed twice.
- Replay (`replay`, `bin/gideon-dev gate replay`): feed blocks from the ledger back to the current criteria (fresh session, nothing read),
  to see whether what should be blocked still is; state gates (background tasks / ego / machine) that can't be judged record n/a. ⛔ Side effects: call pure criteria only, never entries that record claims.
Doc `docs/design/gates.md`.
"""
from __future__ import annotations

import ast
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .. import config as C

GATES_FILE = "config/gates.toml"
DOC_OUT = "docs/generated/gates.md"
GATES_START, GATES_END = "<!-- gates:start -->", "<!-- gates:end -->"
HEAD_RE = re.compile(r"^(?:⛔\s*(?:Gideon\s+)?|Gideon\s+)(?:[A-Za-z][\w-]*\s){1,5}gate[::]")
PLAN_RE = re.compile(r"^bl-[0-9a-f]{8}$")
GEN_HEADER = "<!-- Generated: run bin/gideon-dev gen after editing config/gates.toml. Do not edit by hand. -->"


class GateError(ValueError):
    pass


@dataclass(frozen=True)
class Check:
    id: str
    at: str
    what: str
    plan: str = ""
    red_line: bool = False


@dataclass(frozen=True)
class Gate:
    id: str
    name: str
    triggers: tuple[str, ...]
    blocks: str
    release: str
    card: str
    heads: tuple[str, ...] = ()
    ledger: tuple[str, ...] = ()
    red_line: bool = False
    modules: tuple[str, ...] = ()
    checks: tuple[Check, ...] = ()


@dataclass(frozen=True)
class Registry:
    triggers: dict[str, str]
    events: dict[str, str]
    githooks: dict[str, str]
    shared_modules: tuple[str, ...]
    gates: tuple[Gate, ...] = field(default=())


def load(root: Path | None = None) -> Registry:
    root = root or C.REPO_ROOT
    p = root / GATES_FILE
    try:
        d = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise GateError(f"cannot read {GATES_FILE}: {e}") from e
    try:
        gates = tuple(Gate(id=g["id"], name=g["name"], triggers=tuple(g["triggers"]), blocks=g["blocks"],
                           release=g["release"], card=g["card"], heads=tuple(g.get("heads", ())),
                           ledger=tuple(g.get("ledger", ())), red_line=bool(g.get("red_line", False)),
                           modules=tuple(g.get("modules", ())),
                           checks=tuple(Check(id=c["id"], at=c["at"], what=c["what"], plan=c.get("plan", ""),
                                              red_line=bool(c.get("red_line", False))) for c in g.get("checks", ())))
                      for g in d.get("gate", ()))
        return Registry(triggers=dict(d["triggers"]), events=dict(d["events"]), githooks=dict(d["githooks"]),
                        shared_modules=tuple(d.get("shared", {}).get("modules", ())), gates=gates)
    except (KeyError, TypeError, AttributeError) as e:
        raise GateError(f"{GATES_FILE} has the wrong shape: {type(e).__name__} {e}") from e


def _resolves(root: Path, at: str) -> bool:
    """"file::function": the file exists and contains `def function` / `class function` (last dotted part, `Executor.execute` matches execute); without :: only the file."""
    path, _, name = at.partition("::")
    f = root / path
    if not f.is_file():
        return False
    if not name:
        return True
    last = name.rsplit(".", 1)[-1]
    return re.search(rf"^\s*(?:async\s+)?(?:def|class)\s+{re.escape(last)}\b", f.read_text(encoding="utf-8"), re.M) is not None


def validate(reg: Registry, root: Path | None = None) -> list[str]:
    """Shape / references of the registry itself: unique ids, known triggers, cards / criteria / files exist, backlog id shape, each file in one gate only."""
    root = root or C.REPO_ROOT
    out: list[str] = []
    seen: set[str] = set()
    owner: dict[str, str] = {m: "[shared]" for m in reg.shared_modules}
    for t in list(reg.events.values()) + list(reg.githooks.values()):
        if t and t not in reg.triggers:
            out.append(f"[events]/[githooks] use unregistered trigger {t}")
    for g in reg.gates:
        if g.id in seen:
            out.append(f"duplicate gate id: {g.id}")
        seen.add(g.id)
        if not g.triggers or any(t not in reg.triggers for t in g.triggers):
            out.append(f"{g.id}: triggers empty or contains unregistered triggers {list(g.triggers)}")
        if not (root / "docs/features" / f"{g.card}.md").is_file():
            out.append(f"{g.id}: card docs/features/{g.card}.md does not exist")
        if not g.checks:
            out.append(f"{g.id}: register at least one check")
        for c in g.checks:
            if not _resolves(root, c.at):
                out.append(f"{g.id}.{c.id}: criterion {c.at} not found")
            if c.plan and not PLAN_RE.match(c.plan):
                out.append(f"{g.id}.{c.id}: plan is not a backlog id ({c.plan})")
        for m in g.modules:
            if not (root / m).is_file():
                out.append(f"{g.id}: {m} in modules does not exist")
            elif m in owner:
                out.append(f"{m} belongs to both {owner[m]} and {g.id} (its lines would be counted twice)")
            owner.setdefault(m, g.id)
    for m in reg.shared_modules:
        if not (root / m).is_file():
            out.append(f"{m} in [shared].modules does not exist")
    return out


def _string_heads(root: Path) -> dict[str, str]:
    """Non-docstring strings in src/gideon/dev/*.py (except the block ledger's own match table) starting with "... gate:" → {gate name: file}."""
    out: dict[str, str] = {}
    for f in sorted((root / "src/gideon/dev").glob("*.py")):
        text = f.read_text(encoding="utf-8")
        if f.name == "denyledger.py" or not re.search("gate[::]", text):      # coarse filter first: a full AST is too slow (90 files ~6s)
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
                m = HEAD_RE.match(n.value)
                if m:
                    out.setdefault(m.group(0).replace("⛔", "").strip(), f.relative_to(root).as_posix())
    return out


def _source_text(root: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted((root / "src/gideon").rglob("*.py")))


def reconcile(reg: Registry, root: Path | None = None) -> list[str]:
    """Unregistered new gate / registration pointing to something missing → list of problems (empty = consistent)."""
    root = root or C.REPO_ROOT
    from . import denyledger as DL
    from . import hookrecovery as HR
    out = validate(reg, root)
    ev = set(HR.EVENTS)
    out += [f"hook event {e} is not registered in [events] of {GATES_FILE} (if it is a gate, give its trigger, not \"\")" for e in sorted(ev - set(reg.events))]
    out += [f"{e} in [events] is no longer a hook event (not in hookrecovery.EVENTS)" for e in sorted(set(reg.events) - ev)]
    gh = {p.name for p in (root / "githooks").iterdir() if p.is_file()} if (root / "githooks").is_dir() else set()
    out += [f"githooks/{h} is not registered in [githooks] of {GATES_FILE}" for h in sorted(gh - set(reg.githooks))]
    out += [f"{h} in [githooks] is not under githooks/" for h in sorted(set(reg.githooks) - gh)]
    ledger_ids = {gid for _, gid, _ in DL.GATES}
    mine = {i for g in reg.gates for i in g.ledger}
    out += [f"block ledger gate id {i} (denyledger.GATES) is in no gate's ledger" for i in sorted(ledger_ids - mine)]
    out += [f"{i} in ledger is not in denyledger.GATES" for i in sorted(mine - ledger_ids)]
    heads = [h for g in reg.gates for h in g.heads]
    for name, where in sorted(_string_heads(root).items()):
        if not any(h in name or name in h for h in heads):
            out.append(f"{where} has a block message of gate \"{name}\" not registered in {GATES_FILE} (register a new gate first)")
    src = _source_text(root)
    out += [f"\"{h}\" in heads is no longer found in the src/gideon source" for h in heads if h not in src]
    return out


def _lines(root: Path, files) -> int:
    return sum(len((root / f).read_text(encoding="utf-8").splitlines()) for f in files if (root / f).is_file())


def stats(reg: Registry, root: Path | None = None) -> dict:
    """Gate and line counts: gates = gates (one per block message / card); checks = checks within gates; pending = checks queued to be merged / moved."""
    root = root or C.REPO_ROOT
    checks = [c for g in reg.gates for c in g.checks]
    pending = [c for c in checks if c.plan]
    moved_out = {g.id for g in reg.gates if g.checks and all(c.plan for c in g.checks) and g.id in MOVE_OUT}
    mods = [m for g in reg.gates for m in g.modules] + list(reg.shared_modules)
    return {"gates": len(reg.gates), "checks": len(checks), "pending": len(pending),
            "gates_after_plan": len(reg.gates) - len(moved_out),
            "plans": sorted({c.plan for c in pending}),
            "lines": _lines(root, mods), "files": len(mods)}


#: gates planned to move wholly out of Gideon (back to their own projects); stats' gates_after_plan subtracts them.
MOVE_OUT = frozenset({"ego-stop", "calib"})


def _cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def render_agents_block(reg: Registry) -> str:
    """AGENTS.md gate table (entry layer, keep short): name / trigger / blocks / card. Release and check list are in docs/generated/gates.md."""
    lines = [GATES_START, "", "| Gate | Trigger | Blocks | Card |", "| --- | --- | --- | --- |"]
    for g in reg.gates:
        trig = "/".join(dict.fromkeys(reg.triggers[t] for t in g.triggers))
        mark = "🔴" if g.red_line else ""
        lines.append(f"| {mark}{g.name} | {trig} | {_cell(g.blocks)} | {g.card} |")
    lines += ["", GATES_END]
    return "\n".join(lines)


def apply_agents(text: str, block: str) -> str:
    if GATES_START not in text or GATES_END not in text:
        raise GateError("AGENTS.md is missing the gate table marker " + GATES_START)
    a, rest = text.split(GATES_START, 1)
    _, b = rest.split(GATES_END, 1)
    return a + block + b


def render_doc(reg: Registry, root: Path | None = None) -> str:
    st = stats(reg, root)
    out = [GEN_HEADER, "", "# Gate table (generated from config/gates.toml)", "",
           f"Now {st['gates']} gates, {st['checks']} checks ({st['pending']} of them queued to be merged / moved: "
           f"{', '.join(st['plans']) or 'none'}). {st['gates_after_plan']} gates once all are done. "
           "🔴 = safety red line, ⛔ never trimmed. See line counts with `bin/gideon-dev gate list` (⛔ not written into generated files: any gate code change would need a new gen); "
           "doc `docs/design/gates.md`.", "",
           "| Gate | Trigger | Blocks | Release | Card |", "| --- | --- | --- | --- | --- |"]
    for g in reg.gates:
        trig = " / ".join(reg.triggers[t] for t in g.triggers)
        out.append(f"| {'🔴 ' if g.red_line else ''}{g.name} | {trig} | {_cell(g.blocks)} | {_cell(g.release)} | `{g.card}` |")
    for g in reg.gates:
        out += ["", f"## {g.name}(`{g.id}`)", ""]
        for c in g.checks:
            tail = f" -- to be merged: {c.plan}" if c.plan else ""
            out.append(f"- `{c.id}` {'🔴 ' if c.red_line else ''}{c.what}(`{c.at}`){tail}")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- replaying the block ledger

_EXPERT_RE = re.compile(r"(gideon(?:-[a-z]+)?) (?:dev session|session)")


#: messages more precise than the ledger gate id (the ledger records "⛔ Gideon coordination gate: session role records…" as domain-coord, but it is the write ownership gate)
_BY_TEXT = (("Session role records", "coord"), ("main-session tokens", "coord"))


def _gate_of(reg: Registry, rec: dict) -> Gate | None:
    gid = rec.get("gate") or ""
    msg = rec.get("message") or ""
    by_id = {g.id: g for g in reg.gates}
    for needle, want in _BY_TEXT:
        if needle in msg and want in by_id:
            return by_id[want]
    for g in reg.gates:
        if gid in g.ledger:
            return g
    for g in reg.gates:
        if any(h in msg for h in g.heads):
            return g
    return None


def _is_patch(text: str) -> bool:
    """Codex apply_patch body: starts with the patch header (⛔ not merely contains it -- shell command strings / heredocs have that line too)."""
    return text.lstrip().startswith("*** Begin Patch")


def _is_path(cmd_or_path: str, event: str, is_cmd: bool | None) -> bool:
    """If the ledger recorded cmd (new records) use it; old records: pre-write = file, for the three CLIs' generic pre event guess "one line, no spaces" means a file."""
    if is_cmd is not None:
        return not is_cmd
    return event == "pre-write" or (event in ("qwen-pre", "codex-pre", "agy-pre") and "\n" not in cmd_or_path
                                    and " " not in cmd_or_path)


def _targets(cmd_or_path: str, event: str, cwd: str = "",
             is_cmd: bool | None = None) -> tuple[list[str], bool, bool]:
    """Blocked target → (repo-relative paths, has unrecognized write targets possibly in the repo, is a command). File targets count directly; Codex patches by patch header
    (`rules.patch_files`, as codex-pre); commands have write targets parsed by bashwrite, unrecognized ones judged as the hook does (`hooks._unknown_in_repo`).
    cwd: the working dir recorded in the ledger (old records none → repo root); is_cmd: the ledger's "is a command" (old records none → guess)."""
    from . import bashwrite as BW
    from . import hooks as H
    from . import rules as RL
    base = Path(cwd) if cwd else C.REPO_ROOT
    if _is_patch(cmd_or_path):
        files = [f if Path(f).is_absolute() else str(base / f) for f in RL.patch_files(cmd_or_path)]
        return [r for r in (H._repo_rel(f) for f in files) if r], False, False
    if _is_path(cmd_or_path, event, is_cmd):
        rel = H._repo_rel(cmd_or_path if Path(cmd_or_path).is_absolute() else str(C.REPO_ROOT / cmd_or_path))
        return ([rel] if rel else []), False, False
    at: list[Path | None] = []
    tg = BW.write_targets(cmd_or_path, base, unknown_at=at)
    rels = [r for r in (H._repo_rel(t) for t in tg if t != BW.UNKNOWN) if r]
    return rels, H._unknown_in_repo(tg, at, base), True


def replay_one(reg: Registry, rec: dict, session: str | None = None) -> tuple[str, str]:
    """→ (still / allowed / n/a, explanation). Re-judged under a fresh session (a never-seen session id each time: no read receipts, not a dev session).
    A truncated command in the ledger (old records keep 160 chars) is re-judged on the prefix: still blocked = still; allowed ⛔ doesn't count (the rest may be what should be blocked), record n/a."""
    import uuid
    session = session or f"gate-replay-{uuid.uuid4().hex}"
    target = str(rec.get("full") or rec.get("target") or "")
    cwd = str(rec.get("cwd") or "")
    other = Path(str(rec.get("_root"))) if rec.get("_root") else _worktree_of(cwd)
    if other is not None and other != C.REPO_ROOT:      # recorded in another worktree: map paths into this repo before judging (else in-repo targets count as outside)
        target, cwd = (s.replace(str(other), str(C.REPO_ROOT)) for s in (target, cwd))
    cut = target.endswith("…")
    v, why = _replay(reg, {**rec, "full": target[:-1] if cut else target, "cwd": cwd}, session)
    if cut:
        return ("still", "still blocked on the truncated prefix") if v == "still" else ("n/a", "the ledger command is truncated, the prefix can't decide")
    return v, why


def _worktree_of(cwd: str) -> Path | None:
    """Root of the git worktree containing cwd (nearest level with .git); none / gone → None."""
    if not cwd:
        return None
    p = Path(cwd)
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return None


def _replay(reg: Registry, rec: dict, session: str) -> tuple[str, str]:
    from . import hooks as H
    from . import rules as RL
    target = str(rec.get("full") or "")
    event, msg = str(rec.get("event") or ""), str(rec.get("message") or "")
    g = _gate_of(reg, rec)
    if g is None:
        return "n/a", "cannot tell which gate"
    if g.id in ("headless", "ego-stop", "config", "machine"):
        return "n/a", f"{g.name} depends on session / machine state, cannot replay"
    m = _EXPERT_RE.search(msg)
    expert = m.group(1) if m else None
    if g.id == "shell":
        return ("still", "") if H.bash_violation(target, str(C.REPO_ROOT), None) else ("allowed", "shell gate allows")
    if g.id == "expert-call":
        from . import domaingate as DG
        from . import expertgate as EG
        why = DG.violation(target, expert) or EG.violation(target, expert, session)
        return ("still", "") if why else ("allowed", f"allowed when re-judged as {expert or 'main session'}")
    if g.id == "coord":
        if "main-session tokens" in msg:
            from . import mainsession as MS
            return ("still", "") if MS.forges_token(target) else ("allowed", "main-session token criterion allows")
        if "Session role records" in msg:
            ok = H.forges_role(target) or H._git_clean_wipes_gate(target, str(C.REPO_ROOT))
            return ("still", "") if ok else ("allowed", "role record criterion allows")
        if "domain dev gate" in msg and event == "pre-bash" and re.search(r"(^|[\s;&|(])git\s", target):
            return "n/a", "a domain session's git write targets depend on the branch / index at the time, cannot replay"
        return _replay_coord(target, event, msg, expert, session, str(rec.get("cwd") or ""), rec.get("cmd"))
    rels, unknown, _ = _targets(target, event, str(rec.get("cwd") or ""), rec.get("cmd"))
    if g.id == "rules-write":
        if unknown:
            return "still", ""
        miss = RL.unread(C.REPO_ROOT, session, rels) if rels else []
        return ("still", "") if miss else ("allowed", "write target outside the repo / nothing to read")
    return "n/a", f"{g.name} has no replay criterion"


def _replay_coord(target: str, event: str, msg: str, expert: str | None, session: str,
                  cwd: str = "", is_cmd: bool | None = None) -> tuple[str, str]:
    """Write ownership gate: re-judge under the original identity. Domain dev session = agent_type is that expert + dispatch's DEV_ENV points to this session (set temporarily, restored);
    otherwise the main session (no agent_type). Commands take the same path as `hooks.bash_pre_write` (domain sessions' git write targets parsed separately),
    only the ownership gate's block messages count -- the write gate blocking a fresh session for unread packs doesn't. A fresh session's write gate always blocks and records no claims (no side effects)."""
    import os
    from . import devmode as DM
    from . import hooks as H
    domain = "domain dev gate" in msg and expert is not None
    data = {"session_id": session, **({"agent_type": expert} if domain else {})}
    old = os.environ.get(DM.DEV_ENV)
    if domain:
        os.environ[DM.DEV_ENV] = session
    try:
        if _is_patch(target):
            rels, _, _ = _targets(target, event, cwd, is_cmd)
            rc, out = H.coord_gate(data, [str(C.REPO_ROOT / r) for r in rels])
        elif event != "pre-bash" and _is_path(target, event, is_cmd):
            rc, out = H.coord_gate(data, [target if Path(target).is_absolute() else str(C.REPO_ROOT / target)])
        else:
            rc, out = H.bash_pre_write(session, target, cwd or str(C.REPO_ROOT), data=data)
    finally:
        if domain:
            if old is None:
                os.environ.pop(DM.DEV_ENV, None)
            else:
                os.environ[DM.DEV_ENV] = old
    hit = bool(rc) and any(k in out for k in ("domain dev gate", "main session only coordinates", "Gideon coordination gate"))
    return ("still", "") if hit else ("allowed", f"allowed when re-judged as {'domain session ' + str(expert) if domain else 'main session'}")


def load_ledger(dirs: list[Path]) -> list[dict]:
    """Several ledger dirs (this repo / worktrees / pulled from the NAS by logship) → deduplicated block records (same session, time, event, dir, target, gate
    count once). A dir under some worktree's `denyledger.LEDGER_DIR` → record `_root`, replay maps that worktree's paths into this repo."""
    from . import denyledger as DL
    tail = Path(DL.LEDGER_DIR).parts
    seen: dict[tuple, dict] = {}
    for d in dirs:
        d = Path(d).resolve()          # relative --ledger (run inside the repo) → don't record the root as "." (replay would replace every period)
        root = str(d.parents[len(tail) - 1]) if d.parts[-len(tail):] == tail else ""
        for f in sorted(Path(d).glob("*.jsonl")) if Path(d).is_dir() else ():
            for line in f.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(r, dict) and r.get("type") == "deny":
                    key = tuple(r.get(k) for k in ("session", "at", "event", "cwd", "target", "full", "gate"))
                    seen.setdefault(key, {**r, **({"_root": root} if root else {})})
    return sorted(seen.values(), key=lambda r: str(r.get("at")))


def replay(reg: Registry, records: list[dict]) -> dict[str, dict[str, int]]:
    """→ {gate id: {still, allowed, n/a}}; details of allowed are printed by the caller via replay_one."""
    out: dict[str, dict[str, int]] = {}
    for r in records:
        g = _gate_of(reg, r)
        v, _ = replay_one(reg, r)
        row = out.setdefault(g.id if g else "?", {"still": 0, "allowed": 0, "n/a": 0})
        row[v] += 1
    return out
