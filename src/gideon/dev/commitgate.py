# -*- coding: utf-8 -*-
"""Commit gate (git commit-msg hook): code changes need tests, behavior changes need updated docs. Agent-agnostic.

- Test gate: code files added / modified in the index (.py under src/, services/; bin/, githooks/ scripts) without any
  test file (tests/, services/**/test_*.py) -> rejected. Escape hatch: `Tests: n/a — <real reason>` in the commit message
  (pure rename, comment-only changes etc.).
- Docs gate: a "behavior surface" signal (new code file, changed CLI argument definitions, changed capability / expert /
  scheduled-job registries) without any doc change (docs/dev, docs/design, docs/reference, services/**/README.md) ->
  rejected. Changing only the entry layer (AGENTS.md, generated files) doesn't count. Escape hatch: `Docs-Sync: n/a — <real reason>`.
- Feature-card gate (`docs/features/`):
  · Docs matched per card: changing (non-test) code under a card's paths requires changing that card or one of the
    design docs it points to in the same commit; behavior unchanged (pure bug fix, refactor) -> `Docs-Sync: n/a — <reason>`.
  · Receipt hint (formerly a gate, now only a hint: reading receipts are enforced only at write time by the rules write gate): cards matched by the changed code
    without a "read the current version" receipt (`.rules-gate/<session>.json`) -> one hint line, not blocked. The session comes from GIDEON_SESSION /
    CLAUDE_CODE_SESSION_ID / ANTIGRAVITY_CONVERSATION_ID (`agyproc.session_from_env`); none -> any session's receipt counts.
- Commit-hygiene gate (aligned with a sibling harness's commit-mine / indexclaims): a staged path whose latest claim
  comes from another session (`claims.py`: hooks record claims before writing, post-commit clears them) -> rejected with
  the `git restore --staged` path. Humans committing in a terminal aren't checked; no escape hatch — someone else's
  changes don't belong in your commit.
- Review debt (`review.py`, aligned with a sibling harness's require-dev-review, now record-only): staged code files not
  covered by any saved adversarial review (`bin/gideon-dev review`) -> NOT blocked; a "review debt" backlog item is
  recorded instead (no escape hatch; if the backlog DB is unreachable the warning is printed and swallowed).
- Agent call-site gate (`agentuse.py`): staged changes that turn a file from "no agent calls" into "calls
  gideon.agents.runner.run_agent" (a new file, or an old file's first call) -> must be registered in
  config/agent_uses.toml with code_part/agent_part/why_not_code/output_check/fallback, plus an `Agent-Use: <id>` line in
  the commit message. No n/a escape hatch — this isn't "no time for tests / docs", it's "could this step be code".
- Expert knowledge-sync gate (`knowledge_sync_problems`): changing code owned by a `mode=specialist` expert (same
  ownership rule as `cards_without_docs`: which card matches, who is the card's `expert`) -> the same commit must update
  its knowledge cards (`knowledge/<expert>/*.md`) or the feature card (that card / its design doc). Escape hatch
  `Knowledge: n/a — reason`. Knowledge cards' source of truth is the DB and `knowledge/` is no longer tracked by git, so
  the staged diff can't see them; besides the old path (card files staged, still accepted for historic commits /
  file-mode repos), `claims.claimed_entries_under` is accepted too (claims recorded when `knowledge.Store.add/update`
  writes the local cache; any session claiming a path under this expert's dir within the window counts as synced).
  Paths satisfied via claims are snapshotted with `claims.queue_release` (the commit object isn't written yet, so they
  can't be released here); after the commit really lands `claims.post_commit` does a CAS-style `release_if_unchanged`,
  so a claim is consumed once and claims refreshed within the window aren't deleted by mistake.
- Credential hard gate (`credgate.py`): added lines under src/ services/ reading/writing credential files directly or
  logging credentials -> blocked, no escape hatch (only an end-of-line `# credgate: ok — reason`); right path
  `bin/gideon secret put` + secretstore.
- Off-the-shelf evaluation gate (`designeval.py`): new docs/design/*.md, new services in `config/services.toml`, new
  connector files -> the design must have an "off-the-shelf evaluation" section (candidates / maintenance / license /
  security + one of three conclusions with a reason) and the four expert-principles sections; old docs aren't
  retroactively checked. Escape hatch `Design-Eval: n/a — reason`.
- LangGraph gate (hint at first, blocking now; `flowcheck.py`, rule code.langgraph-for-flows): a new / heavily changed multi-step flow not going through
  `gideon.adapters.flowgraph` -> blocked, logged to `<git-common-dir>/gideon/flowcheck.jsonl`; small fixes write `Flowgraph: 待迁移 bl-…` (pending migration),
  false positives `Flowgraph: n/a — reason` (false-positive rate and replay: `bin/gideon-dev graph flowcheck`).
Escape-hatch reasons need at least 6 chars; uses are logged to `.git/gideon-gate-waivers.log`. Merge commits aren't checked.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import claims as CL

CODE_RE = re.compile(r"^(src/.+\.py|services/.+\.py|bin/[^/]+|githooks/[^/]+)$")
TEST_RE = re.compile(r"^(tests/.+\.py|services/(?:.+/)?test_[^/]+\.py)$")   # includes test files at the top of services/
DOC_RE = re.compile(r"^(docs/(dev|design|reference)/.+\.md|services/[^/]+/README\.md)$")
SURFACE_FILES = ("src/gideon/cli.py", "src/gideon/dev/cli.py", "config/capabilities.toml",
                 "config/experts.toml", "config/services.toml")
TRAILER_RE = r"^{key}:\s*n/a\s*[—\-:]+\s*(?P<why>.{{6,}})$"


@dataclass
class Verdict:
    ok: bool
    problems: list[str]
    waivers: list[str]


def staged(root: Path) -> list[tuple[str, str]]:
    out = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--name-status", "-M"],
                         capture_output=True, text=True, check=True).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        st = parts[0][0]
        rows.append((st, parts[-1]))
    return rows


def trailer(msg: str, key: str) -> str:
    m = re.search(TRAILER_RE.format(key=re.escape(key)), msg, re.M | re.I)
    return m.group("why").strip() if m else ""


def judge(changes: list[tuple[str, str]], msg: str, cards: list | None = None) -> Verdict:
    code = [p for st, p in changes if st in "AM" and CODE_RE.match(p) and not TEST_RE.match(p)]
    added_code = [p for st, p in changes if st == "A" and CODE_RE.match(p) and not TEST_RE.match(p)]
    tests = [p for st, p in changes if st != "D" and TEST_RE.match(p)]      # deleting a test doesn't count as bringing tests
    docs = [p for st, p in changes if DOC_RE.match(p)]
    surface = added_code + [p for st, p in changes if p in SURFACE_FILES]
    problems, waivers = [], []
    if code and not tests:
        why = trailer(msg, "Tests")
        if why:
            waivers.append(f"Tests: {why}")
        else:
            problems.append("code changed without tests: " + ", ".join(code[:5]) +
                            "\n    -> add tests (state what change would turn them red); if truly unneeded add `Tests: n/a — <reason>` to the commit message")
    if surface and not docs:
        why = trailer(msg, "Docs-Sync")
        if why:
            waivers.append(f"Docs-Sync: {why}")
        else:
            problems.append("behavior surface changed without updating docs: " + ", ".join(surface[:5]) +
                            "\n    -> update the matching doc in docs/dev | docs/design | docs/reference (AGENTS.md alone doesn't count); "
                            "if truly unneeded add `Docs-Sync: n/a — <reason>`")
    stale = cards_without_docs(changes, cards or [])
    if stale:
        why = trailer(msg, "Docs-Sync")
        if why:
            if f"Docs-Sync: {why}" not in waivers:
                waivers.append(f"Docs-Sync: {why}")
        else:
            problems += [f"changed code governed by feature card {c.id} ({', '.join(fs[:3])}) without changing that card or its docs: "
                         f"{', '.join(c.docs)}\n    -> update one of them; if behavior truly didn't change add `Docs-Sync: n/a — <reason>`"
                         for c, fs in stale]
    return Verdict(ok=not problems, problems=problems, waivers=waivers)


def _code_changes(changes: list[tuple[str, str]]) -> list[str]:
    return [p for st, p in changes if st in "AM" and CODE_RE.match(p) and not TEST_RE.match(p)]


AGENT_USE_TRAILER_RE = re.compile(r"^Agent-Use:\s*(\S+)\s*$", re.M)


def _git_show(root: Path, ref: str) -> str | None:
    r = subprocess.run(["git", "-C", str(root), "show", ref], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def new_agent_use_files(root: Path, changes: list[tuple[str, str]]) -> list[str]:
    """Which staged .py files contain a "Call whose name includes run_agent" for the first time (a new file, or an old
    file's first call) — compares the staged version (`git show :path`) with HEAD, so changing other parts of an old file
    isn't "new". Only non-test files under `agentuse.RUNTIME_ROOTS`; renames / deletions (status not A/M) aren't checked (as in `_code_changes`)."""
    from . import agentuse as AU
    out = []
    for st, p in changes:
        if st not in "AM" or not p.endswith(".py") or TEST_RE.match(p):
            continue
        if not any(p.startswith(d + "/") for d in AU.RUNTIME_ROOTS) or p in AU.DEFINITION_FILES:
            continue                     # the unified entry's own definition files (runner / structured …) are not call sites
        staged_text = _git_show(root, f":{p}")
        if staged_text is None or not AU.call_sites_in_text(staged_text):
            continue
        head_text = _git_show(root, f"HEAD:{p}")
        had_before = head_text is not None and AU.call_sites_in_text(head_text)
        if not had_before:
            out.append(p)
    return out


def agent_use_problems(root: Path, changes: list[tuple[str, str]], msg: str) -> list[str]:
    """New agent call sites must be registered in config/agent_uses.toml and claimed with an `Agent-Use: <id>` line in the
    commit message. No n/a escape hatch — this isn't "no time for tests / docs", it's "could this step be code";
    too-short fields (boilerplate) count as unregistered."""
    from . import agentuse as AU
    new_sites = new_agent_use_files(root, changes)
    if not new_sites:
        return []
    ids = AGENT_USE_TRAILER_RE.findall(msg)
    uses = AU.load_uses(root)
    uses_by_id = {u.id: u for u in uses if u.id}
    dup = set(AU.duplicate_ids(uses))
    problems: list[str] = []
    covered: set[str] = set()
    for i in ids:
        u = uses_by_id.get(i)
        if u is None:
            problems.append(f"`Agent-Use: {i}` in the commit message: id not found in config/agent_uses.toml")
            continue
        if i in dup:                    # several entries with one id: which one is claimed is undecidable
            problems.append(f"`Agent-Use: {i}` appears more than once in config/agent_uses.toml; use a unique id")
            continue
        problems += AU.field_problems(u)
        covered.add(u.file)
    missing = [f for f in new_sites if f not in covered]
    if missing:
        problems.append("new agent call sites without a claim in the commit message: " + ", ".join(missing) +
                        "\n    -> first register an entry in config/agent_uses.toml (id/file/code_part/agent_part/"
                        "why_not_code/output_check/fallback all required), then add an `Agent-Use: <id>` line to the commit message")
    return problems


def chain_registry_problems(root: Path, changes: list[tuple[str, str]]) -> list[str]:
    """Problems in the registry itself (registered as a system category / disallowed kind etc.) also block the commit;
    checked only when this commit touches the registry ("not registered" is judged per commit by chain_problems)."""
    from . import chainuse as CU
    if CU.EXC_FILE not in {p for _, p in changes}:
        return []
    return CU.problems(root, unregistered=False)


def _registered(text: str | None, table: str) -> set[tuple[str, str]]:
    """Registered (file, category) pairs: category = "order" for chain_exceptions cloud_first, otherwise "use" / "direct".
    Entries without an id don't count as registered (`agentuse.problems` / `chainuse.problems` treat them the same)."""
    import tomllib
    try:
        rows = tomllib.loads(text or "").get(table, [])
    except (tomllib.TOMLDecodeError, RecursionError):
        return set()
    if not isinstance(rows, list):
        return set()
    out = set()
    for r in rows:
        if isinstance(r, dict) and r.get("file") and str(r.get("id") or "").strip():
            kind = "use" if table == "use" else ("order" if r.get("kind") == "cloud_first" else "direct")
            out.add((str(r["file"]), kind))
    return out


def _staged_renames(root: Path) -> dict[str, str]:
    r = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--name-status", "-M"], capture_output=True, text=True)
    out = {}
    for line in (r.stdout if r.returncode == 0 else "").splitlines():
        parts = line.split("\t")
        if parts[0].startswith("R") and len(parts) == 3:
            out[parts[1]] = parts[2]
    return out


def removed_registration_problems(root: Path, changes: list[tuple[str, str]]) -> list[str]:
    """Registrations removed by this commit from agent_uses / chain_exceptions ((file, category) in HEAD but not in the
    staged version) whose file (staged version; new path if renamed) still calls an agent / connects to Qwen directly /
    uses a downgraded order -> blocked (domain sessions may delete their own registrations; previously the commit gate
    only looked at "new" calls, so a deleted registration with the call kept went red only at push-time tests). Doesn't
    require the registry in changes: a moved / renamed table = gone from the staged version, compared all the same.
    qwen_first changed to cloud_first = the direct registration removed; no id = not registered. No escape hatch."""
    from . import agentuse as AU
    from . import chainuse as CU
    still = {"use": AU.call_sites_in_text, "direct": CU.direct_in_text, "order": CU.demoted_in_text}
    what = {"use": "calls an agent", "direct": "connects to local Qwen directly", "order": "puts Qwen later in the order"}
    renames: dict[str, str] | None = None
    out = []
    for rel, table in ((AU.USES_FILE, "use"), (CU.EXC_FILE, "exception")):
        head = _git_show(root, f"HEAD:{rel}")
        now = _git_show(root, f":{rel}")
        if head == now:
            continue
        for f, kind in sorted(_registered(head, table) - _registered(now, table)):
            text = _git_show(root, f":{f}")
            if text is None:
                renames = _staged_renames(root) if renames is None else renames
                text = _git_show(root, f":{renames[f]}") if f in renames else None
            if text is None:
                continue                            # the code file was deleted too
            if (kind == "use" and f in AU.DIRECT_BYPASS_FILES) or still[kind](text):
                out.append(f"{rel} removed the registration of {f}, but that file still {what[kind]}"
                           f"{' (an old file handed wholesale to an agent, recognized by path; keep its registration)' if f in AU.DIRECT_BYPASS_FILES and kind == 'use' else ''}"
                           ": delete / change the code too, or keep the registration")
    return out


def chain_problems(root: Path, changes: list[tuple[str, str]]) -> list[str]:
    """Model call-order hard gate: files that connect to local Qwen directly (bypassing runner) for the first time in this
    commit must be registered as qwen_first in config/chain_exceptions.toml (with system_fallback); files where an order
    tuple "putting Qwen later" appears for the first time must be registered as cloud_first. No n/a escape hatch."""
    from . import agentuse as AU
    from . import chainuse as CU
    cloud = {e.file for e in CU.load(root) if e.kind == "cloud_first"}
    registered = {e.file for e in CU.load(root)} - cloud     # cloud_first registrations don't count as "direct registered"
    chains: dict[str, set] = {}
    for e in CU.load(root):
        if e.kind == "cloud_first":
            chains.setdefault(e.file, set()).add(CU._order(e.chain))
    out = []
    for st, p in changes:
        if st not in "AM" or not p.endswith(".py") or TEST_RE.match(p) or p in CU.CHAIN_INTERNALS:
            continue
        if not any(p.startswith(d + "/") for d in AU.RUNTIME_ROOTS):
            continue
        staged = _git_show(root, f":{p}")
        if staged is None:
            continue
        head = _git_show(root, f"HEAD:{p}")
        # every downgraded order new in this commit (absent from HEAD) must match the registered chain: unregistered /
        # deleted-registration-with-changed-order / a second order on an already registered file are all blocked
        unreg = set(CU.demoted_orders(staged)) - set(CU.demoted_orders(head or "")) - chains.get(p, set())
        if unreg and p not in cloud:
            out.append(f"{p} adds a model order putting Qwen later without a cloud_first registration in config/chain_exceptions.toml: "
                       "order exceptions need the owner's sign-off; register chain and approved")
        elif unreg:
            out.append(f"{p} adds an unregistered downgraded order {sorted(','.join(o) for o in unreg)}: "
                       "one file may register only one order exception, with the owner's sign-off")
        if not CU.direct_in_text(staged):
            continue
        if (head is not None and CU.direct_in_text(head)) or p in registered:
            continue
        out.append(f"{p} adds a call connecting to local Qwen directly, bypassing runner, without a registration in config/chain_exceptions.toml: "
                   "use gideon.agents.runner (Qwen->Codex->Claude); if a direct connection is truly needed (Gideon tool loop), register qwen_first with system_fallback")
    return out


REGISTRY_FILES = ("config/capabilities.toml", "config/services.toml")


def expert_ownership_problems(root: Path, changes: list[tuple[str, str]], cards: list) -> list[str]:
    """New capabilities / scheduled jobs / feature cards without an owning expert (field missing, or the expert isn't
    registered in experts.toml) -> the commit gate blocks. Only the registry files this commit actually touches are
    checked, independently (changing one feature card shouldn't drag in unrelated checks such as whether
    `deploy.load_services`'s pm2 scripts exist). `config.load()` / `deploy.load_services()` already validate that
    expert / owner exist and are registered; this only turns their `ConfigError` into the commit gate's message; card experts are checked separately via `features.unregistered_experts` (config.py doesn't know cards)."""
    touched = {p for _, p in changes}
    checks_caps_or_cards = "config/capabilities.toml" in touched or any(p.startswith("docs/features/") for p in touched)
    checks_services = "config/services.toml" in touched
    if not (checks_caps_or_cards or checks_services):
        return []
    from .. import config as C
    from . import deploy as D
    from . import features as F
    problems = []
    if checks_caps_or_cards:
        try:
            reg = C.load(root / "config", check_handlers=False)
        except C.ConfigError as e:
            return [f"config/*.toml owning experts not registered correctly: {e}"]
        if any(p.startswith("docs/features/") for p in touched):
            problems += F.unregistered_experts(cards, reg)
    if checks_services:
        try:
            D.load_services(root)
        except C.ConfigError as e:
            problems.append(f"config/services.toml owning experts not registered correctly: {e}")
    return problems


def knowledge_sync_problems(root: Path, changes: list[tuple[str, str]], msg: str, cards: list,
                             reg=None) -> tuple[list[str], str, list[tuple[str, float]]]:
    """Changing code owned by a `mode=specialist` expert requires updating, in the same commit, its knowledge cards
    (knowledge/<expert>/*.md) or the feature card (that card, or the design doc it points to) — finishing the code isn't
    done; the expert's index / knowledge must follow. -> ([problems…], waiver line or "", snapshot of (path, claim time) satisfied via the claims ledger).

    Only the path "code -> matching card -> card's expert" counts, the same ownership rule as `cards_without_docs` —
    pure metadata changes to capability / service registries (no code) aren't checked here, see `docs/design/expert-gate.md` ("Limits").

    The third return value is non-empty only when satisfied via the claims ledger (not via real `knowledge/<expert>/`
    paths in the index): `check()` must release them with `claims.release_if_unchanged()` only after the commit really
    lands (`claims.post_commit`; not here, when the commit object isn't written yet), so a claim is consumed once —
    otherwise one knowledge update could satisfy several unrelated commits within the 24h window. The timestamp is for
    CAS: consumption deletes only entries whose timestamp is unchanged, so paths refreshed by another session within the window (= a real new sync) aren't deleted by mistake.
    """
    touched = {p for _, p in changes}
    code = _code_changes(changes)
    hit_cards = [c for c in cards if any(c.matches(p) for p in code)]
    if not hit_cards:
        return [], "", []
    if reg is None:
        from .. import config as C
        try:
            reg = C.load(root / "config", check_handlers=False)
        except C.ConfigError:
            return [], "", []
    specialists = sorted({c.expert for c in hit_cards
                          if (x := reg.expert(c.expert)) is not None and x.mode == "specialist"})
    if not specialists:
        return [], "", []
    # Only syncing the matched card itself (or its design) counts — changing card A's code can't be excused by touching an
    # unrelated card B of the same expert (aggregating by expert would lose this binding). Knowledge cards still count by
    # expert dir, since they never map one-to-one to a specific feature card.
    synced = {c.expert for c in hit_cards if touched & set(c.docs)}
    missing, consumed = [], []
    for e in specialists:
        if e in synced or any(p.startswith(f"knowledge/{e}/") for p in touched):
            continue
        via_claim = CL.claimed_entries_under(root, f"knowledge/{e}/")
        if via_claim:
            consumed += via_claim
        else:
            missing.append(e)
    if not missing:
        return [], "", consumed
    why = trailer(msg, "Knowledge")
    if why:
        return [], f"Knowledge: {why}", consumed
    return [f"changed code owned by {e} without updating its knowledge cards (knowledge/{e}/*.md) or the feature card (that card, or its design doc)"
            f"\n    -> bin/gideon-dev knowledge add --expert {e} --slug <slug> --kind <pitfall|howto|fact|decision> "
            "--title <…> --summary <…>; if there is truly no new knowledge add `Knowledge: n/a — <reason>` to the commit message"
            for e in missing], "", []


def cards_without_docs(changes: list[tuple[str, str]], cards: list) -> list[tuple[object, list[str]]]:
    """Changed card-governed code without changing that card or its design doc -> [(card, changed files)]."""
    touched = {p for _, p in changes}
    out = []
    for c in cards:
        fs = [p for p in _code_changes(changes) if c.matches(p)]
        if fs and not touched & set(c.docs):
            out.append((c, fs))
    return out


def _receipts(root: Path, session: str) -> list[dict]:
    d = root / ".rules-gate"
    if session:
        files = [d / (re.sub(r"[^A-Za-z0-9_.-]", "_", session) + ".json")]
    else:
        files = sorted(d.glob("*.json")) if d.is_dir() else []
    out = []
    for f in files:
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def unread_cards(root: Path, changes: list[tuple[str, str]], cards: list, session: str) -> list[str]:
    """Cards matched by the changed code without a receipt for the current version -> [card paths]. Cards changed in this commit count as read."""
    from . import rules as RL
    touched = {p for _, p in changes}
    need = sorted({c.path for c in cards for p in _code_changes(changes) if c.matches(p)} - touched)
    recs = _receipts(root, session)
    return [c for c in need if not any(r.get(c) and r[c] == RL.sha(root / c) for r in recs)]


def design_eval_problems(root: Path, changes: list[tuple[str, str]], msg: str) -> tuple[list[str], str]:
    """New design docs / services / connectors must include the "off-the-shelf evaluation" sections (`designeval.py`).
    -> ([problems…], waiver line or ""). Escape hatch `Design-Eval: n/a — reason`."""
    from . import designeval as DE
    found = DE.problems(root, changes)
    if not found:
        return [], ""
    why = trailer(msg, "Design-Eval")
    if why:
        return [], f"Design-Eval: {why}"
    return found, ""


def current_session() -> str:
    """GIDEON_SESSION -> Claude / agy session id (both present = nested; the nearest in the process chain wins, `agyproc.session_from_env`)."""
    from .agyproc import session_from_env
    return session_from_env(os.environ)


def flow_verdict(root: Path, changes: list[tuple[str, str]], msg: str):
    """LangGraph gate (`flowcheck.py`) → `flowcheck.Verdict` or None. If the gate itself fails (git subprocess etc., other than
    broken source) only warn, don't block: a bug in the criteria must not stall every session's commits (file_hints already leaves broken source to other gates)."""
    try:
        from . import flowcheck as FC
        return FC.verdict(root, changes, msg)
    except Exception as e:
        print(f"⚠ LangGraph gate check failed (not blocking this time): {type(e).__name__}: {e}", flush=True)
        return None


def flow_record(root: Path, fv, session: str) -> None:
    """Log for the LangGraph gate (false-positive rate): only when every other gate passed; a commit rejected elsewhere never landed, logging it would be false."""
    if fv is None or not fv.found:
        return
    try:
        from . import flowcheck as FC
        FC.record(root, fv.found, session, fv.waiver, fv.kept)
    except Exception as e:
        print(f"⚠ LangGraph gate logging failed (commit unaffected): {type(e).__name__}: {e}", flush=True)


def check(root: Path, msg_file: Path) -> int:
    git_dir = Path(subprocess.run(["git", "-C", str(root), "rev-parse", "--git-dir"], capture_output=True,
                                  text=True, check=True).stdout.strip())
    if not git_dir.is_absolute():
        git_dir = root / git_dir
    if (git_dir / "MERGE_HEAD").exists():
        # Merge commits aren't checked, but they must not skip "every commit-msg overwrites the pending snapshot" — otherwise
        # an old snapshot left by a previous failed attempt (commit-msg passed but git never landed the commit) would be
        # released for real by this merge commit's post-commit.
        CL.queue_release(git_dir, [])
        return 0
    msg = "\n".join(ln for ln in msg_file.read_text(encoding="utf-8").splitlines() if not ln.startswith("#"))
    from . import features as F
    changes = staged(root)
    try:
        cards = F.load_cards(root)
    except F.FeatureError as e:
        print(f"⛔ Gideon commit gate: feature card malformed, fix it first: {e}", flush=True)
        return 1
    bad_owner = expert_ownership_problems(root, changes, cards)
    if bad_owner:
        print("⛔ Gideon commit gate: no owning expert (register one in config/experts.toml first; add a new one if none fits):\n  - "
              + "\n  - ".join(bad_owner), flush=True)
        return 1
    v = judge(changes, msg, cards)
    au_problems = agent_use_problems(root, changes, msg)
    if au_problems:
        v.ok = False
        v.problems += au_problems
    ch_problems = (chain_problems(root, changes) + chain_registry_problems(root, changes)
                   + removed_registration_problems(root, changes))
    if ch_problems:
        v.ok = False
        v.problems += ch_problems
    from . import credgate as CG                 # credential hard gate: no escape hatch
    cg_problems = CG.problems(root)
    if cg_problems:
        v.ok = False
        v.problems += cg_problems
    de_problems, de_waiver = design_eval_problems(root, changes, msg)
    if de_problems:
        v.ok = False
        v.problems += de_problems
    if de_waiver:
        v.waivers.append(de_waiver)
    kn_problems, kn_waiver, kn_consumed = knowledge_sync_problems(root, changes, msg, cards)
    if kn_problems:
        v.ok = False
        v.problems += kn_problems
    if kn_waiver:
        v.waivers.append(kn_waiver)
    sid = current_session()
    missing = unread_cards(root, changes, cards, sid)
    if missing:                                  # hint only, not blocking: reading receipts are checked only before writing (rules write gate)
        files = " ".join(_code_changes(changes)[:8])
        print(f"💡 hint: this session has no receipt for the current version of feature cards matched by the changed code: {', '.join(missing)}"
              f" (the rules write gate is what decides; not blocking here. To read them → bin/gideon-dev context "
              f"{'--session ' + sid + ' ' if sid else ''}--files {files})", flush=True)
    theirs = CL.foreign(root, sid, [p for _, p in changes])
    proxied: list = []
    if theirs:                                   # main-session proxy commit of leftover paths whose owner session has ended
        from . import mainsession as MS
        proxied, theirs = MS.split_proxyable(root, sid, theirs)
    if theirs:
        v.ok = False
        rows = ", ".join(f"{p} (session {o[:8]})" for p, o, _ in theirs[:8])
        mine = " ".join(p for p, _, _ in theirs[:8])
        v.problems.append(f"the index contains uncommitted paths changed by other sessions: {rows}"
                          f"\n    -> commit only your own: git restore --staged {mine} (the change stays in the worktree for its owner);"
                          "\n      never git add -A / commit -a / git stash. For a clean tree use dispatch's separate worktree;"
                          "\n      if that session is gone and the change really must be taken -> stop and report; the owner commits it in a terminal (terminal commits aren't checked)")
    # all blocking criteria must be settled before "proxy commit" writes trailers / logs: a blocked commit leaves no commit-proxy record
    others_ok = v.ok
    fv = flow_verdict(root, changes, msg)
    if fv is not None and fv.problems:
        v.ok = False
        v.problems += fv.problems
    if fv is not None and fv.waiver and not fv.kept:
        v.waivers.append(f"Flowgraph: {fv.waiver}")
    if others_ok:
        flow_record(root, fv, sid)
    if proxied and v.ok:
        from . import mainsession as MS
        with msg_file.open("a", encoding="utf-8") as fh:
            fh.write("\n" + MS.proxy_trailer(proxied) + "\n")
        MS.record(root, sid, "commit-proxy", "; ".join(f"{p} (session {o})" for p, o, _ in proxied))
    if v.waivers:
        with (git_dir / "gideon-gate-waivers.log").open("a", encoding="utf-8") as fh:
            for w in v.waivers:
                fh.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {w}\n")
    if not v.ok:
        print("⛔ Gideon commit gate:\n  - " + "\n  - ".join(v.problems), flush=True)
        return 1
    # Review debt is recorded last, only after the commit passes: if any gate above rejected this commit, the change never
    # landed and no "debt" should be recorded — otherwise a rejected commit (e.g. forgot tests) retried after fixing would
    # leave a debt item from the failed attempt pointing at a change that was never really committed.
    try:
        from . import review as RV      # imported here: review.py imports this module for CODE_RE/TEST_RE; avoids a cycle
        debt = RV.staged_debt(root)
        if debt:
            note = RV.record_debt(root, debt)
            if note:
                print(note, flush=True)
    except Exception as e:  # noqa: BLE001 — this whole block is advisory record-keeping (never blocks); any surprise (bad
        # files, broken config, git subprocess failures…) must not take the commit down; the point is the guarantee "never
        # infects the main flow", not "guess every type that can blow up" (adding types one by one never ends).
        print(f"⚠ review-debt check failed (commit unaffected): {type(e).__name__}: {e}", flush=True)
    # Can't release for real yet — commit-msg passing only means "this hook allows it"; the commit object isn't written,
    # and if git then fails (ref lock, disk full) the commit never lands and releasing would make the retry falsely
    # blocked. The real release moved to `claims.post_commit` (githooks/post-commit, after the commit is confirmed).
    # Always write (overwrite wholesale) even if kn_consumed is empty: a commit about to pass that consumes no claims
    # must still record that, overwriting a stale snapshot from a previous failed attempt (commit-msg passed but git
    # never wrote the commit) — otherwise an unrelated later successful commit would have post-commit dig up that stale
    # snapshot and wrongly consume a claim meant for the future.
    CL.queue_release(git_dir, kn_consumed)
    return 0
